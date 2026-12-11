"""Native Windows desktop launcher for NekoSub (FastAPI + PyWebView)."""

from __future__ import annotations

import ctypes
import inspect
import json
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from app.config import DATA_DIR


def _ensure_stdio_for_noconsole() -> None:
    """Redirect None stdout/stderr in --noconsole PyInstaller builds to desktop.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_file = open(DATA_DIR / "desktop.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = log_file
    if sys.stderr is None:
        sys.stderr = log_file


_ensure_stdio_for_noconsole()

import uvicorn  # noqa: E402
from app.main import STATIC_DIR, create_app  # noqa: E402


def _pick_port(preferred: int = 8000) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(base_url: str, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    health_url = f"{base_url}/api/system/status"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _show_message_box(title: str, message: str, flags: int = 0x00000040) -> None:
    if hasattr(ctypes, "windll"):
        ctypes.windll.user32.MessageBoxW(0, message, title, flags)


def _run_smoke_test(base_url: str) -> int:
    try:
        for path in (
            "/",
            "/api/system/status",
            "/api/whisper/status",
            "/api/batch/status",
            "/static/img/mascot.png",
        ):
            with urllib.request.urlopen(f"{base_url}{path}", timeout=5.0) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Unexpected status {resp.status} for {path}")

        import clr  # noqa: F401
        import webview  # noqa: F401

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "smoke_test_result.txt").write_text("SMOKE_TEST_OK\n", encoding="utf-8")
        print("SMOKE_TEST_OK")
        return 0
    except Exception as exc:
        print(f"SMOKE_TEST_FAILED: {exc}", file=sys.stderr)
        return 1


def _run_browser_mode(base_url: str) -> None:
    webbrowser.open(base_url)
    _show_message_box(
        "喵音字幕工坊",
        f"喵音字幕工坊已在默认浏览器中启动：\n{base_url}\n\n"
        "使用完毕后点击【确定】即可关闭本地后台服务。",
    )


def main() -> int:
    port = _pick_port(8000)
    base_url = f"http://127.0.0.1:{port}"

    fastapi_app = create_app()
    config = uvicorn.Config(
        app=fastapi_app,
        host="127.0.0.1",
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # Managed by desktop UI thread

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    try:
        if not _wait_for_server(base_url, timeout_s=20.0):
            _show_message_box(
                "启动失败",
                "本地服务启动超时，请查看 data/desktop.log 获取详细日志。",
                flags=0x00000010,
            )
            return 1

        if "--smoke-test" in sys.argv:
            return _run_smoke_test(base_url)

        if "--browser" in sys.argv:
            _run_browser_mode(base_url)
            return 0

        try:
            import webview

            webview.settings["ALLOW_DOWNLOADS"] = True
            win = webview.create_window(
                "🌸 喵音字幕工坊 - Gemini 音视频字幕提取与 AI 翻译",
                base_url,
                width=1380,
                height=880,
                min_size=(960, 640),
                text_select=True,
            )

            def _bind_native_drop(window) -> None:
                def _on_drop(ev) -> None:
                    files = ((ev or {}).get("dataTransfer") or {}).get("files") or []
                    paths = [
                        str(item.get("pywebviewFullPath"))
                        for item in files
                        if isinstance(item, dict) and item.get("pywebviewFullPath")
                    ]
                    if paths:
                        payload_js = json.dumps(paths, ensure_ascii=False)
                        try:
                            window.evaluate_js(
                                f"window.__onPyWebViewFilesDropped && window.__onPyWebViewFilesDropped({payload_js});"
                            )
                        except Exception:
                            pass

                try:
                    window.dom.document.events.drop += _on_drop
                except Exception:
                    pass

            profile_dir = DATA_DIR / "webview_profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            icon_path = STATIC_DIR / "img" / "mascot.ico"

            start_kwargs: dict[str, object] = {
                "gui": "edgechromium",
                "private_mode": False,
                "storage_path": str(profile_dir),
            }
            if icon_path.is_file() and "icon" in inspect.signature(webview.start).parameters:
                start_kwargs["icon"] = str(icon_path)

            webview.start(_bind_native_drop, win, **start_kwargs)
        except Exception as exc:
            print(f"WebView2 fallback to browser mode: {exc}", file=sys.stderr)
            _run_browser_mode(base_url)

        return 0
    finally:
        server.should_exit = True
        server_thread.join(timeout=3.0)


if __name__ == "__main__":
    raise SystemExit(main())
