"""Multi-format subtitle exporter (.srt, .vtt, .txt) with bilingual/monolingual modes."""

from __future__ import annotations

from app.models import ExportFormat, ExportMode, SubtitleSegment


def format_srt_timestamp(ms: int) -> str:
    """Format milliseconds as SRT timestamp HH:MM:SS,mmm."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_vtt_timestamp(ms: int) -> str:
    """Format milliseconds as WebVTT timestamp HH:MM:SS.mmm."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def wrap_long_subtitle_line(text: str, max_cjk: int = 28, max_latin: int = 58) -> str:
    """Split an overly long single-line subtitle into 2 balanced lines at punctuation or spaces."""
    clean = (text or "").strip()
    if not clean or "\n" in clean:
        return clean

    cjk_count = sum(
        1 for ch in clean if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af"
    )
    is_cjk = cjk_count >= max(4, len(clean) * 0.25)
    limit = max_cjk if is_cjk else max_latin
    if len(clean) <= limit:
        return clean

    mid = len(clean) // 2
    low = max(1, int(len(clean) * 0.30))
    high = min(len(clean) - 1, int(len(clean) * 0.72))

    # Prefer natural punctuation breaks near the midpoint
    punct_chars = "，。？！、；：,?!;"
    best_idx = -1
    best_dist = len(clean)
    for i in range(low, high + 1):
        ch = clean[i]
        if ch in punct_chars:
            split_at = i + 1
            dist = abs(split_at - mid)
            if dist < best_dist:
                best_dist = dist
                best_idx = split_at

    if best_idx == -1 and not is_cjk:
        for i in range(low, high + 1):
            if clean[i] == " ":
                dist = abs(i - mid)
                if dist < best_dist:
                    best_dist = dist
                    best_idx = i

    if best_idx > 0:
        left = clean[:best_idx].strip()
        right = clean[best_idx:].strip()
        if left and right:
            return f"{left}\n{right}"
    return clean


def render_subtitle_lines(seg: SubtitleSegment, mode: ExportMode, wrap: bool = False) -> str:
    """Render cue text lines according to the selected export mode."""
    orig = (seg.original or "").strip()
    trans = (seg.translation or "").strip()
    if wrap:
        orig = wrap_long_subtitle_line(orig)
        trans = wrap_long_subtitle_line(trans)

    if mode == "bilingual_trans_first":
        lines = [line for line in (trans, orig) if line]
        return "\n".join(lines)
    if mode == "bilingual_orig_first":
        lines = [line for line in (orig, trans) if line]
        return "\n".join(lines)
    if mode == "translation_only":
        return trans
    if mode == "original_only":
        return orig

    raise ValueError(f"Unsupported export mode: {mode}")


def export_subtitles(
    subtitles: list[SubtitleSegment],
    fmt: ExportFormat,
    mode: ExportMode = "bilingual_trans_first",
) -> str:
    """Format a list of SubtitleSegment cues into .srt, .vtt, or .txt text."""
    blocks: list[str] = []
    cue_num = 0
    should_wrap = fmt in ("srt", "vtt")

    for seg in subtitles:
        text = render_subtitle_lines(seg, mode, wrap=should_wrap)
        if not text:
            continue
        cue_num += 1
        if fmt == "srt":
            start_ts = format_srt_timestamp(seg.start_ms)
            end_ts = format_srt_timestamp(seg.end_ms)
            blocks.append(f"{cue_num}\n{start_ts} --> {end_ts}\n{text}")
        elif fmt == "vtt":
            start_ts = format_vtt_timestamp(seg.start_ms)
            end_ts = format_vtt_timestamp(seg.end_ms)
            blocks.append(f"{cue_num}\n{start_ts} --> {end_ts}\n{text}")
        elif fmt == "txt":
            blocks.append(text)
        else:
            raise ValueError(f"Unsupported export format: {fmt}")

    if fmt == "vtt":
        body = "\n\n".join(blocks)
        return f"WEBVTT\n\n{body}\n" if body else "WEBVTT\n\n"

    if fmt == "srt":
        return ("\n\n".join(blocks) + "\n") if blocks else ""

    # txt
    sep = "\n\n" if mode.startswith("bilingual") else "\n"
    return (sep.join(blocks) + "\n") if blocks else ""
