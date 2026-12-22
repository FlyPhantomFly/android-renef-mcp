"""Path/env configuration for renef-mcp.

Environment variables:
    RENEF_SERIAL adb serial of the device to use (falls back to ANDROID_SERIAL)
    RENEF_HOME   Renef repo root, for local builds (default: ~/github/renef)
    RENEF_HOST   renef_server host (default: 127.0.0.1, via adb forward)
    RENEF_PORT   renef_server TCP port (default: 1907)
    RENEF_ADB    adb binary path (default: "adb")
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 1907
# Abstract UDS socket the on-device server listens on (see renef Makefile install target)
FORWARD_REMOTE = "localabstract:com.android.internal.os.RuntimeInit"


def renef_home() -> Path:
    """Renef repo root; device binaries are built into its build/android directory."""
    env = os.environ.get("RENEF_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "github" / "renef").resolve()


def adb_binary() -> str:
    return os.environ.get("RENEF_ADB", "adb").strip() or "adb"


def serial() -> str:
    """Configured adb serial, or "" when none was chosen."""
    return (os.environ.get("RENEF_SERIAL", "").strip()
            or os.environ.get("ANDROID_SERIAL", "").strip())


def host() -> str:
    return os.environ.get("RENEF_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST


def port() -> int:
    raw = os.environ.get("RENEF_PORT", "").strip()
    try:
        return int(raw) if raw else DEFAULT_PORT
    except ValueError:
        return DEFAULT_PORT


def uses_local_forward() -> bool:
    """True when the server is reached through a local adb port forward."""
    h = host()
    return h in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
