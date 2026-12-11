"""FastAPI application factory, startup FFmpeg check, and SPA static hosting."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import sys
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as api_router
from app.config import DATA_DIR, ENV_FILE, SettingsManager
from app.services import ffmpeg_service
from app.services.task_manager import TaskManager


def _resolve_static_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        bundled = Path(sys._MEIPASS) / "app" / "static"  # type: ignore[attr-defined]
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent / "static"


STATIC_DIR = _resolve_static_dir()


def _print_startup_banner() -> None:
    if sys.stdout is None:
        return
    status = ffmpeg_service.get_ffmpeg_status()
    try:
        print("=" * 68)
        print("  Gemini 原生音视频字幕提取与 AI 翻译工具")
        if status.ffmpeg_installed:
            print(f"  [OK] FFmpeg 已就绪: {status.ffmpeg_path}")
            if status.ffmpeg_version:
                print(f"       {status.ffmpeg_version}")
        else:
            print("  [WARN] 未检测到 FFmpeg！音视频抽轨与静音切片将无法执行。")
            print("         Windows 推荐安装命令: winget install Gyan.FFmpeg")
            print("         安装完成后请重启终端或点击网页顶部的“重新检测 FFmpeg”。")
        print("=" * 68)
    except (OSError, UnicodeEncodeError):
        pass


def create_app(
    data_dir: Optional[Path] = None,
    env_file: Optional[Path] = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings_manager = SettingsManager(data_dir=data_dir or DATA_DIR, env_file=env_file or ENV_FILE)
    task_manager = TaskManager(settings_manager=settings_manager)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        _print_startup_banner()
        yield

    application = FastAPI(
        title="Gemini 原生音视频字幕提取与翻译工具",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.settings_manager = settings_manager
    application.state.task_manager = task_manager

    application.include_router(api_router)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.middleware("http")
    async def no_cache_ui_assets(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.endswith((".js", ".css", ".html")):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response

    @application.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return application


app = create_app()
