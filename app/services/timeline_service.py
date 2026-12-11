"""Chunk subtitle sanitization, piecewise silence-trimmed remapping, and global timeline merging."""

from __future__ import annotations

from app.models import ChunkMeta, ChunkTimeSegment, RawSubtitleItem, SubtitleSegment


def _estimate_max_display_ms(text: str) -> int:
    """Estimate natural maximum subtitle display duration (3.0s ~ 9.5s) from text length."""
    clean = (text or "").strip()
    if not clean:
        return 4000
    cjk_count = sum(1 for ch in clean if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af")
    other_count = len(clean) - cjk_count
    est_ms = int(cjk_count * 260 + other_count * 75 + 1800)
    return max(3000, min(9500, est_ms))


def clamp_tail_durations(segments: list[SubtitleSegment]) -> list[SubtitleSegment]:
    """Prevent subtitles from lingering on screen across long silent/music gaps."""
    for seg in segments:
        dur = seg.end_ms - seg.start_ms
        if dur <= 8000:
            continue
        basis = seg.original or seg.translation
        max_ms = _estimate_max_display_ms(basis)
        if dur > max_ms:
            seg.end_ms = seg.start_ms + max_ms
    return segments


def sanitize_chunk_items(
    items: list[RawSubtitleItem],
    chunk_duration_ms: int,
) -> list[RawSubtitleItem]:
    """Normalize local timestamps and drop empty cues within a single chunk."""
    cleaned: list[RawSubtitleItem] = []

    for item in items:
        original = (item.original or "").strip()
        translation = (item.translation or "").strip()
        if not original and not translation:
            continue

        start_ms = max(0, int(item.start_ms))
        end_ms = max(0, int(item.end_ms))

        # Fix inverted timestamps
        if start_ms > end_ms:
            start_ms, end_ms = end_ms, start_ms

        if chunk_duration_ms > 0:
            end_ms = min(end_ms, chunk_duration_ms)
            max_start = max(0, chunk_duration_ms - 200)
            start_ms = min(start_ms, max_start)

        # Fix zero/negative duration
        if start_ms >= end_ms:
            if chunk_duration_ms > 0:
                end_ms = min(chunk_duration_ms, start_ms + 1200)
                if start_ms >= end_ms:
                    start_ms = max(0, end_ms - 500)
            else:
                end_ms = start_ms + 1200

        if end_ms <= start_ms:
            continue

        cleaned.append(
            RawSubtitleItem(
                start_ms=start_ms,
                end_ms=end_ms,
                original=original,
                translation=translation,
            )
        )

    return cleaned


def remap_compact_chunk_items(
    items: list[RawSubtitleItem],
    segments: list[ChunkTimeSegment],
) -> list[RawSubtitleItem]:
    """Map timestamps from a silence-trimmed compact chunk back to original video milliseconds."""
    if not segments:
        return items

    compact_total = max(1, segments[-1].compact_end_ms)
    local_clean = sanitize_chunk_items(items, compact_total)
    remapped: list[RawSubtitleItem] = []

    for item in local_clean:
        overlapping = [
            seg
            for seg in segments
            if min(item.end_ms, seg.compact_end_ms) > max(item.start_ms, seg.compact_start_ms)
        ]
        if overlapping:
            best_seg = max(
                overlapping,
                key=lambda s: min(item.end_ms, s.compact_end_ms) - max(item.start_ms, s.compact_start_ms),
            )
        else:
            best_seg = min(
                segments,
                key=lambda s: min(
                    abs(item.start_ms - s.compact_start_ms),
                    abs(item.start_ms - s.compact_end_ms),
                ),
            )

        seg_len = max(1, best_seg.compact_end_ms - best_seg.compact_start_ms)
        rel_start = max(0, min(item.start_ms - best_seg.compact_start_ms, max(0, seg_len - 100)))
        rel_end = max(rel_start + 100, min(item.end_ms - best_seg.compact_start_ms, seg_len))

        o_start = best_seg.orig_start_ms + rel_start
        o_end = min(best_seg.orig_end_ms, best_seg.orig_start_ms + rel_end)
        if o_end <= o_start:
            o_end = o_start + 200

        remapped.append(
            RawSubtitleItem(
                start_ms=o_start,
                end_ms=o_end,
                original=item.original,
                translation=item.translation,
            )
        )

    return remapped


def _sort_and_resolve_overlaps(
    shifted: list[RawSubtitleItem],
    total_duration_ms: int = 0,
) -> list[SubtitleSegment]:
    shifted.sort(key=lambda x: (x.start_ms, x.end_ms))

    resolved: list[SubtitleSegment] = []
    for item in shifted:
        start_ms = item.start_ms
        end_ms = item.end_ms

        if resolved:
            prev = resolved[-1]
            if start_ms < prev.end_ms:
                if prev.start_ms + 100 <= start_ms:
                    prev.end_ms = start_ms
                else:
                    start_ms = prev.end_ms
                    min_end = start_ms + 300
                    if total_duration_ms > 0:
                        min_end = min(total_duration_ms, min_end)
                    end_ms = max(end_ms, min_end)

        if total_duration_ms > 0:
            end_ms = min(end_ms, total_duration_ms)
        if end_ms <= start_ms:
            continue

        resolved.append(
            SubtitleSegment(
                index=len(resolved) + 1,
                start_ms=start_ms,
                end_ms=end_ms,
                original=item.original,
                translation=item.translation,
            )
        )

    return resolved


def merge_chunk_timelines(
    chunks_with_items: list[tuple[int, int, list[RawSubtitleItem]]],
    total_duration_ms: int = 0,
) -> list[SubtitleSegment]:
    """Shift chunk-local subtitles by offset_ms, sanitize, sort, and resolve overlaps."""
    shifted: list[RawSubtitleItem] = []

    for offset_ms, chunk_duration_ms, raw_items in chunks_with_items:
        local_clean = sanitize_chunk_items(raw_items, chunk_duration_ms)
        for item in local_clean:
            g_start = max(0, offset_ms + item.start_ms)
            g_end = max(0, offset_ms + item.end_ms)
            if total_duration_ms > 0:
                g_end = min(g_end, total_duration_ms)
                g_start = min(g_start, max(0, g_end - 100))
            if g_end <= g_start:
                continue
            shifted.append(
                RawSubtitleItem(
                    start_ms=g_start,
                    end_ms=g_end,
                    original=item.original,
                    translation=item.translation,
                )
            )

    return clamp_tail_durations(_sort_and_resolve_overlaps(shifted, total_duration_ms=total_duration_ms))


def merge_mapped_chunks(
    chunks_with_meta: list[tuple[ChunkMeta, list[RawSubtitleItem]]],
    total_duration_ms: int = 0,
) -> list[SubtitleSegment]:
    """Merge chunks supporting both piecewise silence-trimmed segments and legacy contiguous offsets."""
    shifted: list[RawSubtitleItem] = []

    for chunk, raw_items in chunks_with_meta:
        if chunk.segments:
            mapped_items = remap_compact_chunk_items(raw_items, chunk.segments)
        else:
            local_clean = sanitize_chunk_items(raw_items, chunk.duration_ms)
            mapped_items = [
                RawSubtitleItem(
                    start_ms=chunk.offset_ms + it.start_ms,
                    end_ms=chunk.offset_ms + it.end_ms,
                    original=it.original,
                    translation=it.translation,
                )
                for it in local_clean
            ]

        for item in mapped_items:
            g_start = max(0, item.start_ms)
            g_end = max(0, item.end_ms)
            if total_duration_ms > 0:
                g_end = min(g_end, total_duration_ms)
                g_start = min(g_start, max(0, g_end - 100))
            if g_end <= g_start:
                continue
            shifted.append(
                RawSubtitleItem(
                    start_ms=g_start,
                    end_ms=g_end,
                    original=item.original,
                    translation=item.translation,
                )
            )

    return clamp_tail_durations(_sort_and_resolve_overlaps(shifted, total_duration_ms=total_duration_ms))
