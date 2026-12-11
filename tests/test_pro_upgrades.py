"""Tests for tail clamping, line wrapping, find/replace, cache cleanup, retranscribe, and video muxing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import ChunkMeta, SubtitleSegment, TranslationOptions
from app.services import ffmpeg_service
from app.services.exporter import wrap_long_subtitle_line
from app.services.timeline_service import clamp_tail_durations


def test_tail_duration_clamping_and_long_line_wrapping() -> None:
    segs = [
        # Normal 3s cue -> untouched
        SubtitleSegment(index=1, start_ms=1_000, end_ms=4_000, original="Hello there.", translation="你好呀。"),
        # 180s lingering VAD tail -> clamped to natural duration (<= 9.5s)
        SubtitleSegment(
            index=2,
            start_ms=10_000,
            end_ms=190_000,
            original="You get closer to a climax.",
            translation="你越来越接近高潮了。",
        ),
    ]
    clamped = clamp_tail_durations(segs)
    assert clamped[0].end_ms == 4_000
    assert 13_000 <= clamped[1].end_ms <= 19_500

    # Long CJK line splits cleanly at punctuation near middle
    long_zh = "这是一段非常非常长的中文双语字幕测试内容，用来验证标点处自动拆分成两行显示的效果。"
    wrapped_zh = wrap_long_subtitle_line(long_zh)
    assert "\n" in wrapped_zh
    left_zh, right_zh = wrapped_zh.split("\n", 1)
    assert left_zh.endswith("，")
    assert len(right_zh) > 5

    # Long English line splits cleanly at punctuation or space
    long_en = "This is a fairly long English subtitle sentence, which should split cleanly into two balanced lines."
    wrapped_en = wrap_long_subtitle_line(long_en)
    assert "\n" in wrapped_en

    # Short line stays single-line
    assert "\n" not in wrap_long_subtitle_line("Short subtitle line.")


def test_find_replace_and_cache_cleanup_preserves_subtitles(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    manager = app.state.task_manager
    client = TestClient(app)

    # Create a completed task with heavy dummy media files
    done_state, done_src = manager.create_task("lesson01.mp4", ".mp4", TranslationOptions())
    done_src.write_bytes(b"X" * 500_000)
    (manager._task_dir(done_state.task_id) / "audio.mp3").write_bytes(b"A" * 100_000)
    (manager._chunks_dir(done_state.task_id) / "chunk_000.mp3").write_bytes(b"C" * 50_000)
    done_state.stage = "completed"
    done_state.subtitles = [
        SubtitleSegment(index=1, start_ms=0, end_ms=2000, original="Use Ollama today.", translation="今天用奥拉玛跑模型。"),
        SubtitleSegment(index=2, start_ms=2500, end_ms=5000, original="Ollama is fast.", translation="奥拉玛速度很快。"),
    ]
    manager._save_state(done_state)

    # Create a failed task whose media MUST NOT be cleaned
    fail_state, fail_src = manager.create_task("unfinished.mp4", ".mp4", TranslationOptions())
    fail_src.write_bytes(b"Y" * 300_000)
    fail_state.stage = "partial_failed"
    manager._save_state(fail_state)

    # 1. Bulk find & replace
    fr_resp = client.post(
        f"/api/tasks/{done_state.task_id}/subtitles/replace",
        json={"find": "奥拉玛", "replace": "Ollama", "field": "translation"},
    )
    assert fr_resp.status_code == 200
    fr_data = fr_resp.json()
    assert fr_data["replaced_count"] == 2
    assert fr_data["task"]["subtitles"][0]["translation"] == "今天用Ollama跑模型。"
    assert fr_data["task"]["subtitles"][1]["translation"] == "Ollama速度很快。"

    # 2. Cache stats & cleanup
    stats = client.get("/api/system/cache-stats").json()
    assert stats["cleanable_task_count"] == 1
    assert stats["cleanable_bytes"] == 650_000

    clean = client.post("/api/system/cleanup-cache").json()
    assert clean["cleaned_tasks"] == 1
    assert clean["freed_bytes"] == 650_000
    assert not done_src.exists()
    assert fail_src.exists()  # Unfinished task untouched!

    # Subtitles remain intact & exportable after cache cleanup!
    exp = client.get(f"/api/tasks/{done_state.task_id}/export?format=srt")
    assert exp.status_code == 200
    assert "Ollama速度很快。" in exp.text


def test_ffmpeg_soft_subtitle_muxing_real_video(tmp_path: Path) -> None:
    status = ffmpeg_service.get_ffmpeg_status()
    if not status.ffmpeg_installed or not status.ffmpeg_path:
        return

    src_mp4 = tmp_path / "tiny.mp4"
    proc = subprocess.run(
        [
            status.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x180:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(src_mp4),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0 and src_mp4.is_file()

    srt_content = "1\n00:00:00,000 --> 00:00:00,900\n你好世界\nHello world\n"
    out_mkv = tmp_path / "tiny_softsub.mkv"
    produced = ffmpeg_service.export_video_with_subtitles(src_mp4, srt_content, out_mkv, burn_mode="soft")
    assert produced.is_file()
    assert produced.stat().st_size > 1000


def test_glossary_presets_folder_picker_and_remembered_export_dir(tmp_path: Path, monkeypatch) -> None:
    from app.api import routes as api_routes

    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    manager = app.state.task_manager
    client = TestClient(app)

    # 1. Built-in presets loaded by default
    r_list = client.get("/api/glossary-presets")
    assert r_list.status_code == 200
    presets = r_list.json()
    assert len(presets) >= 4
    assert all(p["builtin"] is True for p in presets)

    # 2. Save custom preset & verify persistence
    r_save = client.post(
        "/api/glossary-presets",
        json={"name": "医学纪录片", "content": "Hirudo -> 医蛭；保留拉丁学名"},
    )
    assert r_save.status_code == 200
    saved_list = r_save.json()
    custom = next(p for p in saved_list if not p["builtin"] and p["name"] == "医学纪录片")
    assert "医蛭" in custom["content"]

    # Built-in preset cannot be deleted
    assert client.delete("/api/glossary-presets/builtin_tech_ai").status_code == 400
    # Custom preset can be deleted
    r_del = client.delete(f"/api/glossary-presets/{custom['id']}")
    assert r_del.status_code == 200
    assert all(p["id"] != custom["id"] for p in r_del.json())

    # 3. Folder picker endpoint (selected & cancelled)
    monkeypatch.setattr(api_routes, "_pick_folder_native_sync", lambda title, init: str(tmp_path / "chosen_dir"))
    r_pick = client.post("/api/system/pick-folder", json={"title": "选目录"})
    assert r_pick.status_code == 200
    assert r_pick.json() == {"path": str(tmp_path / "chosen_dir"), "cancelled": False}

    monkeypatch.setattr(api_routes, "_pick_folder_native_sync", lambda title, init: None)
    r_cancel = client.post("/api/system/pick-folder", json={"title": "选目录"})
    assert r_cancel.status_code == 200
    assert r_cancel.json() == {"path": None, "cancelled": True}

    # 4. Batch export remembers custom output folder
    st, _ = manager.create_task("clip.mp4", ".mp4", TranslationOptions())
    st.stage = "completed"
    st.subtitles = [SubtitleSegment(index=1, start_ms=0, end_ms=2000, original="Hi", translation="嗨")]
    manager._save_state(st)

    custom_export = tmp_path / "my_custom_exports"
    r_exp = client.post(
        "/api/batch/export-folder",
        json={"task_ids": [st.task_id], "formats": ["srt"], "output_dir": str(custom_export)},
    )
    assert r_exp.status_code == 200
    assert client.get("/api/batch/default-export-dir").json()["default_output_dir"] == str(custom_export.resolve())


def test_hidden_subprocess_kwargs_gpu_load_mode_and_auto_cleanup(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import os
    from app.api import routes as api_routes
    from app.models import ConfigPayload, RawSubtitleItem
    from app.services import gemini_service
    from app.services.proc_utils import hidden_subprocess_kwargs

    # 1. Verify Windows hidden subprocess flags never include DETACHED_PROCESS
    kw_idle = hidden_subprocess_kwargs("idle")
    assert kw_idle["stdin"] == subprocess.DEVNULL
    if os.name == "nt":
        assert kw_idle["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert not (kw_idle["creationflags"] & getattr(subprocess, "DETACHED_PROCESS", 0x8))
        assert kw_idle["startupinfo"].wShowWindow == subprocess.SW_HIDE

    # 2. Verify gpu_load_mode & auto_cleanup_cache persistence
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    manager = app.state.task_manager
    client = TestClient(app)

    r_cfg = client.post(
        "/api/config",
        json={
            "api_key": "AIzaAutoCleanTest",
            "gpu_load_mode": "balanced",
            "auto_cleanup_cache": True,
        },
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["gpu_load_mode"] == "balanced"
    assert r_cfg.json()["auto_cleanup_cache"] is True

    # 3. Verify pick-files and resolve-dropped-paths
    sample_vid = tmp_path / "movie.mp4"
    sample_vid.write_bytes(b"video-bytes")
    monkeypatch.setattr(api_routes, "_pick_files_native_sync", lambda title: [str(sample_vid)])
    r_pf = client.post("/api/system/pick-files", json={"title": "选文件"})
    assert r_pf.status_code == 200
    assert r_pf.json()["files"][0]["name"] == "movie.mp4"

    r_drop = client.post("/api/system/resolve-dropped-paths", json={"paths": [str(sample_vid), str(tmp_path / "note.txt")]})
    assert r_drop.status_code == 200
    assert len(r_drop.json()["files"]) == 1

    # 4. Verify auto_cleanup_cache deletes temp media right after task completes while keeping subtitles + sidecar
    st, src_copy = manager.create_task(
        "auto_clean.mp4",
        ".mp4",
        TranslationOptions(asr_engine="gemini_audio", auto_cleanup_cache=True),
        auto_export_sidecar=True,
        sidecar_format="srt",
    )
    src_copy.write_bytes(b"V" * 40_000)
    t_dir = manager._task_dir(st.task_id)
    (t_dir / "audio.mp3").write_bytes(b"A" * 20_000)
    (t_dir / "chunks" / "chunk_000.mp3").write_bytes(b"C" * 10_000)
    st.duration_ms = 5_000
    st.chunks = [ChunkMeta(index=0, offset_ms=0, end_ms=5_000, duration_ms=5_000, filename="chunk_000.mp3")]
    manager._save_state(st)

    async def fake_transcribe(api_key, chunk_path, chunk_duration_ms, options, on_retry=None):
        return [RawSubtitleItem(start_ms=0, end_ms=2000, original="Done", translation="完成")]

    monkeypatch.setattr(gemini_service, "transcribe_and_translate_chunk", fake_transcribe)
    asyncio.run(manager.run_task(st.task_id))

    after = manager.get_task(st.task_id)
    assert after.stage == "completed"
    assert len(after.subtitles) == 1
    assert not src_copy.exists()
    assert not (t_dir / "audio.mp3").exists()
    assert not (t_dir / "chunks" / "chunk_000.mp3").exists()
    assert after.sidecar_exported_path is not None
    assert Path(after.sidecar_exported_path).is_file()
