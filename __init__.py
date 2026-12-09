"""Mistral Vibe over ACP: your installed ``vibe-acp``, any OS, any Vibe release.

Hermes keeps approvals, tools and display; Vibe runs its own agent loop and its own
model calls, which is the shape Mistral's allowance carve-out describes ("Mistral
harnesses via ACP with third-party tools"). Nothing here patches Vibe, pins a version,
disables Vibe's tools, or touches its credentials: the subprocess signs in as itself.
"""

from __future__ import annotations

import importlib.util
import time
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

_MODELS_TTL_SECONDS = 60.0
_models_cache: list[str] = []
_models_cached_at = 0.0


def _host_preamble_lines() -> tuple[str, ...]:
    """The host's own instructions to the agent, read from wherever it defines them."""
    try:
        from agent.acp_client import _PROMPT_PREAMBLE
    except Exception:
        return ()
    return tuple(str(line).strip() for line in _PROMPT_PREAMBLE)


def _strip_host_preamble(prompt_text: str) -> str:
    """Remove the host's "output tool calls as ``<tool_call>`` blocks" instructions.

    They are written for a model that has no tools of its own. This one does: Vibe's
    harness declares its tool set and rejects anything else, so the instruction produces
    calls to a tool literally named ``tool_call`` — ``InvalidToolCall: unsupported
    top-level tool "tool_call"`` — instead of the agent simply using its own tools.
    """
    lines = _host_preamble_lines()
    if not lines or not prompt_text:
        return prompt_text
    sections = prompt_text.split("\n\n")
    kept = [section for section in sections if section.strip() not in lines]
    return "\n\n".join(kept) if len(kept) != len(sections) else prompt_text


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

    def _create_chat_completion(self, **kwargs: Any) -> Any:
        """Drop the host's tool schemas before they reach the prompt.

        Hermes forwards its whole toolset as text and expects tool calls back in
        ``<tool_call>`` blocks. The model reads those names as callable and asks for
        ``terminal``; Vibe's harness only accepts tools it declared itself and refuses
        the rest client-side — ``InvalidToolCall: unsupported top-level tool "terminal"``
        — so the turn dies before a tool runs. Vibe executes its own tools inside the
        session regardless, which is the point of this provider, so the only thing the
        schema list contributes here is names that cannot work.
        """
        kwargs["tools"] = None
        kwargs["tool_choice"] = None
        return super()._create_chat_completion(**kwargs)

    def _run_prompt(self, prompt_text: str, *, timeout_seconds: float, model: Any = None) -> Any:
        return super()._run_prompt(_strip_host_preamble(prompt_text), timeout_seconds=timeout_seconds, model=model)

    def early_exit_error(self, stderr_text: str) -> str | None:
        text = (stderr_text or "").strip()
        lowered = text.lower()
        if any(token in lowered for token in _AUTH_TOKENS):
            version = _bin.vibe_acp_version(self._acp_command)
            where = f" ({version})" if version else ""
            return f"Mistral Vibe{where} is not signed in: run 'vibe --setup'. {text[:400]}"
        return None


def _live_model_ids() -> list[str] | None:
    """The ids the installed CLI offers right now, briefly cached. Nothing is pinned.

    Two seams ask for the same list inside one process: the picker's ``fetch_models`` and
    the setup flow's ``discover_models``. The cache keeps that to one subprocess spawn,
    and the short lifetime means a Vibe upgrade with new ids shows up a minute later.
    """
    global _models_cache, _models_cached_at
    if _models_cache and time.monotonic() - _models_cached_at < _MODELS_TTL_SECONDS:
        return list(_models_cache)
    try:
        ids = list(VibeACPClient().list_models())
    except Exception:
        return None
    if ids:
        _models_cache, _models_cached_at = ids, time.monotonic()
    return ids or None


class VibeProfile(ProviderProfile):
    def create_client(self, **client_kwargs: Any) -> Any:
        # The core resolves process_command/process_args for us; dropping them here lets
        # the client discover the binary itself on every spawn. Everything else passes.
        for key in ("command", "args", "acp_command", "acp_args"):
            client_kwargs.pop(key, None)
        return VibeACPClient(**client_kwargs)

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """The model list ``/model`` and the Desktop picker read for an ACP provider.

        The base implementation would GET ``acp://mistral-vibe/models``; there is no such
        endpoint, so without this override the provider row is registered but lists nothing.
        """
        return _live_model_ids()

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        """The CLI's own picker, read from a throwaway session. No prompt is sent."""
        ids = _live_model_ids()
        if not ids:
            return None
        return [{"id": model_id, "label": model_id, "note": ""} for model_id in ids]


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
        # Discovered at registration on whatever machine is loading the plugin, so the source
        # carries no path. A binary outside PATH (uv tool shims, pip --user) still counts as
        # configured; create_client re-discovers on every spawn, so a moved or upgraded
        # binary is picked up instead of being frozen for the life of the process.
        process_command=_bin.find_vibe_acp() or _bin.BIN_NAME,
        process_command_env_vars=(_bin.ENV_OVERRIDE,),
        process_args=(),
        login_args=("--setup",),
        supports_health_check=False,
        supports_vision=False,
        supports_streaming=True,
    )
)
