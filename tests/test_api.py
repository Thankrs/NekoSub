"""API & orchestration integration tests (using isolated temp data_dir & mocked Gemini)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import ChunkMeta, RawSubtitleItem, SubtitleSegment, TranslationOptions
from app.services import gemini_service


def test_basic_endpoints_config_and_export(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    client = TestClient(app)

    # SPA root
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Gemini 原生音视频字幕提取与 AI 翻译" in resp.text

    # System FFmpeg check
    sys_resp = client.get("/api/system/status")
    assert sys_resp.status_code == 200
    sys_data = sys_resp.json()
    assert isinstance(sys_data["ffmpeg_installed"], bool)
    assert sys_data["install_guide"]["winget"] == "winget install Gyan.FFmpeg"

    # Config persistence & masking
    save_resp = client.post(
        "/api/config",
        json={
            "api_key": "AIzaTestSecretKey1234",
            "default_model": "gemini-2.5-flash",
            "target_language": "简体中文",
            "translation_style": "专业严谨",
            "glossary_notes": "LLM -> 大语言模型",
            "concurrency": 2,
        },
    )
    assert save_resp.status_code == 200
    saved = save_resp.json()
    assert saved["has_api_key"] is True
    assert saved["masked_api_key"] == "AIza...1234"
    assert saved["concurrency"] == 2
    assert "GEMINI_API_KEY=AIzaTestSecretKey1234" in (tmp_path / ".env").read_text(encoding="utf-8")

    # Seed a completed task with a Chinese filename to verify edit + RFC 5987 export
    manager = app.state.task_manager
    state, _ = manager.create_task(
        original_filename="测试课程_第一讲.mp4",
        source_ext=".mp4",
        options=TranslationOptions(),
    )
    state.stage = "completed"
    state.duration_ms = 10_000
    state.subtitles = [
        SubtitleSegment(
            index=1,
            start_ms=500,
            end_ms=3000,
            original="Hello world.",
            translation="你好世界。",
        )
    ]
    manager._save_state(state)

    # Patch subtitle text
    patch_resp = client.patch(
        f"/api/tasks/{state.task_id}/subtitles/1",
        json={"translation": "世界，你好！"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["translation"] == "世界，你好！"

    # Export SRT with non-ASCII filename
    exp_resp = client.get(f"/api/tasks/{state.task_id}/export?format=srt&mode=bilingual_trans_first")
    assert exp_resp.status_code == 200
    assert "filename*=UTF-8''" in exp_resp.headers["content-disposition"]
    assert "世界，你好！\nHello world." in exp_resp.text


def test_retry_only_reuses_cached_chunks_and_retranslate(tmp_path: Path, monkeypatch) -> None:
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    manager = app.state.task_manager
    manager.settings.update_config(
        __import__("app.models", fromlist=["ConfigPayload"]).ConfigPayload(api_key="AIzaMockKey9999")
    )

    state, _ = manager.create_task(
        original_filename="lecture.mp3",
        source_ext=".mp3",
        options=TranslationOptions(model="gemini-2.5-flash", concurrency=1),
    )
    task_dir = manager._task_dir(state.task_id)
    (task_dir / "audio.mp3").write_bytes(b"fake-mp3")
    (task_dir / "chunks" / "chunk_000.mp3").write_bytes(b"c0")
    (task_dir / "chunks" / "chunk_001.mp3").write_bytes(b"c1")
    state.duration_ms = 600_000
    state.chunks = [
        ChunkMeta(index=0, offset_ms=0, end_ms=300_000, duration_ms=300_000, filename="chunk_000.mp3", status="completed"),
        ChunkMeta(index=1, offset_ms=300_000, end_ms=600_000, duration_ms=300_000, filename="chunk_001.mp3", status="failed", error="429"),
    ]
    # Cache chunk 0 result
    (task_dir / "cache" / "chunk_000.json").write_text(
        json.dumps([{"start_ms": 1000, "end_ms": 3000, "original": "Part one", "translation": "第一部分"}]),
        encoding="utf-8",
    )
    state.stage = "partial_failed"
    manager._save_state(state)

    called_chunks: list[str] = []

    async def fake_transcribe_chunk(api_key, chunk_path, chunk_duration_ms, options, on_retry=None):
        called_chunks.append(chunk_path.name)
        return [
            RawSubtitleItem(
                start_ms=2000,
                end_ms=5000,
                original="Part two",
                translation="第二部分",
            )
        ]

    async def fake_retranslate_batch(api_key, segments, options, on_retry=None):
        return {seg.index: f"[{options.translation_style}] {seg.original}" for seg in segments}

    monkeypatch.setattr(gemini_service, "transcribe_and_translate_chunk", fake_transcribe_chunk)
    monkeypatch.setattr(gemini_service, "retranslate_subtitles_batch", fake_retranslate_batch)

    # Run retry_only: only chunk_001 should be sent to Gemini; chunk_000 must use cache
    asyncio.run(manager.run_task(state.task_id, retry_only=True))
    updated = manager.get_task(state.task_id)

    assert called_chunks == ["chunk_001.mp3"]
    assert updated.stage == "completed"
    assert len(updated.subtitles) == 2
    assert updated.subtitles[0].start_ms == 1000
    assert updated.subtitles[1].start_ms == 302_000  # 300_000 offset + 2000

    # Run text-only retranslate
    updated.options.translation_style = "学术课程"
    asyncio.run(manager.run_retranslate(state.task_id))
    retranslated = manager.get_task(state.task_id)
    assert retranslated.stage == "completed"
    assert retranslated.subtitles[0].translation == "[学术课程] Part one"
    assert retranslated.subtitles[1].translation == "[学术课程] Part two"


def test_run_with_backoff_retries_on_429(monkeypatch) -> None:
    calls = 0
    retry_logs: list[tuple[int, float]] = []

    async def fake_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def flaky_op() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: retry in 2s")
        return "ok"

    async def on_retry(attempt: int, delay: float, reason: str) -> None:
        retry_logs.append((attempt, delay))

    result = asyncio.run(
        gemini_service.run_with_backoff(flaky_op, on_retry=on_retry, max_retries=4, base_delay=1.0)
    )
    assert result == "ok"
    assert calls == 3
    assert len(retry_logs) == 2

