"""Locate the ``vibe-acp`` console script on any OS, without pinning a Vibe version.

Vibe ships ``vibe-acp`` as a console script of the ``mistral-vibe`` package. Where that
script lands depends on the installer and the platform:

  uv tool, POSIX        ~/.local/share/uv/tools/mistral-vibe/bin/vibe-acp
  uv tool, Windows      %APPDATA%/uv/tools/mistral-vibe/Scripts/vibe-acp.exe
  uv via scoop          <persist>/uv/tools/shims/vibe-acp(.exe)
  pipx / pip --user     ~/.local/bin/vibe-acp(.exe)
  official installer    reported on PATH

So discovery is: explicit override, then PATH, then those layouts. No version is
required or rejected — the caller only needs *a* ``vibe-acp`` that speaks ACP.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

BIN_NAME = "vibe-acp"
ENV_OVERRIDE = "VIBE_ACP_BIN"
INSTALL_HINT = (
    "Install Vibe (uv tool install mistral-vibe, or the official installer) and make sure "
    f"'{BIN_NAME}' is on PATH, or set {ENV_OVERRIDE} to its full path."
)


def _exe_names() -> tuple[str, ...]:
    """``vibe-acp`` plus the ``.exe`` spelling on Windows."""
    return (BIN_NAME, f"{BIN_NAME}.exe") if os.name == "nt" else (BIN_NAME,)


def _home() -> Path | None:
    """``Path.home()`` raises when HOME/USERPROFILE is absent (Windows services, containers)."""
    try:
        return Path.home()
    except (RuntimeError, KeyError):
        return None


def _dedupe(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = str(path).lower() if os.name == "nt" else str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def tool_roots() -> list[Path]:
    """Directories uv keeps tool installs under, in the order worth probing."""
    roots: list[Path] = []
    if override := os.getenv("UV_TOOL_DIR", "").strip():
        roots.append(Path(override))
    if uv := shutil.which("uv"):
        try:
            done = subprocess.run(
                [uv, "tool", "dir"], capture_output=True, text=True, timeout=10, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            done = None
        if done is not None and done.returncode == 0 and done.stdout.strip():
            roots.append(Path(done.stdout.strip()))
    home = _home()
    data_home = os.getenv("XDG_DATA_HOME", "").strip()
    if data_home:
        roots.append(Path(data_home) / "uv" / "tools")
    if home is not None:
        roots.append(home / ".local" / "share" / "uv" / "tools")
    for var in ("APPDATA", "LOCALAPPDATA"):
        if base := os.getenv(var, "").strip():
            roots.append(Path(base) / "uv" / "tools")
    return _dedupe(roots)


def candidates() -> list[Path]:
    """Every plausible absolute location of the console script."""
    found: list[Path] = []
    for root in tool_roots():
        for name in _exe_names():
            found += [
                root / "mistral-vibe" / "Scripts" / name,
                root / "mistral-vibe" / "bin" / name,
                root / "mistral-vibe" / name,
                root / "shims" / name,
            ]
    if (home := _home()) is not None:
        for name in _exe_names():
            found.append(home / ".local" / "bin" / name)
    return _dedupe(found)


def find_vibe_acp() -> str:
    """Full path to ``vibe-acp``, or "" when nothing was found.

    An explicit ``VIBE_ACP_BIN`` wins even if it does not exist yet: the operator asked
    for that path, and the spawn error should name it rather than a guess.
    """
    if override := os.getenv(ENV_OVERRIDE, "").strip():
        return override
    if on_path := shutil.which(BIN_NAME):
        return on_path
    for candidate in candidates():
        if candidate.is_file():
            return str(candidate)
    return ""


def vibe_acp_version(executable: str, *, timeout: float = 10.0) -> str:
    """Whatever the binary reports for ``--version``, for error text only. Never gates."""
    if not executable:
        return ""
    try:
        done = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    text = (done.stdout or done.stderr or "").strip().splitlines()
    return text[0].strip() if text else ""
