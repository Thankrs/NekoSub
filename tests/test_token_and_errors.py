"""Unit & integration tests for token optimization, silence compaction, and natural-language errors."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.main import create_app
from app.models import (
    ChunkMeta,
    ChunkTimeSegment,
    ConfigPayload,
    RawSubtitleItem,
    TranslationOptions,
)
from app.services import ffmpeg_service, gemini_service
from app.services.error_translator import diagnose_error, humanize_error_text
from app.services.gemini_service import GeminiServiceError
from app.services.timeline_service import merge_mapped_chunks, remap_compact_chunk_items


REAL_DAILY_429_RAW = (
    "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota, "
    "please check your plan and billing details. For more information on this error, head to: "
    "https://ai.google.dev/gemini-api/docs/rate-limits. To monitor your current usage, head to: "
    "https://ai.dev/rate-limit. \\n* Quota exceeded for metric: "
    "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 20, "
    "model: gemini-3.6-flash\\nPlease retry in 21h9m29.41s.', 'status': 'RESOURCE_EXHAUSTED', "
    "'details': [{'@type': 'type.googleapis.com/google.rpc.QuotaFailure', 'violations': "
    "[{'quotaMetric': 'generativelanguage.googleapis.com/generate_content_free_tier_requests', "
    "'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier', "
    "'quotaDimensions': {'location': 'global', 'model': 'gemini-3.6-flash'}, "
    "'quotaValue': '20'}]}, {'@type': 'type.googleapis.com/google.rpc.RetryInfo', "
    "'retryDelay': '76169s'}]}}"
)


def test_compute_active_speech_spans_and_100_percent_silence() -> None:
    # Entire clip is silent -> returns empty list (0 Gemini requests!)
    assert ffmpeg_service.compute_active_speech_spans(60_000, [(0, 60_000)]) == []

    # Short pause (1.2s) kept intact; long silences (10s at start, 20s in middle) excised with 300ms pad
    silences = [
        (0, 10_000),       # leading 10s silence -> cut [0, 9700]
        (15_000, 16_200),  # 1.2s breath pause (< 2.0s) -> preserved
        (20_000, 40_000),  # 20s silence -> cut [20300, 39700]
    ]
    spans = ffmpeg_service.compute_active_speech_spans(50_000, silences, min_excise_ms=2000, pad_ms=300)
    assert spans == [(9_700, 20_300), (39_700, 50_000)]

    packed = ffmpeg_service.pack_speech_spans_into_chunks(spans, silences)
    assert len(packed) == 1
    segs = packed[0]
    assert len(segs) == 2
    assert segs[0] == ChunkTimeSegment(
        compact_start_ms=0,
        compact_end_ms=10_600,
        orig_start_ms=9_700,
        orig_end_ms=20_300,
    )
    assert segs[1] == ChunkTimeSegment(
        compact_start_ms=10_600,
        compact_end_ms=20_900,
        orig_start_ms=39_700,
        orig_end_ms=50_000,
    )


def test_piecewise_remap_and_seam_straddle_clamping() -> None:
    chunk = ChunkMeta(
        index=0,
        offset_ms=10_000,
        end_ms=60_000,
        duration_ms=20_000,
        filename="chunk_000.mp3",
        segments=[
            ChunkTimeSegment(
                compact_start_ms=0,
                compact_end_ms=10_000,
                orig_start_ms=10_000,
                orig_end_ms=20_000,
            ),
            ChunkTimeSegment(
                compact_start_ms=10_000,
                compact_end_ms=20_000,
                orig_start_ms=50_000,
                orig_end_ms=60_000,
            ),
        ],
    )
    raw_items = [
        # Inside first speech span [1000..4000] -> [11000..14000]
        RawSubtitleItem(start_ms=1_000, end_ms=4_000, original="First line", translation="第一句"),
        # Straddles seam at 10_000ms (mostly in second span: 9800..13000 -> overlap1=200, overlap2=3000)
        # Must clamp cleanly to second span [50_000..53_000] instead of spanning 30s silent gap!
        RawSubtitleItem(start_ms=9_800, end_ms=13_000, original="Second line", translation="第二句"),
    ]
    remapped = remap_compact_chunk_items(raw_items, chunk.segments)
    assert len(remapped) == 2
    assert (remapped[0].start_ms, remapped[0].end_ms) == (11_000, 14_000)
    assert (remapped[1].start_ms, remapped[1].end_ms) == (50_000, 53_000)

    merged = merge_mapped_chunks([(chunk, raw_items)], total_duration_ms=60_000)
    assert len(merged) == 2
    assert (merged[0].start_ms, merged[0].end_ms) == (11_000, 14_000)
    assert (merged[1].start_ms, merged[1].end_ms) == (50_000, 53_000)


def test_natural_language_error_translator_covers_all_common_failures() -> None:
    # 1. Real 429 Daily Free-Tier Quota Exhausted
    d_daily = diagnose_error(REAL_DAILY_429_RAW)
    assert d_daily.retryable is False
    assert d_daily.abort_task is True
    assert "20" in d_daily.user_message
    assert "21 小时" in d_daily.user_message
    assert "gemini-3.5-flash-lite" in d_daily.user_message
    assert "{'error'" not in d_daily.user_message
    assert "RESOURCE_EXHAUSTED" not in d_daily.user_message

    # 2. Short per-minute 429 rate limit -> retryable
    d_rpm = diagnose_error("429 RESOURCE_EXHAUSTED: Quota exceeded per minute, please retry in 12s")
    assert d_rpm.retryable is True
    assert d_rpm.abort_task is False
    assert d_rpm.retry_delay_s == 12.0
    assert "{'error'" not in d_rpm.user_message

    # 3. Free tier limit: 0
    d_zero = diagnose_error("429 RESOURCE_EXHAUSTED: free_tier_requests, limit: 0, model: gemini-2.5-pro")
    assert d_zero.retryable is False
    assert d_zero.abort_task is True
    assert "免费配额为 0" in d_zero.user_message

    # 4. Invalid API key, unsupported region, 404 model, 503 overload, network timeout, FFmpeg no audio
    assert "密钥无效" in humanize_error_text("400 API_KEY_INVALID: API key not valid")
    assert "地区" in humanize_error_text("403 FAILED_PRECONDITION: User location is not supported")
    assert "找不到所选的 AI 模型" in humanize_error_text("404 NOT_FOUND: models/gemini-2.5-flash is not found")
    assert "繁忙" in humanize_error_text("503 UNAVAILABLE: The model is overloaded")
    assert "网络" in humanize_error_text("httpx.ConnectTimeout: timed out connecting to generativelanguage.googleapis.com")
    assert "没有检测到音轨" in humanize_error_text("Output file #0 does not contain any stream")


def test_thinking_config_and_transcribe_only_mode() -> None:
    tc_g3 = gemini_service.build_thinking_config("gemini-3.5-flash")
    assert tc_g3 is not None
    assert tc_g3.thinking_level is not None

    tc_g25 = gemini_service.build_thinking_config("gemini-2.5-flash")
    assert tc_g25 is not None
    assert tc_g25.thinking_budget == 0

    assert gemini_service.is_transcribe_only("不翻译（仅提取原文）") is True
    assert gemini_service.is_transcribe_only("简体中文") is False

    opts_only = TranslationOptions(target_language="不翻译（仅提取原文）")
    prompt_only = gemini_service.build_chunk_prompt(10_000, opts_only)
    assert "{s,e,o}" in prompt_only
    assert "{s,e,o,t}" not in prompt_only

    opts_bi = TranslationOptions(target_language="简体中文")
    prompt_bi = gemini_service.build_chunk_prompt(10_000, opts_bi)
    assert "{s,e,o,t}" in prompt_bi


def test_task_manager_aborts_sibling_chunks_on_daily_quota_and_sanitizes_saved_errors(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = tmp_path / "data"
    # Pre-seed a legacy task directory with raw 429 JSON error on disk
    legacy_dir = data_dir / "tasks" / "legacyraw001"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "state.json").write_text(
        json.dumps(
            {
                "task_id": "legacyraw001",
                "original_filename": "old_video.mp4",
                "created_at": "2026-12-10T01:00:00+00:00",
                "updated_at": "2026-12-10T01:05:00+00:00",
                "stage": "partial_failed",
                "progress_pct": 35.0,
                "status_message": f"第 2/4 段失败：{REAL_DAILY_429_RAW}",
                "duration_ms": 600_000,
                "options": TranslationOptions().model_dump(),
                "chunks": [
                    {
                        "index": 0,
                        "offset_ms": 0,
                        "end_ms": 300_000,
                        "duration_ms": 300_000,
                        "filename": "chunk_000.mp3",
                        "status": "failed",
                        "error": REAL_DAILY_429_RAW,
                    }
                ],
                "subtitles": [],
                "error": f"共有 1/4 个切片失败，首个错误：{REAL_DAILY_429_RAW}",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    app = create_app(data_dir=data_dir, env_file=tmp_path / ".env")
    manager = app.state.task_manager
    manager.settings.update_config(ConfigPayload(api_key="AIzaQuotaAbortTest"))

    # Verify retroactive startup sanitization converted raw JSON error to clean Chinese
    legacy_loaded = manager.get_task("legacyraw001")
    assert legacy_loaded.error is not None
    assert "{'error'" not in legacy_loaded.error
    assert "RESOURCE_EXHAUSTED" not in legacy_loaded.error
    assert "今日的免费调用次数上限" in legacy_loaded.error

    # Verify early abort: when chunk 0 hits non-retryable daily quota, chunks 1 & 2 are NOT sent to Gemini
    state, _ = manager.create_task(
        original_filename="multi_chunk.mp4",
        source_ext=".mp4",
        options=TranslationOptions(concurrency=1),
    )
    t_dir = manager._task_dir(state.task_id)
    (t_dir / "audio.mp3").write_bytes(b"mp3")
    for idx in range(3):
        (t_dir / "chunks" / f"chunk_{idx:03d}.mp3").write_bytes(b"c")
    state.duration_ms = 900_000
    state.chunks = [
        ChunkMeta(index=i, offset_ms=i * 300_000, end_ms=(i + 1) * 300_000, duration_ms=300_000, filename=f"chunk_{i:03d}.mp3")
        for i in range(3)
    ]
    manager._save_state(state)

    call_count = 0

    async def fail_daily_quota(**kwargs):
        nonlocal call_count
        call_count += 1
        diag = diagnose_error(REAL_DAILY_429_RAW)
        raise GeminiServiceError(diag.user_message, abort_task=diag.abort_task)

    monkeypatch.setattr(gemini_service, "transcribe_and_translate_chunk", fail_daily_quota)
    asyncio.run(manager.run_task(state.task_id))

    after = manager.get_task(state.task_id)
    assert call_count == 1  # Chunks 1 and 2 were skipped immediately!
    assert after.stage == "failed"
    assert after.error is not None
    assert "今日的免费调用次数上限" in after.error
