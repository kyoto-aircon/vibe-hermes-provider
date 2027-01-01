"""Minimal Mistral API client that speaks the way Vibe's CLI does.

Stdlib only. One request per Hermes model call, OpenAI-shaped in and out: Hermes keeps
its loop, tools, approvals and compaction; this module only carries the request to
Mistral with Vibe's credential and Vibe's attribution (the headers and ``metadata``
block captured from a real ``vibe -p`` request), and turns the SSE stream back into
OpenAI chunks.

Nothing here reads Vibe's keyring or ``~/.vibe``: the credential is Hermes-local (the
Plugin credential: a Vibe OAuth sign-in stored in Hermes' auth store, a legacy
``VIBE_API_KEY`` in .env, or ``MISTRAL_API_KEY`` (set from Settings -> API keys).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

DEFAULT_BASE_URL = "https://api.mistral.ai/v1"
DEFAULT_VIBE_VERSION = "3.2.3"
ENV_KEY = "MISTRAL_API_KEY"
#: Legacy key from older installs (or a manual .env entry); still read before OIDC.
VIBE_ENV_KEY = "VIBE_API_KEY"
PLUGIN_ID = "hermes-vibe"
MISSING_KEY_HINT = (
    "Set MISTRAL_API_KEY in Hermes Settings → API keys, "
    "run 'hermes auth add vibe' to sign in, or export MISTRAL_API_KEY."
)

#: The reasoning ladder, weakest to strongest (Hermes' own order).
EFFORT_LADDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: model id -> the levels Mistral said it accepts, learned from a 400 and kept for the process.
_effort_vocab: dict[str, tuple[str, ...]] = {}
_MAX_RETRIES = 2
_RETRY_STATUSES = (429, 500, 502, 503, 504)
_CATALOG_TTL_SECONDS = 60.0
_EXHAUSTED_VIBE_CREDENTIALS: set[str] = set()
_EXHAUSTED_VIBE_CREDENTIALS_LOCK = threading.Lock()


def _capabilities(row: dict[str, Any]) -> dict[str, Any]:
    capabilities = row.get("capabilities")
    return capabilities if isinstance(capabilities, dict) else {}


def parse_supported_efforts(message: str) -> tuple[str, ...]:
    """The supported levels named in Mistral's 400 message.

    Two shapes seen live::

        reasoning_effort none is not supported for this model, supported values:
            [<ReasoningEffort.high: 'high'>, <ReasoningEffort.low: 'low'>, ...]
        reasoning_effort 'medium' is not supported for this model; supported values: ['low', 'high', 'max']
    """
    if "reasoning_effort" not in message or "supported values" not in message:
        return ()
    tail = message.split("supported values", 1)[1]
    found = set(re.findall(r"'([a-z]+)'", tail))
    return tuple(level for level in EFFORT_LADDER if level in found)


def clamp_effort(effort: Any, supported: tuple[str, ...] | list[str] | None) -> Any:
    """Nearest weaker supported level, never escalating; the floor when nothing is weaker.

    Mirrors ``agent.reasoning_effort.clamp_effort``: an unknown level passes through, and
    ``none`` is never a degradation target for an enabled ask.
    """
    requested = str(effort or "").strip().lower()
    levels = [str(level).strip().lower() for level in (supported or ()) if str(level).strip().lower() in EFFORT_LADDER]
    if not requested or not levels or requested in levels or requested not in EFFORT_LADDER:
        return effort
    candidates = [level for level in levels if level != "none"] or levels
    index = EFFORT_LADDER.index(requested)
    weaker = [level for level in candidates if EFFORT_LADDER.index(level) < index]
    return max(weaker, key=EFFORT_LADDER.index) if weaker else min(candidates, key=EFFORT_LADDER.index)


def supported_efforts(model: str | None) -> tuple[str, ...] | None:
    """What this process has learned about *model*'s reasoning levels, or None."""
    return _effort_vocab.get(str(model or ""))


def set_effort_persistence(callback: Any = None) -> Any:
    """Install the profile's cache writer; returns the previous callback for tests."""
    global _effort_persistence
    previous = globals().get("_effort_persistence")
    _effort_persistence = callback
    return previous


def _remember_efforts(model: str, levels: tuple[str, ...]) -> None:
    _effort_vocab[model] = levels
    callback = globals().get("_effort_persistence")
    if callable(callback):
        try:
            callback(model, levels)
        except Exception:
            pass


def _retry_delay(headers: Any, attempt: int) -> float:
    try:
        after = float(headers.get("Retry-After")) if headers is not None else None
    except (TypeError, ValueError):
        after = None
    if after is not None and after >= 0:
        return min(after, 30.0)
    return min(0.5 * (2 ** (attempt - 1)), 8.0)


def _credential_fingerprint(key: str) -> str:
    """Process-local credential identity; never retain raw credentials in fallback state."""
    return hashlib.blake2b(key.encode("utf-8"), digest_size=16).hexdigest()


def vibe_budget_exhausted(key: str) -> bool:
    """Whether this process has seen this credential's Vibe allowance run out."""
    if not key:
        return False
    with _EXHAUSTED_VIBE_CREDENTIALS_LOCK:
        return _credential_fingerprint(key) in _EXHAUSTED_VIBE_CREDENTIALS


def _is_vibe_budget_exhausted(body: str) -> bool:
    """Match only Mistral's explicit exhausted-Vibe-allowance error."""
    try:
        error = json.loads(body)
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(error, dict) and error.get("type") == "billing_vibe_budget_exhausted"


class VibeAPIError(RuntimeError):
    """A Mistral API failure, with the HTTP status and body when there was one."""

    def __init__(self, message: str, *, status: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class VibeAuthError(VibeAPIError):
    """The credential was missing or rejected."""


def _sibling(name: str):
    """Load a module that sits next to this file (plugin dirs are not packages)."""
    key = f"vibe_hermes_provider.{name}"
    module = sys.modules.get(key)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(key, Path(__file__).with_name(f"{name}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name}.py next to this plugin")
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


def vibe_version() -> str:
    """The installed ``mistral-vibe`` version, for the User-Agent and metadata."""
    try:
        from importlib.metadata import version

        return version("mistral-vibe")
    except Exception:
        return DEFAULT_VIBE_VERSION


def user_agent() -> str:
    return f"mistral-client-python/Mistral-Vibe/{vibe_version()}"


def _os_name() -> str:
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


def _arch() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "x64": "amd64", "aarch64": "arm64"}.get(machine, machine or "unknown")


def attribution_metadata(session_id: str, *, message_id: str | None = None) -> dict[str, str]:
    """The ``metadata`` block Vibe puts on every completion request."""
    version = vibe_version()
    return {
        "agent_entrypoint": "programmatic",
        "agent_version": version,
        "client_name": "vibe_programmatic",
        "client_version": version,
        "os": _os_name(),
        "arch": _arch(),
        "os_version": platform.release(),
        "version": version,
        "terminal_emulator": "unknown",
        "session_id": session_id,
        "call_type": "main_call",
        "call_source": "vibe_code",
        "host_kind": "local",
        "message_id": message_id or str(uuid.uuid4()),
    }


def plugin_settings() -> dict[str, Any]:
    """``plugins.entries.hermes-vibe.settings`` from Hermes' config, fail-open."""
    try:
        from hermes_cli.config import load_config_readonly

        settings = (
            load_config_readonly()
            .get("plugins", {})
            .get("entries", {})
            .get(PLUGIN_ID, {})
            .get("settings")
        )
    except Exception:
        return {}
    return settings if isinstance(settings, dict) else {}


def vibe_native_key(settings: dict[str, Any] | None = None) -> str:
    """The Vibe-native credentials only: the plugin's key setting, the console Vibe API
    key, then the OIDC ID token. Empty when the only credential is the environment's."""
    settings = plugin_settings() if settings is None else settings
    key = str((settings or {}).get("api_key") or "").strip()
    if key:
        return key
    try:
        oauth = _sibling("vibe_oauth")
    except Exception:
        return os.getenv(VIBE_ENV_KEY, "").strip()
    try:
        console_key = oauth.load_console_key()
    except Exception:
        console_key = ""
    if console_key:
        return console_key
    # Legacy .env key from older Desktop secret-field installs.
    env_key = os.getenv(VIBE_ENV_KEY, "").strip()
    if env_key:
        return env_key
    try:
        return oauth.bearer_token()
    except Exception:
        return ""


def env_key_allowed(settings: dict[str, Any] | None = None) -> bool:
    """Whether ``MISTRAL_API_KEY`` may be used as a fallback credential.

    ``settings.env_key_fallback: false`` keeps the provider off the ordinary Mistral API
    key — the one other tools (TTS, embeddings, scripts) share — so it can only ever use
    a Vibe credential.
    """
    settings = plugin_settings() if settings is None else settings
    value = (settings or {}).get("env_key_fallback", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def resolve_api_key(settings: dict[str, Any] | None = None) -> str:
    """The Hermes-local credential, in order of how Vibe-native it is.

    1. the plugin's own ``api_key`` setting
    2. the Vibe API key from the console sign-in (the key the Vibe CLI itself uses)
    3. the Vibe OIDC sign-in's ID token
    4. ``MISTRAL_API_KEY`` in the environment, unless ``settings.env_key_fallback`` is false
    """
    settings = plugin_settings() if settings is None else settings
    key = vibe_native_key(settings)
    if key:
        return key
    if not env_key_allowed(settings):
        return ""
    return os.getenv(ENV_KEY, "").strip()


def _effective_timeout(timeout: Any, default: float = 900.0) -> float:
    if isinstance(timeout, (int, float)):
        return float(timeout)
    candidates = [getattr(timeout, attr, None) for attr in ("read", "write", "connect", "pool", "timeout")]
    return max((float(v) for v in candidates if isinstance(v, (int, float))), default=default)


def _usage_from_wire(usage: Any) -> SimpleNamespace:
    if not isinstance(usage, dict):
        return SimpleNamespace(
            prompt_tokens=0, completion_tokens=0, total_tokens=0,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        )
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details")
    cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=int(usage.get("total_tokens") or prompt + completion),
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
    )


def _tool_call_deltas(raw: Any) -> list[SimpleNamespace] | None:
    if not isinstance(raw, list) or not raw:
        return None
    out: list[SimpleNamespace] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        out.append(
            SimpleNamespace(
                index=item.get("index", index),
                id=item.get("id"),
                type=item.get("type", "function"),
                function=SimpleNamespace(name=fn.get("name"), arguments=fn.get("arguments")),
            )
        )
    return out or None


def _split_content(value: Any) -> tuple[str | None, str | None]:
    """Mistral sends ``content`` as a string or as a list of typed chunks.

    ``{"type": "thinking", "thinking": [{"type": "text", "text": "..."}]}`` is the
    model's reasoning, ``{"type": "text", "text": "..."}`` the answer. Hermes wants the
    answer in ``content`` and the reasoning in ``reasoning_content``.
    """
    if value is None or isinstance(value, str):
        return value, None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return str(value), None
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    for chunk in value:
        if isinstance(chunk, str):
            text_parts.append(chunk)
            continue
        if not isinstance(chunk, dict):
            continue
        if chunk.get("type") == "thinking":
            inner = chunk.get("thinking")
            if isinstance(inner, str):
                thinking_parts.append(inner)
            elif isinstance(inner, list):
                for piece in inner:
                    if isinstance(piece, dict) and isinstance(piece.get("text"), str):
                        thinking_parts.append(piece["text"])
                    elif isinstance(piece, str):
                        thinking_parts.append(piece)
        elif isinstance(chunk.get("text"), str):
            text_parts.append(chunk["text"])
    return ("".join(text_parts) or None), ("".join(thinking_parts) or None)


def _wire_message(message: Any) -> Any:
    """One message in the shape Mistral accepts.

    Hermes replays reasoning as ``reasoning_content`` on assistant messages, which
    Mistral rejects (422 extra_forbidden). Mistral's own shape is a ``content`` list of
    typed chunks, so the reasoning goes back as a thinking chunk.
    """
    if not isinstance(message, dict):
        return message
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    cleaned = {key: value for key, value in message.items() if key not in ("reasoning_content", "reasoning", "reasoning_details")}
    if reasoning and cleaned.get("role") == "assistant":
        content = cleaned.get("content")
        chunks: list[dict[str, Any]] = [{"type": "thinking", "thinking": [{"type": "text", "text": str(reasoning)}]}]
        if isinstance(content, str) and content:
            chunks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            chunks.extend(content)
        cleaned["content"] = chunks
    return cleaned


def _chunk_from_wire(obj: dict[str, Any]) -> SimpleNamespace:
    choices: list[SimpleNamespace] = []
    for choice in obj.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        content, thinking = _split_content(delta.get("content"))
        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or thinking
        choices.append(
            SimpleNamespace(
                index=choice.get("index", 0),
                delta=SimpleNamespace(
                    role=delta.get("role"),
                    content=content,
                    tool_calls=_tool_call_deltas(delta.get("tool_calls")),
                    reasoning_content=reasoning,
                    reasoning=reasoning,
                ),
                finish_reason=choice.get("finish_reason"),
            )
        )
    return SimpleNamespace(choices=choices, model=obj.get("model"), usage=_usage_from_wire(obj.get("usage")))


class VibeClient:
    """OpenAI-client-shaped facade over Mistral's chat completions endpoint."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 900.0,
        session_id: str | None = None,
        settings: dict[str, Any] | None = None,
        **_: Any,
    ) -> None:
        self._api_key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self.session_id = session_id or str(uuid.uuid4())
        self._settings = settings
        # Standalone clients learn only from their own 400 responses. Profile-created
        # clients replace this with the credential-scoped persistent lookup.
        self._learned_efforts: dict[str, tuple[str, ...]] = {}
        self.supported_efforts = self._learned_efforts.get
        self._effort_persistence: Any = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create_chat_completion))
        self.is_closed = False
        self._catalog: list[dict[str, Any]] = []
        self._catalog_at = 0.0

    def _remember_efforts(self, model: str, levels: tuple[str, ...]) -> bool:
        self._learned_efforts[model] = levels
        callback = self._effort_persistence
        if not callable(callback):
            return True
        try:
            return bool(callback(model, levels))
        except Exception:
            return False

    def close(self) -> None:
        """Hermes' client lifecycle calls ``close()`` on every client it holds."""
        self.is_closed = True

    # ── credential / headers ──────────────────────────────────────────────

    def _key(self) -> str:
        key = self._api_key or resolve_api_key(self._settings)
        if key and env_key_allowed(self._settings):
            fingerprint = _credential_fingerprint(key)
            with _EXHAUSTED_VIBE_CREDENTIALS_LOCK:
                exhausted = fingerprint in _EXHAUSTED_VIBE_CREDENTIALS
            fallback_key = os.getenv(ENV_KEY, "").strip() if exhausted else ""
            if fallback_key and fallback_key != key:
                return fallback_key
        if not key:
            raise VibeAuthError(MISSING_KEY_HINT)
        return key

    # Hermes reads ``client.api_key`` on any client it holds — vision, accounting,
    # error classification, async rebuild, turn recovery (which also assigns it).
    # Without this the vision tool died with "'VibeClient' object has no attribute
    # 'api_key'" before sending a request.
    @property
    def api_key(self) -> str:
        try:
            return self._key()
        except VibeAuthError:
            return ""

    @api_key.setter
    def api_key(self, value: str | None) -> None:
        self._api_key = value

    def _headers(self, *, stream: bool) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._key()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "User-Agent": user_agent(),
            "x-affinity": self.session_id,
        }

    # ── request ───────────────────────────────────────────────────────────

    def _payload(self, *, model, messages, tools, tool_choice, stream, temperature, reasoning_effort, extra) -> dict[str, Any]:
        supported = self.supported_efforts(model)
        if supported is None:
            supported = self._learned_efforts.get(model)
        payload: dict[str, Any] = {
            "model": model,
            "messages": [_wire_message(message) for message in (messages or [])],
            "stream": bool(stream),
            "metadata": attribution_metadata(self.session_id),
        }
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if temperature is not None:
            payload["temperature"] = temperature
        if reasoning_effort and supported != ():
            payload["reasoning_effort"] = clamp_effort(reasoning_effort, supported)
        for key in ("max_tokens", "top_p", "stop", "random_seed", "response_format", "presence_penalty", "frequency_penalty"):
            if extra.get(key) is not None:
                payload[key] = extra[key]
        return payload

    def _open(self, payload: dict[str, Any], *, stream: bool, timeout: Any) -> Any:
        url = f"{self.base_url}/chat/completions"
        attempt = 0
        while True:
            attempt += 1
            request = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=self._headers(stream=stream),
                method="POST",
            )
            try:
                return urllib.request.urlopen(request, timeout=_effective_timeout(timeout, self.timeout))
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                exc.close()
                if (
                    exc.code == 402
                    and env_key_allowed(self._settings)
                    and _is_vibe_budget_exhausted(body)
                ):
                    fallback_key = os.getenv(ENV_KEY, "").strip()
                    authorization = request.get_header("Authorization") or ""
                    sent_key = authorization[7:] if authorization.startswith("Bearer ") else ""
                    if fallback_key and sent_key and fallback_key != sent_key:
                        with _EXHAUSTED_VIBE_CREDENTIALS_LOCK:
                            _EXHAUSTED_VIBE_CREDENTIALS.add(_credential_fingerprint(sent_key))
                        self._api_key = fallback_key
                        attempt = 0  # Do not spend the fallback key's 400/429/network retry budget.
                        continue
                if exc.code == 401:
                    raise VibeAuthError(
                        f"Mistral rejected the credential (401). {MISSING_KEY_HINT} {body[:300]}",
                        status=401, body=body,
                    ) from exc
                # A model rejects levels it does not know (400, "supported values: [...]").
                # Learn the vocabulary, clamp to the nearest weaker level, and retry once.
                if exc.code == 400 and attempt == 1:
                    supported = parse_supported_efforts(body)
                    model = str(payload.get("model") or "")
                    if "reasoning_effort is not enabled" in body and payload.pop("reasoning_effort", None):
                        self._remember_efforts(model, ())
                        continue
                    if supported and model:
                        self._remember_efforts(model, supported)
                        current = payload.get("reasoning_effort")
                        clamped = clamp_effort(current, supported)
                        if clamped != current:
                            payload["reasoning_effort"] = clamped
                            continue
                if exc.code in _RETRY_STATUSES and attempt <= _MAX_RETRIES:
                    time.sleep(_retry_delay(exc.headers, attempt))
                    continue
                raise VibeAPIError(f"Mistral API error {exc.code}: {body[:500]}", status=exc.code, body=body) from exc
            except urllib.error.URLError as exc:
                if attempt <= _MAX_RETRIES:
                    time.sleep(_retry_delay(None, attempt))
                    continue
                raise VibeAPIError(f"Could not reach Mistral API at {url}: {exc.reason}") from exc

    # ── responses ─────────────────────────────────────────────────────────

    def _create_chat_completion(
        self,
        *,
        model: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        stream: bool = False,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        timeout: Any = None,
        **extra: Any,
    ) -> Any:
        payload = self._payload(
            model=model, messages=messages, tools=tools, tool_choice=tool_choice,
            stream=stream, temperature=temperature, reasoning_effort=reasoning_effort, extra=extra,
        )
        if stream:
            return self._stream(payload, timeout=timeout)
        return self._complete(payload, timeout=timeout)

    def _complete(self, payload: dict[str, Any], *, timeout: Any) -> SimpleNamespace:
        response = self._open(payload, stream=False, timeout=timeout)
        with response:
            obj = json.loads(response.read().decode("utf-8", "replace"))
        if obj.get("error"):
            raise VibeAPIError(f"Mistral API error: {obj['error']}")
        choice = (obj.get("choices") or [{}])[0] if isinstance(obj.get("choices"), list) else {}
        message = choice.get("message") or {}
        tool_calls = None
        if message.get("tool_calls"):
            tool_calls = [
                SimpleNamespace(
                    id=call.get("id") or f"call_{index}",
                    type=call.get("type", "function"),
                    function=SimpleNamespace(
                        name=(call.get("function") or {}).get("name"),
                        arguments=(call.get("function") or {}).get("arguments") or "{}",
                    ),
                )
                for index, call in enumerate(message["tool_calls"])
                if isinstance(call, dict)
            ] or None
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        content, thinking = _split_content(message.get("content"))
        reasoning = reasoning or thinking
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=content,
                        tool_calls=tool_calls,
                        reasoning=reasoning,
                        reasoning_content=reasoning,
                        reasoning_details=None,
                    ),
                    finish_reason=choice.get("finish_reason") or ("tool_calls" if tool_calls else "stop"),
                )
            ],
            usage=_usage_from_wire(obj.get("usage")),
            model=obj.get("model") or payload.get("model"),
        )

    def _stream(self, payload: dict[str, Any], *, timeout: Any) -> Iterator[SimpleNamespace]:
        response = self._open(payload, stream=True, timeout=timeout)
        return self._iter_chunks(response)

    @staticmethod
    def _iter_chunks(response: Any) -> Iterator[SimpleNamespace]:
        saw_done = False
        saw_finish = False
        try:
            for raw in response:
                line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
                line = line.strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    saw_done = True
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if obj.get("error"):
                    raise VibeAPIError(f"Mistral stream error: {obj['error']}")
                chunk = _chunk_from_wire(obj)
                if any(choice.finish_reason for choice in chunk.choices):
                    saw_finish = True
                yield chunk
        finally:
            try:
                response.close()
            except Exception:
                pass
        if not saw_done and not saw_finish:
            raise VibeAPIError("Mistral stream ended before completion (no finish_reason, no [DONE]).")

    # ── models ────────────────────────────────────────────────────────────

    def model_catalog(self, *, timeout: float = 15.0, refresh: bool = False) -> list[dict[str, Any]]:
        """The account's live ``/v1/models`` rows, cached for a minute.

        Each row carries ``capabilities`` (``completion_chat``, ``function_calling``,
        ``reasoning``, ``vision``), ``max_context_length``, ``aliases`` and
        ``deprecation`` — enough to filter the picker and annotate it without guessing.
        """
        now = time.monotonic()
        if not refresh and self._catalog and now - self._catalog_at < _CATALOG_TTL_SECONDS:
            return list(self._catalog)
        request = urllib.request.Request(
            f"{self.base_url}/models",
            headers={
                "Authorization": f"Bearer {self._key()}",
                "User-Agent": user_agent(),
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                obj = json.loads(response.read().decode("utf-8", "replace"))
        except Exception:
            return []
        data = obj.get("data") if isinstance(obj, dict) else None
        if not isinstance(data, list):
            return []
        rows = list(data)
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                return []
            model = row.get("id")
            if not isinstance(model, str) or not model.strip() or model.strip() in seen:
                return []
            seen.add(model.strip())
            capabilities = row.get("capabilities")
            if capabilities is not None and not isinstance(capabilities, dict):
                return []
        for row in rows:
            published = row.get("reasoning_efforts")
            if isinstance(published, (list, tuple)):
                normalized = [level for level in EFFORT_LADDER if level in {
                    str(item).strip().lower() for item in published
                }]
                row["reasoning_efforts"] = normalized
        if rows:
            self._catalog, self._catalog_at = rows, now
        return rows

    def list_models(self, *, timeout: float = 15.0, chat_only: bool = True) -> list[str]:
        """Model ids the picker offers: chat models only, unless ``chat_only=False``.

        ``/v1/models`` also lists embeddings, OCR, TTS and transcription models; offering
        those in the picker only produces a 400 on the first turn.
        """
        rows = self.model_catalog(timeout=timeout)
        ids: list[str] = []
        for row in rows:
            if chat_only and _capabilities(row).get("completion_chat") is False:
                continue
            ids.append(str(row["id"]))
        return ids

    def model_notes(self, *, timeout: float = 15.0) -> dict[str, str]:
        """One short annotation per model for the setup picker: context, vision, reasoning."""
        notes: dict[str, str] = {}
        for row in self.model_catalog(timeout=timeout):
            capabilities = _capabilities(row)
            parts: list[str] = []
            context = row.get("max_context_length")
            if isinstance(context, int) and context > 0:
                parts.append(f"{context // 1000}k ctx" if context < 1_000_000 else f"{context // 1_000_000}M ctx")
            if capabilities.get("vision"):
                parts.append("vision")
            if capabilities.get("reasoning"):
                parts.append("reasoning")
            if row.get("deprecation"):
                parts.append("deprecated")
            if parts:
                notes[str(row["id"])] = " · ".join(parts)
        return notes
