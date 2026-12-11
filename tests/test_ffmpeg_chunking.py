"""Unit tests for FFmpeg silencedetect parsing and 5~8 min boundary chunking."""

from __future__ import annotations

from app.services.ffmpeg_service import (
    compute_chunk_boundaries,
    parse_silencedetect_output,
)


def test_parse_silencedetect_output_complete_and_trailing() -> None:
    sample_stderr = """
    [silencedetect @ 000001] silence_start: 12.345
    [silencedetect @ 000001] silence_end: 13.800 | silence_duration: 1.455
    [silencedetect @ 000001] silence_start: 345.1
    [silencedetect @ 000001] silence_end: 346.9 | silence_duration: 1.8
    [silencedetect @ 000001] silence_start: 598.0
    """
    intervals = parse_silencedetect_output(sample_stderr, total_duration_ms=600_000)
    assert intervals == [
        (12_345, 13_800),
        (345_100, 346_900),
        (598_000, 600_000),
    ]


def test_short_audio_not_split() -> None:
    # 4 minutes <= 5 minutes threshold -> single chunk with offset 0
    boundaries = compute_chunk_boundaries(240_000, [(10_000, 11_000), (120_000, 122_000)])
    assert boundaries == [(0, 240_000)]

    # Exactly 5 minutes -> single chunk
    boundaries_exact = compute_chunk_boundaries(300_000, [(150_000, 152_000)])
    assert boundaries_exact == [(0, 300_000)]


def test_long_audio_splits_at_silence_pauses_within_5_to_8_min() -> None:
    total_ms = 1_080_000  # 18 minutes
    silences = [
        (120_000, 121_000),  # too early (2 min)
        (355_000, 357_000),  # inside [300s, 480s], midpoint 356_000 (~5.93 min)
        (410_000, 410_600),  # weaker pause inside [300s, 480s]
        (718_000, 720_000),  # inside [356s+300s=656s, 356s+480s=836s], midpoint 719_000
    ]
    boundaries = compute_chunk_boundaries(total_ms, silences)

    assert len(boundaries) == 3
    assert boundaries[0] == (0, 356_000)
    assert boundaries[1] == (356_000, 719_000)
    assert boundaries[2] == (719_000, 1_080_000)

    # Verify contiguous coverage with zero gaps or overlaps
    assert boundaries[0][0] == 0
    assert boundaries[-1][1] == total_ms
    for prev, nxt in zip(boundaries, boundaries[1:]):
        assert prev[1] == nxt[0]
        assert 300_000 <= (prev[1] - prev[0]) <= 480_000


def test_long_audio_without_silence_uses_deterministic_fallback() -> None:
    total_ms = 900_000  # 15 minutes with zero silences
    boundaries = compute_chunk_boundaries(total_ms, [])

    assert len(boundaries) == 3
    assert boundaries[0] == (0, 360_000)
    assert boundaries[1] == (360_000, 720_000)
    assert boundaries[2] == (720_000, 900_000)


def test_near_8_min_avoids_tiny_tail_chunk() -> None:
    # 7m50s total with a pause at 7m40s (leaving only 10s tail < 30s)
    total_ms = 470_000
    silences = [(459_500, 460_500)]
    boundaries = compute_chunk_boundaries(total_ms, silences)
    assert boundaries == [(0, 470_000)]
