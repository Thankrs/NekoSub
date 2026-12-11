"""Unit tests for chunk offset merging and anomalous timestamp sanitization."""

from __future__ import annotations

from app.models import RawSubtitleItem
from app.services.timeline_service import merge_chunk_timelines, sanitize_chunk_items


def test_sanitize_chunk_items_fixes_inverted_negative_oob_and_empty() -> None:
    raw = [
        RawSubtitleItem(start_ms=-500, end_ms=2000, original="  Hello  ", translation="  你好  "),
        RawSubtitleItem(start_ms=5000, end_ms=3000, original="Inverted", translation="倒置"),
        RawSubtitleItem(start_ms=8000, end_ms=8000, original="Zero dur", translation="零时长"),
        RawSubtitleItem(start_ms=9500, end_ms=15000, original="Out of bounds", translation="越界"),
        RawSubtitleItem(start_ms=1000, end_ms=1500, original="   ", translation="  "),
    ]
    cleaned = sanitize_chunk_items(raw, chunk_duration_ms=10_000)

    assert len(cleaned) == 4
    assert cleaned[0].start_ms == 0 and cleaned[0].end_ms == 2000
    assert cleaned[0].original == "Hello" and cleaned[0].translation == "你好"
    # Inverted swapped to (3000, 5000)
    assert cleaned[1].start_ms == 3000 and cleaned[1].end_ms == 5000
    # Zero duration expanded safely
    assert cleaned[2].start_ms == 8000 and cleaned[2].end_ms == 9200
    # Out-of-bounds clamped inside [0, 10_000]
    assert cleaned[3].start_ms <= 9800 and cleaned[3].end_ms == 10_000
    assert cleaned[3].start_ms < cleaned[3].end_ms


def test_merge_chunk_timelines_applies_offsets_and_resolves_overlaps() -> None:
    chunks = [
        (
            0,
            350_000,
            [
                RawSubtitleItem(start_ms=1000, end_ms=4000, original="A1", translation="甲1"),
                RawSubtitleItem(start_ms=345_000, end_ms=355_000, original="A2", translation="甲2"),
            ],
        ),
        (
            350_000,
            360_000,
            [
                # Slightly overlaps trimmed boundary or out of order
                RawSubtitleItem(start_ms=5000, end_ms=8000, original="B2", translation="乙2"),
                RawSubtitleItem(start_ms=0, end_ms=3000, original="B1", translation="乙1"),
            ],
        ),
        (
            710_000,
            100_000,
            [
                RawSubtitleItem(start_ms=2000, end_ms=6000, original="C1", translation="丙1"),
            ],
        ),
    ]

    merged = merge_chunk_timelines(chunks, total_duration_ms=810_000)
    assert [s.index for s in merged] == [1, 2, 3, 4, 5]
    assert [(s.original, s.start_ms, s.end_ms) for s in merged] == [
        ("A1", 1000, 4000),
        ("A2", 345_000, 350_000),
        ("B1", 350_000, 353_000),
        ("B2", 355_000, 358_000),
        ("C1", 712_000, 716_000),
    ]


def test_merge_chunk_timelines_resolves_intra_chunk_overlap() -> None:
    chunks = [
        (
            10_000,
            20_000,
            [
                RawSubtitleItem(start_ms=1000, end_ms=5000, original="First", translation="第一句"),
                RawSubtitleItem(start_ms=4000, end_ms=7000, original="Second", translation="第二句"),
            ],
        )
    ]
    merged = merge_chunk_timelines(chunks, total_duration_ms=30_000)
    assert len(merged) == 2
    assert merged[0].start_ms == 11_000 and merged[0].end_ms == 14_000
    assert merged[1].start_ms == 14_000 and merged[1].end_ms == 17_000
