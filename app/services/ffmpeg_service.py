"""FFmpeg discovery, audio transcoding, silence detection, and anti-drift chunking."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from app.models import ChunkMeta, ChunkTimeSegment, SystemStatusResponse
from app.services.error_translator import humanize_error_text
from app.services.proc_utils import hidden_subprocess_kwargs

SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
SILENCE_END_RE = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")
FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")

CHUNK_THRESHOLD_MS = 300_000  # 5 minutes
MIN_CHUNK_MS = 300_000        # 5 minutes
MAX_CHUNK_MS = 480_000        # 8 minutes
TARGET_CHUNK_MS = 360_000     # 6 minutes
MIN_TAIL_MS = 30_000          # Avoid tiny <30s trailing chunk


class FFmpegNotFoundError(RuntimeError):
    """Raised when FFmpeg cannot be located on the system."""


class FFmpegExecutionError(RuntimeError):
    """Raised when an FFmpeg or FFprobe command fails."""


def _windows_candidate_paths() -> list[Path]:
    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    user_profile = os.environ.get("USERPROFILE")
    program_data = os.environ.get("ProgramData") or r"C:\ProgramData"

    if local_app_data:
        base = Path(local_app_data)
        candidates.append(base / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
        winget_pkgs = base / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.exists():
            candidates.extend(winget_pkgs.glob("Gyan.FFmpeg*/*/bin/ffmpeg.exe"))
            candidates.extend(winget_pkgs.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"))

    if user_profile:
        candidates.append(Path(user_profile) / "scoop" / "shims" / "ffmpeg.exe")

    candidates.append(Path(program_data) / "chocolatey" / "bin" / "ffmpeg.exe")
    candidates.append(Path(r"C:\ffmpeg\bin\ffmpeg.exe"))
    return candidates


def find_ffmpeg_binaries() -> tuple[Optional[str], Optional[str]]:
    """Locate ffmpeg and ffprobe executables on Windows / POSIX."""
    ffmpeg_path: Optional[str] = None
    env_ffmpeg = (os.environ.get("FFMPEG_PATH") or "").strip()
    if env_ffmpeg:
        p = Path(env_ffmpeg)
        if p.is_dir():
            exe = p / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if exe.is_file():
                ffmpeg_path = str(exe)
        elif p.is_file():
            ffmpeg_path = str(p)

    if not ffmpeg_path:
        ffmpeg_path = shutil.which("ffmpeg")

    if not ffmpeg_path and os.name == "nt":
        for cand in _windows_candidate_paths():
            if cand.is_file():
                ffmpeg_path = str(cand)
                break

    ffprobe_path: Optional[str] = None
    if ffmpeg_path:
        sibling_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
        sibling = Path(ffmpeg_path).parent / sibling_name
        if sibling.is_file():
            ffprobe_path = str(sibling)

    if not ffprobe_path:
        ffprobe_path = shutil.which("ffprobe")

    if ffmpeg_path:
        try:
            ffmpeg_path = str(Path(ffmpeg_path).resolve())
        except OSError:
            pass
    if ffprobe_path:
        try:
            ffprobe_path = str(Path(ffprobe_path).resolve())
        except OSError:
            pass
    return ffmpeg_path, ffprobe_path


def get_ffmpeg_status() -> SystemStatusResponse:
    """Inspect FFmpeg availability and return Windows installation guidance if missing."""
    ffmpeg_path, ffprobe_path = find_ffmpeg_binaries()
    ffmpeg_version: Optional[str] = None
    installed = False

    if ffmpeg_path:
        try:
            proc = subprocess.run(
                [ffmpeg_path, "-version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                **hidden_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                installed = True
                first_line = (proc.stdout or proc.stderr or "").splitlines()
                ffmpeg_version = first_line[0].strip() if first_line else "FFmpeg installed"
        except (OSError, subprocess.SubprocessError):
            installed = False

    install_guide = {
        "winget": "winget install Gyan.FFmpeg",
        "scoop": "scoop install ffmpeg",
        "choco": "choco install ffmpeg",
        "manual_url": "https://www.gyan.dev/ffmpeg/builds/",
        "note": "安装完成后请重启本工具或点击页面上的“重新检测 FFmpeg”按钮。",
    }

    return SystemStatusResponse(
        ffmpeg_installed=installed,
        ffmpeg_path=ffmpeg_path if installed else None,
        ffprobe_path=ffprobe_path if installed else None,
        ffmpeg_version=ffmpeg_version,
        install_guide=install_guide,
    )


def _require_ffmpeg() -> tuple[str, Optional[str]]:
    ffmpeg_path, ffprobe_path = find_ffmpeg_binaries()
    if not ffmpeg_path:
        raise FFmpegNotFoundError(
            "未检测到 FFmpeg。请在 Windows 终端运行 `winget install Gyan.FFmpeg` 安装后重试。"
        )
    if ffmpeg_path:
        try:
            ffmpeg_path = str(Path(ffmpeg_path).resolve())
        except OSError:
            pass
    if ffprobe_path:
        try:
            ffprobe_path = str(Path(ffprobe_path).resolve())
        except OSError:
            pass
    return ffmpeg_path, ffprobe_path


def probe_duration_ms(media_path: Path) -> int:
    """Get exact media duration in integer milliseconds via ffprobe or ffmpeg stderr."""
    ffmpeg_path, ffprobe_path = _require_ffmpeg()

    if ffprobe_path:
        proc = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            raw = (proc.stdout or "").strip()
            try:
                seconds = float(raw)
                if seconds > 0:
                    return max(1, int(round(seconds * 1000)))
            except ValueError:
                pass

    proc = subprocess.run(
        [ffmpeg_path, "-hide_banner", "-i", str(media_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    match = FFMPEG_DURATION_RE.search(proc.stderr or "")
    if match:
        hours, minutes, secs = match.groups()
        total_sec = int(hours) * 3600 + int(minutes) * 60 + float(secs)
        if total_sec > 0:
            return max(1, int(round(total_sec * 1000)))

    raise FFmpegExecutionError(f"无法读取音视频时长：{media_path.name}")


def extract_and_compress_audio(input_path: Path, output_mp3_path: Path) -> int:
    """Extract audio track and compress to 16kHz mono 32kbps MP3. Returns duration_ms."""
    ffmpeg_path, _ = _require_ffmpeg()
    output_mp3_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        ffmpeg_path,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "32k",
        str(output_mp3_path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if proc.returncode != 0 or not output_mp3_path.exists():
        detail = (proc.stderr or proc.stdout or "未知错误").strip()
        friendly = humanize_error_text(detail) or "提取音视频中的音轨失败，请检查文件是否完整。"
        raise FFmpegExecutionError(friendly)

    return probe_duration_ms(output_mp3_path)


def parse_silencedetect_output(
    stderr_text: str,
    total_duration_ms: Optional[int] = None,
) -> list[tuple[int, int]]:
    """Parse FFmpeg silencedetect stderr output into (start_ms, end_ms) intervals."""
    intervals: list[tuple[int, int]] = []
    current_start_ms: Optional[int] = None

    for line in stderr_text.splitlines():
        start_match = SILENCE_START_RE.search(line)
        if start_match:
            val_ms = max(0, int(round(float(start_match.group(1)) * 1000)))
            current_start_ms = val_ms
            continue

        end_match = SILENCE_END_RE.search(line)
        if end_match and current_start_ms is not None:
            end_ms = max(current_start_ms, int(round(float(end_match.group(1)) * 1000)))
            if total_duration_ms is not None:
                end_ms = min(end_ms, total_duration_ms)
            if end_ms > current_start_ms:
                intervals.append((current_start_ms, end_ms))
            current_start_ms = None

    if current_start_ms is not None and total_duration_ms is not None:
        if total_duration_ms > current_start_ms:
            intervals.append((current_start_ms, total_duration_ms))

    return intervals


def detect_silences(audio_mp3_path: Path, total_duration_ms: int) -> list[tuple[int, int]]:
    """Run FFmpeg silencedetect on compressed audio and return silence intervals."""
    try:
        ffmpeg_path, _ = _require_ffmpeg()
    except FFmpegNotFoundError:
        return []
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-nostats",
        "-i",
        str(audio_mp3_path),
        "-af",
        "silencedetect=noise=-30dB:d=0.5",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        # Return empty list to gracefully allow deterministic fallback chunking
        return []
    return parse_silencedetect_output(proc.stderr or "", total_duration_ms=total_duration_ms)


def _pick_best_silence_cut(
    silence_intervals: list[tuple[int, int]],
    win_start: int,
    win_end: int,
    ideal_ms: int,
) -> Optional[int]:
    """Select the highest-scoring silence midpoint inside [win_start, win_end]."""
    if win_end <= win_start:
        return None

    best_score: Optional[float] = None
    best_cut: Optional[int] = None
    half_span = max(1.0, (win_end - win_start) / 2.0)

    for s_start, s_end in silence_intervals:
        if s_end <= win_start or s_start >= win_end:
            continue
        clamped_start = max(s_start, win_start)
        clamped_end = min(s_end, win_end)
        if clamped_end <= clamped_start:
            continue

        mid_ms = (clamped_start + clamped_end) // 2
        overlap_dur_s = (clamped_end - clamped_start) / 1000.0
        full_dur_s = (s_end - s_start) / 1000.0
        distance_penalty = abs(mid_ms - ideal_ms) / half_span
        score = (overlap_dur_s * 1.5 + full_dur_s * 0.5) - distance_penalty

        if best_score is None or score > best_score:
            best_score = score
            best_cut = mid_ms

    return best_cut


def compute_chunk_boundaries(
    total_duration_ms: int,
    silence_intervals: list[tuple[int, int]],
    threshold_ms: int = CHUNK_THRESHOLD_MS,
    min_chunk_ms: int = MIN_CHUNK_MS,
    max_chunk_ms: int = MAX_CHUNK_MS,
    target_chunk_ms: int = TARGET_CHUNK_MS,
    min_tail_ms: int = MIN_TAIL_MS,
) -> list[tuple[int, int]]:
    """Compute contiguous non-overlapping (start_ms, end_ms) chunk boundaries.

    Audio <= threshold_ms (5 min) stays as a single chunk.
    Longer audio is split at silence pauses inside [5 min, 8 min] windows,
    falling back to deterministic target cuts when no silence exists.
    """
    if total_duration_ms <= 0:
        return []
    if total_duration_ms <= threshold_ms:
        return [(0, total_duration_ms)]

    boundaries: list[tuple[int, int]] = []
    cursor = 0

    while cursor < total_duration_ms:
        remaining = total_duration_ms - cursor
        if remaining <= min_chunk_ms:
            boundaries.append((cursor, total_duration_ms))
            break

        if remaining <= max_chunk_ms:
            # Fits inside 5~8 min window; only split if a silence leaves >= min_tail_ms
            tail_limit = total_duration_ms - min_tail_ms
            cut = _pick_best_silence_cut(
                silence_intervals,
                cursor + min_chunk_ms,
                tail_limit,
                cursor + target_chunk_ms,
            )
            if cut is not None and cursor < cut < total_duration_ms:
                boundaries.append((cursor, cut))
                cursor = cut
                continue
            boundaries.append((cursor, total_duration_ms))
            break

        # Remaining > max_chunk_ms: pick silence in [cursor + min_chunk_ms, cursor + max_chunk_ms]
        # while avoiding leaving a tiny < min_tail_ms tail at the very end.
        max_allowed_cut = min(cursor + max_chunk_ms, total_duration_ms - min_tail_ms)
        min_allowed_cut = cursor + min_chunk_ms
        ideal_cut = cursor + target_chunk_ms

        cut = _pick_best_silence_cut(
            silence_intervals,
            min_allowed_cut,
            max_allowed_cut,
            ideal_cut,
        )

        # Wider search fallback [4 min, 8m20s] if 5~8 min window had zero pauses
        if cut is None:
            wider_start = cursor + min(240_000, min_chunk_ms)
            wider_end = min(cursor + max_chunk_ms + 20_000, total_duration_ms - min_tail_ms)
            cut = _pick_best_silence_cut(
                silence_intervals,
                wider_start,
                wider_end,
                ideal_cut,
            )

        # Deterministic hard-cut fallback
        if cut is None or cut <= cursor:
            cut = min(ideal_cut, total_duration_ms - min_tail_ms)
            if cut <= cursor:
                cut = min(cursor + target_chunk_ms, total_duration_ms)

        boundaries.append((cursor, cut))
        cursor = cut

    return boundaries


def slice_audio_chunks(
    audio_mp3_path: Path,
    chunks_dir: Path,
    boundaries: list[tuple[int, int]],
    total_duration_ms: int,
) -> list[ChunkMeta]:
    """Slice compressed audio into chunk MP3 files and record exact offset_ms."""
    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunks: list[ChunkMeta] = []

    if len(boundaries) == 1 and boundaries[0] == (0, total_duration_ms):
        filename = "chunk_000.mp3"
        dest = chunks_dir / filename
        shutil.copy2(audio_mp3_path, dest)
        return [
            ChunkMeta(
                index=0,
                offset_ms=0,
                end_ms=total_duration_ms,
                duration_ms=total_duration_ms,
                filename=filename,
                status="pending",
            )
        ]

    ffmpeg_path, _ = _require_ffmpeg()
    for idx, (start_ms, end_ms) in enumerate(boundaries):
        filename = f"chunk_{idx:03d}.mp3"
        dest = chunks_dir / filename
        start_sec = f"{start_ms / 1000.0:.3f}"
        end_sec = f"{end_ms / 1000.0:.3f}"
        cmd = [
            ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(audio_mp3_path),
            "-ss",
            start_sec,
            "-to",
            end_sec,
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "32k",
            str(dest),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not dest.exists():
            detail = (proc.stderr or proc.stdout or "切片失败").strip()
            friendly = humanize_error_text(detail) or f"音频第 {idx + 1} 段切片处理失败。"
            raise FFmpegExecutionError(friendly)

        chunks.append(
            ChunkMeta(
                index=idx,
                offset_ms=start_ms,
                end_ms=end_ms,
                duration_ms=max(1, end_ms - start_ms),
                filename=filename,
                status="pending",
            )
        )

    return chunks


def compute_active_speech_spans(
    total_duration_ms: int,
    silence_intervals: list[tuple[int, int]],
    min_excise_ms: int = 2000,
    pad_ms: int = 300,
) -> list[tuple[int, int]]:
    """Return non-silent active audio spans [(orig_start_ms, orig_end_ms), ...].

    Excises dead silent stretches >= min_excise_ms while keeping pad_ms of natural
    breath silence on each side of speech. Returns [] if the entire clip is silent.
    """
    if total_duration_ms <= 0:
        return []
    if not silence_intervals:
        return [(0, total_duration_ms)]

    # Normalize and merge overlapping silence intervals
    norm_silences: list[tuple[int, int]] = []
    for s0, s1 in sorted(silence_intervals):
        c0 = max(0, min(total_duration_ms, int(s0)))
        c1 = max(0, min(total_duration_ms, int(s1)))
        if c1 <= c0:
            continue
        if norm_silences and c0 <= norm_silences[-1][1]:
            prev0, prev1 = norm_silences[-1]
            norm_silences[-1] = (prev0, max(prev1, c1))
        else:
            norm_silences.append((c0, c1))

    excised: list[tuple[int, int]] = []
    for s_start, s_end in norm_silences:
        if (s_end - s_start) < min_excise_ms:
            continue
        if s_start <= 50 and s_end >= total_duration_ms - 50:
            return []
        cut_start = 0 if s_start <= 50 else s_start + pad_ms
        cut_end = total_duration_ms if s_end >= total_duration_ms - 50 else s_end - pad_ms
        if cut_end > cut_start:
            excised.append((cut_start, cut_end))

    if not excised:
        return [(0, total_duration_ms)]

    active: list[tuple[int, int]] = []
    cursor = 0
    for c_start, c_end in excised:
        if c_start > cursor:
            active.append((cursor, c_start))
        cursor = max(cursor, c_end)
    if cursor < total_duration_ms:
        active.append((cursor, total_duration_ms))

    return [sp for sp in active if sp[1] - sp[0] >= 150]


def pack_speech_spans_into_chunks(
    spans: list[tuple[int, int]],
    silence_intervals: Optional[list[tuple[int, int]]] = None,
    max_compact_chunk_ms: int = 420_000,
    target_compact_chunk_ms: int = 360_000,
    max_segments_per_chunk: int = 75,
) -> list[list[ChunkTimeSegment]]:
    """Pack active speech spans into compacted chunks with exact piecewise time mapping."""
    if not spans:
        return []

    all_silences = silence_intervals or []
    fine_spans: list[tuple[int, int]] = []
    for sp_start, sp_end in spans:
        sp_dur = sp_end - sp_start
        if sp_dur <= 0:
            continue
        if sp_dur <= max_compact_chunk_ms:
            fine_spans.append((sp_start, sp_end))
        else:
            local_sil = [
                (max(0, s0 - sp_start), min(sp_dur, s1 - sp_start))
                for s0, s1 in all_silences
                if s1 > sp_start and s0 < sp_end
            ]
            sub_bounds = compute_chunk_boundaries(
                total_duration_ms=sp_dur,
                silence_intervals=local_sil,
                threshold_ms=max_compact_chunk_ms,
                min_chunk_ms=min(240_000, max_compact_chunk_ms),
                max_chunk_ms=max_compact_chunk_ms,
                target_chunk_ms=min(target_compact_chunk_ms, max_compact_chunk_ms),
            )
            for b0, b1 in sub_bounds:
                if b1 > b0:
                    fine_spans.append((sp_start + b0, sp_start + b1))

    packed: list[list[ChunkTimeSegment]] = []
    current: list[ChunkTimeSegment] = []
    compact_cursor = 0

    for o_start, o_end in fine_spans:
        seg_dur = o_end - o_start
        if current and (
            compact_cursor + seg_dur > max_compact_chunk_ms
            or len(current) >= max_segments_per_chunk
        ):
            packed.append(current)
            current = []
            compact_cursor = 0

        current.append(
            ChunkTimeSegment(
                compact_start_ms=compact_cursor,
                compact_end_ms=compact_cursor + seg_dur,
                orig_start_ms=o_start,
                orig_end_ms=o_end,
            )
        )
        compact_cursor += seg_dur

    if current:
        packed.append(current)

    return packed


def slice_compacted_audio_chunks(
    audio_mp3_path: Path,
    chunks_dir: Path,
    packed_chunks: list[list[ChunkTimeSegment]],
    total_duration_ms: int,
) -> list[ChunkMeta]:
    """Create compacted chunk MP3 files stripping long silences while recording exact segments."""
    chunks_dir.mkdir(parents=True, exist_ok=True)
    if not packed_chunks:
        return []

    if (
        len(packed_chunks) == 1
        and len(packed_chunks[0]) == 1
        and packed_chunks[0][0].orig_start_ms == 0
        and packed_chunks[0][0].orig_end_ms == total_duration_ms
    ):
        filename = "chunk_000.mp3"
        shutil.copy2(audio_mp3_path, chunks_dir / filename)
        return [
            ChunkMeta(
                index=0,
                offset_ms=0,
                end_ms=total_duration_ms,
                duration_ms=total_duration_ms,
                filename=filename,
                status="pending",
                segments=packed_chunks[0],
            )
        ]

    ffmpeg_path, _ = _require_ffmpeg()
    chunks: list[ChunkMeta] = []

    for idx, segs in enumerate(packed_chunks):
        filename = f"chunk_{idx:03d}.mp3"
        dest = chunks_dir / filename

        if len(segs) == 1:
            s = segs[0]
            cmd = [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(audio_mp3_path),
                "-ss",
                f"{s.orig_start_ms / 1000.0:.3f}",
                "-to",
                f"{s.orig_end_ms / 1000.0:.3f}",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "32k",
                str(dest),
            ]
        else:
            between_terms = "+".join(
                f"between(t\\,{s.orig_start_ms / 1000.0:.3f}\\,{s.orig_end_ms / 1000.0:.3f})"
                for s in segs
            )
            af_expr = f"aselect={between_terms},asetpts=N/SR/TB"
            cmd = [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(audio_mp3_path),
                "-af",
                af_expr,
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "32k",
                str(dest),
            ]

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not dest.exists():
            detail = (proc.stderr or proc.stdout or "切片失败").strip()
            friendly = humanize_error_text(detail) or f"音频第 {idx + 1} 段静音裁剪失败。"
            raise FFmpegExecutionError(friendly)

        compact_dur = max(1, segs[-1].compact_end_ms)
        chunks.append(
            ChunkMeta(
                index=idx,
                offset_ms=segs[0].orig_start_ms,
                end_ms=segs[-1].orig_end_ms,
                duration_ms=compact_dur,
                filename=filename,
                status="pending",
                segments=segs,
            )
        )

    return chunks


def export_video_with_subtitles(
    source_video: Path,
    srt_content: str,
    output_video: Path,
    burn_mode: str = "soft",
) -> Path:
    """Mux soft subtitles (lossless & instant) or burn hard subtitles into a video via FFmpeg."""
    ffmpeg_path, _ = _require_ffmpeg()
    output_video.parent.mkdir(parents=True, exist_ok=True)

    # Write ASCII-named temp .srt inside output_video.parent so libass on Windows never trips on C:\ or CJK paths
    tmp_srt = output_video.parent / f"_nekosub_tmp_{os.getpid()}.srt"
    tmp_srt.write_text(srt_content, encoding="utf-8")

    try:
        ext = output_video.suffix.lower()
        if burn_mode == "hard":
            style = (
                "FontName=Microsoft YaHei,FontSize=20,PrimaryColour=&H00FFFFFF,"
                "OutlineColour=&H00000000,BorderStyle=1,Outline=1.8,Shadow=0.6,MarginV=24"
            )
            vf = f"subtitles=filename='{tmp_srt.name}':charenc=UTF-8:force_style='{style}'"
            cmd = [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source_video.resolve()),
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "21",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(output_video.resolve()),
            ]
        else:
            # Soft subtitle stream muxing (zero re-encoding, completes in ~1 second!)
            sub_codec = "mov_text" if ext == ".mp4" else "srt"
            cmd = [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source_video.resolve()),
                "-i",
                str(tmp_srt.resolve()),
                "-map",
                "0:v",
                "-map",
                "0:a?",
                "-map",
                "1:0",
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-c:s",
                sub_codec,
                "-metadata:s:s:0",
                "language=chi",
                str(output_video.resolve()),
            ]

        proc = subprocess.run(
            cmd,
            cwd=str(output_video.parent.resolve()),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3600,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not output_video.exists():
            detail = (proc.stderr or proc.stdout or "视频字幕合成失败").strip()
            friendly = humanize_error_text(detail) or "合成带字幕的视频失败，请检查源视频完整性或尝试软字幕封装。"
            raise FFmpegExecutionError(friendly)
        return output_video
    finally:
        try:
            tmp_srt.unlink(missing_ok=True)
        except OSError:
            pass
