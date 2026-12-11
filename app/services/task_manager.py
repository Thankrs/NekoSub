"""Async task lifecycle, local per-chunk caching, retry-failed-only, and SSE pub/sub."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncGenerator, Optional

from pydantic import TypeAdapter

from app.config import TRANSLATION_PROVIDER_SPECS, SettingsManager
from app.models import (
    BatchQueueStatus,
    CacheCleanupResponse,
    CacheStatsResponse,
    ChunkMeta,
    ExportFormat,
    ExportMode,
    RawSubtitleItem,
    RetranslateRequest,
    RetryTaskRequest,
    SubtitleSegment,
    TaskState,
    TaskSummary,
    TranslationOptions,
)
from app.services import ffmpeg_service, gemini_service, translation_service, whisper_service
from app.services.error_translator import format_duration_cn, humanize_error_text
from app.services.exporter import export_subtitles
from app.services.gemini_service import GeminiServiceError
from app.services.timeline_service import merge_mapped_chunks

_RAW_ITEM_LIST_ADAPTER = TypeAdapter(list[RawSubtitleItem])


def _supports_kwarg(fn: object, name: str) -> bool:
    try:
        sig = inspect.signature(fn)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskNotFoundError(KeyError):
    """Raised when a requested task_id does not exist."""


class TaskConflictError(RuntimeError):
    """Raised when an operation conflicts with the task's current state."""


class TaskManager:
    """Coordinates FFmpeg preprocessing, Gemini chunk inference, caching, and SSE updates."""

    STALL_TIMEOUT_SECONDS: float = 420.0  # 7 minutes without any progress -> auto-shelve & advance queue
    STALL_CHECK_INTERVAL_SECONDS: float = 15.0

    def __init__(self, settings_manager: SettingsManager) -> None:
        self.settings = settings_manager
        self.tasks_dir = settings_manager.tasks_dir
        self._tasks: dict[str, TaskState] = {}
        self._subscribers: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]]] = {}
        self._active_jobs: dict[str, asyncio.Task[None]] = {}
        self._pending_queue: list[tuple[str, bool]] = []
        self._queue_paused: bool = False
        self._queue_worker_task: Optional[asyncio.Task[None]] = None
        self._cancelled_jobs: set[str] = set()
        self._stalled_jobs: set[str] = set()
        self._task_last_activity: dict[str, float] = {}
        self._load_existing_tasks()

    def _task_dir(self, task_id: str) -> Path:
        return self.tasks_dir / task_id

    def _state_path(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "state.json"

    def _audio_path(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "audio.mp3"

    def _chunks_dir(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "chunks"

    def _cache_dir(self, task_id: str) -> Path:
        return self._task_dir(task_id) / "cache"

    def _chunk_cache_path(self, task_id: str, chunk_index: int) -> Path:
        return self._cache_dir(task_id) / f"chunk_{chunk_index:03d}.json"

    def _load_existing_tasks(self) -> None:
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        for state_file in self.tasks_dir.glob("*/state.json"):
            try:
                raw = state_file.read_text(encoding="utf-8")
                state = TaskState.model_validate_json(raw)
                dirty = False
                # Mark interrupted in-flight tasks cleanly on server restart
                if state.stage in (
                    "queued",
                    "extracting_audio",
                    "detecting_silence",
                    "downloading_model",
                    "transcribing",
                    "translating",
                    "retranslating",
                    "merging",
                ):
                    for chunk in state.chunks:
                        if chunk.status == "processing":
                            chunk.status = "pending"
                    if state.chunks:
                        state.stage = "partial_failed"
                        state.status_message = "服务重启中断，可点击“仅重试失败切片”继续"
                    else:
                        state.stage = "failed"
                        state.status_message = "服务重启中断"
                    dirty = True

                # Retroactively translate any raw technical errors stored in older task states
                cleaned_err = humanize_error_text(state.error)
                if cleaned_err != state.error:
                    state.error = cleaned_err
                    dirty = True
                for chunk in state.chunks:
                    c_err = humanize_error_text(chunk.error)
                    if c_err != chunk.error:
                        chunk.error = c_err
                        dirty = True
                if state.status_message and (
                    "RESOURCE_EXHAUSTED" in state.status_message
                    or "{'error'" in state.status_message
                    or "Traceback" in state.status_message
                ):
                    state.status_message = (
                        humanize_error_text(state.status_message) or "处理未能完成，请查看下方提示"
                    )
                    dirty = True

                if dirty:
                    try:
                        state_file.write_text(
                            state.model_dump_json(indent=2),
                            encoding="utf-8",
                        )
                    except OSError:
                        pass

                self._tasks[state.task_id] = state
            except Exception:
                continue

    def _save_state(self, state: TaskState) -> None:
        state.updated_at = _now_iso()
        self._task_last_activity[state.task_id] = time.monotonic()
        task_dir = self._task_dir(state.task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        payload = state.model_dump_json()
        self._state_path(state.task_id).write_text(
            payload,
            encoding="utf-8",
        )
        self._broadcast(state, payload=payload)

    def _broadcast(self, state: TaskState, payload: Optional[str] = None) -> None:
        self._task_last_activity[state.task_id] = time.monotonic()
        subs = self._subscribers.get(state.task_id)
        if not subs:
            return
        data = payload if payload is not None else state.model_dump_json()

        def _push_latest(q: asyncio.Queue[str], item: str) -> None:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        for loop, q in list(subs):
            if loop.is_closed():
                continue
            if current_loop is loop:
                _push_latest(q, data)
            else:
                try:
                    loop.call_soon_threadsafe(_push_latest, q, data)
                except RuntimeError:
                    pass

    def list_tasks(self) -> list[TaskSummary]:
        items = sorted(
            self._tasks.values(),
            key=lambda s: s.created_at,
            reverse=True,
        )
        return [
            TaskSummary(
                task_id=t.task_id,
                original_filename=t.original_filename,
                created_at=t.created_at,
                updated_at=t.updated_at,
                stage=t.stage,
                progress_pct=t.progress_pct,
                status_message=t.status_message,
                duration_ms=t.duration_ms,
                subtitle_count=len(t.subtitles),
                chunk_count=len(t.chunks),
                model=t.options.model,
                asr_engine=t.options.asr_engine,
                whisper_model=t.options.whisper_model,
                translation_provider=t.options.translation_provider,
                target_language=t.options.target_language,
                error=t.error,
                sidecar_exported_path=t.sidecar_exported_path,
                token_usage=t.token_usage,
            )
            for t in items
        ]

    def get_task(self, task_id: str) -> TaskState:
        state = self._tasks.get(task_id)
        if not state:
            raise TaskNotFoundError(task_id)
        return state

    def get_audio_file(self, task_id: str) -> Path:
        self.get_task(task_id)
        audio_path = self._audio_path(task_id)
        if not audio_path.exists():
            raise FileNotFoundError("音频文件尚未生成")
        return audio_path

    def is_running(self, task_id: str) -> bool:
        job = self._active_jobs.get(task_id)
        return job is not None and not job.done()

    def create_task(
        self,
        original_filename: str,
        source_ext: str,
        options: TranslationOptions,
        auto_export_sidecar: bool = False,
        sidecar_format: ExportFormat = "srt",
        sidecar_mode: ExportMode = "bilingual_trans_first",
    ) -> tuple[TaskState, Path]:
        task_id = uuid.uuid4().hex[:12]
        task_dir = self._task_dir(task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        self._chunks_dir(task_id).mkdir(parents=True, exist_ok=True)
        self._cache_dir(task_id).mkdir(parents=True, exist_ok=True)

        safe_ext = source_ext if source_ext.startswith(".") else f".{source_ext}"
        source_path = task_dir / f"source{safe_ext.lower()}"

        now = _now_iso()
        state = TaskState(
            task_id=task_id,
            original_filename=original_filename,
            created_at=now,
            updated_at=now,
            stage="queued",
            progress_pct=0.0,
            status_message="任务已创建，准备开始处理",
            options=options,
            auto_export_sidecar=auto_export_sidecar,
            sidecar_format=sidecar_format,
            sidecar_mode=sidecar_mode,
        )
        self._tasks[task_id] = state
        self._save_state(state)
        return state, source_path

    def create_local_task(
        self,
        source_file: Path,
        options: TranslationOptions,
        auto_export_sidecar: bool = True,
        sidecar_format: ExportFormat = "srt",
        sidecar_mode: ExportMode = "bilingual_trans_first",
    ) -> TaskState:
        """Create a task referencing an existing local media file without copying it."""
        task_id = uuid.uuid4().hex[:12]
        task_dir = self._task_dir(task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        self._chunks_dir(task_id).mkdir(parents=True, exist_ok=True)
        self._cache_dir(task_id).mkdir(parents=True, exist_ok=True)

        now = _now_iso()
        state = TaskState(
            task_id=task_id,
            original_filename=source_file.name,
            created_at=now,
            updated_at=now,
            stage="queued",
            progress_pct=0.0,
            status_message="任务已加入批量队列",
            options=options,
            external_source_path=str(source_file.resolve()),
            auto_export_sidecar=auto_export_sidecar,
            sidecar_format=sidecar_format,
            sidecar_mode=sidecar_mode,
        )
        self._tasks[task_id] = state
        self._save_state(state)
        return state

    def delete_task(self, task_id: str) -> None:
        self.get_task(task_id)
        self._pending_queue = [(tid, ro) for tid, ro in self._pending_queue if tid != task_id]
        job = self._active_jobs.pop(task_id, None)
        if job and not job.done():
            self._cancelled_jobs.add(task_id)
            job.cancel()
        self._tasks.pop(task_id, None)
        self._subscribers.pop(task_id, None)
        task_dir = self._task_dir(task_id)
        if task_dir.exists():
            shutil.rmtree(task_dir, ignore_errors=True)
        self._refresh_queue_messages()

    def _refresh_queue_messages(self) -> None:
        for pos, (tid, _ro) in enumerate(self._pending_queue, start=1):
            st = self._tasks.get(tid)
            if st and st.stage == "queued":
                st.status_message = (
                    f"队列已暂停（排第 {pos} 位）"
                    if self._queue_paused
                    else f"批量队列排队中（排第 {pos} 位）"
                )
                self._save_state(st)

    def _ensure_queue_worker(self) -> None:
        if self._queue_paused or not self._pending_queue:
            return
        if self._queue_worker_task is None or self._queue_worker_task.done():
            self._queue_worker_task = asyncio.create_task(self._run_queue_loop())

    async def _run_queue_loop(self) -> None:
        try:
            while not self._queue_paused and self._pending_queue:
                task_id, retry_only = self._pending_queue.pop(0)
                if task_id not in self._tasks:
                    continue
                self._refresh_queue_messages()
                self._stalled_jobs.discard(task_id)
                self._task_last_activity[task_id] = time.monotonic()
                job = asyncio.create_task(self.run_task(task_id, retry_only=retry_only))
                self._active_jobs[task_id] = job

                async def _stall_watchdog(tid: str = task_id, target_job: asyncio.Task[None] = job) -> None:
                    while not target_job.done():
                        await asyncio.sleep(self.STALL_CHECK_INTERVAL_SECONDS)
                        if target_job.done():
                            return
                        last_ts = self._task_last_activity.get(tid, time.monotonic())
                        if (time.monotonic() - last_ts) >= self.STALL_TIMEOUT_SECONDS:
                            self._stalled_jobs.add(tid)
                            target_job.cancel()
                            return

                watchdog = asyncio.create_task(_stall_watchdog())
                try:
                    await job
                except asyncio.CancelledError:
                    if task_id in self._stalled_jobs:
                        self._stalled_jobs.discard(task_id)
                    elif task_id in self._cancelled_jobs:
                        self._cancelled_jobs.discard(task_id)
                    else:
                        raise
                finally:
                    watchdog.cancel()
                    try:
                        await watchdog
                    except asyncio.CancelledError:
                        pass
                    self._task_last_activity.pop(task_id, None)
        finally:
            self._queue_worker_task = None
            if not self._queue_paused and self._pending_queue:
                self._ensure_queue_worker()

    def enqueue_task(self, task_id: str, retry_only: bool = False) -> TaskState:
        state = self.get_task(task_id)
        if self.is_running(task_id):
            raise TaskConflictError("当前任务正在运行中，请稍候")

        if any(tid == task_id for tid, _ in self._pending_queue):
            return state

        state.stage = "queued"
        state.error = None
        self._pending_queue.append((task_id, retry_only))
        self._refresh_queue_messages()
        self._ensure_queue_worker()
        return state

    def start_processing(self, task_id: str, retry_only: bool = False) -> TaskState:
        return self.enqueue_task(task_id, retry_only=retry_only)

    def pause_queue(self) -> BatchQueueStatus:
        self._queue_paused = True
        self._refresh_queue_messages()
        return self.get_queue_status()

    def resume_queue(self) -> BatchQueueStatus:
        self._queue_paused = False
        self._refresh_queue_messages()
        self._ensure_queue_worker()
        return self.get_queue_status()

    def cancel_task(self, task_id: str) -> TaskState:
        state = self.get_task(task_id)
        before_len = len(self._pending_queue)
        self._pending_queue = [(tid, ro) for tid, ro in self._pending_queue if tid != task_id]
        if len(self._pending_queue) != before_len:
            state.stage = "partial_failed" if any(c.status == "completed" for c in state.chunks) else "failed"
            state.error = "任务已手动取消"
            state.status_message = "已从批量队列取消"
            self._save_state(state)
            self._refresh_queue_messages()
            return state

        job = self._active_jobs.get(task_id)
        if job and not job.done():
            self._cancelled_jobs.add(task_id)
            job.cancel()
            state.error = "任务已手动取消"
            state.status_message = "正在取消任务..."
            self._save_state(state)
            return state

        raise TaskConflictError("当前任务未在运行或排队中")

    def retry_all_failed(self) -> int:
        retried = 0
        ordered = sorted(self._tasks.values(), key=lambda t: t.created_at)
        for t in ordered:
            if t.stage in ("failed", "partial_failed") and not self.is_running(t.task_id):
                if any(tid == t.task_id for tid, _ in self._pending_queue):
                    continue
                self.enqueue_task(t.task_id, retry_only=bool(t.chunks))
                retried += 1
        return retried

    def get_queue_status(self) -> BatchQueueStatus:
        running_ids = [tid for tid, job in self._active_jobs.items() if not job.done()]
        queued_ids = [tid for tid, _ in self._pending_queue if tid in self._tasks]
        completed_count = sum(1 for t in self._tasks.values() if t.stage == "completed")
        failed_count = sum(
            1 for t in self._tasks.values() if t.stage in ("failed", "partial_failed")
        )
        return BatchQueueStatus(
            running_task_id=running_ids[0] if running_ids else None,
            queued_task_ids=queued_ids,
            paused=self._queue_paused,
            running_count=len(running_ids),
            queued_count=len(queued_ids),
            completed_count=completed_count,
            failed_count=failed_count,
            total_count=len(self._tasks),
        )

    def retry_task(self, task_id: str, req: Optional[RetryTaskRequest] = None) -> TaskState:
        state = self.get_task(task_id)
        if self.is_running(task_id):
            raise TaskConflictError("当前任务正在运行中，请稍候")
        if req:
            if req.asr_engine in ("local_whisper", "gemini_audio"):
                state.options.asr_engine = req.asr_engine
            if req.whisper_model and req.whisper_model.strip():
                state.options.whisper_model = req.whisper_model.strip()
            if req.whisper_language and req.whisper_language.strip():
                state.options.whisper_language = req.whisper_language.strip()
            if req.whisper_device in ("gpu", "cpu"):
                state.options.whisper_device = req.whisper_device
            if req.gpu_load_mode in ("performance", "balanced", "quiet"):
                state.options.gpu_load_mode = req.gpu_load_mode
            if req.translation_provider and req.translation_provider in TRANSLATION_PROVIDER_SPECS:
                state.options.translation_provider = req.translation_provider
            if req.translation_base_url is not None:
                state.options.translation_base_url = req.translation_base_url.strip()
            if req.model and req.model.strip():
                state.options.model = req.model.strip()
            if req.concurrency is not None:
                state.options.concurrency = max(1, min(3, req.concurrency))
        state.error = None
        state.status_message = "准备继续处理未完成部分..."
        self._save_state(state)
        return self.enqueue_task(task_id, retry_only=True)

    def start_retranslate(self, task_id: str, req: RetranslateRequest) -> TaskState:
        state = self.get_task(task_id)
        if self.is_running(task_id):
            raise TaskConflictError("当前任务正在运行中，请稍候")
        if not state.subtitles:
            raise TaskConflictError("尚无已提取的字幕原文，无法执行纯文本重译")

        if req.translation_provider and req.translation_provider in TRANSLATION_PROVIDER_SPECS:
            state.options.translation_provider = req.translation_provider
        if req.translation_base_url is not None:
            state.options.translation_base_url = req.translation_base_url.strip()
        if req.model and req.model.strip():
            state.options.model = req.model.strip()
        state.options.target_language = req.target_language.strip() or state.options.target_language
        state.options.translation_style = req.translation_style.strip() or state.options.translation_style
        state.options.glossary_notes = req.glossary_notes
        state.options.concurrency = max(1, min(3, req.concurrency))
        state.error = None
        self._save_state(state)

        job = asyncio.create_task(self.run_retranslate(task_id))
        self._active_jobs[task_id] = job
        return state

    def update_subtitles(self, task_id: str, subtitles: list[SubtitleSegment]) -> TaskState:
        state = self.get_task(task_id)
        normalized: list[SubtitleSegment] = []
        for idx, seg in enumerate(subtitles, start=1):
            start_ms = max(0, seg.start_ms)
            end_ms = max(start_ms, seg.end_ms)
            normalized.append(
                SubtitleSegment(
                    index=idx,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    original=seg.original.strip(),
                    translation=seg.translation.strip(),
                )
            )
        state.subtitles = normalized
        self._maybe_write_sidecar(state)
        self._save_state(state)
        return state

    def patch_single_subtitle(
        self,
        task_id: str,
        index: int,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        original: Optional[str] = None,
        translation: Optional[str] = None,
    ) -> SubtitleSegment:
        state = self.get_task(task_id)
        for seg in state.subtitles:
            if seg.index == index:
                if start_ms is not None:
                    seg.start_ms = max(0, start_ms)
                if end_ms is not None:
                    seg.end_ms = max(seg.start_ms, end_ms)
                if original is not None:
                    seg.original = original.strip()
                if translation is not None:
                    seg.translation = translation.strip()
                self._maybe_write_sidecar(state)
                self._save_state(state)
                return seg
        raise TaskNotFoundError(f"字幕序号 {index} 不存在")

    def find_and_replace_subtitles(
        self,
        task_id: str,
        find: str,
        replace: str = "",
        field: str = "translation",
        case_sensitive: bool = False,
    ) -> tuple[TaskState, int]:
        state = self.get_task(task_id)
        if not find:
            return state, 0
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = re.compile(re.escape(find), flags)
        total_replaced = 0

        for seg in state.subtitles:
            if field in ("translation", "both") and seg.translation:
                new_t, cnt = pattern.subn(lambda _m: replace, seg.translation)
                if cnt:
                    seg.translation = new_t
                    total_replaced += cnt
            if field in ("original", "both") and seg.original:
                new_o, cnt = pattern.subn(lambda _m: replace, seg.original)
                if cnt:
                    seg.original = new_o
                    total_replaced += cnt

        if total_replaced > 0:
            self._maybe_write_sidecar(state)
            self._save_state(state)
        return state, total_replaced

    def retranscribe_task(self, task_id: str, req: Optional[RetryTaskRequest] = None) -> TaskState:
        state = self.get_task(task_id)
        if self.is_running(task_id):
            raise TaskConflictError("当前任务正在运行中，请稍候")

        # Ensure either audio.mp3 or source file still exists before wiping cache
        has_audio = self._audio_path(task_id).is_file()
        has_source = False
        try:
            self._find_source_file(task_id)
            has_source = True
        except FileNotFoundError:
            has_source = False
        if not has_audio and not has_source:
            raise TaskConflictError("该任务的本地音视频缓存已被清理，无法重新听写，请重新拖入原文件。")

        if req:
            if req.asr_engine in ("local_whisper", "gemini_audio"):
                state.options.asr_engine = req.asr_engine
            if req.whisper_model and req.whisper_model.strip():
                state.options.whisper_model = req.whisper_model.strip()
            if req.whisper_language and req.whisper_language.strip():
                state.options.whisper_language = req.whisper_language.strip()
            if req.whisper_device in ("gpu", "cpu"):
                state.options.whisper_device = req.whisper_device
            if req.gpu_load_mode in ("performance", "balanced", "quiet"):
                state.options.gpu_load_mode = req.gpu_load_mode
            if req.translation_provider and req.translation_provider in TRANSLATION_PROVIDER_SPECS:
                state.options.translation_provider = req.translation_provider
            if req.translation_base_url is not None:
                state.options.translation_base_url = req.translation_base_url.strip()
            if req.model and req.model.strip():
                state.options.model = req.model.strip()
            if req.concurrency is not None:
                state.options.concurrency = max(1, min(3, req.concurrency))

        cache_dir = self._cache_dir(task_id)
        if cache_dir.is_dir():
            for f in cache_dir.glob("chunk_*.json"):
                try:
                    f.unlink()
                except OSError:
                    pass
        for chunk in state.chunks:
            chunk.status = "pending"
            chunk.error = None
            chunk.retries = 0
        state.subtitles = []
        state.error = None
        state.progress_pct = 0.0
        state.status_message = "已清空旧听写缓存，准备重新听写..."
        self._save_state(state)
        return self.enqueue_task(task_id, retry_only=False)

    def get_video_file(self, task_id: str) -> Optional[Path]:
        self.get_task(task_id)
        video_exts = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
        try:
            src = self._find_source_file(task_id)
        except FileNotFoundError:
            return None
        return src if src.suffix.lower() in video_exts else None

    def get_cache_stats(self) -> CacheStatsResponse:
        total_bytes = 0
        cleanable_bytes = 0
        cleanable_tasks = 0
        queued_ids = {tid for tid, _ in self._pending_queue}

        for tid, st in self._tasks.items():
            t_dir = self._task_dir(tid)
            if not t_dir.is_dir():
                continue
            for p in t_dir.rglob("*"):
                if p.is_file():
                    try:
                        total_bytes += p.stat().st_size
                    except OSError:
                        pass

            if st.stage == "completed" and not self.is_running(tid) and tid not in queued_ids:
                task_cleanable = 0
                for cand in [self._audio_path(tid), *t_dir.glob("source.*"), *self._chunks_dir(tid).glob("*.mp3")]:
                    if cand.is_file():
                        try:
                            task_cleanable += cand.stat().st_size
                        except OSError:
                            pass
                if task_cleanable > 0:
                    cleanable_bytes += task_cleanable
                    cleanable_tasks += 1

        return CacheStatsResponse(
            cleanable_bytes=cleanable_bytes,
            cleanable_task_count=cleanable_tasks,
            total_tasks_bytes=total_bytes,
        )

    def cleanup_task_media_cache(self, task_id: str) -> int:
        """Delete temporary media files inside a single task directory while preserving state.json."""
        t_dir = self._task_dir(task_id)
        if not t_dir.is_dir():
            return 0
        freed = 0
        for cand in [self._audio_path(task_id), *t_dir.glob("source.*"), *self._chunks_dir(task_id).glob("*.mp3")]:
            if cand.is_file():
                try:
                    sz = cand.stat().st_size
                    cand.unlink()
                    freed += sz
                except OSError:
                    pass
        return freed

    def cleanup_completed_media_cache(self) -> CacheCleanupResponse:
        freed_bytes = 0
        cleaned_files = 0
        cleaned_tasks = 0
        queued_ids = {tid for tid, _ in self._pending_queue}

        for tid, st in list(self._tasks.items()):
            if st.stage != "completed" or self.is_running(tid) or tid in queued_ids:
                continue
            t_dir = self._task_dir(tid)
            if not t_dir.is_dir():
                continue
            task_freed = 0
            for cand in [self._audio_path(tid), *t_dir.glob("source.*"), *self._chunks_dir(tid).glob("*.mp3")]:
                if cand.is_file():
                    try:
                        sz = cand.stat().st_size
                        cand.unlink()
                        task_freed += sz
                        cleaned_files += 1
                    except OSError:
                        pass
            if task_freed > 0:
                freed_bytes += task_freed
                cleaned_tasks += 1

        return CacheCleanupResponse(
            freed_bytes=freed_bytes,
            cleaned_files=cleaned_files,
            cleaned_tasks=cleaned_tasks,
        )

    def _read_chunk_cache(self, task_id: str, chunk_index: int) -> Optional[list[RawSubtitleItem]]:
        cache_path = self._chunk_cache_path(task_id, chunk_index)
        if not cache_path.exists():
            return None
        try:
            return _RAW_ITEM_LIST_ADAPTER.validate_json(cache_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _write_chunk_cache(
        self,
        task_id: str,
        chunk_index: int,
        items: list[RawSubtitleItem],
    ) -> None:
        cache_path = self._chunk_cache_path(task_id, chunk_index)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [item.model_dump() for item in items]
        cache_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _find_source_file(self, task_id: str) -> Path:
        state = self._tasks.get(task_id)
        if state and state.external_source_path:
            ext_path = Path(state.external_source_path)
            if ext_path.is_file():
                return ext_path
            raise FileNotFoundError(f"本地源媒体文件不存在或已移动：{ext_path}")

        task_dir = self._task_dir(task_id)
        for p in task_dir.glob("source.*"):
            if p.is_file():
                return p
        raise FileNotFoundError("未找到原始媒体文件")

    def _maybe_write_sidecar(self, state: TaskState) -> None:
        if not state.auto_export_sidecar or not state.subtitles:
            return
        try:
            if state.external_source_path:
                src = Path(state.external_source_path)
                out_path = src.with_suffix(f".{state.sidecar_format}")
            else:
                # Fallback for uploaded files without external path: write to configured export dir
                out_dir_str = self.settings.get_last_export_dir()
                out_dir = Path(out_dir_str) if out_dir_str else (self.settings.data_dir.parent / "exports")
                out_dir.mkdir(parents=True, exist_ok=True)
                stem = Path(state.original_filename).stem or state.task_id
                out_path = out_dir / f"{stem}.{state.sidecar_format}"
            content = export_subtitles(
                state.subtitles,
                fmt=state.sidecar_format,
                mode=state.sidecar_mode,
            )
            out_path.write_text(content, encoding="utf-8")
            state.sidecar_exported_path = str(out_path)
        except OSError:
            pass

    def _merge_available_chunks(self, state: TaskState) -> list[SubtitleSegment]:
        chunks_with_meta: list[tuple[ChunkMeta, list[RawSubtitleItem]]] = []
        for chunk in state.chunks:
            cached = self._read_chunk_cache(state.task_id, chunk.index)
            if cached is not None:
                chunks_with_meta.append((chunk, cached))
        return merge_mapped_chunks(chunks_with_meta, total_duration_ms=state.duration_ms)

    async def _translate_segments_multi_api(
        self,
        state: TaskState,
        segments_to_translate: list[SubtitleSegment],
        progress_start: float,
        progress_span: float,
        stage_name: str,
    ) -> Optional[str]:
        """Translate subtitle segments in batches via the task's selected translation API provider.

        Mutates `state.subtitles` in-place as batches complete. Returns error message if any batch fails.
        """
        if not segments_to_translate:
            return None

        prov = (state.options.translation_provider or "gemini").strip().lower()
        spec = TRANSLATION_PROVIDER_SPECS.get(prov, {})
        prov_short = str(spec.get("label") or prov).split("(")[0].strip()
        api_key = self.settings.get_api_key(prov)
        base_url = (state.options.translation_base_url or "").strip() or self.settings.get_provider_base_url(prov)

        if spec.get("needs_api_key", True) and not api_key:
            return f"请先在左侧配置区填写并保存「{prov_short}」的 API Key，再点击重试或重新翻译。"

        state.stage = stage_name  # type: ignore[assignment]
        state.progress_pct = round(progress_start, 1)
        state.status_message = f"正在调用 {prov_short} ({state.options.model}) 分批翻译字幕..."
        self._save_state(state)

        batch_size = 80
        cooldown_s = 0.0
        if prov == "ollama":
            # Local Ollama defaults to 4096 ctx; 20~30 lines/batch avoids context truncation & ReadTimeout
            if state.options.gpu_load_mode == "balanced":
                batch_size = 25
                cooldown_s = 4.0
            elif state.options.gpu_load_mode == "quiet":
                batch_size = 18
                cooldown_s = 10.0
            else:
                batch_size = 30
        batches = [
            segments_to_translate[i : i + batch_size]
            for i in range(0, len(segments_to_translate), batch_size)
        ]
        total_batches = max(1, len(batches))
        sem = asyncio.Semaphore(max(1, min(3, state.options.concurrency)))
        completed_batches = 0
        abort_error: Optional[str] = None
        first_batch_error: Optional[str] = None
        by_index: dict[int, SubtitleSegment] = {s.index: s for s in state.subtitles}

        # Backward-compat with tests that monkeypatch gemini_service.retranslate_subtitles_batch
        retrans_fn = gemini_service.retranslate_subtitles_batch
        gemini_accepts_usage = _supports_kwarg(retrans_fn, "on_usage")
        gemini_accepts_ctx = _supports_kwarg(retrans_fn, "context_pairs")
        trans_fn = translation_service.translate_subtitles_batch
        trans_accepts_ctx = _supports_kwarg(trans_fn, "context_pairs")

        def _record_usage(usage: dict[str, int]) -> None:
            state.token_usage.input_tokens += int(usage.get("input", 0))
            state.token_usage.output_tokens += int(usage.get("output", 0))
            state.token_usage.thinking_tokens += int(usage.get("thinking", 0))
            state.token_usage.api_requests += 1

        async def _run_batch(
            b_idx: int,
            batch: list[SubtitleSegment],
            ctx_pairs: Optional[list[tuple[str, str]]] = None,
        ) -> None:
            nonlocal completed_batches, abort_error, first_batch_error
            if abort_error:
                return
            async with sem:
                if abort_error:
                    return

                async def _on_retry(attempt: int, delay: float, reason: str) -> None:
                    clean_reason = humanize_error_text(reason) or reason
                    state.status_message = (
                        f"文本翻译第 {b_idx + 1}/{total_batches} 批等待 {delay:.0f} 秒后重试：{clean_reason}"
                    )
                    self._save_state(state)

                try:
                    if prov == "gemini":
                        call_kwargs: dict[str, object] = {
                            "api_key": api_key,
                            "segments": batch,
                            "options": state.options,
                            "on_retry": _on_retry,
                        }
                        if gemini_accepts_usage:
                            call_kwargs["on_usage"] = _record_usage
                        if gemini_accepts_ctx and ctx_pairs:
                            call_kwargs["context_pairs"] = ctx_pairs
                        partial = await retrans_fn(**call_kwargs)  # type: ignore[arg-type]
                    else:
                        t_kwargs: dict[str, object] = {
                            "provider": prov,
                            "api_key": api_key,
                            "base_url": base_url,
                            "segments": batch,
                            "options": state.options,
                            "on_retry": _on_retry,
                            "on_usage": _record_usage,
                        }
                        if trans_accepts_ctx and ctx_pairs:
                            t_kwargs["context_pairs"] = ctx_pairs
                        partial = await trans_fn(**t_kwargs)  # type: ignore[arg-type]

                    for idx_key, trans_val in partial.items():
                        if idx_key in by_index and trans_val:
                            by_index[idx_key].translation = trans_val

                    completed_batches += 1
                    state.progress_pct = round(
                        progress_start + (completed_batches / total_batches) * progress_span,
                        1,
                    )
                    state.status_message = (
                        f"正在使用 {prov_short} 翻译第 {completed_batches}/{total_batches} 批字幕..."
                    )
                    self._save_state(state)
                except Exception as exc:
                    friendly = humanize_error_text(str(exc)) or "翻译请求未成功，请检查 API 配置后重试。"
                    if isinstance(exc, GeminiServiceError) and exc.abort_task and not abort_error:
                        abort_error = friendly
                    if not first_batch_error:
                        first_batch_error = abort_error or friendly

        try:
            # Sequential with rolling 3-line context when concurrency==1 or local Ollama GPU
            if state.options.concurrency <= 1 or prov == "ollama":
                prev_context: list[tuple[str, str]] = []
                for i, b in enumerate(batches):
                    if abort_error:
                        break
                    await _run_batch(i, b, prev_context or None)
                    prev_context = [
                        (s.original, by_index[s.index].translation)
                        for s in b[-3:]
                        if s.index in by_index and by_index[s.index].translation.strip()
                    ]
                    if cooldown_s > 0 and i < len(batches) - 1 and not abort_error:
                        mode_label = "🌿 均衡护卡" if state.options.gpu_load_mode == "balanced" else "🧊 静音低温"
                        state.status_message = f"{mode_label}：显卡降温休息 {int(cooldown_s)} 秒..."
                        self._save_state(state)
                        await asyncio.sleep(cooldown_s)
            else:
                await asyncio.gather(*[_run_batch(i, b) for i, b in enumerate(batches)])
        finally:
            if prov == "ollama":
                await translation_service.unload_ollama_model(base_url, state.options.model)

        return abort_error or first_batch_error

    async def run_task(self, task_id: str, retry_only: bool = False) -> None:
        state = self.get_task(task_id)
        try:
            use_local_whisper = state.options.asr_engine == "local_whisper"
            need_translation = not gemini_service.is_transcribe_only(state.options.target_language)

            if not use_local_whisper:
                api_key = self.settings.get_api_key("gemini")
                if not api_key:
                    raise RuntimeError("当前为 Gemini 云端音频听写模式，请先在左侧配置并保存 Gemini API Key（或切换为本地显卡 Whisper Large-v3 听写）。")
            else:
                api_key = ""
                if need_translation:
                    prov = (state.options.translation_provider or "gemini").strip().lower()
                    spec = TRANSLATION_PROVIDER_SPECS.get(prov, {})
                    prov_key = self.settings.get_api_key(prov)
                    if spec.get("needs_api_key", True) and not prov_key:
                        prov_short = str(spec.get("label") or prov).split("(")[0].strip()
                        raise RuntimeError(
                            f"请先在左侧填写并保存「{prov_short}」的翻译 API Key（若只需原文字幕，可将目标语言选为“不翻译·仅提取原文”）。"
                        )

                # Ensure local Vulkan Whisper engine & Large-v3 model are ready
                await whisper_service.ensure_whisper_engine(self.settings.data_dir)
                if whisper_service.resolve_model_file(state.options.whisper_model, self.settings.data_dir) is None:
                    state.stage = "downloading_model"
                    state.progress_pct = 3.0
                    state.status_message = f"正在自动下载本地模型 {state.options.whisper_model}（支持断点续传）..."
                    self._save_state(state)

                    def _on_dl_prog(got: int, total: int, speed: float) -> None:
                        dl_pct = (got / max(1, total)) * 100.0
                        state.progress_pct = round(3.0 + (dl_pct / 100.0) * 9.0, 1)
                        state.status_message = (
                            f"正在下载本地模型 {state.options.whisper_model}："
                            f"{got / (1024 * 1024):.0f} / {total / (1024 * 1024):.0f} MB "
                            f"({dl_pct:.0f}% · {speed:.1f} MB/s)"
                        )
                        self._save_state(state)

                    await whisper_service.ensure_whisper_model(
                        state.options.whisper_model,
                        data_dir=self.settings.data_dir,
                        on_progress=_on_dl_prog,
                    )

            audio_path = self._audio_path(task_id)
            if not audio_path.exists() or state.duration_ms <= 0:
                state.stage = "extracting_audio"
                state.progress_pct = 12.0 if use_local_whisper else 5.0
                state.status_message = "正在提取并压缩音频为 16kHz 轻量单声道..."
                self._save_state(state)

                source_path = self._find_source_file(task_id)
                duration_ms = await asyncio.to_thread(
                    ffmpeg_service.extract_and_compress_audio,
                    source_path,
                    audio_path,
                )
                state.duration_ms = duration_ms
                state.progress_pct = 16.0
                self._save_state(state)

            chunks_dir = self._chunks_dir(task_id)
            all_chunks_present = bool(state.chunks) and all(
                (chunks_dir / c.filename).exists() for c in state.chunks
            )

            if not all_chunks_present:
                state.stage = "detecting_silence"
                state.progress_pct = 18.0
                if state.options.smart_silence_trim:
                    state.status_message = "正在智能检测并裁剪长静音段..."
                else:
                    state.status_message = "正在分析静音停顿并执行防漂移切片..."
                self._save_state(state)

                if state.options.smart_silence_trim:
                    silences = await asyncio.to_thread(
                        ffmpeg_service.detect_silences,
                        audio_path,
                        state.duration_ms,
                    )
                    spans = ffmpeg_service.compute_active_speech_spans(
                        state.duration_ms,
                        silences,
                    )
                    packed = ffmpeg_service.pack_speech_spans_into_chunks(spans, silences)
                    active_ms = sum(
                        s.orig_end_ms - s.orig_start_ms
                        for grp in packed
                        for s in grp
                    )
                    state.token_usage.saved_audio_ms = max(0, state.duration_ms - active_ms)

                    if not packed:
                        state.chunks = []
                        state.subtitles = []
                        state.stage = "completed"
                        state.progress_pct = 100.0
                        state.error = None
                        state.status_message = "音频中未检测到人声对白，已自动跳过识别与翻译（0 Token 消耗）"
                        self._save_state(state)
                        return

                    state.chunks = await asyncio.to_thread(
                        ffmpeg_service.slice_compacted_audio_chunks,
                        audio_path,
                        chunks_dir,
                        packed,
                        state.duration_ms,
                    )
                else:
                    silences = []
                    if state.duration_ms > ffmpeg_service.CHUNK_THRESHOLD_MS:
                        silences = await asyncio.to_thread(
                            ffmpeg_service.detect_silences,
                            audio_path,
                            state.duration_ms,
                        )
                    boundaries = ffmpeg_service.compute_chunk_boundaries(
                        state.duration_ms,
                        silences,
                    )
                    state.token_usage.saved_audio_ms = 0
                    state.chunks = await asyncio.to_thread(
                        ffmpeg_service.slice_audio_chunks,
                        audio_path,
                        chunks_dir,
                        boundaries,
                        state.duration_ms,
                    )

                state.progress_pct = 24.0
                engine_hint = "本地显卡 Whisper Large-v3" if use_local_whisper else "Gemini 云端模型"
                if state.token_usage.saved_audio_ms >= 1000:
                    saved_txt = format_duration_cn(state.token_usage.saved_audio_ms / 1000.0)
                    state.status_message = (
                        f"已裁剪 {saved_txt} 无声片段（共 {len(state.chunks)} 段），准备启动{engine_hint}..."
                    )
                else:
                    state.status_message = f"已完成智能切片（共 {len(state.chunks)} 段），准备启动{engine_hint}..."
                self._save_state(state)

            # Remember any already-translated lines when retrying after a partial translation interruption
            prev_translations: dict[tuple[int, str], str] = {
                (seg.start_ms, seg.original): seg.translation
                for seg in state.subtitles
                if seg.translation.strip()
            }

            # Transcribing chunks
            state.stage = "transcribing"
            total_chunks = max(1, len(state.chunks))
            pending_indices: list[int] = []

            for chunk in state.chunks:
                cached = self._read_chunk_cache(task_id, chunk.index)
                if retry_only and cached is not None:
                    chunk.status = "completed"
                    chunk.error = None
                elif cached is not None and chunk.status == "completed":
                    chunk.error = None
                else:
                    chunk.status = "pending"
                    chunk.error = None
                    pending_indices.append(chunk.index)

            transcribe_span = 46.0 if (use_local_whisper and need_translation) else 66.0
            completed_count = sum(1 for c in state.chunks if c.status == "completed")
            state.progress_pct = round(24.0 + (completed_count / total_chunks) * transcribe_span, 1)
            state.status_message = (
                f"第 {min(completed_count + 1, total_chunks)}/{total_chunks} 段听写处理中..."
                if pending_indices
                else "所有音频切片已命中本地听写缓存..."
            )
            self._save_state(state)

            if pending_indices:
                if use_local_whisper:
                    dev_tag = "显卡 Vulkan" if state.options.whisper_device == "gpu" else "CPU"
                    whisper_cooldown_s = 0.0
                    if state.options.whisper_device == "gpu":
                        if state.options.gpu_load_mode == "balanced":
                            whisper_cooldown_s = 4.0
                        elif state.options.gpu_load_mode == "quiet":
                            whisper_cooldown_s = 10.0
                    for pos_i, chunk_idx in enumerate(pending_indices):
                        chunk = state.chunks[chunk_idx]
                        chunk_file = chunks_dir / chunk.filename
                        chunk.status = "processing"
                        chunk.error = None
                        done_before = sum(1 for c in state.chunks if c.status == "completed")
                        state.status_message = (
                            f"[{dev_tag}] Whisper Large-v3 正在听写第 {chunk_idx + 1}/{total_chunks} 段..."
                        )
                        self._save_state(state)

                        running_loop = asyncio.get_running_loop()
                        last_emit_ts = [0.0]

                        def _apply_whisper_pct(pct_val: int, idx_now: int = chunk_idx, base_done: int = done_before) -> None:
                            frac = (base_done + pct_val / 100.0) / total_chunks
                            state.progress_pct = round(24.0 + frac * transcribe_span, 1)
                            state.status_message = (
                                f"[{dev_tag}] Whisper Large-v3 正在听写第 {idx_now + 1}/{total_chunks} 段 ({pct_val}%)..."
                            )
                            state.updated_at = _now_iso()
                            self._broadcast(state)

                        def _on_whisper_pct(pct_val: int) -> None:
                            now_ts = time.monotonic()
                            if pct_val < 100 and (now_ts - last_emit_ts[0]) < 0.45:
                                return
                            last_emit_ts[0] = now_ts
                            try:
                                running_loop.call_soon_threadsafe(_apply_whisper_pct, pct_val)
                            except RuntimeError:
                                pass

                        try:
                            items = await whisper_service.transcribe_chunk_with_whisper(
                                chunk_path=chunk_file,
                                options=state.options,
                                data_dir=self.settings.data_dir,
                                on_chunk_progress=_on_whisper_pct,
                            )
                            self._write_chunk_cache(task_id, chunk_idx, items)
                            chunk.status = "completed"
                            chunk.error = None
                        except Exception as exc:
                            chunk.status = "failed"
                            chunk.error = humanize_error_text(str(exc)) or "本地 Whisper 听写该片段失败，请重试。"
                            self._save_state(state)
                            break

                        done_after = sum(1 for c in state.chunks if c.status == "completed")
                        state.progress_pct = round(24.0 + (done_after / total_chunks) * transcribe_span, 1)
                        state.status_message = (
                            f"[{dev_tag}] 第 {chunk_idx + 1}/{total_chunks} 段听写完成（{done_after}/{total_chunks}）"
                        )
                        self._save_state(state)
                        if whisper_cooldown_s > 0 and pos_i < len(pending_indices) - 1:
                            mode_label = "🌿 均衡护卡" if state.options.gpu_load_mode == "balanced" else "🧊 静音低温"
                            state.status_message = f"{mode_label}：显卡降温休息 {int(whisper_cooldown_s)} 秒..."
                            self._save_state(state)
                            await asyncio.sleep(whisper_cooldown_s)
                else:
                    sem = asyncio.Semaphore(max(1, min(3, state.options.concurrency)))
                    abort_error: Optional[str] = None
                    transcribe_fn = gemini_service.transcribe_and_translate_chunk
                    accepts_usage = _supports_kwarg(transcribe_fn, "on_usage")

                    def _record_usage(usage: dict[str, int]) -> None:
                        state.token_usage.input_tokens += int(usage.get("input", 0))
                        state.token_usage.output_tokens += int(usage.get("output", 0))
                        state.token_usage.thinking_tokens += int(usage.get("thinking", 0))
                        state.token_usage.api_requests += 1

                    async def _process_one(chunk_idx: int) -> None:
                        nonlocal abort_error
                        chunk = state.chunks[chunk_idx]
                        chunk_file = chunks_dir / chunk.filename
                        if abort_error:
                            chunk.status = "failed"
                            chunk.error = abort_error
                            return

                        async with sem:
                            if abort_error:
                                chunk.status = "failed"
                                chunk.error = abort_error
                                return

                            chunk.status = "processing"
                            chunk.error = None
                            done_now = sum(1 for c in state.chunks if c.status == "completed")
                            state.status_message = (
                                f"第 {chunk_idx + 1}/{total_chunks} 段听写处理中（已完成 {done_now}/{total_chunks}）"
                            )
                            self._save_state(state)

                            async def _on_retry(attempt: int, delay: float, reason: str) -> None:
                                chunk.retries = attempt
                                clean_reason = humanize_error_text(reason) or reason
                                state.status_message = (
                                    f"第 {chunk_idx + 1}/{total_chunks} 段排队等待 {delay:.0f} 秒后自动重试（第 {attempt} 次）：{clean_reason}"
                                )
                                self._save_state(state)

                            try:
                                call_kwargs: dict[str, object] = {
                                    "api_key": api_key,
                                    "chunk_path": chunk_file,
                                    "chunk_duration_ms": chunk.duration_ms,
                                    "options": state.options,
                                    "on_retry": _on_retry,
                                }
                                if accepts_usage:
                                    call_kwargs["on_usage"] = _record_usage
                                items = await transcribe_fn(**call_kwargs)  # type: ignore[arg-type]
                                self._write_chunk_cache(task_id, chunk_idx, items)
                                chunk.status = "completed"
                                chunk.error = None
                            except Exception as exc:
                                friendly = humanize_error_text(str(exc)) or "该片段处理未成功，请点击重试。"
                                if isinstance(exc, GeminiServiceError) and exc.abort_task and not abort_error:
                                    abort_error = friendly
                                chunk.status = "failed"
                                chunk.error = abort_error or friendly

                            done_after = sum(1 for c in state.chunks if c.status == "completed")
                            state.progress_pct = round(24.0 + (done_after / total_chunks) * transcribe_span, 1)
                            if chunk.status == "completed":
                                state.status_message = f"第 {chunk_idx + 1}/{total_chunks} 段处理完成（总进度 {done_after}/{total_chunks}）"
                            else:
                                state.status_message = f"第 {chunk_idx + 1}/{total_chunks} 段已暂停，请查看下方提示"
                            self._save_state(state)

                    await asyncio.gather(*[_process_one(idx) for idx in pending_indices])

            failed_chunks = [c for c in state.chunks if c.status != "completed"]
            if failed_chunks:
                state.subtitles = self._merge_available_chunks(state)
                completed_ok = sum(1 for c in state.chunks if c.status == "completed")
                state.stage = "partial_failed" if completed_ok > 0 else "failed"
                first_err = (
                    humanize_error_text(failed_chunks[0].error)
                    or "部分音频片段未能完成识别，请稍后点击重试。"
                )
                if completed_ok > 0:
                    state.error = (
                        f"已完成 {completed_ok}/{total_chunks} 段（进度已缓存，不会重复耗时），剩余片段暂停：{first_err}"
                    )
                    state.status_message = (
                        f"已完成 {completed_ok}/{total_chunks} 段，解决问题后点“仅重试失败切片”即可继续"
                    )
                else:
                    state.error = first_err
                    state.status_message = "任务未能完成，请查看下方原因与建议"
                self._save_state(state)
                return

            state.stage = "merging"
            state.progress_pct = 72.0 if (use_local_whisper and need_translation) else 95.0
            state.status_message = "正在还原全局时间轴并整理原文字幕..."
            self._save_state(state)

            merged_subtitles = self._merge_available_chunks(state)
            if retry_only and prev_translations:
                for seg in merged_subtitles:
                    prev_t = prev_translations.get((seg.start_ms, seg.original))
                    if prev_t and not seg.translation.strip():
                        seg.translation = prev_t
            state.subtitles = merged_subtitles
            self._save_state(state)

            # Step 4 for Local Whisper: Batch Text Translation via chosen Translation API Provider
            if use_local_whisper and need_translation and state.subtitles:
                untranslated = [s for s in state.subtitles if not s.translation.strip()]
                target_batch = untranslated if (retry_only and untranslated) else state.subtitles
                trans_err = await self._translate_segments_multi_api(
                    state=state,
                    segments_to_translate=target_batch,
                    progress_start=73.0,
                    progress_span=24.0,
                    stage_name="translating",
                )
                if trans_err:
                    done_lines = sum(1 for s in state.subtitles if s.translation.strip())
                    state.stage = "partial_failed"
                    state.error = (
                        f"本地显卡已提取全部 {len(state.subtitles)} 条原文字幕（已翻译 {done_lines} 条，听写结果已安全保存）；"
                        f"翻译阶段暂停：{trans_err}"
                    )
                    state.status_message = "原文时间轴已全部就绪！切换或修复翻译 API 后点击「仅重新翻译」或「仅重试失败切片」即可秒出译文"
                    self._save_state(state)
                    return

            state.stage = "completed"
            state.progress_pct = 100.0
            state.error = None
            self._maybe_write_sidecar(state)
            cleanup_note = ""
            if state.options.auto_cleanup_cache:
                freed_bytes = self.cleanup_task_media_cache(task_id)
                if freed_bytes > 0:
                    freed_mb = freed_bytes / (1024 * 1024)
                    cleanup_note = f" · 已自动清理缓存 {freed_mb:.1f} MB"
            sidecar_note = f"（已写入 {Path(state.sidecar_exported_path).name}）" if state.sidecar_exported_path else ""
            sub_kind = "原文字幕" if not need_translation else "双语字幕"
            state.status_message = f"全部完成，共生成 {len(state.subtitles)} 条{sub_kind}{sidecar_note}{cleanup_note}"
            self._save_state(state)
        except asyncio.CancelledError:
            if task_id in self._tasks:
                state.stage = "partial_failed" if (any(c.status == "completed" for c in state.chunks) or state.subtitles) else "failed"
                if task_id in self._stalled_jobs:
                    mins = max(1, int(round(self.STALL_TIMEOUT_SECONDS / 60.0)))
                    msg = (
                        f"⏱️ 该任务已连续 {mins} 分钟无进展，已自动搁置并跳过，优先继续处理队列中的下一个任务"
                        "（已完成的听写与译文已安全保留，稍后可点「仅重试失败切片」续跑）。"
                    )
                    state.error = msg
                    state.status_message = msg
                else:
                    state.error = "任务已手动取消"
                    state.status_message = "任务已手动取消"
                self._save_state(state)
            raise
        except Exception as exc:
            clean_err = humanize_error_text(str(exc)) or "处理过程中遇到意外问题，请稍后重试。"
            state.stage = "failed"
            state.error = clean_err
            state.status_message = clean_err
            self._save_state(state)
        finally:
            self._active_jobs.pop(task_id, None)

    async def run_retranslate(self, task_id: str) -> None:
        state = self.get_task(task_id)
        try:
            trans_err = await self._translate_segments_multi_api(
                state=state,
                segments_to_translate=state.subtitles,
                progress_start=5.0,
                progress_span=90.0,
                stage_name="retranslating",
            )
            if trans_err:
                state.stage = "partial_failed" if any(s.translation.strip() for s in state.subtitles) else "failed"
                state.error = trans_err
                state.status_message = "重新翻译未全部完成，请查看下方提示"
                self._save_state(state)
                return

            prov = (state.options.translation_provider or "gemini").strip().lower()
            prov_short = str(TRANSLATION_PROVIDER_SPECS.get(prov, {}).get("label") or prov).split("(")[0].strip()
            state.stage = "completed"
            state.progress_pct = 100.0
            state.error = None
            self._maybe_write_sidecar(state)
            state.status_message = (
                f"已通过 {prov_short} 完成全量纯文本重译（{state.options.target_language} / {state.options.translation_style}）"
            )
            self._save_state(state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            clean_err = humanize_error_text(str(exc)) or "重新翻译时遇到问题，请稍后重试。"
            state.stage = "failed"
            state.error = clean_err
            state.status_message = clean_err
            self._save_state(state)
        finally:
            self._active_jobs.pop(task_id, None)

    async def subscribe(self, task_id: str) -> AsyncGenerator[str, None]:
        state = self.get_task(task_id)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=16)
        entry = (loop, queue)
        subs = self._subscribers.setdefault(task_id, set())
        subs.add(entry)
        try:
            # Emit initial snapshot immediately
            yield f"data: {state.model_dump_json()}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            subs.discard(entry)
            if not subs:
                self._subscribers.pop(task_id, None)
