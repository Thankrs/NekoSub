"""Pydantic v2 data models for subtitle extraction, translation, and API payloads."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

ChunkStatus = Literal["pending", "processing", "completed", "failed"]

AsrEngine = Literal["local_whisper", "gemini_audio"]

WhisperDevice = Literal["gpu", "cpu"]

GpuLoadMode = Literal["performance", "balanced", "quiet"]

TranslationProvider = Literal[
    "gemini",
    "deepseek",
    "siliconflow",
    "dashscope",
    "openai",
    "groq",
    "ollama",
    "openai_compatible",
]

TaskStage = Literal[
    "queued",
    "extracting_audio",
    "detecting_silence",
    "downloading_model",
    "transcribing",
    "translating",
    "retranslating",
    "merging",
    "completed",
    "partial_failed",
    "failed",
]

ExportFormat = Literal["srt", "vtt", "txt"]

ExportMode = Literal[
    "bilingual_trans_first",
    "bilingual_orig_first",
    "translation_only",
    "original_only",
]


class RawSubtitleItem(BaseModel):
    """Structured output schema enforced on Gemini multimodal chunk transcription."""

    start_ms: int = Field(
        description=(
            "Start timestamp in integer milliseconds relative to the start of THIS audio chunk "
            "(0 <= start_ms < end_ms <= chunk_duration_ms)."
        )
    )
    end_ms: int = Field(
        description=(
            "End timestamp in integer milliseconds relative to the start of THIS audio chunk "
            "(0 <= start_ms < end_ms <= chunk_duration_ms)."
        )
    )
    original: str = Field(
        description="Accurate verbatim transcription of the spoken dialogue in its original language."
    )
    translation: str = Field(
        description="Natural, accurate translation of the spoken dialogue into the requested target language."
    )


class RetranslatedItem(BaseModel):
    """Structured output schema for text-only batch re-translation."""

    index: int = Field(description="1-based subtitle index matching the input item.")
    translation: str = Field(description="Updated translation in the requested target language and style.")


class SubtitleSegment(BaseModel):
    """Global merged and editable subtitle cue."""

    index: int = Field(ge=1)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    original: str = ""
    translation: str = ""


class ChunkTimeSegment(BaseModel):
    """Piecewise mapping from compacted chunk milliseconds to original media milliseconds."""

    compact_start_ms: int = Field(ge=0)
    compact_end_ms: int = Field(ge=0)
    orig_start_ms: int = Field(ge=0)
    orig_end_ms: int = Field(ge=0)


class ChunkMeta(BaseModel):
    """Metadata and status for a single audio chunk."""

    index: int = Field(ge=0)
    offset_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    filename: str
    status: ChunkStatus = "pending"
    error: Optional[str] = None
    retries: int = 0
    segments: list[ChunkTimeSegment] = Field(default_factory=list)


class TokenUsageStats(BaseModel):
    """Token consumption and silence-trimming savings tracked per task."""

    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    api_requests: int = 0
    saved_audio_ms: int = 0


class TranslationOptions(BaseModel):
    """ASR engine, translation provider, and model settings attached to a task."""

    asr_engine: AsrEngine = "gemini_audio"
    whisper_model: str = "large-v3-q5_0"
    whisper_language: str = "auto"
    whisper_device: WhisperDevice = "gpu"
    gpu_load_mode: GpuLoadMode = "performance"
    translation_provider: TranslationProvider = "gemini"
    translation_base_url: str = ""
    model: str = "gemini-3.5-flash"
    target_language: str = "简体中文"
    translation_style: str = "口语自然"
    glossary_notes: str = ""
    concurrency: int = Field(default=1, ge=1, le=3)
    smart_silence_trim: bool = True
    auto_cleanup_cache: bool = False


class TaskState(BaseModel):
    """Full persisted state of an extraction/translation task."""

    task_id: str
    original_filename: str
    created_at: str
    updated_at: str
    stage: TaskStage = "queued"
    progress_pct: float = 0.0
    status_message: str = "等待处理"
    duration_ms: int = 0
    options: TranslationOptions = Field(default_factory=TranslationOptions)
    chunks: list[ChunkMeta] = Field(default_factory=list)
    subtitles: list[SubtitleSegment] = Field(default_factory=list)
    error: Optional[str] = None
    external_source_path: Optional[str] = None
    auto_export_sidecar: bool = False
    sidecar_format: ExportFormat = "srt"
    sidecar_mode: ExportMode = "bilingual_trans_first"
    sidecar_exported_path: Optional[str] = None
    token_usage: TokenUsageStats = Field(default_factory=TokenUsageStats)


class TaskSummary(BaseModel):
    """Compact summary for task history listing."""

    task_id: str
    original_filename: str
    created_at: str
    updated_at: str
    stage: TaskStage
    progress_pct: float
    status_message: str
    duration_ms: int
    subtitle_count: int
    chunk_count: int
    model: str
    asr_engine: AsrEngine = "gemini_audio"
    whisper_model: str = "large-v3-q5_0"
    translation_provider: TranslationProvider = "gemini"
    target_language: str
    error: Optional[str] = None
    sidecar_exported_path: Optional[str] = None
    token_usage: TokenUsageStats = Field(default_factory=TokenUsageStats)


class ProviderPublicInfo(BaseModel):
    """Public masked status for each translation API provider."""

    id: str
    label: str
    has_api_key: bool = False
    masked_api_key: str = ""
    needs_api_key: bool = True
    base_url: str = ""
    default_base_url: str = ""
    model: str = ""
    preset_models: list[str] = Field(default_factory=list)


class ConfigPayload(BaseModel):
    """Incoming payload for updating local configuration."""

    api_key: Optional[str] = None
    clear_api_key: bool = False
    asr_engine: Optional[AsrEngine] = None
    whisper_model: str = "large-v3-q5_0"
    whisper_language: str = "auto"
    whisper_device: WhisperDevice = "gpu"
    gpu_load_mode: GpuLoadMode = "performance"
    translation_provider: TranslationProvider = "gemini"
    translation_base_url: str = ""
    default_model: str = "gemini-3.5-flash"
    target_language: str = "简体中文"
    translation_style: str = "口语自然"
    glossary_notes: str = ""
    concurrency: int = Field(default=1, ge=1, le=3)
    smart_silence_trim: bool = True
    auto_cleanup_cache: bool = False


class ConfigResponse(BaseModel):
    """Public configuration response with masked API keys and provider map."""

    has_api_key: bool
    masked_api_key: str
    asr_engine: AsrEngine = "gemini_audio"
    whisper_model: str = "large-v3-q5_0"
    whisper_language: str = "auto"
    whisper_device: WhisperDevice = "gpu"
    gpu_load_mode: GpuLoadMode = "performance"
    translation_provider: TranslationProvider = "gemini"
    translation_base_url: str = ""
    default_model: str
    target_language: str
    translation_style: str
    glossary_notes: str
    concurrency: int
    smart_silence_trim: bool = True
    auto_cleanup_cache: bool = False
    providers_status: dict[str, ProviderPublicInfo] = Field(default_factory=dict)


class WhisperModelInfo(BaseModel):
    """Metadata and local installation state of a GGML Whisper model."""

    id: str
    label: str
    filename: str
    size_mb: int
    installed: bool
    downloading: bool = False
    download_pct: float = 0.0
    downloaded_mb: float = 0.0
    speed_mb_s: float = 0.0


class WhisperStatusResponse(BaseModel):
    """Local Vulkan Whisper engine and model readiness status."""

    engine_installed: bool
    vulkan_enabled: bool
    gpu_name: Optional[str] = None
    binary_path: Optional[str] = None
    models_dir: str
    models: list[WhisperModelInfo] = Field(default_factory=list)
    download_error: Optional[str] = None


class SystemStatusResponse(BaseModel):
    """Local environment readiness check response."""

    ffmpeg_installed: bool
    ffmpeg_path: Optional[str] = None
    ffprobe_path: Optional[str] = None
    ffmpeg_version: Optional[str] = None
    install_guide: dict


class SubtitleUpdateRequest(BaseModel):
    """Bulk update request for subtitle list."""

    subtitles: list[SubtitleSegment]


class SingleSubtitlePatch(BaseModel):
    """Partial patch for a single subtitle segment."""

    start_ms: Optional[int] = Field(default=None, ge=0)
    end_ms: Optional[int] = Field(default=None, ge=0)
    original: Optional[str] = None
    translation: Optional[str] = None


class RetryTaskRequest(BaseModel):
    """Optional overrides when retrying failed chunks."""

    asr_engine: Optional[AsrEngine] = None
    whisper_model: Optional[str] = None
    whisper_language: Optional[str] = None
    whisper_device: Optional[WhisperDevice] = None
    gpu_load_mode: Optional[GpuLoadMode] = None
    translation_provider: Optional[TranslationProvider] = None
    translation_base_url: Optional[str] = None
    model: Optional[str] = None
    concurrency: Optional[int] = Field(default=None, ge=1, le=3)


class RetranslateRequest(BaseModel):
    """Request to re-translate existing original subtitles without re-uploading audio."""

    translation_provider: Optional[TranslationProvider] = None
    translation_base_url: Optional[str] = None
    model: Optional[str] = None
    target_language: str = "简体中文"
    translation_style: str = "口语自然"
    glossary_notes: str = ""
    concurrency: int = Field(default=1, ge=1, le=3)


class BatchQueueStatus(BaseModel):
    """Snapshot of the sequential batch processing queue."""

    running_task_id: Optional[str] = None
    queued_task_ids: list[str] = Field(default_factory=list)
    paused: bool = False
    running_count: int = 0
    queued_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    total_count: int = 0


class LocalFolderScanRequest(BaseModel):
    """Request to scan a local Windows folder or media file."""

    path: str
    recursive: bool = False


class ScannedMediaFile(BaseModel):
    """Discovered media file returned by folder scan."""

    path: str
    name: str
    size_bytes: int


class LocalFolderScanResponse(BaseModel):
    """Result of scanning a local folder or file."""

    root_path: str
    files: list[ScannedMediaFile] = Field(default_factory=list)
    truncated: bool = False


class LocalBatchImportRequest(BaseModel):
    """Import multiple local media files into the sequential queue without copying."""

    file_paths: list[str]
    auto_export_sidecar: bool = True
    sidecar_format: ExportFormat = "srt"
    sidecar_mode: ExportMode = "bilingual_trans_first"
    asr_engine: Optional[AsrEngine] = None
    whisper_model: Optional[str] = None
    whisper_language: Optional[str] = None
    whisper_device: Optional[WhisperDevice] = None
    gpu_load_mode: Optional[GpuLoadMode] = None
    translation_provider: Optional[TranslationProvider] = None
    translation_base_url: Optional[str] = None
    model: Optional[str] = None
    target_language: Optional[str] = None
    translation_style: Optional[str] = None
    glossary_notes: Optional[str] = None
    concurrency: Optional[int] = Field(default=None, ge=1, le=3)
    smart_silence_trim: Optional[bool] = None
    auto_cleanup_cache: Optional[bool] = None


class BatchFolderExportRequest(BaseModel):
    """Export selected or all completed subtitle tasks directly to a local folder."""

    task_ids: list[str] = Field(default_factory=list)
    formats: list[ExportFormat] = Field(default_factory=lambda: ["srt"])
    mode: ExportMode = "bilingual_trans_first"
    output_dir: str = ""


class BatchFolderExportResponse(BaseModel):
    """Result summary of batch local folder export."""

    output_dir: str
    exported_files: list[str] = Field(default_factory=list)
    file_count: int


class OpenFolderRequest(BaseModel):
    """Request to open a local folder in Windows Explorer."""

    path: str


class FindReplaceRequest(BaseModel):
    """Bulk find-and-replace across a task's subtitle lines."""

    find: str
    replace: str = ""
    field: Literal["translation", "original", "both"] = "translation"
    case_sensitive: bool = False


class FindReplaceResponse(BaseModel):
    """Result of bulk find-and-replace."""

    replaced_count: int
    task: TaskState


class VideoExportRequest(BaseModel):
    """Request to mux soft subtitles or burn hard subtitles into a video file."""

    burn_mode: Literal["soft", "hard"] = "soft"
    container: Literal["mkv", "mp4"] = "mkv"
    mode: ExportMode = "bilingual_trans_first"
    output_dir: str = ""


class VideoExportResponse(BaseModel):
    """Result of exporting a subtitled video file."""

    output_path: str
    output_dir: str
    filename: str
    size_bytes: int
    burn_mode: str


class CacheStatsResponse(BaseModel):
    """Disk space usage of cleanable temporary media files in completed tasks."""

    cleanable_bytes: int
    cleanable_task_count: int
    total_tasks_bytes: int


class CacheCleanupResponse(BaseModel):
    """Result of cleaning temporary media files while preserving subtitle records."""

    freed_bytes: int
    cleaned_files: int
    cleaned_tasks: int


class PickFolderRequest(BaseModel):
    """Request to open a native Windows folder selection dialog."""

    title: str = "选择文件夹"
    initial_dir: str = ""


class PickFolderResponse(BaseModel):
    """Result of the native Windows folder picker."""

    path: Optional[str] = None
    cancelled: bool = False


class PickFilesResponse(BaseModel):
    """Result of the native Windows multi-file picker."""

    files: list[ScannedMediaFile] = Field(default_factory=list)
    cancelled: bool = False


class GlossaryPreset(BaseModel):
    """Reusable glossary/context preset for different video genres."""

    id: str
    name: str
    content: str
    builtin: bool = False


class GlossaryPresetSaveRequest(BaseModel):
    """Create or update a custom glossary preset."""

    id: Optional[str] = None
    name: str
    content: str
