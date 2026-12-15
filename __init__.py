"""Mistral Vibe for Hermes Agent: a model provider that speaks Mistral's API the way
Vibe's CLI does, with Hermes' own loop, tools, approvals and compaction.

Default mode (``direct``): a stdlib-only client (``vibe_client.py``) posts Hermes'
OpenAI-shaped request to ``api.mistral.ai/v1/chat/completions`` with Vibe's credential
and Vibe's attribution (the headers and ``metadata`` block captured from a real
``vibe -p`` request), and turns the SSE stream back into OpenAI chunks. No subprocess,
no Vibe session, no Vibe state touched.

Credential is Hermes-local: the plugin's own API key setting, a Vibe OAuth sign-in
stored in Hermes' auth store (``vibe_oauth.py``), or ``MISTRAL_API_KEY``.

Fallback mode (``acp``): the original stock ``vibe-acp`` over stdio, for anyone who
wants the CLI to be the agent.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from agent.acp_client import ACPClient
from providers import register_provider
from providers.base import ProviderProfile


def _load_sibling(name: str):
    """Plugin directories are imported as loose modules, not as a package."""
    key = f"{__name__}.{name}"
    if (cached := sys.modules.get(key)) is not None:
        return cached
    spec = importlib.util.spec_from_file_location(key, Path(__file__).with_name(f"{name}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name}.py next to this plugin")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


_bin = _load_sibling("vibe_binary")
_client = _load_sibling("vibe_client")
_oauth = _load_sibling("vibe_oauth")

_AUTH_TOKENS = (
    "sign in", "sign-in", "signin", "log in", "login", "unauthorised", "unauthorized",
    "not authenticated", "authentication", "no api key", "setup",
)

_MODELS_TTL_SECONDS = 60.0
_models_cache: list[str] = []
_models_cached_at = 0.0
_notes_cache: dict[str, str] = {}


def _settings() -> dict[str, Any]:
    return _client.plugin_settings()


def _mode() -> str:
    return str(_settings().get("mode") or "direct").strip().lower()


# ── ACP fallback ──────────────────────────────────────────────────────────────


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


# ── direct mode ───────────────────────────────────────────────────────────────


def _live_model_ids() -> list[str] | None:
    """The ids the account offers right now, briefly cached. Nothing is pinned.

    Two seams ask for the same list inside one process: the picker's ``fetch_models`` and
    the setup flow's ``discover_models``. The cache keeps that to one request, and the
    short lifetime means a new model shows up a minute later.
    """
    global _models_cache, _models_cached_at, _notes_cache
    if _models_cache and time.monotonic() - _models_cached_at < _MODELS_TTL_SECONDS:
        return list(_models_cache)
    notes: dict[str, str] = {}
    try:
        if _mode() == "acp":
            ids = list(VibeACPClient().list_models())
        else:
            client = _client.VibeClient()
            ids = list(client.list_models())
            try:
                notes = client.model_notes()
            except Exception:
                notes = {}
    except Exception:
        return None
    if ids:
        _models_cache, _models_cached_at, _notes_cache = ids, time.monotonic(), notes
    return ids or None


def _console_login(open_browser: bool = True) -> bool:
    """Vibe console sign-in: provisions the Vibe API key itself, no loopback needed."""
    def show(url: str) -> None:
        print(f"Open this URL to sign in to Vibe:\n  {url}")
        if not open_browser:
            return
        try:
            webbrowser.open(url)
        except Exception:
            pass

    result = _oauth.console_login(on_url=show)
    key = str(result.get("api_key") or "")
    _oauth.save_console_key(key)
    identity = result.get("identity") or {}
    who = identity.get("email") or identity.get("workspace_name") or identity.get("name") or ""
    print(f"Signed in to Vibe for Hermes{f' as {who}' if who else ''}.")
    return True


def _device_login() -> bool:
    """Headless sign-in: print a code and a URL, poll until it is approved."""
    metadata = _oauth.discover()
    endpoint = str(metadata.get("device_authorization_endpoint") or "")
    token_endpoint = str(metadata.get("token_endpoint") or "")
    if not endpoint or not token_endpoint:
        print("Vibe's issuer advertises no device sign-in endpoint; set an API key instead.")
        return False
    device = _oauth.device_authorize(device_endpoint=endpoint)
    if device.get("error"):
        print(f"Vibe device sign-in failed: {device.get('error')}: {device.get('error_description', '')}".strip())
        return False
    url = device.get("verification_uri_complete") or device.get("verification_uri") or ""
    print(f"Open {url} and enter the code: {device.get('user_code', '')}")
    tokens = _oauth.poll_device_token(device, token_endpoint=token_endpoint)
    _save_login_tokens(tokens)
    print("Signed in to Vibe for Hermes.")
    return True


def _oauth_login(open_browser: bool = True) -> bool:
    """OIDC PKCE sign-in (ID token). Headless: device code, or a pasted redirect URL."""
    session = _oauth.PKCELoginSession()
    try:
        print(f"Open this URL to sign in to Vibe:\n  {session.auth_url}")
        if not open_browser:
            opened = True  # the operator opens it themselves; keep the loopback wait
        else:
            try:
                opened = bool(webbrowser.open(session.auth_url))
            except Exception:
                opened = False
        if not opened:
            # No browser here (headless server, SSH, container): the device code needs no
            # loopback at all, so the sign-in can be finished from any other machine.
            session.close()
            return _device_login()
        tokens: dict[str, Any] = {}
        errors: list[BaseException] = []
        done = threading.Event()

        def finish(step: Any) -> None:
            try:
                got = step()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                done.set()
                return
            if got:
                tokens.update(got)
                done.set()

        threading.Thread(target=finish, args=(session.wait_for_callback,), daemon=True).start()
        if sys.stdin is not None and sys.stdin.isatty():
            def read_stdin() -> None:
                print("Or paste the redirect URL (or the code) here and press Enter:")
                try:
                    line = sys.stdin.readline().strip()
                except Exception:
                    return
                if line:
                    finish(lambda: session.submit_code(line))

            threading.Thread(target=read_stdin, daemon=True).start()
        done.wait(timeout=session.expires_in)
    finally:
        session.close()
    if errors:
        raise errors[0]
    if not tokens:
        print("Vibe sign-in timed out.")
        return False
    _save_login_tokens(tokens, session)
    print("Signed in to Vibe for Hermes.")
    return True


def _save_login_tokens(tokens: dict[str, Any], session: Any = None) -> dict[str, Any]:
    endpoint = str(getattr(session, "_token_endpoint", "") or tokens.get("token_endpoint") or "")
    stored = _oauth._tokens_from_response(tokens, token_endpoint=endpoint)
    _oauth.save_tokens(stored)
    return {}


def _save_console_key(result: Any) -> dict[str, Any]:
    key = str((result or {}).get("api_key") or "") if isinstance(result, dict) else ""
    if key:
        _oauth.save_console_key(key)
    return {}


def _start_pkce_login() -> Any:
    """Desktop Accounts card: Vibe console sign-in, key saved in Hermes' credential pool."""
    session = _oauth.ConsoleLoginSession()
    return {"session": session, "on_complete": lambda result: _save_console_key(result)}


def _credential_source() -> tuple[str, str]:
    """Which credential would be used right now, and its value. Empty when signed out."""
    settings = _settings()
    if str(settings.get("api_key") or "").strip():
        return "plugin api_key setting", str(settings["api_key"]).strip()
    if key := _oauth.load_console_key():
        return "Vibe API key (console sign-in)", key
    vibe_env = str(_client.os.getenv(_client.VIBE_ENV_KEY, "") or "").strip()
    if vibe_env:
        return f"{_client.VIBE_ENV_KEY} (Desktop key field)", vibe_env
    if tokens := _oauth.load_tokens():
        return "Vibe OIDC sign-in (ID token)", str(tokens.get("id_token") or tokens.get("access_token") or "")
    env = str(_client.os.getenv(_client.ENV_KEY, "") or "").strip()
    if env and _client.env_key_allowed(settings):
        return f"{_client.ENV_KEY} environment", env
    return "", ""


def _account_status() -> dict[str, Any]:
    """The Accounts card's live status: console key, OAuth sign-in, API key, or signed out."""
    if _oauth.load_console_key():
        return {
            "logged_in": True, "source": "api_key", "source_label": "Vibe API key (console sign-in)",
            "token_preview": "", "expires_at": None, "has_refresh_token": False,
        }
    tokens = _oauth.load_tokens()
    if tokens:
        return {
            "logged_in": True, "source": "oauth", "source_label": "Vibe OAuth (Hermes auth store)",
            "token_preview": "", "expires_at": None,
            "has_refresh_token": bool(tokens.get("refresh_token")),
        }
    if _client.resolve_api_key():
        return {
            "logged_in": True, "source": "api_key", "source_label": "Mistral API key",
            "token_preview": "", "expires_at": None, "has_refresh_token": False,
        }
    return {
        "logged_in": False, "source": "", "source_label": "",
        "token_preview": "", "expires_at": None, "has_refresh_token": False,
    }


def _disconnect_account(mode: str = "disconnect", sub: Any = None) -> dict[str, Any]:
    _oauth.clear_tokens()
    _oauth.clear_console_key()
    return {"ok": True}


def _auth_handler(action: str, args: Any = None) -> bool:
    """``hermes auth add|status|logout vibe`` — the plugin owns these."""
    if action == "logout":
        _oauth.clear_tokens()
        _oauth.clear_console_key()
        print("Signed out of Vibe for Hermes.")
        return True
    if action == "status":
        label, key = _credential_source()
        if key:
            tail = f"…{key[-4:]}" if len(key) > 8 else ""
            print(f"Vibe: signed in — {label} {tail}".rstrip())
        else:
            print("Vibe: not signed in")
        return True
    if action == "add":
        # Default: the Vibe console sign-in, which provisions the API key the Vibe CLI
        # itself uses. ``--type oauth`` keeps the OIDC sign-in (ID token) instead.
        kind = str(getattr(args, "type", "") or "").strip().lower()
        open_browser = not bool(getattr(args, "no_browser", False))
        if kind == "oauth":
            return _oauth_login(open_browser=open_browser)
        return _console_login(open_browser=open_browser)
    return False


class VibeProfile(ProviderProfile):
    def create_client(self, **client_kwargs: Any) -> Any:
        for key in ("command", "args", "acp_command", "acp_args", "auxiliary_chain"):
            client_kwargs.pop(key, None)
        if _mode() == "acp":
            return VibeACPClient(**client_kwargs)
        # Hermes resolves an api_key provider from ``.env`` / ``MISTRAL_API_KEY`` — the
        # ordinary Mistral API key, which draws on the much smaller API allowance. When a
        # Vibe-native credential exists (plugin setting, console Vibe API key, OIDC ID
        # token) it must win, so drop the host's key and let the client resolve its own.
        # ``settings.env_key_fallback: false`` drops it even with no Vibe credential, so
        # the provider never spends the shared MISTRAL_API_KEY.
        if _client.vibe_native_key() or not _client.env_key_allowed():
            client_kwargs.pop("api_key", None)
        return _client.VibeClient(**client_kwargs)

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """The model list ``/model`` and the Desktop picker read for this provider."""
        return _live_model_ids()

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        """The account's own picker. No prompt is sent."""
        ids = _live_model_ids()
        if not ids:
            return None
        return [{"id": model_id, "label": model_id, "note": _notes_cache.get(model_id, "")} for model_id in ids]

    def supported_reasoning_efforts(self, model: str | None) -> tuple[str, ...] | None:
        """Levels Mistral accepts for *model*, once a 400 has told us; None while unknown."""
        return _client.supported_efforts(model)


register_provider(
    VibeProfile(
        name="vibe",
        # Old ids stay as aliases so a command that already worked keeps working.
        aliases=("vibe-acp", "mistral-vibe", "mistral-vibe-stock", "vibe-stock"),
        api_mode="chat_completions",
        display_name="Mistral Vibe",
        description="Mistral's API with Vibe's credential and attribution: Hermes' loop, tools and context.",
        signup_url="https://console.mistral.ai/",
        env_vars=("MISTRAL_API_KEY", "VIBE_API_KEY"),
        base_url=_client.DEFAULT_BASE_URL,
        auth_type="api_key",
        auth_handler=_auth_handler,
        # Desktop Accounts tab: a card with an in-app PKCE sign-in (Vibe's OIDC issuer).
        account_card={
            "name": "Mistral Vibe",
            "flow": "pkce",
            "cli_command": "hermes auth add vibe",
            "docs_url": "https://console.mistral.ai/",
            "sign_in_label": "Sign in with Vibe",
            "sign_out_label": "Sign out",
            "subtitle": "Mistral's API with Vibe's credential and attribution",
        },
        account_status=_account_status,
        start_pkce_login=_start_pkce_login,
        disconnect_account=_disconnect_account,
        # Reasoning levels per model, learned from Mistral's own 400 and clamped in the client.
        setup_reasoning_efforts=_client.supported_efforts,
        # Shown in the picker when the live list cannot be fetched; tool-calling chat models only.
        fallback_models=("mistral-vibe-cli-latest", "mistral-large-4-0", "zai-glm-5-3", "deepseek-v4-1-flash-1017"),
        model_aliases={
            "vibe": "mistral-vibe-cli-latest",
            "large": "mistral-large-4-0",
            "glm": "zai-glm-5-3",
            "glm-flash": "zai-glm-5-3-flash",
            "deepseek": "deepseek-v4-1-flash-1017",
        },
        supports_health_check=True,
        supports_vision=True,
        supports_streaming=True,
        # create_client owns the transport: without this the auxiliary api-key chain skips
        # the profile and falls back to a plain OpenAI client, which passes Mistral's typed
        # content chunks through raw — session titling then dies on
        # "'list' object has no attribute 'strip'".
        strict_client=True,
        # ACP fallback (settings.mode = "acp") still resolves the binary per spawn.
        process_command=_bin.find_vibe_acp() or _bin.BIN_NAME,
        process_command_env_vars=(_bin.ENV_OVERRIDE,),
        process_args=(),
        login_args=("--setup",),
    )
)
