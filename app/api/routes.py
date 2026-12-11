"""REST API and SSE endpoints for subtitle extraction, translation, and export."""

from __future__ import annotations

import asyncio
import io
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import webbrowser
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse

from app.config import BASE_DIR, PRESET_MODELS, TRANSLATION_PROVIDER_SPECS, SettingsManager
from app.models import (
    AsrEngine,
    BatchFolderExportRequest,
    BatchFolderExportResponse,
    BatchQueueStatus,
    CacheCleanupResponse,
    CacheStatsResponse,
    ConfigPayload,
    ConfigResponse,
    ExportFormat,
    ExportMode,
    FindReplaceRequest,
    FindReplaceResponse,
    GlossaryPreset,
    GlossaryPresetSaveRequest,
    GpuLoadMode,
    LocalBatchImportRequest,
    LocalFolderScanRequest,
    LocalFolderScanResponse,
    OpenFolderRequest,
    PickFilesResponse,
    PickFolderRequest,
    PickFolderResponse,
    RetranslateRequest,
    RetryTaskRequest,
    ScannedMediaFile,
    SingleSubtitlePatch,
    SubtitleSegment,
    SubtitleUpdateRequest,
    SystemStatusResponse,
    TaskState,
    TaskSummary,
    TranslationOptions,
    TranslationProvider,
    VideoExportRequest,
    VideoExportResponse,
    WhisperDevice,
    WhisperStatusResponse,
)
from app.services import ffmpeg_service, gemini_service, translation_service, whisper_service
from app.services.error_translator import humanize_error_text
from app.services.exporter import export_subtitles
from app.services.proc_utils import hidden_subprocess_kwargs
from app.services.task_manager import TaskConflictError, TaskManager, TaskNotFoundError

ALLOWED_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
    ".ogg",
    ".aac",
    ".mp4",
    ".mkv",
    ".mov",
    ".webm",
    ".avi",
}

router = APIRouter(prefix="/api")


def _get_settings(request: Request) -> SettingsManager:
    return request.app.state.settings_manager


def _get_manager(request: Request) -> TaskManager:
    return request.app.state.task_manager


@router.get("/system/status", response_model=SystemStatusResponse)
async def system_status() -> SystemStatusResponse:
    return ffmpeg_service.get_ffmpeg_status()


@router.get("/system/cache-stats", response_model=CacheStatsResponse)
async def get_cache_stats(request: Request) -> CacheStatsResponse:
    return await asyncio.to_thread(_get_manager(request).get_cache_stats)


@router.post("/system/cleanup-cache", response_model=CacheCleanupResponse)
async def cleanup_cache(request: Request) -> CacheCleanupResponse:
    return await asyncio.to_thread(_get_manager(request).cleanup_completed_media_cache)


def _pick_folder_native_sync(title: str, initial_dir: str) -> Optional[str]:
    clean_init = (initial_dir or "").strip().strip('"').strip("'")
    init_dir = str(Path(clean_init).expanduser()) if clean_init and Path(clean_init).expanduser().is_dir() else ""

    # 1. Prefer PyWebView native Windows Explorer folder dialog when running as desktop EXE
    try:
        webview_mod = sys.modules.get("webview")
        if webview_mod is not None and getattr(webview_mod, "windows", None):
            win = webview_mod.windows[0]
            dialog_type = getattr(getattr(webview_mod, "FileDialog", None), "FOLDER", 20)
            res = win.create_file_dialog(dialog_type, directory=init_dir)
            if isinstance(res, (list, tuple)) and res:
                return str(res[0])
            if isinstance(res, str) and res.strip():
                return res.strip()
            return None
    except Exception:
        pass

    # 2. Fallback for browser mode on Windows: TopMost WinForms FolderBrowserDialog via PowerShell STA
    if os.name == "nt":
        safe_title = (title or "选择文件夹").replace("'", "''")
        safe_init = init_dir.replace("'", "''")
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$dlg.Description = '{safe_title}'; "
            "$dlg.UseDescriptionForTitle = $true; "
            "$dlg.ShowNewFolderButton = $true; "
            + (f"$dlg.SelectedPath = '{safe_init}'; " if safe_init else "")
            + "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) "
            "{ [Console]::Write($dlg.SelectedPath) }; "
            "$owner.Dispose()"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        chosen = (proc.stdout or "").strip()
        return chosen or None

    return None


def _pick_files_native_sync(title: str) -> list[str]:
    # 1. Prefer PyWebView native Windows Explorer multi-file dialog when running as desktop EXE
    try:
        webview_mod = sys.modules.get("webview")
        if webview_mod is not None and getattr(webview_mod, "windows", None):
            win = webview_mod.windows[0]
            dialog_type = getattr(getattr(webview_mod, "FileDialog", None), "OPEN", 10)
            file_types = (
                "音视频文件 (*.mp4;*.mkv;*.mov;*.webm;*.avi;*.mp3;*.wav;*.m4a;*.flac;*.ogg;*.aac)",
                "所有文件 (*.*)",
            )
            res = win.create_file_dialog(dialog_type, allow_multiple=True, file_types=file_types)
            if isinstance(res, (list, tuple)):
                return [str(p) for p in res if p]
            if isinstance(res, str) and res.strip():
                return [res.strip()]
            return []
    except Exception:
        pass

    # 2. Fallback for browser mode on Windows: TopMost WinForms OpenFileDialog (Multiselect=True)
    if os.name == "nt":
        safe_title = (title or "选择音视频文件（支持多选）").replace("'", "''")
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
            f"$dlg.Title = '{safe_title}'; "
            "$dlg.Multiselect = $true; "
            "$dlg.Filter = '音视频文件|*.mp4;*.mkv;*.mov;*.webm;*.avi;*.mp3;*.wav;*.m4a;*.flac;*.ogg;*.aac|所有文件|*.*'; "
            "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) "
            "{ foreach ($f in $dlg.FileNames) { [Console]::WriteLine($f) } }; "
            "$owner.Dispose()"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            **hidden_subprocess_kwargs(),
        )
        return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]

    return []


@router.post("/system/pick-folder", response_model=PickFolderResponse)
async def pick_local_folder(payload: PickFolderRequest = Body(default_factory=PickFolderRequest)) -> PickFolderResponse:
    chosen = await asyncio.to_thread(_pick_folder_native_sync, payload.title, payload.initial_dir)
    if not chosen:
        return PickFolderResponse(path=None, cancelled=True)
    return PickFolderResponse(path=chosen, cancelled=False)


@router.post("/system/pick-files", response_model=PickFilesResponse)
async def pick_local_files(payload: PickFolderRequest = Body(default_factory=PickFolderRequest)) -> PickFilesResponse:
    raw_paths = await asyncio.to_thread(_pick_files_native_sync, payload.title or "选择音视频文件（支持多选）")
    if not raw_paths:
        return PickFilesResponse(files=[], cancelled=True)
    items: list[ScannedMediaFile] = []
    for raw in raw_paths:
        p = Path(raw)
        if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS:
            try:
                sz = p.stat().st_size
            except OSError:
                sz = 0
            items.append(ScannedMediaFile(path=str(p.resolve()), name=p.name, size_bytes=sz))
    return PickFilesResponse(files=items, cancelled=False)


@router.post("/system/resolve-dropped-paths", response_model=PickFilesResponse)
async def resolve_dropped_paths(payload: dict = Body(default_factory=dict)) -> PickFilesResponse:
    raw_paths = payload.get("paths") if isinstance(payload, dict) else []
    if not isinstance(raw_paths, list):
        return PickFilesResponse(files=[], cancelled=False)
    items: list[ScannedMediaFile] = []
    for raw in raw_paths:
        p = Path(str(raw))
        if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS:
            try:
                sz = p.stat().st_size
            except OSError:
                sz = 0
            items.append(ScannedMediaFile(path=str(p.resolve()), name=p.name, size_bytes=sz))
    return PickFilesResponse(files=items, cancelled=False)


@router.get("/glossary-presets", response_model=list[GlossaryPreset])
async def list_glossary_presets(request: Request) -> list[GlossaryPreset]:
    return _get_settings(request).list_glossary_presets()


@router.post("/glossary-presets", response_model=list[GlossaryPreset])
async def save_glossary_preset(
    request: Request,
    payload: GlossaryPresetSaveRequest,
) -> list[GlossaryPreset]:
    try:
        return _get_settings(request).save_glossary_preset(
            name=payload.name,
            content=payload.content,
            preset_id=payload.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/glossary-presets/{preset_id}", response_model=list[GlossaryPreset])
async def delete_glossary_preset(request: Request, preset_id: str) -> list[GlossaryPreset]:
    try:
        return _get_settings(request).delete_glossary_preset(preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/system/open-browser")
async def open_system_browser(payload: dict = Body(default_factory=dict)) -> dict:
    url = str(payload.get("url") or "").strip()
    if not (url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
        raise HTTPException(status_code=400, detail="仅允许打开本地服务地址")
    webbrowser.open(url)
    return {"opened": True, "url": url}


@router.get("/config", response_model=ConfigResponse)
async def get_config(request: Request) -> ConfigResponse:
    return _get_settings(request).get_config()


@router.post("/config", response_model=ConfigResponse)
async def update_config(request: Request, payload: ConfigPayload) -> ConfigResponse:
    return _get_settings(request).update_config(payload)


@router.get("/whisper/status", response_model=WhisperStatusResponse)
async def get_whisper_status(request: Request) -> WhisperStatusResponse:
    settings = _get_settings(request)
    return whisper_service.get_whisper_status(settings.data_dir)


@router.post("/whisper/download", response_model=WhisperStatusResponse)
async def download_whisper_model(
    request: Request,
    payload: dict = Body(default_factory=dict),
) -> WhisperStatusResponse:
    settings = _get_settings(request)
    model_id = str(payload.get("model_id") or "large-v3-q5_0").strip()
    try:
        return whisper_service.start_background_model_download(model_id, settings.data_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/models")
async def get_models(
    request: Request,
    provider: Optional[str] = Query(default=None, description="Translation provider ID"),
    base_url: Optional[str] = Query(default=None, description="Optional override Base URL"),
    refresh: bool = Query(default=False, description="Whether to query live API for model list"),
) -> dict:
    settings = _get_settings(request)
    cfg = settings.get_config()
    prov = (provider or cfg.translation_provider or "gemini").strip().lower()
    if prov not in TRANSLATION_PROVIDER_SPECS:
        prov = "gemini"
    spec = TRANSLATION_PROVIDER_SPECS[prov]

    if prov == "gemini":
        presets = PRESET_MODELS
        preset_ids = [m["id"] for m in PRESET_MODELS]
    else:
        preset_ids = list(spec.get("preset_models") or [])
        presets = [{"id": mid, "label": mid} for mid in preset_ids]

    live_models: list[str] = []
    live_error: Optional[str] = None

    if refresh:
        api_key = settings.get_api_key(prov)
        eff_base = (base_url or "").strip() or settings.get_provider_base_url(prov)
        if spec.get("needs_api_key", True) and not api_key:
            prov_short = str(spec.get("label") or prov).split("(")[0].strip()
            live_error = f"请先配置并保存「{prov_short}」的 API Key 再刷新模型列表"
        else:
            try:
                live_models = await translation_service.list_provider_models(
                    provider=prov,
                    api_key=api_key,
                    base_url=eff_base,
                )
            except Exception as exc:
                live_error = humanize_error_text(str(exc)) or "获取在线模型列表失败，请稍后重试。"

    return {
        "provider": prov,
        "presets": presets,
        "preset_ids": preset_ids,
        "live_models": live_models,
        "error": live_error,
    }


@router.get("/tasks", response_model=list[TaskSummary])
async def list_tasks(request: Request) -> list[TaskSummary]:
    return _get_manager(request).list_tasks()


@router.post("/tasks", response_model=TaskState)
async def create_task(
    request: Request,
    file: UploadFile = File(...),
    asr_engine: Optional[str] = Form(default=None),
    whisper_model: Optional[str] = Form(default=None),
    whisper_language: Optional[str] = Form(default=None),
    whisper_device: Optional[str] = Form(default=None),
    gpu_load_mode: Optional[str] = Form(default=None),
    translation_provider: Optional[str] = Form(default=None),
    translation_base_url: Optional[str] = Form(default=None),
    model: Optional[str] = Form(default=None),
    target_language: Optional[str] = Form(default=None),
    translation_style: Optional[str] = Form(default=None),
    glossary_notes: Optional[str] = Form(default=None),
    concurrency: Optional[int] = Form(default=None),
    smart_silence_trim: Optional[bool] = Form(default=None),
    auto_cleanup_cache: Optional[bool] = Form(default=None),
    auto_export_sidecar: Optional[bool] = Form(default=False),
    sidecar_format: ExportFormat = Form(default="srt"),
    sidecar_mode: ExportMode = Form(default="bilingual_trans_first"),
) -> TaskState:
    settings = _get_settings(request)
    manager = _get_manager(request)

    filename = file.filename or "media.mp3"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件格式 ({ext or '未知'})。支持：{', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    options = _build_options_from_overrides(
        settings=settings,
        asr_engine=asr_engine,
        whisper_model=whisper_model,
        whisper_language=whisper_language,
        whisper_device=whisper_device,
        gpu_load_mode=gpu_load_mode,
        translation_provider=translation_provider,
        translation_base_url=translation_base_url,
        model=model,
        target_language=target_language,
        translation_style=translation_style,
        glossary_notes=glossary_notes,
        concurrency=concurrency,
        smart_silence_trim=smart_silence_trim,
        auto_cleanup_cache=auto_cleanup_cache,
    )
    _require_ready_for_processing(settings, options)

    state, source_path = manager.create_task(
        original_filename=filename,
        source_ext=ext,
        options=options,
        auto_export_sidecar=bool(auto_export_sidecar),
        sidecar_format=sidecar_format,
        sidecar_mode=sidecar_mode,
    )

    try:
        with source_path.open("wb") as out_f:
            shutil.copyfileobj(file.file, out_f, length=1024 * 1024)
    except Exception as exc:
        manager.delete_task(state.task_id)
        friendly = humanize_error_text(str(exc)) or "保存上传文件失败，请检查磁盘剩余空间。"
        raise HTTPException(status_code=500, detail=friendly) from exc
    finally:
        await file.close()

    return manager.start_processing(state.task_id, retry_only=False)


@router.get("/tasks/{task_id}", response_model=TaskState)
async def get_task(request: Request, task_id: str) -> TaskState:
    try:
        return _get_manager(request).get_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


@router.delete("/tasks/{task_id}")
async def delete_task(request: Request, task_id: str) -> dict:
    try:
        _get_manager(request).delete_task(task_id)
        return {"deleted": True, "task_id": task_id}
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


@router.get("/tasks/{task_id}/events")
async def task_events(request: Request, task_id: str) -> StreamingResponse:
    manager = _get_manager(request)
    try:
        manager.get_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc

    return StreamingResponse(
        manager.subscribe(task_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/tasks/{task_id}/retry", response_model=TaskState)
async def retry_task(
    request: Request,
    task_id: str,
    payload: Optional[RetryTaskRequest] = Body(default=None),
) -> TaskState:
    try:
        return _get_manager(request).retry_task(task_id, payload)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/retranslate", response_model=TaskState)
async def retranslate_task(
    request: Request,
    task_id: str,
    payload: RetranslateRequest,
) -> TaskState:
    try:
        return _get_manager(request).start_retranslate(task_id, payload)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/retranscribe", response_model=TaskState)
async def retranscribe_task(
    request: Request,
    task_id: str,
    payload: Optional[RetryTaskRequest] = Body(default=None),
) -> TaskState:
    try:
        return _get_manager(request).retranscribe_task(task_id, payload)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/subtitles/replace", response_model=FindReplaceResponse)
async def find_replace_subtitles(
    request: Request,
    task_id: str,
    payload: FindReplaceRequest,
) -> FindReplaceResponse:
    if not payload.find:
        raise HTTPException(status_code=400, detail="请输入要查找的关键词")
    try:
        updated, count = _get_manager(request).find_and_replace_subtitles(
            task_id=task_id,
            find=payload.find,
            replace=payload.replace,
            field=payload.field,
            case_sensitive=payload.case_sensitive,
        )
        return FindReplaceResponse(replaced_count=count, task=updated)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


@router.put("/tasks/{task_id}/subtitles", response_model=TaskState)
async def replace_subtitles(
    request: Request,
    task_id: str,
    payload: SubtitleUpdateRequest,
) -> TaskState:
    try:
        return _get_manager(request).update_subtitles(task_id, payload.subtitles)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc


@router.patch("/tasks/{task_id}/subtitles/{index}", response_model=SubtitleSegment)
async def patch_subtitle(
    request: Request,
    task_id: str,
    index: int,
    payload: SingleSubtitlePatch,
) -> SubtitleSegment:
    try:
        return _get_manager(request).patch_single_subtitle(
            task_id=task_id,
            index=index,
            start_ms=payload.start_ms,
            end_ms=payload.end_ms,
            original=payload.original,
            translation=payload.translation,
        )
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/tasks/{task_id}/audio")
async def get_task_audio(request: Request, task_id: str) -> FileResponse:
    try:
        audio_path = _get_manager(request).get_audio_file(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return FileResponse(path=audio_path, media_type="audio/mpeg", filename="audio.mp3")


@router.get("/tasks/{task_id}/media-info")
async def get_task_media_info(request: Request, task_id: str) -> dict:
    manager = _get_manager(request)
    try:
        video_path = manager.get_video_file(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc

    has_audio = False
    try:
        manager.get_audio_file(task_id)
        has_audio = True
    except FileNotFoundError:
        has_audio = False

    return {
        "has_video": video_path is not None,
        "has_audio": has_audio,
        "video_ext": video_path.suffix.lower() if video_path else None,
    }


@router.get("/tasks/{task_id}/media")
async def get_task_video_media(request: Request, task_id: str) -> FileResponse:
    try:
        video_path = _get_manager(request).get_video_file(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    if not video_path:
        raise HTTPException(status_code=404, detail="当前任务没有可用的本地源视频文件")
    mime, _ = mimetypes.guess_type(str(video_path))
    return FileResponse(path=video_path, media_type=mime or "video/mp4", filename=video_path.name)


@router.post("/tasks/{task_id}/export-video", response_model=VideoExportResponse)
async def export_task_video_with_subtitles(
    request: Request,
    task_id: str,
    payload: VideoExportRequest,
) -> VideoExportResponse:
    manager = _get_manager(request)
    try:
        state = manager.get_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc

    if not state.subtitles:
        raise HTTPException(status_code=400, detail="当前任务暂无可合成的字幕内容")

    video_path = manager.get_video_file(task_id)
    if not video_path:
        raise HTTPException(
            status_code=400,
            detail="未找到本地源视频文件（可能为纯音频或已清理媒体缓存），无法合成带字幕视频。",
        )

    raw_dir = (payload.output_dir or "").strip()
    out_dir = _resolve_user_path(raw_dir) if raw_dir else (BASE_DIR / "exports").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = _sanitize_filename_stem(state.original_filename, state.task_id)
    ext = "mp4" if payload.burn_mode == "hard" else payload.container
    suffix_tag = "hardsub" if payload.burn_mode == "hard" else "softsub"
    out_path = out_dir / f"{stem}_{suffix_tag}.{ext}"
    srt_text = export_subtitles(state.subtitles, fmt="srt", mode=payload.mode)

    try:
        produced = await asyncio.to_thread(
            ffmpeg_service.export_video_with_subtitles,
            video_path,
            srt_text,
            out_path,
            payload.burn_mode,
        )
    except Exception as exc:
        friendly = humanize_error_text(str(exc)) or "视频字幕合成失败，请稍后重试。"
        raise HTTPException(status_code=500, detail=friendly) from exc

    return VideoExportResponse(
        output_path=str(produced),
        output_dir=str(produced.parent),
        filename=produced.name,
        size_bytes=produced.stat().st_size,
        burn_mode=payload.burn_mode,
    )


@router.get("/tasks/{task_id}/export")
async def export_task_subtitles(
    request: Request,
    task_id: str,
    format: ExportFormat = Query(default="srt"),
    mode: ExportMode = Query(default="bilingual_trans_first"),
) -> Response:
    try:
        state = _get_manager(request).get_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc

    if not state.subtitles:
        raise HTTPException(status_code=400, detail="当前任务暂无可导出的字幕内容")

    content = export_subtitles(state.subtitles, fmt=format, mode=mode)
    stem = Path(state.original_filename).stem or "subtitles"
    download_name = f"{stem}.{format}"
    quoted_name = quote(download_name)

    media_types = {
        "srt": "application/x-subrip; charset=utf-8",
        "vtt": "text/vtt; charset=utf-8",
        "txt": "text/plain; charset=utf-8",
    }

    return Response(
        content=content.encode("utf-8"),
        media_type=media_types[format],
        headers={
            "Content-Disposition": (
                f'attachment; filename="subtitles.{format}"; filename*=UTF-8\'\'{quoted_name}'
            )
        },
    )


def _natural_sort_key(text: str) -> list[object]:
    parts = re.split(r"(\d+)", text.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _resolve_user_path(raw: str) -> Path:
    cleaned = (raw or "").strip().strip('"').strip("'")
    if not cleaned:
        raise HTTPException(status_code=400, detail="请输入本地文件夹或文件路径")
    try:
        return Path(cleaned).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"路径格式无效：{exc}") from exc


def _require_ready_for_processing(settings: SettingsManager, options: TranslationOptions) -> None:
    ff_status = ffmpeg_service.get_ffmpeg_status()
    if not ff_status.ffmpeg_installed:
        raise HTTPException(
            status_code=400,
            detail="未检测到 FFmpeg，请先运行 `winget install Gyan.FFmpeg` 安装后重试。",
        )
    if options.asr_engine == "gemini_audio":
        if not settings.get_api_key("gemini"):
            raise HTTPException(
                status_code=400,
                detail="当前为 Gemini 云端音频听写模式，请先填写并保存 Gemini API Key（或切换为本地显卡 Whisper Large-v3 听写）。",
            )
    else:
        if not gemini_service.is_transcribe_only(options.target_language):
            prov = (options.translation_provider or "gemini").strip().lower()
            spec = TRANSLATION_PROVIDER_SPECS.get(prov, {})
            if spec.get("needs_api_key", True) and not settings.get_api_key(prov):
                prov_short = str(spec.get("label") or prov).split("(")[0].strip()
                raise HTTPException(
                    status_code=400,
                    detail=f"请先在左侧配置并保存「{prov_short}」的 API Key（或将目标语言设为“不翻译·仅提取原文”）。",
                )


def _build_options_from_overrides(
    settings: SettingsManager,
    model: Optional[str],
    target_language: Optional[str],
    translation_style: Optional[str],
    glossary_notes: Optional[str],
    concurrency: Optional[int],
    smart_silence_trim: Optional[bool] = None,
    auto_cleanup_cache: Optional[bool] = None,
    asr_engine: Optional[str] = None,
    whisper_model: Optional[str] = None,
    whisper_language: Optional[str] = None,
    whisper_device: Optional[str] = None,
    gpu_load_mode: Optional[str] = None,
    translation_provider: Optional[str] = None,
    translation_base_url: Optional[str] = None,
) -> TranslationOptions:
    cfg = settings.get_config()
    eff_engine: AsrEngine = (
        asr_engine if asr_engine in ("local_whisper", "gemini_audio") else cfg.asr_engine  # type: ignore[assignment]
    )
    eff_dev: WhisperDevice = (
        whisper_device if whisper_device in ("gpu", "cpu") else cfg.whisper_device  # type: ignore[assignment]
    )
    eff_load: GpuLoadMode = (
        gpu_load_mode if gpu_load_mode in ("performance", "balanced", "quiet") else cfg.gpu_load_mode  # type: ignore[assignment]
    )
    raw_prov = (translation_provider or cfg.translation_provider or "gemini").strip().lower()
    eff_prov: TranslationProvider = (
        raw_prov if raw_prov in TRANSLATION_PROVIDER_SPECS else "gemini"  # type: ignore[assignment]
    )
    if eff_engine == "gemini_audio":
        eff_prov = "gemini"

    prov_spec = TRANSLATION_PROVIDER_SPECS.get(eff_prov, {})
    fallback_model = str(prov_spec.get("default_model") or cfg.default_model or "gemini-3.5-flash")
    eff_model = (model or cfg.default_model).strip() or fallback_model
    eff_base_url = (
        translation_base_url.strip()
        if translation_base_url is not None
        else settings.get_provider_base_url(eff_prov)
    )
    eff_concurrency = concurrency if concurrency is not None else cfg.concurrency
    eff_trim = smart_silence_trim if smart_silence_trim is not None else cfg.smart_silence_trim
    eff_cleanup = auto_cleanup_cache if auto_cleanup_cache is not None else cfg.auto_cleanup_cache

    return TranslationOptions(
        asr_engine=eff_engine,
        whisper_model=(whisper_model or cfg.whisper_model).strip() or "large-v3-q5_0",
        whisper_language=(whisper_language or cfg.whisper_language).strip() or "auto",
        whisper_device=eff_dev,
        gpu_load_mode=eff_load,
        translation_provider=eff_prov,
        translation_base_url=eff_base_url,
        model=eff_model,
        target_language=(target_language or cfg.target_language).strip() or cfg.target_language,
        translation_style=(translation_style or cfg.translation_style).strip() or cfg.translation_style,
        glossary_notes=glossary_notes if glossary_notes is not None else cfg.glossary_notes,
        concurrency=max(1, min(3, int(eff_concurrency))),
        smart_silence_trim=bool(eff_trim),
        auto_cleanup_cache=bool(eff_cleanup),
    )


@router.get("/batch/status", response_model=BatchQueueStatus)
async def get_batch_status(request: Request) -> BatchQueueStatus:
    return _get_manager(request).get_queue_status()


@router.post("/batch/pause", response_model=BatchQueueStatus)
async def pause_batch_queue(request: Request) -> BatchQueueStatus:
    return _get_manager(request).pause_queue()


@router.post("/batch/resume", response_model=BatchQueueStatus)
async def resume_batch_queue(request: Request) -> BatchQueueStatus:
    return _get_manager(request).resume_queue()


@router.post("/batch/retry-failed")
async def retry_all_failed(request: Request) -> dict:
    manager = _get_manager(request)
    retried_count = manager.retry_all_failed()
    return {"retried_count": retried_count, "status": manager.get_queue_status()}


@router.post("/tasks/{task_id}/cancel", response_model=TaskState)
async def cancel_task(request: Request, task_id: str) -> TaskState:
    try:
        return _get_manager(request).cancel_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail="任务不存在") from exc
    except TaskConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/batch/scan", response_model=LocalFolderScanResponse)
async def scan_local_folder(payload: LocalFolderScanRequest) -> LocalFolderScanResponse:
    target = _resolve_user_path(payload.path)
    if not target.exists():
        raise HTTPException(status_code=400, detail=f"路径不存在：{target}")

    found: list[Path] = []
    if target.is_file():
        if target.suffix.lower() not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的文件格式：{target.suffix or '未知'}",
            )
        found = [target]
    elif target.is_dir():
        max_scan = 500
        truncated = False
        try:
            iterator = target.rglob("*") if payload.recursive else target.iterdir()
            for entry in iterator:
                try:
                    if entry.is_file() and entry.suffix.lower() in ALLOWED_EXTENSIONS:
                        found.append(entry)
                except OSError:
                    continue
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=f"无权限访问目录：{target}") from exc

        found.sort(key=lambda p: _natural_sort_key(str(p.relative_to(target))))
        if len(found) > max_scan:
            found = found[:max_scan]
            truncated = True
        return LocalFolderScanResponse(
            root_path=str(target),
            files=[
                ScannedMediaFile(
                    path=str(p),
                    name=str(p.relative_to(target)),
                    size_bytes=p.stat().st_size,
                )
                for p in found
            ],
            truncated=truncated,
        )
    else:
        raise HTTPException(status_code=400, detail=f"无效路径类型：{target}")

    return LocalFolderScanResponse(
        root_path=str(target.parent),
        files=[
            ScannedMediaFile(
                path=str(p),
                name=p.name,
                size_bytes=p.stat().st_size,
            )
            for p in found
        ],
        truncated=False,
    )


@router.post("/batch/import-local", response_model=list[TaskState])
async def import_local_batch(
    request: Request,
    payload: LocalBatchImportRequest,
) -> list[TaskState]:
    settings = _get_settings(request)
    manager = _get_manager(request)

    if not payload.file_paths:
        raise HTTPException(status_code=400, detail="请至少选择一个音视频文件")

    options = _build_options_from_overrides(
        settings=settings,
        asr_engine=payload.asr_engine,
        whisper_model=payload.whisper_model,
        whisper_language=payload.whisper_language,
        whisper_device=payload.whisper_device,
        gpu_load_mode=payload.gpu_load_mode,
        translation_provider=payload.translation_provider,
        translation_base_url=payload.translation_base_url,
        model=payload.model,
        target_language=payload.target_language,
        translation_style=payload.translation_style,
        glossary_notes=payload.glossary_notes,
        concurrency=payload.concurrency,
        smart_silence_trim=payload.smart_silence_trim,
        auto_cleanup_cache=payload.auto_cleanup_cache,
    )
    _require_ready_for_processing(settings, options)

    validated_paths: list[Path] = []
    for raw_path in payload.file_paths:
        resolved = _resolve_user_path(raw_path)
        if not resolved.is_file():
            raise HTTPException(status_code=400, detail=f"文件不存在：{resolved}")
        if resolved.suffix.lower() not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的文件格式 ({resolved.suffix or '未知'})：{resolved.name}",
            )
        validated_paths.append(resolved)

    created: list[TaskState] = []
    for path in validated_paths:
        state = manager.create_local_task(
            source_file=path,
            options=options.model_copy(),
            auto_export_sidecar=payload.auto_export_sidecar,
            sidecar_format=payload.sidecar_format,
            sidecar_mode=payload.sidecar_mode,
        )
        manager.enqueue_task(state.task_id, retry_only=False)
        created.append(state)

    return created


def _sanitize_filename_stem(name: str, fallback: str) -> str:
    stem = Path(name).stem.strip()
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", stem).strip(" .")
    return cleaned or fallback


def _select_exportable_tasks(
    manager: TaskManager,
    task_ids_list: Optional[list[str]],
) -> list[TaskState]:
    selected: list[TaskState] = []
    if task_ids_list:
        seen: set[str] = set()
        for tid in task_ids_list:
            clean_tid = tid.strip()
            if not clean_tid or clean_tid in seen:
                continue
            seen.add(clean_tid)
            try:
                st = manager.get_task(clean_tid)
                if st.subtitles:
                    selected.append(st)
            except TaskNotFoundError:
                continue
    else:
        for summary in manager.list_tasks():
            st = manager.get_task(summary.task_id)
            if st.subtitles:
                selected.append(st)

    if not selected:
        raise HTTPException(status_code=400, detail="所选任务中没有可导出的字幕内容")
    return selected


def _dedup_filename(stem: str, fmt: str, used_names: dict[str, int]) -> str:
    candidate = f"{stem}.{fmt}"
    if candidate in used_names:
        used_names[candidate] += 1
        return f"{stem} ({used_names[candidate]}).{fmt}"
    used_names[candidate] = 1
    return candidate


@router.get("/batch/export-zip")
async def export_batch_zip(
    request: Request,
    format: ExportFormat = Query(default="srt"),
    formats: Optional[str] = Query(default=None, description="Comma-separated formats: srt,vtt,txt"),
    mode: ExportMode = Query(default="bilingual_trans_first"),
    task_ids: Optional[str] = Query(default=None),
) -> Response:
    manager = _get_manager(request)

    eff_formats: list[ExportFormat] = []
    if formats is not None and formats.strip():
        allowed_fmts = {"srt", "vtt", "txt"}
        for raw_f in formats.split(","):
            fmt = raw_f.strip().lower()
            if not fmt:
                continue
            if fmt not in allowed_fmts:
                raise HTTPException(status_code=400, detail=f"不支持的字幕格式：{fmt}")
            if fmt not in eff_formats:
                eff_formats.append(fmt)  # type: ignore[arg-type]
    if not eff_formats:
        eff_formats = [format]

    requested_ids = (
        [x.strip() for x in task_ids.split(",") if x.strip()]
        if task_ids
        else None
    )
    selected_tasks = _select_exportable_tasks(manager, requested_ids)

    buf = io.BytesIO()
    used_names: dict[str, int] = {}
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for st in selected_tasks:
            stem = _sanitize_filename_stem(st.original_filename, st.task_id)
            for fmt in eff_formats:
                arc_name = _dedup_filename(stem, fmt, used_names)
                content = export_subtitles(st.subtitles, fmt=fmt, mode=mode)
                zf.writestr(arc_name, content.encode("utf-8"))

    zip_bytes = buf.getvalue()
    zip_filename = (
        f"subtitles_batch_{eff_formats[0]}.zip"
        if len(eff_formats) == 1
        else "subtitles_batch.zip"
    )
    quoted_zip = quote(zip_filename)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{zip_filename}"; '
                f"filename*=UTF-8''{quoted_zip}"
            )
        },
    )


@router.get("/batch/default-export-dir")
async def get_default_export_dir(request: Request) -> dict[str, str]:
    saved_dir = _get_settings(request).get_last_export_dir()
    return {"default_output_dir": saved_dir or str(BASE_DIR / "exports")}


@router.post("/batch/export-folder", response_model=BatchFolderExportResponse)
async def export_batch_folder(
    request: Request,
    payload: BatchFolderExportRequest,
) -> BatchFolderExportResponse:
    manager = _get_manager(request)

    eff_formats: list[ExportFormat] = []
    for fmt in payload.formats:
        if fmt not in eff_formats:
            eff_formats.append(fmt)
    if not eff_formats:
        raise HTTPException(status_code=400, detail="请至少选择一种导出格式")

    selected_tasks = _select_exportable_tasks(
        manager,
        payload.task_ids if payload.task_ids else None,
    )

    raw_dir = (payload.output_dir or "").strip()
    target_dir = _resolve_user_path(raw_dir) if raw_dir else (BASE_DIR / "exports").resolve()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法创建导出目录：{exc}") from exc

    used_names: dict[str, int] = {}
    exported_files: list[str] = []
    for st in selected_tasks:
        stem = _sanitize_filename_stem(st.original_filename, st.task_id)
        for fmt in eff_formats:
            filename = _dedup_filename(stem, fmt, used_names)
            out_path = target_dir / filename
            content = export_subtitles(st.subtitles, fmt=fmt, mode=payload.mode)
            try:
                out_path.write_text(content, encoding="utf-8")
            except OSError as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"写入字幕文件失败 ({out_path.name})：{exc}",
                ) from exc
            exported_files.append(str(out_path))

    _get_settings(request).set_last_export_dir(str(target_dir))
    return BatchFolderExportResponse(
        output_dir=str(target_dir),
        exported_files=exported_files,
        file_count=len(exported_files),
    )


@router.post("/batch/open-folder")
async def open_local_folder(payload: OpenFolderRequest) -> dict:
    target = _resolve_user_path(payload.path)
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"文件夹不存在：{target}")
    if os.name == "nt":
        try:
            os.startfile(str(target))
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"打开文件夹失败：{exc}") from exc
    return {"opened": True, "path": str(target)}
