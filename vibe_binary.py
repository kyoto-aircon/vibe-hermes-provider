"""Locate the ``vibe-acp`` console script on any OS, without pinning a Vibe version.

Vibe ships ``vibe-acp`` as a console script of the ``mistral-vibe`` package. Where that
script lands depends on the installer, not on this plugin:

  uv tool, POSIX        ~/.local/share/uv/tools/mistral-vibe/bin/vibe-acp
  uv tool, Windows      %APPDATA%/uv/tools/mistral-vibe/Scripts/vibe-acp.exe
  uv via scoop          <persist>/uv/tools/shims/vibe-acp(.exe)
  pipx / pip --user     ~/.local/bin/vibe-acp(.exe)
  official installer    reported on PATH

One code path runs on every OS. Both the bare and ``.exe`` spellings are probed
everywhere: probing a name that cannot exist costs one failed stat, while branching on
the platform is how a plugin ends up working on exactly one of them. Case handling goes
through ``os.path.normcase`` so each filesystem keeps its own rules instead of this
module deciding for it.

No version is required or rejected: the caller only needs *a* ``vibe-acp`` that speaks ACP.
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

#: Every spelling a console script can take. The ``.exe`` form is the Windows one; it is
#: probed on all platforms so the same list drives every OS.
SCRIPT_NAMES = (BIN_NAME, f"{BIN_NAME}.exe")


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
        key = os.path.normcase(str(path))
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
    if data_home := os.getenv("XDG_DATA_HOME", "").strip():
        roots.append(Path(data_home) / "uv" / "tools")
    if home is not None:
        roots.append(home / ".local" / "share" / "uv" / "tools")
    for var in ("APPDATA", "LOCALAPPDATA"):
        if base := os.getenv(var, "").strip():
            roots.append(Path(base) / "uv" / "tools")
    return _dedupe(roots)


def candidates() -> list[Path]:
    """Every plausible absolute location of the console script, on every OS."""
    found: list[Path] = []
    for root in tool_roots():
        for name in SCRIPT_NAMES:
            found += [
                root / "mistral-vibe" / "Scripts" / name,  # uv tool, Windows
                root / "mistral-vibe" / "bin" / name,      # uv tool, POSIX
                root / "mistral-vibe" / name,
                root / "shims" / name,                     # scoop-persisted uv
            ]
    if (home := _home()) is not None:
        for name in SCRIPT_NAMES:
            found.append(home / ".local" / "bin" / name)
    return _dedupe(found)


def find_on_path() -> str:
    """First PATH hit across the spellings this OS can execute."""
    for name in SCRIPT_NAMES:
        if hit := shutil.which(name):
            return hit
    return ""


def find_vibe_acp() -> str:
    """Full path to ``vibe-acp``, or "" when nothing was found.

    An explicit ``VIBE_ACP_BIN`` wins even if it does not exist yet: the operator asked
    for that path, and the spawn error should name it rather than a guess.
    """
    if override := os.getenv(ENV_OVERRIDE, "").strip():
        return override
    if on_path := find_on_path():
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
