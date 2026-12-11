"""Local GPU (Vulkan / AMD / NVIDIA / Intel) & CPU Whisper Large-v3 transcription service."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Callable, Optional

import httpx

from app.config import DATA_DIR
from app.models import RawSubtitleItem, TranslationOptions, WhisperModelInfo, WhisperStatusResponse
from app.services.error_translator import humanize_error_text
from app.services.proc_utils import hidden_subprocess_kwargs

WHISPER_ENGINE_ZIP_URL = (
    "https://github.com/lemonade-sdk/whisper.cpp-rocm/releases/download/v1.8.4/"
    "whisper-v1.8.4-windows-vulkan-x64.zip"
)

HF_MODEL_BASES = (
    "https://huggingface.co/ggerganov/whisper.cpp/resolve/main",
    "https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main",
)

HF_VAD_URLS = (
    "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v6.2.0.bin",
    "https://hf-mirror.com/ggml-org/whisper-vad/resolve/main/ggml-silero-v6.2.0.bin",
)
VAD_MODEL_FILENAME = "ggml-silero-v6.2.0.bin"

WHISPER_MODEL_SPECS: list[dict[str, object]] = [
    {
        "id": "large-v3-q5_0",
        "label": "Whisper Large-v3 (Q5 量化高速 · 推荐 1.0GB)",
        "filename": "ggml-large-v3-q5_0.bin",
        "size_mb": 1031,
    },
    {
        "id": "large-v3",
        "label": "Whisper Large-v3 (FP16 满血原版 · 2.95GB)",
        "filename": "ggml-large-v3.bin",
        "size_mb": 2952,
    },
    {
        "id": "large-v3-turbo",
        "label": "Whisper Large-v3-Turbo (FP16 4倍极速 · 1.55GB)",
        "filename": "ggml-large-v3-turbo.bin",
        "size_mb": 1549,
    },
    {
        "id": "large-v3-turbo-q5_0",
        "label": "Whisper Large-v3-Turbo (Q5 轻量极速 · 547MB)",
        "filename": "ggml-large-v3-turbo-q5_0.bin",
        "size_mb": 547,
    },
]

_MODEL_BY_ID: dict[str, dict[str, object]] = {str(m["id"]): m for m in WHISPER_MODEL_SPECS}

_VULKAN_DEV_RE = re.compile(r"ggml_vulkan:\s*\d+\s*=\s*([^|\r\n]+)")
_PROGRESS_RE = re.compile(r"progress\s*=\s*(\d+)%")
_NON_SPEECH_ONLY_RE = re.compile(
    r"^\s*(?:\[[^\]]*\]|\([^\)]*\)|♪+|♫+|\.{2,}|字幕由.*提供|thank you for watching\.?)\s*$",
    re.IGNORECASE,
)

_CACHED_GPU_INFO: dict[str, tuple[bool, Optional[str]]] = {}
_GPU_INFERENCE_LOCK = asyncio.Lock()
_DOWNLOAD_LOCKS: dict[str, asyncio.Lock] = {}
_DOWNLOAD_STATES: dict[str, dict[str, object]] = {}
_DOWNLOAD_TASKS: dict[str, asyncio.Task[Path]] = {}

DownloadProgressCb = Optional[Callable[[int, int, float], None]]
ChunkProgressCb = Optional[Callable[[int], None]]


def _whisper_root(data_dir: Optional[Path] = None) -> Path:
    return (data_dir or DATA_DIR) / "whisper"


def find_whisper_binary(data_dir: Optional[Path] = None) -> Optional[Path]:
    candidates = [_whisper_root(data_dir) / "bin" / "whisper-cli.exe"]
    if data_dir is not None and data_dir.resolve() != DATA_DIR.resolve():
        candidates.append(_whisper_root(DATA_DIR) / "bin" / "whisper-cli.exe")
    for c in candidates:
        if c.is_file():
            return c
    return None


def _probe_vulkan_gpu(cli_path: Path) -> tuple[bool, Optional[str]]:
    cache_key = str(cli_path.resolve())
    if cache_key in _CACHED_GPU_INFO:
        return _CACHED_GPU_INFO[cache_key]
    try:
        proc = subprocess.run(
            [str(cli_path), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
        m = _VULKAN_DEV_RE.search(combined)
        if m:
            gpu_raw = m.group(1).strip()
            # Clean trailing "(AMD proprietary driver)" suffix for crisp display
            gpu_clean = re.sub(r"\s*\([^\)]*driver[^\)]*\)\s*$", "", gpu_raw, flags=re.IGNORECASE).strip()
            res = (True, gpu_clean or gpu_raw)
        else:
            res = ("ggml_vulkan" in combined.lower(), None)
    except OSError:
        res = (False, None)
    _CACHED_GPU_INFO[cache_key] = res
    return res


def resolve_model_file(model_id_or_path: str, data_dir: Optional[Path] = None) -> Optional[Path]:
    clean = (model_id_or_path or "large-v3-q5_0").strip().strip('"').strip("'")
    spec = _MODEL_BY_ID.get(clean)
    if spec:
        fname = str(spec["filename"])
        for base in [data_dir or DATA_DIR, DATA_DIR]:
            candidate = _whisper_root(base) / "models" / fname
            if candidate.is_file() and candidate.stat().st_size > 10_000_000:
                return candidate
        return None

    custom = Path(clean).expanduser()
    if custom.is_file():
        return custom.resolve()
    return None


def get_whisper_status(data_dir: Optional[Path] = None) -> WhisperStatusResponse:
    target_data = data_dir or DATA_DIR
    models_dir = _whisper_root(target_data) / "models"
    models_dir.mkdir(parents=True, exist_ok=True)

    cli_path = find_whisper_binary(target_data)
    vulkan_ok = False
    gpu_name: Optional[str] = None
    if cli_path:
        vulkan_ok, gpu_name = _probe_vulkan_gpu(cli_path)

    models_info: list[WhisperModelInfo] = []
    last_err: Optional[str] = None
    for spec in WHISPER_MODEL_SPECS:
        mid = str(spec["id"])
        fname = str(spec["filename"])
        size_mb = int(spec["size_mb"])  # type: ignore[arg-type]
        resolved = resolve_model_file(mid, target_data)
        dl_state = _DOWNLOAD_STATES.get(mid, {})
        if dl_state.get("error") and not last_err:
            last_err = str(dl_state["error"])
        models_info.append(
            WhisperModelInfo(
                id=mid,
                label=str(spec["label"]),
                filename=fname,
                size_mb=size_mb,
                installed=resolved is not None,
                downloading=bool(dl_state.get("downloading", False)),
                download_pct=float(dl_state.get("pct", 0.0) or 0.0),
                downloaded_mb=float(dl_state.get("downloaded_mb", 0.0) or 0.0),
                speed_mb_s=float(dl_state.get("speed_mb_s", 0.0) or 0.0),
            )
        )

    return WhisperStatusResponse(
        engine_installed=cli_path is not None,
        vulkan_enabled=vulkan_ok,
        gpu_name=gpu_name,
        binary_path=str(cli_path) if cli_path else None,
        models_dir=str(models_dir),
        models=models_info,
        download_error=last_err,
    )


async def ensure_whisper_engine(data_dir: Optional[Path] = None) -> Path:
    """Ensure Vulkan whisper-cli.exe exists locally; auto-download 21MB package if missing."""
    existing = find_whisper_binary(data_dir)
    if existing:
        return existing

    bin_dir = _whisper_root(data_dir or DATA_DIR) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lock = _DOWNLOAD_LOCKS.setdefault("__engine__", asyncio.Lock())
    async with lock:
        existing = find_whisper_binary(data_dir)
        if existing:
            return existing
        try:
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
                resp = await client.get(WHISPER_ENGINE_ZIP_URL)
                resp.raise_for_status()
                payload = resp.content
            await asyncio.to_thread(_extract_zip_bytes, payload, bin_dir)
        except Exception as exc:
            friendly = humanize_error_text(str(exc)) or "下载本地显卡语音识别引擎失败，请检查网络连接。"
            raise RuntimeError(friendly) from exc

    cli = bin_dir / "whisper-cli.exe"
    if not cli.is_file():
        raise RuntimeError("解压本地 Whisper 引擎后未找到 whisper-cli.exe。")
    return cli


def _extract_zip_bytes(raw_bytes: bytes, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        zf.extractall(dest_dir)


async def ensure_whisper_model(
    model_id: str,
    data_dir: Optional[Path] = None,
    on_progress: DownloadProgressCb = None,
) -> Path:
    """Return local GGML model path, downloading with HTTP Range resume if not yet installed."""
    clean_id = (model_id or "large-v3-q5_0").strip()
    found = resolve_model_file(clean_id, data_dir)
    if found:
        return found

    spec = _MODEL_BY_ID.get(clean_id)
    if not spec:
        raise RuntimeError(f"未找到指定的本地 Whisper 模型文件：{clean_id}")

    fname = str(spec["filename"])
    expected_mb = int(spec["size_mb"])  # type: ignore[arg-type]
    models_dir = _whisper_root(data_dir or DATA_DIR) / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    target_path = models_dir / fname
    part_path = models_dir / f"{fname}.part"

    lock = _DOWNLOAD_LOCKS.setdefault(clean_id, asyncio.Lock())
    async with lock:
        found = resolve_model_file(clean_id, data_dir)
        if found:
            return found

        _DOWNLOAD_STATES[clean_id] = {
            "downloading": True,
            "pct": 0.0,
            "downloaded_mb": 0.0,
            "speed_mb_s": 0.0,
            "error": None,
        }
        last_exc: Optional[Exception] = None

        try:
            for base_url in HF_MODEL_BASES:
                url = f"{base_url}/{fname}"
                try:
                    await _stream_download_with_resume(
                        clean_id=clean_id,
                        url=url,
                        part_path=part_path,
                        target_path=target_path,
                        expected_bytes=expected_mb * 1024 * 1024,
                        on_progress=on_progress,
                    )
                    _DOWNLOAD_STATES[clean_id] = {
                        "downloading": False,
                        "pct": 100.0,
                        "downloaded_mb": round(target_path.stat().st_size / (1024 * 1024), 1),
                        "speed_mb_s": 0.0,
                        "error": None,
                    }
                    return target_path
                except Exception as exc:
                    last_exc = exc
                    continue

            friendly = (
                humanize_error_text(str(last_exc))
                or f"下载 Whisper 模型 ({fname}) 超时或中断，已保留断点缓存，点击重试可继续下载。"
            )
            _DOWNLOAD_STATES[clean_id] = {
                "downloading": False,
                "pct": 0.0,
                "downloaded_mb": round((part_path.stat().st_size if part_path.exists() else 0) / (1024 * 1024), 1),
                "speed_mb_s": 0.0,
                "error": friendly,
            }
            raise RuntimeError(friendly) from last_exc
        finally:
            if clean_id in _DOWNLOAD_STATES and _DOWNLOAD_STATES[clean_id].get("downloading"):
                _DOWNLOAD_STATES[clean_id]["downloading"] = False


async def _stream_download_with_resume(
    clean_id: str,
    url: str,
    part_path: Path,
    target_path: Path,
    expected_bytes: int,
    on_progress: DownloadProgressCb,
) -> None:
    existing = part_path.stat().st_size if part_path.exists() else 0
    headers = {"Range": f"bytes={existing}-"} if existing > 0 else {}
    timeout = httpx.Timeout(60.0, connect=20.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code == 416 and existing > 10_000_000:
                part_path.replace(target_path)
                return
            resp.raise_for_status()
            is_resume = existing > 0 and resp.status_code == 206
            content_len = int(resp.headers.get("content-length") or 0)
            total_bytes = (existing + content_len) if (is_resume and content_len) else (content_len or expected_bytes)
            got = existing if is_resume else 0
            mode = "ab" if is_resume else "wb"

            t_start = time.monotonic()
            t_last_emit = 0.0
            bytes_since_start = 0

            with part_path.open(mode) as out_f:
                async for chunk in resp.aiter_bytes(262144):
                    out_f.write(chunk)
                    got += len(chunk)
                    bytes_since_start += len(chunk)
                    now = time.monotonic()
                    if now - t_last_emit >= 0.35:
                        t_last_emit = now
                        elapsed = max(0.1, now - t_start)
                        speed = (bytes_since_start / (1024 * 1024)) / elapsed
                        pct = min(99.9, (got / max(1, total_bytes)) * 100.0)
                        _DOWNLOAD_STATES[clean_id] = {
                            "downloading": True,
                            "pct": round(pct, 1),
                            "downloaded_mb": round(got / (1024 * 1024), 1),
                            "speed_mb_s": round(speed, 2),
                            "error": None,
                        }
                        if on_progress:
                            on_progress(got, total_bytes, speed)

    part_path.replace(target_path)


def start_background_model_download(model_id: str, data_dir: Optional[Path] = None) -> WhisperStatusResponse:
    """Kick off non-blocking background download for the UI '一键下载' button."""
    clean_id = (model_id or "large-v3-q5_0").strip()
    if clean_id not in _MODEL_BY_ID:
        raise ValueError(f"未知的预置 Whisper 模型 ID：{clean_id}")

    existing_task = _DOWNLOAD_TASKS.get(clean_id)
    if existing_task is None or existing_task.done():
        _DOWNLOAD_STATES[clean_id] = {
            "downloading": True,
            "pct": 0.0,
            "downloaded_mb": 0.0,
            "speed_mb_s": 0.0,
            "error": None,
        }
        _DOWNLOAD_TASKS[clean_id] = asyncio.create_task(ensure_whisper_model(clean_id, data_dir=data_dir))
    return get_whisper_status(data_dir)


def resolve_vad_model_file(data_dir: Optional[Path] = None) -> Optional[Path]:
    for base in [data_dir or DATA_DIR, DATA_DIR]:
        candidate = _whisper_root(base) / "models" / VAD_MODEL_FILENAME
        if candidate.is_file() and candidate.stat().st_size > 100_000:
            return candidate
    return None


async def ensure_vad_model(data_dir: Optional[Path] = None) -> Optional[Path]:
    """Ensure the lightweight 885KB Silero VAD GGML model exists to prevent Whisper hallucinations."""
    existing = resolve_vad_model_file(data_dir)
    if existing:
        return existing

    models_dir = _whisper_root(data_dir or DATA_DIR) / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    target = models_dir / VAD_MODEL_FILENAME
    lock = _DOWNLOAD_LOCKS.setdefault("__vad__", asyncio.Lock())
    async with lock:
        existing = resolve_vad_model_file(data_dir)
        if existing:
            return existing
        for url in HF_VAD_URLS:
            try:
                async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    if len(resp.content) > 100_000:
                        target.write_bytes(resp.content)
                        return target
            except Exception:
                continue
    return None


def _deduplicate_hallucination_runs(items: list[RawSubtitleItem]) -> list[RawSubtitleItem]:
    """Collapse Whisper repetition-loop hallucinations (>=3 consecutive identical cues)."""
    if len(items) < 3:
        return items

    def _norm(text: str) -> str:
        return re.sub(r"[\s\W_]+", "", (text or "").lower())

    result: list[RawSubtitleItem] = []
    i = 0
    n = len(items)
    while i < n:
        key = _norm(items[i].original)
        j = i + 1
        while j < n and _norm(items[j].original) == key and key:
            j += 1
        run_len = j - i
        if run_len >= 3:
            # Keep only the first occurrence of a repetition loop
            result.append(items[i])
        else:
            result.extend(items[i:j])
        i = j
    return result


def _run_whisper_cli_sync(
    cli_path: Path,
    model_path: Path,
    chunk_path: Path,
    out_prefix: Path,
    options: TranslationOptions,
    vad_model_path: Optional[Path] = None,
    on_chunk_progress: ChunkProgressCb = None,
) -> list[RawSubtitleItem]:
    lang = (options.whisper_language or "auto").strip() or "auto"
    cmd = [
        str(cli_path),
        "-m",
        str(model_path),
        "-f",
        str(chunk_path),
        "-l",
        lang,
        "-mc",
        "0",
        "-sns",
        "-np",
        "-pp",
        "-oj",
        "-of",
        str(out_prefix),
    ]
    if vad_model_path and vad_model_path.is_file():
        cmd.extend(
            [
                "--vad",
                "-vm",
                str(vad_model_path),
                "-vt",
                "0.45",
                "-vsd",
                "300",
                "-vmsd",
                "12",
                "-vp",
                "150",
            ]
        )
    if options.whisper_device == "cpu":
        cmd.append("-ng")

    glossary = (options.glossary_notes or "").strip()
    if glossary:
        cmd.extend(["--prompt", glossary[:220]])

    json_path = Path(f"{out_prefix}.json")
    if json_path.exists():
        try:
            json_path.unlink()
        except OSError:
            pass

    priority = "normal"
    if options.gpu_load_mode == "balanced":
        priority = "below_normal"
    elif options.gpu_load_mode == "quiet":
        priority = "idle"

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **hidden_subprocess_kwargs(priority=priority),
    )

    stderr_tail: list[str] = []
    assert proc.stderr is not None
    for line in proc.stderr:
        stderr_tail.append(line.rstrip())
        if len(stderr_tail) > 40:
            stderr_tail.pop(0)
        pm = _PROGRESS_RE.search(line)
        if pm and on_chunk_progress:
            try:
                on_chunk_progress(max(0, min(100, int(pm.group(1)))))
            except Exception:
                pass

    ret = proc.wait(timeout=1800)
    if ret != 0 or not json_path.is_file():
        err_detail = "\n".join(stderr_tail[-12:])
        friendly = (
            humanize_error_text(err_detail)
            or "本地 Whisper 显卡听写执行失败，请尝试切换为 CPU 模式或重新下载模型文件。"
        )
        raise RuntimeError(friendly)

    try:
        payload = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    finally:
        try:
            json_path.unlink()
        except OSError:
            pass

    entries = payload.get("transcription") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return []

    items: list[RawSubtitleItem] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text or _NON_SPEECH_ONLY_RE.match(text):
            continue
        offsets = entry.get("offsets") if isinstance(entry.get("offsets"), dict) else {}
        start_ms = max(0, int(offsets.get("from", 0) or 0))
        end_ms = max(start_ms + 120, int(offsets.get("to", start_ms + 1200) or (start_ms + 1200)))
        items.append(
            RawSubtitleItem(
                start_ms=start_ms,
                end_ms=end_ms,
                original=text,
                translation="",
            )
        )
    return _deduplicate_hallucination_runs(items)


async def transcribe_chunk_with_whisper(
    chunk_path: Path,
    options: TranslationOptions,
    data_dir: Optional[Path] = None,
    on_chunk_progress: ChunkProgressCb = None,
) -> list[RawSubtitleItem]:
    """Run Whisper Large-v3 locally (serialized on GPU to prevent VRAM contention)."""
    cli_path = await ensure_whisper_engine(data_dir)
    model_path = await ensure_whisper_model(options.whisper_model, data_dir=data_dir)
    vad_model_path = await ensure_vad_model(data_dir)
    out_prefix = chunk_path.parent / f"whisper_tmp_{chunk_path.stem}"

    if options.whisper_device == "gpu":
        async with _GPU_INFERENCE_LOCK:
            return await asyncio.to_thread(
                _run_whisper_cli_sync,
                cli_path,
                model_path,
                chunk_path,
                out_prefix,
                options,
                vad_model_path,
                on_chunk_progress,
            )
    return await asyncio.to_thread(
        _run_whisper_cli_sync,
        cli_path,
        model_path,
        chunk_path,
        out_prefix,
        options,
        vad_model_path,
        on_chunk_progress,
    )
