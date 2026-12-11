"""Tests for Local Vulkan Whisper Large-v3 pipeline and Multi-API translation providers."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import ChunkMeta, RawSubtitleItem, RetryTaskRequest, TranslationOptions
from app.services import translation_service, whisper_service
from app.services.error_translator import humanize_error_text
from app.services.gemini_service import GeminiServiceError


def test_multi_provider_independent_keys_and_ollama_keyless(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    client = TestClient(app)

    # 1. Save Gemini key
    r1 = client.post(
        "/api/config",
        json={
            "api_key": "AIzaGeminiKey1111",
            "translation_provider": "gemini",
            "default_model": "gemini-3.5-flash-lite",
        },
    )
    assert r1.status_code == 200

    # 2. Save DeepSeek key without overwriting Gemini key
    r2 = client.post(
        "/api/config",
        json={
            "api_key": "sk-deepseek-22223333",
            "asr_engine": "local_whisper",
            "whisper_model": "large-v3-q5_0",
            "translation_provider": "deepseek",
            "translation_base_url": "https://api.deepseek.com/v1",
            "default_model": "deepseek-chat",
        },
    )
    assert r2.status_code == 200
    cfg2 = r2.json()
    assert cfg2["asr_engine"] == "local_whisper"
    assert cfg2["translation_provider"] == "deepseek"
    assert cfg2["providers_status"]["deepseek"]["has_api_key"] is True
    assert cfg2["providers_status"]["deepseek"]["masked_api_key"] == "sk-d...3333"
    assert cfg2["providers_status"]["gemini"]["has_api_key"] is True
    assert cfg2["providers_status"]["gemini"]["masked_api_key"] == "AIza...1111"

    # 3. Switch to Ollama (no API key needed!)
    r3 = client.post(
        "/api/config",
        json={
            "asr_engine": "local_whisper",
            "translation_provider": "ollama",
            "default_model": "qwen2.5:7b",
        },
    )
    assert r3.status_code == 200
    cfg3 = r3.json()
    assert cfg3["has_api_key"] is True
    assert cfg3["providers_status"]["ollama"]["needs_api_key"] is False


def test_openai_url_normalization_and_resilient_response_parser() -> None:
    assert translation_service.normalize_openai_base_url("https://api.deepseek.com", "deepseek") == "https://api.deepseek.com/v1"
    assert translation_service.normalize_openai_base_url("http://127.0.0.1:11434/v1/chat/completions", "ollama") == "http://127.0.0.1:11434/v1"

    # Parses <think> reasoning tags + fenced JSON
    raw_r1 = '<think>Let me translate carefully...</think>\n```json\n[{"i": 1, "t": "你好，世界"}, {"i": 2, "t": "欢迎回来"}]\n```'
    parsed = translation_service.parse_translation_response_text(raw_r1, {1, 2})
    assert parsed == {1: "你好，世界", 2: "欢迎回来"}

    # Parses line-pair fallback from small local models
    raw_lines = "1|第一句译文\n2|第二句译文"
    assert translation_service.parse_translation_response_text(raw_lines, {1, 2}) == {
        1: "第一句译文",
        2: "第二句译文",
    }

    # New natural error diagnoses: 402 Insufficient Balance & Ollama 11434 offline
    assert "余额不足" in humanize_error_text("HTTP 402: Insufficient Balance")
    assert "Ollama" in humanize_error_text("ConnectError: [WinError 10061] 127.0.0.1:11434 connection refused")


def test_local_whisper_pipeline_preserves_asr_on_translation_error_and_switches_api(
    tmp_path: Path, monkeypatch
) -> None:
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    manager = app.state.task_manager
    client = TestClient(app)

    client.post(
        "/api/config",
        json={
            "api_key": "sk-deepseek-empty",
            "asr_engine": "local_whisper",
            "translation_provider": "deepseek",
            "default_model": "deepseek-chat",
        },
    )

    state, _ = manager.create_task(
        original_filename="episode01.mp4",
        source_ext=".mp4",
        options=TranslationOptions(
            asr_engine="local_whisper",
            whisper_model="large-v3-q5_0",
            translation_provider="deepseek",
            model="deepseek-chat",
            target_language="简体中文",
        ),
    )
    t_dir = manager._task_dir(state.task_id)
    (t_dir / "audio.mp3").write_bytes(b"mp3")
    (t_dir / "chunks" / "chunk_000.mp3").write_bytes(b"c0")
    state.duration_ms = 60_000
    state.chunks = [
        ChunkMeta(index=0, offset_ms=0, end_ms=60_000, duration_ms=60_000, filename="chunk_000.mp3")
    ]
    manager._save_state(state)

    whisper_calls = 0
    used_providers: list[str] = []

    async def fake_ensure_engine(data_dir=None):
        return Path("whisper-cli.exe")

    monkeypatch.setattr(whisper_service, "ensure_whisper_engine", fake_ensure_engine)
    monkeypatch.setattr(whisper_service, "resolve_model_file", lambda mid, dd=None: Path("ggml-large-v3-q5_0.bin"))

    async def fake_whisper_transcribe(chunk_path, options, data_dir=None, on_chunk_progress=None):
        nonlocal whisper_calls
        whisper_calls += 1
        if on_chunk_progress:
            on_chunk_progress(50)
            on_chunk_progress(100)
        return [
            RawSubtitleItem(start_ms=500, end_ms=3200, original="Welcome to the lab.", translation=""),
            RawSubtitleItem(start_ms=3500, end_ms=6800, original="Let's start the experiment.", translation=""),
        ]

    async def fake_translate_batch(provider, api_key, base_url, segments, options, on_retry=None, on_usage=None):
        used_providers.append(provider)
        if provider == "deepseek":
            raise GeminiServiceError("当前翻译 API 账号余额不足或套餐额度已用完。", abort_task=True)
        if on_usage:
            on_usage({"input": 120, "output": 85, "thinking": 0})
        return {seg.index: f"[{provider}] 译文 {seg.index}" for seg in segments}

    monkeypatch.setattr(whisper_service, "transcribe_chunk_with_whisper", fake_whisper_transcribe)
    monkeypatch.setattr(translation_service, "translate_subtitles_batch", fake_translate_batch)

    # First run: Whisper succeeds (extracting 2 lines), DeepSeek fails with 402 Insufficient Balance
    asyncio.run(manager.run_task(state.task_id))
    mid_state = manager.get_task(state.task_id)
    assert whisper_calls == 1
    assert mid_state.stage == "partial_failed"
    assert len(mid_state.subtitles) == 2
    assert mid_state.subtitles[0].original == "Welcome to the lab."
    assert "余额不足" in (mid_state.error or "")

    # Now user switches provider to Ollama and retries -> Whisper MUST NOT re-run (whisper_calls stays 1!)
    async def _do_retry() -> None:
        manager.retry_task(
            state.task_id,
            RetryTaskRequest(translation_provider="ollama", model="qwen2.5:7b"),
        )
        if manager._queue_worker_task:
            await manager._queue_worker_task

    asyncio.run(_do_retry())

    final_state = manager.get_task(state.task_id)
    assert whisper_calls == 1
    assert used_providers == ["deepseek", "ollama"]
    assert final_state.stage == "completed"
    assert final_state.subtitles[0].translation == "[ollama] 译文 1"
    assert final_state.subtitles[1].translation == "[ollama] 译文 2"
    assert final_state.token_usage.input_tokens == 120


def test_real_deployed_vulkan_whisper_and_large_v3_status() -> None:
    status = whisper_service.get_whisper_status()
    assert status.engine_installed is True
    q5 = next(m for m in status.models if m.id == "large-v3-q5_0")
    assert q5.installed is True
    assert whisper_service.resolve_vad_model_file() is not None


def test_whisper_hallucination_repetition_loop_dedup() -> None:
    items = [
        RawSubtitleItem(start_ms=0, end_ms=2000, original="Real line one.", translation=""),
        *[
            RawSubtitleItem(
                start_ms=2000 + i * 2000,
                end_ms=4000 + i * 2000,
                original="I'm going to show you how to make a new video.",
                translation="",
            )
            for i in range(10)
        ],
        RawSubtitleItem(start_ms=25000, end_ms=28000, original="Real line two.", translation=""),
    ]
    cleaned = whisper_service._deduplicate_hallucination_runs(items)
    assert len(cleaned) == 3
    assert cleaned[0].original == "Real line one."
    assert cleaned[2].original == "Real line two."
