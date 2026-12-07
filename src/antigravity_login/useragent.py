"""Shared Antigravity client identity used on every outbound request.

Google can fingerprint non-Antigravity clients (User-Agent strings, missing
client metadata). To stay indistinguishable from the real Antigravity IDE/CLI
and avoid ToS enforcement, every request this package makes carries the same
``antigravity/<version> <os>/<arch>`` identity the official client sends.
"""

from __future__ import annotations

import os
import platform

DEFAULT_IDE_VERSION = "1.23.2"

_VERSION_ENV_VARS = ("ANTIGRAVITY_IDE_VERSION", "GOOGLE_ANTIGRAVITY_IDE_VERSION")


def get_ide_version() -> str:
    """Return the Antigravity IDE version to impersonate (env override or default)."""
    for name in _VERSION_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return DEFAULT_IDE_VERSION


def antigravity_user_agent(version: str | None = None) -> str:
    """Build the official Antigravity client User-Agent for this platform."""
    resolved = version or get_ide_version()
    sys_name = platform.system().lower() or "linux"
    if sys_name == "darwin":
        os_label = "darwin"
    elif sys_name == "windows":
        os_label = "windows"
    else:
        os_label = "linux"
    machine = platform.machine().lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "amd64"
    return f"antigravity/{resolved} {os_label}/{arch}"