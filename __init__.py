"""Mistral Vibe over ACP: your installed ``vibe-acp``, any OS, any Vibe release.

Hermes keeps approvals, tools and display; Vibe runs its own agent loop and its own
model calls, which is the shape Mistral's allowance carve-out describes ("Mistral
harnesses via ACP with third-party tools"). Nothing here patches Vibe, pins a version,
disables Vibe's tools, or touches its credentials: the subprocess signs in as itself.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from agent.acp_client import ACPClient
from providers import register_provider
from providers.base import ProviderProfile


def _load_sibling(name: str):
    """Plugin directories are imported as loose modules, not as a package."""
    spec = importlib.util.spec_from_file_location(f"{__name__}.{name}", Path(__file__).with_name(f"{name}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name}.py next to this plugin")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_bin = _load_sibling("vibe_binary")

_AUTH_TOKENS = (
    "sign in", "sign-in", "signin", "log in", "login", "unauthorised", "unauthorized",
    "not authenticated", "authentication", "no api key", "setup",
)


class VibeACPClient(ACPClient):
    """Stock ``vibe-acp`` over stdio. Model listing and selection stay the CLI's job."""

    label = "Mistral Vibe"
    marker_base_url = "acp://mistral-vibe"
    placeholder_model = "vibe-default"
    missing_command_hint = _bin.INSTALL_HINT
    auth_required_hint = "Run 'vibe --setup' once to sign in to Vibe, then retry."

    def _resolve_command(self) -> str:
        # Resolved per spawn, not at import: an upgrade, a moved tool root or a changed
        # PATH between turns is picked up instead of being frozen for the process life.
        return _bin.find_vibe_acp() or _bin.BIN_NAME

    def early_exit_error(self, stderr_text: str) -> str | None:
        text = (stderr_text or "").strip()
        lowered = text.lower()
        if any(token in lowered for token in _AUTH_TOKENS):
            version = _bin.vibe_acp_version(self._acp_command)
            where = f" ({version})" if version else ""
            return f"Mistral Vibe{where} is not signed in: run 'vibe --setup'. {text[:400]}"
        return None


class VibeProfile(ProviderProfile):
    def create_client(self, **client_kwargs: Any) -> Any:
        # The core resolves process_command/process_args for us; dropping them here lets
        # the client discover the binary itself on every spawn. Everything else passes.
        for key in ("command", "args", "acp_command", "acp_args"):
            client_kwargs.pop(key, None)
        return VibeACPClient(**client_kwargs)

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        """The CLI's own picker, read from a throwaway session. No prompt is sent."""
        try:
            ids = VibeACPClient().list_models()
        except Exception:
            return None
        return [{"id": model_id, "label": model_id, "note": ""} for model_id in ids] or None


register_provider(
    VibeProfile(
        name="vibe",
        # Old ids stay as aliases so a command that already worked keeps working.
        aliases=("vibe-acp", "mistral-vibe", "mistral-vibe-stock", "vibe-stock"),
        api_mode="chat_completions",
        display_name="Mistral Vibe",
        description="Your installed vibe-acp over ACP: any Vibe version, any OS, no shim.",
        signup_url="https://console.mistral.ai/",
        env_vars=(),
        base_url=VibeACPClient.marker_base_url,
        auth_type="external_process",
        # Portable on purpose: the profile carries no machine path, so the sign-in
        # command reads "vibe-acp --setup" for everyone. Hermes resolves the name on
        # PATH (plus ~/.local/bin); create_client re-discovers by absolute path on
        # every spawn, so a thin GUI PATH cannot stop a turn from starting.
        process_command=_bin.BIN_NAME,
        process_command_env_vars=(_bin.ENV_OVERRIDE,),
        process_args=(),
        login_args=("--setup",),
        supports_health_check=False,
        supports_vision=False,
        supports_streaming=True,
    )
)
