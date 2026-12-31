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
import base64
import hashlib
import json
import os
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
_catalog = _load_sibling("model_catalog")

_AUTH_TOKENS = (
    "sign in", "sign-in", "signin", "log in", "login", "unauthorised", "unauthorized",
    "not authenticated", "authentication", "no api key", "setup",
)

_CORE_CACHE_TTL_SECONDS = 3600.0
#: Offered only until this account's catalog has been read once; tool-calling chat models.
_STATIC_FALLBACK_MODELS = ("mistral-vibe-cli-latest", "mistral-large-4-0", "zai-glm-5-3", "deepseek-v4-1-flash-1017")
_models_cache: list[str] = []
_models_cached_at = 0.0
_notes_cache: dict[str, str] = {}
_active_catalog_store: Any = None
_active_catalog_scope: tuple[Path, str] | None = None
_catalog_lock = threading.RLock()
_catalog_fetch_locks: dict[tuple[Path, str], threading.Lock] = {}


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


def _hermes_home_dir() -> Path:
    """Resolve the active profile's home exactly as core does."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except ImportError:
        pass
    if home := os.environ.get("HERMES_HOME", "").strip():
        return Path(home).expanduser()
    if sys.platform == "win32" and (local := os.environ.get("LOCALAPPDATA", "").strip()):
        return Path(local) / "hermes"
    return Path.home() / ".hermes"


def _catalog_credential_identity(source: str, credential: str) -> str:
    """Stable account identity where OIDC claims provide one; never store the claims."""
    if source == "Vibe OIDC sign-in (ID token)":
        try:
            encoded = credential.split(".")[1]
            payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            issuer, subject = payload.get("iss"), payload.get("sub")
            if isinstance(issuer, str) and issuer.strip() and isinstance(subject, str) and subject.strip():
                return f"oidc\0{issuer.strip()}\0{subject.strip()}"
        except (ValueError, TypeError, IndexError, json.JSONDecodeError):
            pass
    return f"{source}\0{credential}"


def _catalog_scope() -> tuple[Path, str]:
    """A credential-specific cache path; the secret itself never reaches disk."""
    source, credential = _credential_source()
    identity = _catalog_credential_identity(source, credential)
    scoped_identity = f"{_hermes_home_dir()}|{identity}"
    digest = hashlib.blake2b(scoped_identity.encode("utf-8"), digest_size=12).hexdigest()
    return _hermes_home_dir() / "cache" / "vibe" / f"models-{digest}.json", digest


def _get_catalog_store() -> Any:
    global _active_catalog_store, _active_catalog_scope
    with _catalog_lock:
        scope = _catalog_scope()
        if _active_catalog_store is None or _active_catalog_scope != scope:
            _active_catalog_store = _catalog.ModelCatalogStore(*scope)
            _active_catalog_scope = scope
            _active_catalog_store.load()
        return _active_catalog_store


def _core_credential_fingerprint() -> str:
    try:
        from hermes_cli.models import _credential_fingerprint
        return str(_credential_fingerprint("vibe") or "")
    except Exception:
        return ""


def read_core_disk_models() -> tuple[list[str], float] | None:
    """Read a fresh, same-credential, non-fallback core picker row; never raise."""
    try:
        path = _hermes_home_dir() / "provider_models_cache.json"
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        entry = payload.get("vibe")
        if not isinstance(entry, dict) or entry.get("fallback"):
            return None
        models, at = entry.get("models"), entry.get("at")
        if not isinstance(models, list) or not models or not isinstance(at, (int, float)) or isinstance(at, bool):
            return None
        fingerprint = _core_credential_fingerprint()
        if not fingerprint or entry.get("fp") != fingerprint:
            return None
        age = max(0.0, time.time() - float(at))
        if age >= _CORE_CACHE_TTL_SECONDS:
            return None
        ids = []
        for value in models:
            model = str(value or "").strip()
            if not model or model.lower().endswith((":free", ":fast", ":online")):
                continue
            if model not in ids:
                ids.append(model)
        return (ids, age) if ids else None
    except Exception:
        return None


def _chat_rows(rows: Any) -> list[dict[str, Any]] | None:
    """Validate the entire live response before any row can replace the good cache."""
    if not isinstance(rows, (list, tuple)):
        return None
    result = []
    seen = set()
    for raw in rows:
        if not isinstance(raw, dict):
            return None
        model = raw.get("id")
        if not isinstance(model, str) or not model.strip() or model.strip() in seen:
            return None
        model = model.strip()
        capabilities = raw.get("capabilities")
        if capabilities is not None and not isinstance(capabilities, dict):
            return None
        if isinstance(capabilities, dict) and capabilities.get("completion_chat") is False:
            continue
        result.append(raw)
        seen.add(model)
    return result or None


def _live_catalog_rows(*, refresh: bool = False) -> list[dict[str, Any]] | None:
    if _mode() == "acp":
        ids = VibeACPClient().list_models()
        return [{"id": model, "capabilities": {"completion_chat": True}} for model in ids]
    client = _client.VibeClient()
    rows = client.model_catalog(refresh=refresh)
    return _chat_rows(rows)


def _catalog_fetch_lock(scope: tuple[Path, str]) -> threading.Lock:
    with _catalog_lock:
        return _catalog_fetch_locks.setdefault(scope, threading.Lock())


def _catalog_entries(*, force_refresh: bool = False) -> list[dict[str, Any]] | None:
    """One shared snapshot for IDs, notes, and known reasoning metadata."""
    global _models_cache, _models_cached_at, _notes_cache
    scope = _catalog_scope()
    with _catalog_fetch_lock(scope):
        with _catalog_lock:
            scope = _catalog_scope()
            store = _get_catalog_store()
            if _active_catalog_scope != scope:
                return None
            if not force_refresh:
                entries = store.entries()
                if entries:
                    return entries
                seeded = read_core_disk_models()
                if seeded is not None:
                    ids, age = seeded
                    rows = [{"id": model, "seeded_from_core": True} for model in ids]
                    if store.replace(rows, fetched_at=time.time() - age):
                        return store.entries()
        try:
            rows = _live_catalog_rows(refresh=force_refresh)
        except Exception:
            rows = None
        with _catalog_lock:
            if _active_catalog_scope != scope or _catalog_scope() != scope:
                return _catalog.ModelCatalogStore(*scope).load().entries() or None
            store = _active_catalog_store
            if rows:
                if store.replace(rows):
                    entries = store.entries()
                else:
                    entries = store.load().entries()
            else:
                entries = store.load().entries()
            if entries:
                _models_cache = [entry["id"] for entry in entries]
                _models_cached_at = time.monotonic()
                _notes_cache = {entry["id"]: entry.get("note", "") for entry in entries}
                return entries
            return None


def picker_catalog(force_refresh: bool = False) -> list[str] | None:
    """Authoritative picker IDs: cache-first normally, reconcile only on Refresh."""
    try:
        entries = _catalog_entries(force_refresh=bool(force_refresh))
        return [entry["id"] for entry in _catalog.picker_rows(entries)] or None if entries else None
    except Exception:
        return None


def _cached_entries() -> list[dict[str, Any]]:
    """The account's catalog as last saved; never fetches, never raises."""
    try:
        with _catalog_lock:
            return _get_catalog_store().entries()
    except Exception:
        return []


def supported_model_efforts(model: str | None) -> tuple[str, ...] | None:
    """Credential-scoped, cache-only tri-state lookup; never construct a client."""
    model = str(model or "").strip()
    if not model:
        return None
    try:
        with _catalog_lock:
            return _get_catalog_store().efforts(model)
    except Exception:
        return None


def remember_model_efforts(model: str, levels: tuple[str, ...]) -> bool:
    """Persist a vendor-learned vocabulary for the active Hermes credential."""
    try:
        with _catalog_lock:
            return _get_catalog_store().remember_efforts(model, levels)
    except Exception:
        return False


def invalidate_catalog_cache() -> None:
    """Core Refresh clears process state first; persistent good data must survive it."""
    global _active_catalog_store, _active_catalog_scope, _models_cache, _models_cached_at, _notes_cache
    with _catalog_lock:
        _models_cache = []
        _models_cached_at = 0.0
        _notes_cache = {}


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
    picker_catalog(True)  # so the first picker open already lists this account's models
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
    picker_catalog(True)
    return {}


def _save_console_key(result: Any) -> dict[str, Any]:
    key = str((result or {}).get("api_key") or "") if isinstance(result, dict) else ""
    if key:
        _oauth.save_console_key(key)
        picker_catalog(True)
    return {}


def _start_pkce_login() -> Any:
    """Desktop Accounts card: Vibe console sign-in, key saved in Hermes' credential pool."""
    session = _oauth.ConsoleLoginSession()
    return {"session": session, "on_complete": lambda result: _save_console_key(result)}


def _credential_source() -> tuple[str, str]:
    """Which credential would be used right now, and its value. Empty when signed out."""
    settings = _settings()
    if str(settings.get("api_key") or "").strip():
        source, key = "plugin api_key setting", str(settings["api_key"]).strip()
    elif key := _oauth.load_console_key():
        source = "Vibe API key (console sign-in)"
    elif vibe_env := str(_client.os.getenv(_client.VIBE_ENV_KEY, "") or "").strip():
        source, key = f"{_client.VIBE_ENV_KEY} (Desktop key field)", vibe_env
    elif tokens := _oauth.load_tokens():
        source, key = "Vibe OIDC sign-in (ID token)", str(tokens.get("id_token") or tokens.get("access_token") or "")
    else:
        source, key = "", ""

    if key and _client.env_key_allowed(settings) and _client.vibe_budget_exhausted(key):
        fallback = str(_client.os.getenv(_client.ENV_KEY, "") or "").strip()
        if fallback and fallback != key:
            return f"{_client.ENV_KEY} environment", fallback
    if key:
        return source, key
    env = str(_client.os.getenv(_client.ENV_KEY, "") or "").strip()
    if env and _client.env_key_allowed(settings):
        return f"{_client.ENV_KEY} environment", env
    return "", ""


def _account_status() -> dict[str, Any]:
    """The Accounts card's live status: console key, OAuth sign-in, API key, or signed out."""
    label, key = _credential_source()
    if not key:
        return {
            "logged_in": False, "source": "", "source_label": "",
            "token_preview": "", "expires_at": None, "has_refresh_token": False,
        }
    is_oauth = label == "Vibe OIDC sign-in (ID token)"
    tokens = _oauth.load_tokens() if is_oauth else {}
    return {
        "logged_in": True,
        "source": "oauth" if is_oauth else "api_key",
        "source_label": label,
        "token_preview": "",
        "expires_at": None,
        "has_refresh_token": bool(tokens.get("refresh_token")) if isinstance(tokens, dict) else False,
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
        client = _client.VibeClient(**client_kwargs)
        store = _get_catalog_store()
        client.supported_efforts = store.efforts
        client._effort_persistence = store.remember_efforts
        return client

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """The model list ``/model`` and the Desktop picker read for this provider."""
        return picker_catalog(False)

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        """The account's own picker. No prompt is sent."""
        entries = _catalog_entries()
        if not entries:
            return None
        return [
            {"id": entry["id"], "label": entry.get("label") or entry["id"], "note": entry.get("note", "")}
            for entry in _catalog.picker_rows(entries)
        ]

    # Core reads the next two as plain fields. They are properties so they follow the saved
    # catalog; the setters exist because the base dataclass assigns them on construction.
    @property
    def fallback_models(self) -> tuple[str, ...]:
        """Core shows this list whenever its own cache is cold, which any provider's token
        refresh causes, so it has to be the account's catalog and not a stub."""
        rows = _catalog.picker_rows(_cached_entries())
        return tuple(entry["id"] for entry in rows) or _STATIC_FALLBACK_MODELS

    @fallback_models.setter
    def fallback_models(self, value: Any) -> None:
        pass

    @property
    def model_capabilities(self) -> dict[str, dict[str, Any]]:
        """Per-model metadata for core: the Thinking control, image routing, context window."""
        declared: dict[str, dict[str, Any]] = {}
        for entry in _cached_entries():
            fields: dict[str, Any] = {}
            if context := entry.get("max_context_length"):
                fields["context_window"] = context
            for ours, core in (("reasoning", "supports_reasoning"), ("vision", "supports_vision"),
                               ("function_calling", "supports_tools")):
                if ours in entry["capabilities"]:
                    fields[core] = entry["capabilities"][ours]
            # The key core's config uses for a model's levels; [] means Mistral refuses the field.
            levels = entry.get("reasoning_efforts")
            if levels:
                fields["reasoning_efforts"] = list(levels)
            elif levels is not None:
                fields["supports_reasoning"] = False
            if fields:
                declared[entry["id"]] = fields
        return declared

    @model_capabilities.setter
    def model_capabilities(self, value: Any) -> None:
        pass

    def get_model_context_length(self, model: str) -> int | None:
        return self.model_capabilities.get(str(model or "").strip(), {}).get("context_window")

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, model: str | None = None, **context: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Send the chosen effort, at a level the model takes. Unset keeps Mistral's default."""
        config = reasoning_config if isinstance(reasoning_config, dict) else {}
        effort = "none" if config.get("enabled") is False else config.get("effort")
        supported = self.supported_reasoning_efforts(model)
        if not effort or supported == ():
            return {}, {}
        return {}, {"reasoning_effort": _client.clamp_effort(effort, supported)}

    def invalidate_catalog_cache(self) -> None:
        invalidate_catalog_cache()

    def supported_reasoning_efforts(self, model: str | None) -> tuple[str, ...] | None:
        """Levels cached for *model*; None while unknown, () when reasoning is unsupported."""
        return supported_model_efforts(model)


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
        # Authoritative live/catalog results; never merge static fallbacks back in.
        picker_catalog=picker_catalog,
        # Reasoning levels per model from the shared cache and Mistral's own 400 responses.
        setup_reasoning_efforts=supported_model_efforts,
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


def register(ctx: Any) -> None:
    """Register the image-generation backend alongside the model profile."""
    image_gen = _load_sibling("vibe_image_gen")
    ctx.register_image_gen_provider(image_gen.VibeImageGenProvider(_client))
