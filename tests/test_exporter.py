"""Unit tests for SRT, VTT, and TXT subtitle export formatting."""

from __future__ import annotations

from app.models import SubtitleSegment
from app.services.exporter import export_subtitles, format_srt_timestamp, format_vtt_timestamp


SAMPLE_CUES = [
    SubtitleSegment(
        index=1,
        start_ms=1250,
        end_ms=4500,
        original="Welcome to the course.",
        translation="欢迎来到本课程。",
    ),
    SubtitleSegment(
        index=2,
        start_ms=3_661_005,
        end_ms=3_665_900,
        original="Let's get started.",
        translation="让我们开始吧。",
    ),
]


def test_timestamp_formatting() -> None:
    assert format_srt_timestamp(0) == "00:00:00,000"
    assert format_srt_timestamp(3_661_005) == "01:01:01,005"
    assert format_vtt_timestamp(3_661_005) == "01:01:01.005"


def test_export_srt_bilingual_trans_first() -> None:
    out = export_subtitles(SAMPLE_CUES, fmt="srt", mode="bilingual_trans_first")
    expected = (
        "1\n"
        "00:00:01,250 --> 00:00:04,500\n"
        "欢迎来到本课程。\n"
        "Welcome to the course.\n\n"
        "2\n"
        "01:01:01,005 --> 01:01:05,900\n"
        "让我们开始吧。\n"
        "Let's get started.\n"
    )
    assert out == expected


def test_export_vtt_bilingual_orig_first() -> None:
    out = export_subtitles(SAMPLE_CUES, fmt="vtt", mode="bilingual_orig_first")
    assert out.startswith("WEBVTT\n\n")
    assert "00:00:01.250 --> 00:00:04.500\nWelcome to the course.\n欢迎来到本课程。" in out
    assert "01:01:01.005 --> 01:01:05.900\nLet's get started.\n让我们开始吧。" in out


def test_export_txt_monolingual_modes() -> None:
    trans_txt = export_subtitles(SAMPLE_CUES, fmt="txt", mode="translation_only")
    assert trans_txt == "欢迎来到本课程。\n让我们开始吧。\n"

    orig_txt = export_subtitles(SAMPLE_CUES, fmt="txt", mode="original_only")
    assert orig_txt == "Welcome to the course.\nLet's get started.\n"
