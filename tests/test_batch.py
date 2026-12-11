"""Integration tests for batch scan, zero-copy local import, FIFO queue, sidecar & ZIP export."""

from __future__ import annotations

import asyncio
import io
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import ConfigPayload, RawSubtitleItem, SubtitleSegment, TranslationOptions
from app.services import ffmpeg_service, gemini_service


def test_batch_scan_and_local_import_fifo_sidecar_and_zip(tmp_path: Path, monkeypatch) -> None:
    # Prepare fake media folder with nested file & non-media file
    media_dir = tmp_path / "videos"
    sub_dir = media_dir / "nested"
    sub_dir.mkdir(parents=True)
    f1 = media_dir / "01_intro.mp4"
    f2 = media_dir / "02_lesson.mkv"
    f3 = sub_dir / "01_intro.mp4"  # same stem to verify ZIP collision deduplication
    ignored = media_dir / "readme.txt"
    for f in (f1, f2, f3, ignored):
        f.write_bytes(b"dummy-data")

    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    app.state.settings_manager.update_config(ConfigPayload(api_key="AIzaBatchTest1234"))

    monkeypatch.setattr(
        ffmpeg_service,
        "get_ffmpeg_status",
        lambda: __import__("app.models", fromlist=["SystemStatusResponse"]).SystemStatusResponse(
            ffmpeg_installed=True,
            ffmpeg_path="ffmpeg",
            install_guide={"winget": "winget install Gyan.FFmpeg"},
        ),
    )

    def fake_extract(input_path: Path, output_mp3_path: Path) -> int:
        output_mp3_path.parent.mkdir(parents=True, exist_ok=True)
        output_mp3_path.write_bytes(b"fake-mp3")
        return 10_000

    monkeypatch.setattr(ffmpeg_service, "extract_and_compress_audio", fake_extract)

    active_calls = 0
    max_concurrent_calls = 0

    async def fake_transcribe(api_key, chunk_path, chunk_duration_ms, options, on_retry=None):
        nonlocal active_calls, max_concurrent_calls
        active_calls += 1
        max_concurrent_calls = max(max_concurrent_calls, active_calls)
        await asyncio.sleep(0.05)
        active_calls -= 1
        return [
            RawSubtitleItem(
                start_ms=500,
                end_ms=2500,
                original="Hello batch",
                translation="你好批量",
            )
        ]

    monkeypatch.setattr(gemini_service, "transcribe_and_translate_chunk", fake_transcribe)

    with TestClient(app) as client:
        # 1. Scan non-recursive (quoted path supported)
        scan_resp = client.post(
            "/api/batch/scan",
            json={"path": f'"{media_dir}"', "recursive": False},
        )
        assert scan_resp.status_code == 200
        names = [x["name"] for x in scan_resp.json()["files"]]
        assert names == ["01_intro.mp4", "02_lesson.mkv"]

        # 2. Scan recursive
        rec_resp = client.post(
            "/api/batch/scan",
            json={"path": str(media_dir), "recursive": True},
        )
        assert rec_resp.status_code == 200
        assert len(rec_resp.json()["files"]) == 3

        # 3. Import all 3 local files with auto_export_sidecar=True
        imp_resp = client.post(
            "/api/batch/import-local",
            json={
                "file_paths": [str(f1), str(f2), str(f3)],
                "auto_export_sidecar": True,
                "sidecar_format": "srt",
                "sidecar_mode": "bilingual_trans_first",
            },
        )
        assert imp_resp.status_code == 200
        created = imp_resp.json()
        assert len(created) == 3

        # Zero-copy verification: no source.* file inside task_dir
        for item in created:
            t_dir = app.state.task_manager._task_dir(item["task_id"])
            assert list(t_dir.glob("source.*")) == []

        # Poll until FIFO queue completes all 3 tasks
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            q_stat = client.get("/api/batch/status").json()
            if q_stat["completed_count"] == 3 and q_stat["running_count"] == 0 and q_stat["queued_count"] == 0:
                break
            time.sleep(0.05)

        final_q = client.get("/api/batch/status").json()
        assert final_q["completed_count"] == 3
        # Sequential execution guarantee
        assert max_concurrent_calls == 1

        # Verify sidecar .srt files generated alongside source videos
        for src in (f1, f2, f3):
            sidecar = src.with_suffix(".srt")
            assert sidecar.is_file()
            text = sidecar.read_text(encoding="utf-8")
            assert "你好批量\nHello batch" in text

        # Verify editing subtitle updates sidecar file automatically
        first_id = created[0]["task_id"]
        patch_resp = client.patch(
            f"/api/tasks/{first_id}/subtitles/1",
            json={"translation": "已校对批量字幕"},
        )
        assert patch_resp.status_code == 200
        assert "已校对批量字幕" in f1.with_suffix(".srt").read_text(encoding="utf-8")

        # 4. Verify ZIP export with duplicate stem deduplication
        zip_resp = client.get("/api/batch/export-zip?format=srt&mode=bilingual_trans_first")
        assert zip_resp.status_code == 200
        assert zip_resp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            arc_names = sorted(zf.namelist())
            assert arc_names == ["01_intro (2).srt", "01_intro.srt", "02_lesson.srt"]
            intro_contents = [
                zf.read("01_intro.srt").decode("utf-8"),
                zf.read("01_intro (2).srt").decode("utf-8"),
            ]
            assert any("已校对批量字幕" in text for text in intro_contents)


def test_batch_queue_pause_resume_cancel_and_retry_failed(tmp_path: Path, monkeypatch) -> None:
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    a = media_dir / "a.mp3"
    b = media_dir / "b.mp3"
    a.write_bytes(b"a")
    b.write_bytes(b"b")

    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    app.state.settings_manager.update_config(ConfigPayload(api_key="AIzaQueueTest1234"))
    monkeypatch.setattr(
        ffmpeg_service,
        "get_ffmpeg_status",
        lambda: __import__("app.models", fromlist=["SystemStatusResponse"]).SystemStatusResponse(
            ffmpeg_installed=True,
            ffmpeg_path="ffmpeg",
            install_guide={"winget": "winget install Gyan.FFmpeg"},
        ),
    )

    with TestClient(app) as client:
        # Pause before importing so tasks stay queued
        pause_resp = client.post("/api/batch/pause")
        assert pause_resp.status_code == 200
        assert pause_resp.json()["paused"] is True

        imp = client.post(
            "/api/batch/import-local",
            json={"file_paths": [str(a), str(b)], "auto_export_sidecar": False},
        )
        assert imp.status_code == 200
        tasks = imp.json()
        assert len(tasks) == 2

        qs = client.get("/api/batch/status").json()
        assert qs["queued_count"] == 2
        assert qs["running_count"] == 0

        # Cancel second task while queued
        cancel_resp = client.post(f"/api/tasks/{tasks[1]['task_id']}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["stage"] == "failed"

        qs2 = client.get("/api/batch/status").json()
        assert qs2["queued_count"] == 1
        assert qs2["failed_count"] == 1

        # Retry all failed re-enqueues the cancelled task (still paused)
        retry_resp = client.post("/api/batch/retry-failed")
        assert retry_resp.status_code == 200
        assert retry_resp.json()["retried_count"] == 1
        assert retry_resp.json()["status"]["queued_count"] == 2

        resume_resp = client.post("/api/batch/resume")
        assert resume_resp.status_code == 200
        assert resume_resp.json()["paused"] is False


def test_batch_selective_multiformat_zip_and_folder_export(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data", env_file=tmp_path / ".env")
    manager = app.state.task_manager

    seeded: list[str] = []
    for name, orig, trans in [
        ("视频一.mp4", "Line one.", "第一行。"),
        ("视频二.mp4", "Line two.", "第二行。"),
        ("视频三.mp4", "Line three.", "第三行。"),
    ]:
        st, _ = manager.create_task(
            original_filename=name,
            source_ext=".mp4",
            options=TranslationOptions(),
        )
        st.stage = "completed"
        st.duration_ms = 5000
        st.subtitles = [
            SubtitleSegment(
                index=1,
                start_ms=500,
                end_ms=2500,
                original=orig,
                translation=trans,
            )
        ]
        manager._save_state(st)
        seeded.append(st.task_id)

    t1, _t2, t3 = seeded
    with TestClient(app) as client:
        # 1. Default export dir endpoint
        dir_resp = client.get("/api/batch/default-export-dir")
        assert dir_resp.status_code == 200
        assert "default_output_dir" in dir_resp.json()

        # 2. Selective multi-format ZIP (t1 & t3 only, srt + txt, translation_only)
        zip_resp = client.get(
            f"/api/batch/export-zip?formats=srt,txt&mode=translation_only&task_ids={t1},{t3}"
        )
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = sorted(zf.namelist())
            assert names == ["视频一.srt", "视频一.txt", "视频三.srt", "视频三.txt"]
            assert zf.read("视频一.txt").decode("utf-8") == "第一行。\n"
            assert zf.read("视频三.txt").decode("utf-8") == "第三行。\n"
            assert "Line one." not in zf.read("视频一.srt").decode("utf-8")

        # 3. Direct batch export to local folder (auto-creates directory)
        out_dir = tmp_path / "out_subs"
        folder_resp = client.post(
            "/api/batch/export-folder",
            json={
                "task_ids": [t1, t3],
                "formats": ["srt", "vtt"],
                "mode": "bilingual_trans_first",
                "output_dir": str(out_dir),
            },
        )
        assert folder_resp.status_code == 200
        data = folder_resp.json()
        assert data["file_count"] == 4
        assert Path(data["output_dir"]) == out_dir.resolve()
        assert (out_dir / "视频一.srt").is_file()
        assert (out_dir / "视频一.vtt").is_file()
        assert (out_dir / "视频三.srt").is_file()
        assert (out_dir / "视频三.vtt").is_file()
        assert (out_dir / "视频一.vtt").read_text(encoding="utf-8").startswith("WEBVTT\n\n")
        assert not (out_dir / "视频二.srt").exists()
