"""Windows-safe hidden subprocess helpers (prevents flashing blank console windows)."""

from __future__ import annotations

import os
import subprocess
from typing import Any

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
_IDLE_PRIORITY = getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x00000040)


def hidden_subprocess_kwargs(priority: str = "normal", include_stdin: bool = True) -> dict[str, Any]:
    """Return kwargs ensuring zero console window flashes on Windows 10/11 (including WinGet shims)."""
    kwargs: dict[str, Any] = {}
    if include_stdin:
        kwargs["stdin"] = subprocess.DEVNULL
    if os.name != "nt":
        return kwargs

    flags = _CREATE_NO_WINDOW
    if priority == "below_normal":
        flags |= _BELOW_NORMAL
    elif priority == "idle":
        flags |= _IDLE_PRIORITY

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE

    kwargs["creationflags"] = flags
    kwargs["startupinfo"] = si
    return kwargs
