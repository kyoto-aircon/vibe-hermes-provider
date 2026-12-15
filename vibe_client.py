"""Minimal Mistral API client that speaks the way Vibe's CLI does.

Stdlib only. One request per Hermes model call, OpenAI-shaped in and out: Hermes keeps
its loop, tools, approvals and compaction; this module only carries the request to
Mistral with Vibe's credential and Vibe's attribution (the headers and ``metadata``
block captured from a real ``vibe -p`` request), and turns the SSE stream back into
OpenAI chunks.

Nothing here reads Vibe's keyring or ``~/.vibe``: the credential is Hermes-local (the
plugin's own API key setting, a Vibe OAuth sign-in stored in Hermes' auth store, or
``MISTRAL_API_KEY``).
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

DEFAULT_BASE_URL = "https://api.mistral.ai/v1"
DEFAULT_VIBE_VERSION = "3.2.3"
ENV_KEY = "MISTRAL_API_KEY"
PLUGIN_ID = "hermes-vibe"
MISSING_KEY_HINT = (
    "Set your Mistral API key (hermes config set plugins.entries.hermes-vibe.settings.api_key <key>), "
    "run 'hermes auth add vibe' to sign in, or export MISTRAL_API_KEY."
)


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


def resolve_api_key(settings: dict[str, Any] | None = None) -> str:
    """The Hermes-local credential: API key setting, then OAuth sign-in, then env."""
    settings = plugin_settings() if settings is None else settings
    key = str((settings or {}).get("api_key") or "").strip()
    if key:
        return key
    try:
        token = _sibling("vibe_oauth").bearer_token()
    except Exception:
        token = ""
    if token:
        return token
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
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create_chat_completion))
        self.is_closed = False

    # ── credential / headers ──────────────────────────────────────────────

    def _key(self) -> str:
        if self._api_key:
            return self._api_key
        key = resolve_api_key(self._settings)
        if not key:
            raise VibeAuthError(MISSING_KEY_HINT)
        return key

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
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        for key in ("max_tokens", "top_p", "stop", "random_seed", "response_format", "presence_penalty", "frequency_penalty"):
            if extra.get(key) is not None:
                payload[key] = extra[key]
        return payload

    def _open(self, payload: dict[str, Any], *, stream: bool, timeout: Any) -> Any:
        url = f"{self.base_url}/chat/completions"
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
            if exc.code == 401:
                raise VibeAuthError(
                    f"Mistral rejected the credential (401). {MISSING_KEY_HINT} {body[:300]}",
                    status=401, body=body,
                ) from exc
            raise VibeAPIError(f"Mistral API error {exc.code}: {body[:500]}", status=exc.code, body=body) from exc
        except urllib.error.URLError as exc:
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

    def list_models(self, *, timeout: float = 15.0) -> list[str]:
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
        return [str(m["id"]) for m in (obj.get("data") or []) if isinstance(m, dict) and m.get("id")]
