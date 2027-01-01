"""Mistral Vibe image-generation backend for Hermes' ``image_generate`` tool.

Loaded by the root ``hermes-vibe`` plugin's ``register(ctx)``. Mistral has no
standalone image endpoint; generation runs through the built-in
``image_generation`` tool on the Conversations API. The provider downloads the
returned ``tool_file`` ids from the Files API and saves them through Hermes'
generated-image cache helpers.

The root plugin injects its already-loaded ``vibe_client`` module so credentials,
attribution headers/metadata and the base URL stay identical to the model
provider. This module deliberately imports nothing from the root module.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    normalize_reference_images,
    resolve_aspect_ratio,
    save_b64_image,
    success_response,
)

PROVIDER_NAME = "vibe"
DISPLAY_NAME = "Mistral Vibe"
DEFAULT_MODEL = "mistral-medium-latest"
MODEL_CATALOG: dict[str, dict[str, Any]] = {
    DEFAULT_MODEL: {
        "display": "Mistral Medium (Image Generation)",
        "strengths": "Image generation via Mistral's image_generation tool",
    },
}
ENV_IMAGE_MODEL = "VIBE_IMAGE_MODEL"
ENV_IMAGE_BASE_URL = "VIBE_IMAGE_BASE_URL"
ENV_FALLBACK_KEY = "MISTRAL_API_KEY"
MAX_SOURCE_IMAGES = 4
MAX_SOURCE_BYTES = 25 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_JSON_BYTES = 10 * 1024 * 1024
CONVERSATION_TIMEOUT = 180.0
DOWNLOAD_TIMEOUT = 60.0
ORIENTATION_INSTRUCTIONS = {
    "landscape": "Image orientation: landscape (16:9 wide).",
    "square": "Image orientation: square (1:1).",
    "portrait": "Image orientation: portrait (9:16 tall).",
}
_ALLOWED_IMAGE_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}


class _ImageGenError(Exception):
    """Expected failure with a Hermes ``error_type`` and optional HTTP context."""

    def __init__(
        self,
        message: str,
        error_type: str = "provider_error",
        *,
        status: Optional[int] = None,
        body: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.status = status
        self.body = body


def _truncate(text: str, limit: int = 500) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


_ERROR_UI_MAX_CHARS = 680


def _normalize_error_message(message: Any, limit: int = _ERROR_UI_MAX_CHARS) -> str:
    """One concise paragraph that survives the desktop tool row unclipped.

    The desktop error row clips at 700 chars / 12 lines; staying below that
    keeps the visible summary identical to the text Hermes carries in the
    result, so the raw result-field block is not rendered beneath it.
    """
    text = " ".join(str(message or "").split())
    if len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    if text and text[-1] not in ".!?":
        text += "."
    return text


def _limit_label(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"{max_bytes // (1024 * 1024)} MB"
    if max_bytes >= 1024 and max_bytes % 1024 == 0:
        return f"{max_bytes // 1024} KB"
    return f"{max_bytes} bytes"


def _http_error_copy(status: int, detail: str, *, resource: str) -> tuple[str, str]:
    detail = _truncate(detail or "no error details were returned", 300).rstrip(".")
    if status in (401, 403):
        return (
            f"Mistral rejected the Vibe/Mistral credential while handling the {resource} "
            f"(HTTP {status}): {detail}. Check the API key or sign in again with "
            "`hermes auth add vibe`.",
            "auth_error",
        )
    if status == 402:
        return (
            f"Mistral could not charge for the {resource} (HTTP 402): {detail}. "
            "Check your Mistral billing or top up your plan.",
            "provider_error",
        )
    if status == 429:
        return (
            f"Mistral rate-limited the {resource} (HTTP 429): {detail}. "
            "Wait a moment and try again.",
            "provider_error",
        )
    if status in (400, 422):
        return (
            f"Mistral rejected the {resource} (HTTP {status}): {detail}. "
            "Check the prompt and model, then try again.",
            "provider_error",
        )
    if status == 404:
        return (
            f"Mistral returned HTTP 404 for the {resource}: {detail}. "
            "Check the configured model and API base URL.",
            "provider_error",
        )
    if status >= 500:
        return (
            f"Mistral's service returned HTTP {status} while handling the {resource}: "
            f"{detail}. Try again in a moment.",
            "provider_error",
        )
    return (
        f"Mistral failed to handle the {resource} (HTTP {status}): {detail}.",
        "provider_error",
    )


def _open_url(request: urllib.request.Request, timeout: float) -> Any:
    """Small seam so tests can fake timeouts/connection failures."""
    return urllib.request.urlopen(request, timeout=timeout)


def _read_bounded(
    response: Any, max_bytes: int, error_type: str, label: str = "Mistral"
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise _ImageGenError(
                f"{label} response exceeds the {_limit_label(max_bytes)} limit",
                error_type,
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _http_request(
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]],
    data: Optional[bytes],
    timeout: float,
    max_bytes: int,
    label: str,
    oversized_error_type: str = "provider_error",
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        response = _open_url(request, timeout)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(1024 * 1024)
        except Exception:
            raw = b""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return int(exc.code), dict(exc.headers.items()), raw
    except (socket.timeout, TimeoutError) as exc:
        raise _ImageGenError(
            f"{label} timed out after {timeout:g}s. Check your connection and try again.",
            "timeout",
        ) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise _ImageGenError(
                f"{label} timed out after {timeout:g}s. Check your connection and try again.",
                "timeout",
            ) from exc
        raise _ImageGenError(
            f"{label} connection error: {_truncate(str(reason), 240)}. "
            "Check your connection and try again.",
            "connection_error",
        ) from exc
    except OSError as exc:
        raise _ImageGenError(
            f"{label} connection error: {_truncate(str(exc), 240)}. "
            "Check your connection and try again.",
            "connection_error",
        ) from exc
    try:
        with response:
            raw = _read_bounded(response, max_bytes, oversized_error_type, label)
            return int(getattr(response, "status", 200)), dict(response.headers.items()), raw
    except _ImageGenError:
        raise
    except (socket.timeout, TimeoutError) as exc:
        raise _ImageGenError(
            f"{label} timed out after {timeout:g}s. Check your connection and try again.",
            "timeout",
        ) from exc
    except OSError as exc:
        raise _ImageGenError(
            f"{label} connection error: {_truncate(str(exc), 240)}. "
            "Check your connection and try again.",
            "connection_error",
        ) from exc


def _error_message(raw: bytes | str) -> str:
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    try:
        parsed = json.loads(text)
    except Exception:
        return _truncate(text)
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            for key in ("message", "detail", "type"):
                value = error.get(key)
                if isinstance(value, str) and value.strip():
                    return _truncate(value)
            return "Mistral did not provide an error message"
        if isinstance(error, str) and error.strip():
            return _truncate(error)
        for key in ("message", "detail", "type"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return _truncate(value)
        return "Mistral did not provide an error message"
    if isinstance(parsed, str) and parsed.strip():
        return _truncate(parsed)
    if not isinstance(parsed, (int, float, bool)) and parsed is not None:
        return "Mistral returned an unexpected error body"
    return _truncate(text)


def _request_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    status, _headers, raw = _http_request(
        "POST",
        url,
        headers=headers,
        data=data,
        timeout=timeout,
        max_bytes=MAX_JSON_BYTES,
        label="Mistral image generation",
    )
    text = raw.decode("utf-8", "replace")
    if status < 200 or status >= 300:
        message, error_type = _http_error_copy(
            status, _error_message(raw), resource="image request"
        )
        raise _ImageGenError(
            message,
            error_type,
            status=status,
            body=text,
        )
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        raise _ImageGenError(
            "Mistral returned invalid JSON for the image request. "
            "Try again; if it keeps happening, check Mistral's status page.",
            "provider_error",
            status=status,
            body=text,
        )
    if not isinstance(parsed, dict):
        raise _ImageGenError(
            "Mistral returned an unexpected response shape for the image request. "
            "Try again; if it keeps happening, check Mistral's status page.",
            "provider_error",
            status=status,
            body=text,
        )
    return parsed


def _request_bytes(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
    error_type: str,
    label: str,
) -> tuple[bytes, dict[str, str]]:
    status, response_headers, raw = _http_request(
        "GET",
        url,
        headers=headers,
        data=None,
        timeout=timeout,
        max_bytes=max_bytes,
        label=label,
        oversized_error_type=error_type,
    )
    if status < 200 or status >= 300:
        resource = label.strip()
        if resource.lower().startswith("mistral "):
            resource = resource[len("Mistral ") :]
        message, _status_error_type = _http_error_copy(
            status,
            _error_message(raw),
            resource=(resource or "request").lower(),
        )
        raise _ImageGenError(
            message,
            error_type,
            status=status,
            body=raw.decode("utf-8", "replace"),
        )
    return raw, response_headers


def _image_gen_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
    except Exception:
        return {}
    section = config.get("image_gen") if isinstance(config, dict) else None
    return section if isinstance(section, dict) else {}


def resolve_model(
    explicit: Optional[str] = None,
    *,
    config: Optional[dict[str, Any]] = None,
    env: Optional[dict[str, str]] = None,
) -> str:
    """Scoped config → env → known explicit → known top-level → default.

    Provider-scoped values and the env var pass through verbatim; top-level
    ``image_gen.model`` is only accepted when it names one of this provider's
    catalog ids because it may belong to another image provider.
    """
    config = _image_gen_config() if config is None else config
    if not isinstance(config, dict):
        config = {}
    env_map = os.environ if env is None else env

    scoped = config.get("vibe")
    if isinstance(scoped, dict):
        value = scoped.get("model")
        if isinstance(value, str) and value.strip():
            return value.strip()

    env_value = env_map.get(ENV_IMAGE_MODEL) if hasattr(env_map, "get") else None
    if isinstance(env_value, str) and env_value.strip():
        return env_value.strip()

    if isinstance(explicit, str) and explicit.strip() in MODEL_CATALOG:
        return explicit.strip()

    top = config.get("model")
    if isinstance(top, str) and top.strip() in MODEL_CATALOG:
        return top.strip()

    return DEFAULT_MODEL


def orientation_instruction(aspect_ratio: str) -> str:
    return ORIENTATION_INSTRUCTIONS.get(resolve_aspect_ratio(aspect_ratio), ORIENTATION_INSTRUCTIONS["landscape"])


def effective_prompt(prompt: str, aspect_ratio: str) -> str:
    return f"{prompt.strip()}\n\n{orientation_instruction(aspect_ratio)}"


def collect_source_images(
    image_url: Optional[str],
    reference_image_urls: Optional[list[str]],
    *,
    limit: int = MAX_SOURCE_IMAGES,
) -> list[str]:
    sources: list[str] = []
    if isinstance(image_url, str) and image_url.strip():
        sources.append(image_url.strip())
    sources.extend(normalize_reference_images(reference_image_urls) or [])
    return sources[:limit]


def _sniff_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _mime_from_name(name: str) -> str:
    extension = os.path.splitext(str(name or ""))[1].lower().lstrip(".")
    return {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "gif": "image/gif",
    }.get(extension, "")


def load_source_image(
    source: str,
    *,
    user_agent: str = "Hermes-Agent",
    timeout: Optional[float] = None,
    max_bytes: Optional[int] = None,
) -> dict[str, str]:
    """Convert one edit/reference source into a Mistral ``ImageURLChunk``."""
    timeout = DOWNLOAD_TIMEOUT if timeout is None else timeout
    max_bytes = MAX_SOURCE_BYTES if max_bytes is None else max_bytes
    source = str(source or "").strip()
    if not source:
        raise _ImageGenError("Image source is empty", "invalid_input")
    lower = source.lower()

    if lower.startswith("data:"):
        header, separator, payload = source.partition(",")
        if not separator or ";base64" not in header.lower():
            raise _ImageGenError("Image data URL must be base64-encoded", "invalid_input")
        mime = header[5:].split(";", 1)[0].strip().lower()
        if mime not in _ALLOWED_IMAGE_TYPES:
            raise _ImageGenError(f"Unsupported image data URL type: {mime or 'unknown'}", "invalid_input")
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception as exc:
            raise _ImageGenError(f"Invalid base64 image data URL: {exc}", "invalid_input") from exc
        if not raw:
            raise _ImageGenError("Image data URL is empty", "invalid_input")
        if len(raw) > max_bytes:
            raise _ImageGenError(
                f"Image data URL exceeds the {max_bytes} byte limit", "invalid_input"
            )
        return {"type": "image_url", "image_url": source}

    if lower.startswith(("http://", "https://")):
        headers = {"User-Agent": user_agent or "Hermes-Agent", "Accept": "image/*,*/*;q=0.8"}
        try:
            raw, response_headers = _request_bytes(
                source,
                headers=headers,
                timeout=timeout,
                max_bytes=max_bytes,
                error_type="invalid_input",
                label="Source image",
            )
        except _ImageGenError as exc:
            raise _ImageGenError(f"Could not fetch source image {source}: {exc.message}", "invalid_input") from exc
        if not raw:
            raise _ImageGenError(f"Source image {source} returned 0 bytes", "invalid_input")
        content_type = ""
        for key, value in response_headers.items():
            if key.lower() == "content-type":
                content_type = str(value).split(";", 1)[0].strip().lower()
                break
        mime = _sniff_image_mime(raw) or (content_type if content_type in _ALLOWED_IMAGE_TYPES else "")
        if not mime:
            raise _ImageGenError(
                f"Source image {source} has unsupported content type: {content_type or 'unknown'}",
                "invalid_input",
            )
        encoded = base64.b64encode(raw).decode("ascii")
        return {"type": "image_url", "image_url": f"data:{mime};base64,{encoded}"}

    path = Path(os.path.expanduser(source))
    if not path.is_file():
        raise _ImageGenError(f"Source image file not found: {source}", "invalid_input")
    try:
        size = path.stat().st_size
        if size > max_bytes:
            raise _ImageGenError(
                f"Source image {source} exceeds the {max_bytes} byte limit", "invalid_input"
            )
        raw = path.read_bytes()
    except _ImageGenError:
        raise
    except OSError as exc:
        raise _ImageGenError(f"Could not read source image {source}: {exc}", "invalid_input") from exc
    if not raw:
        raise _ImageGenError(f"Source image {source} is empty", "invalid_input")
    mime = _mime_from_name(path.name) or _sniff_image_mime(raw)
    if not mime:
        raise _ImageGenError(
            f"Source image {source} has an unsupported file type", "invalid_input"
        )
    encoded = base64.b64encode(raw).decode("ascii")
    return {"type": "image_url", "image_url": f"data:{mime};base64,{encoded}"}


def build_conversation_payload(
    prompt: str,
    aspect_ratio: str = DEFAULT_ASPECT_RATIO,
    *,
    model: str = DEFAULT_MODEL,
    image_chunks: Optional[list[dict[str, Any]]] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    aspect = resolve_aspect_ratio(aspect_ratio)
    content: list[dict[str, Any]] = [
        {"type": "text", "text": effective_prompt(prompt, aspect)}
    ]
    content.extend(image_chunks or [])
    payload: dict[str, Any] = {
        "model": model,
        "tools": [{"type": "image_generation"}],
        "inputs": [{"role": "user", "content": content}],
        "store": False,
    }
    if metadata:
        payload["metadata"] = metadata
    return payload


def extract_tool_files(outputs: Any) -> list[dict[str, str]]:
    files: list[dict[str, str]] = []
    seen: set[str] = set()
    if not isinstance(outputs, list):
        return files
    for output in outputs:
        if not isinstance(output, dict) or output.get("type") != "message.output":
            continue
        content = output.get("content")
        if not isinstance(content, list):
            continue
        for chunk in content:
            if not isinstance(chunk, dict) or chunk.get("type") != "tool_file":
                continue
            file_type = str(chunk.get("file_type") or "").strip().lower().lstrip(".")
            tool = chunk.get("tool")
            if tool != "image_generation" and file_type not in _ALLOWED_EXTENSIONS:
                continue
            file_id = chunk.get("file_id")
            if not isinstance(file_id, str) or not file_id.strip():
                continue
            file_id = file_id.strip()
            if file_id in seen:
                continue
            seen.add(file_id)
            files.append(
                {
                    "file_id": file_id,
                    "file_type": file_type or "png",
                    "file_name": str(chunk.get("file_name") or ""),
                }
            )
    return files


def extract_text(outputs: Any) -> str:
    parts: list[str] = []
    if not isinstance(outputs, list):
        return ""
    for output in outputs:
        if not isinstance(output, dict) or output.get("type") != "message.output":
            continue
        content = output.get("content")
        if not isinstance(content, list):
            continue
        for chunk in content:
            if isinstance(chunk, dict) and chunk.get("type") == "text":
                text = chunk.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
    return " ".join(parts)


def extension_for(file_type_or_name: Any, data: bytes) -> str:
    value = str(file_type_or_name or "").strip().lower()
    if value.startswith("image/"):
        value = value.split("/", 1)[1]
    if value == "jpeg":
        value = "jpg"
    if value in {"png", "jpg", "webp", "gif"}:
        return value
    sniffed = _sniff_image_mime(data)
    return _ALLOWED_IMAGE_TYPES.get(sniffed, "png")


def _client_attr(client: Any, name: str, default: Any = None) -> Any:
    return getattr(client, name, default)


def _client_settings(client: Any) -> dict[str, Any]:
    loader = _client_attr(client, "plugin_settings")
    if callable(loader):
        try:
            settings = loader()
        except Exception:
            settings = {}
        return settings if isinstance(settings, dict) else {}
    return {}


def _resolve_api_key(client: Any, settings: dict[str, Any]) -> str:
    resolver = _client_attr(client, "resolve_api_key")
    if not callable(resolver):
        return ""
    try:
        return str(resolver(settings) or "").strip()
    except TypeError:
        try:
            return str(resolver() or "").strip()
        except Exception:
            return ""
    except Exception:
        return ""


def _env_key_allowed(client: Any, settings: dict[str, Any]) -> bool:
    checker = _client_attr(client, "env_key_allowed")
    if not callable(checker):
        return True
    try:
        return bool(checker(settings))
    except TypeError:
        try:
            return bool(checker())
        except Exception:
            return True
    except Exception:
        return True


def _fallback_api_key(client: Any) -> str:
    env_name = str(_client_attr(client, "ENV_KEY", ENV_FALLBACK_KEY) or ENV_FALLBACK_KEY)
    return os.getenv(env_name, "").strip()


def _is_budget_error(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("type") == "billing_vibe_budget_exhausted":
        return True
    code = str(value.get("code") or "").strip()
    if code in ("3304", "2304"):
        return True
    message = str(value.get("message") or "").lower()
    if "included vibe usage is used up" in message or "vibe usage is used up" in message:
        return True
    return False


def _budget_exhausted(client: Any, body: str) -> bool:
    checker = _client_attr(client, "_is_vibe_budget_exhausted")
    if callable(checker):
        try:
            if bool(checker(body)):
                return True
        except Exception:
            pass
    try:
        parsed = json.loads(body)
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    return _is_budget_error(parsed) or _is_budget_error(parsed.get("error"))


def _quota_exhausted_message(exc: _ImageGenError, *, fallback: str) -> str:
    detail = _error_message(exc.body) if exc.body else _truncate(exc.message, 300)
    if detail.lower().startswith("mistral image generation failed"):
        detail = detail.split(":", 1)[-1].strip()
    detail = detail.rstrip(".")
    if fallback == "both":
        return (
            f"Image generation failed: Mistral's plan quota is exhausted (HTTP 402: {detail}). "
            "Both the Vibe credential and MISTRAL_API_KEY received the same Vibe-usage error, "
            "so switching keys or retrying will not work. Wait for the Vibe usage to reset "
            "(time shown above) or enable pay-as-you-go in the Mistral console."
        )
    if fallback == "disabled":
        reason = "MISTRAL_API_KEY fallback is disabled (env_key_fallback=false)."
    elif fallback == "missing":
        reason = "MISTRAL_API_KEY is not set, so there is no fallback key."
    else:
        reason = "No different MISTRAL_API_KEY fallback is available."
    return (
        f"Image generation failed: Mistral's plan quota is exhausted (HTTP 402: {detail}). "
        f"{reason} Image generation will keep failing until the Vibe usage resets "
        "(time shown above) or pay-as-you-go is enabled in the Mistral console."
    )


def _is_native_key(client: Any, settings: dict[str, Any], key: str) -> bool:
    """Whether ``key`` is a Vibe credential (so Vibe attribution applies)."""
    getter = _client_attr(client, "vibe_native_key")
    if not callable(getter):
        return True
    try:
        native = getter(settings)
    except TypeError:
        try:
            native = getter()
        except Exception:
            return True
    except Exception:
        return True
    if not isinstance(native, str) or not native.strip():
        return False
    return native.strip() == key


def _base_url(client: Any) -> str:
    override = os.environ.get(ENV_IMAGE_BASE_URL, "").strip()
    base = override or str(_client_attr(client, "DEFAULT_BASE_URL", "https://api.mistral.ai/v1"))
    return base.rstrip("/")


def _user_agent(client: Any) -> str:
    getter = _client_attr(client, "user_agent")
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:
            pass
    return "mistral-client-python/Mistral-Vibe/0.0.0"


def _attribution_metadata(client: Any, session_id: str) -> Optional[dict[str, Any]]:
    builder = _client_attr(client, "attribution_metadata")
    if not callable(builder):
        return None
    try:
        metadata = builder(session_id)
    except TypeError:
        try:
            metadata = builder(session_id=session_id)
        except Exception:
            return None
    except Exception:
        return None
    return metadata if isinstance(metadata, dict) else None


def _request_headers(
    client: Any, key: str, session_id: str, *, json_body: bool = True
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {key}",
        "User-Agent": _user_agent(client),
        "x-affinity": session_id,
    }
    if json_body:
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
    else:
        headers["Accept"] = "*/*"
    return headers


def download_file(
    base_url: str,
    file_id: str,
    *,
    headers: dict[str, str],
    timeout: Optional[float] = None,
    max_bytes: Optional[int] = None,
) -> bytes:
    timeout = DOWNLOAD_TIMEOUT if timeout is None else timeout
    max_bytes = MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    quoted = urllib.parse.quote(file_id, safe="")
    raw, _headers = _request_bytes(
        f"{base_url}/files/{quoted}/content",
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
        error_type="provider_error",
        label="Mistral file download",
    )
    if not raw:
        raise _ImageGenError(
            f"Mistral returned an empty image file (0 bytes, file id {file_id}). Try again.",
            "empty_response",
        )
    return raw


class VibeImageGenProvider(ImageGenProvider):
    """Mistral/Vibe backend for Hermes' ``image_generate`` tool."""

    def __init__(self, client_module: Any) -> None:
        self._client = client_module
        self._session_id = str(uuid.uuid4())

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    @property
    def display_name(self) -> str:
        return DISPLAY_NAME

    def list_models(self) -> list[dict[str, Any]]:
        return [{"id": model_id, **meta} for model_id, meta in MODEL_CATALOG.items()]

    def default_model(self) -> Optional[str]:
        return DEFAULT_MODEL

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": DISPLAY_NAME,
            "badge": "paid",
            "tag": "Image generation through Mistral's image_generation tool with Vibe credentials",
            "env_vars": [
                {
                    "key": "VIBE_API_KEY",
                    "prompt": "Mistral / Vibe API key",
                    "url": "https://console.mistral.ai/api-keys",
                    "aliases": ["MISTRAL_API_KEY"],
                }
            ],
        }

    def capabilities(self) -> dict[str, Any]:
        return {
            "modalities": ["text", "image"],
            "max_reference_images": MAX_SOURCE_IMAGES,
            "max_source_images": MAX_SOURCE_IMAGES,
        }

    def is_available(self) -> bool:
        try:
            settings = _client_settings(self._client)
            return bool(_resolve_api_key(self._client, settings))
        except Exception:
            return False

    def _post_conversation(
        self, base_url: str, payload: dict[str, Any], key: str
    ) -> dict[str, Any]:
        return _request_json(
            f"{base_url}/conversations",
            headers=_request_headers(self._client, key, self._session_id, json_body=True),
            payload=payload,
            timeout=CONVERSATION_TIMEOUT,
        )

    def _fallback_key_after_budget(
        self, settings: dict[str, Any], sent_key: str, exc: _ImageGenError
    ) -> str:
        if exc.status != 402 or not exc.body:
            return ""
        if not _budget_exhausted(self._client, exc.body):
            return ""
        if not _env_key_allowed(self._client, settings):
            return ""
        fallback = _fallback_api_key(self._client)
        return fallback if fallback and fallback != sent_key else ""

    def generate(
        self,
        prompt: str,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
        *,
        image_url: Optional[str] = None,
        reference_image_urls: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        aspect = resolve_aspect_ratio(aspect_ratio)
        prompt_text = prompt if isinstance(prompt, str) else ""
        try:
            model = resolve_model(kwargs.get("model"))
        except Exception:
            model = DEFAULT_MODEL

        def fail(message: str, error_type: str) -> dict[str, Any]:
            error = _normalize_error_message(message)
            result = error_response(
                error=error,
                error_type=error_type,
                provider=PROVIDER_NAME,
                model=model,
                prompt=prompt_text,
                aspect_ratio=aspect,
            )
            if isinstance(result, dict):
                # The desktop tool row uses `context` for its detail text and
                # dedups it against the error summary; matching the two keeps
                # a failed image call to one readable error paragraph instead
                # of appending the raw result-field block.
                result["context"] = error
            return result

        if not isinstance(prompt, str) or not prompt.strip():
            return fail(
                "Prompt is required and must be a non-empty string. Describe the image you want.",
                "invalid_input",
            )

        try:
            return self._generate(
                prompt,
                prompt_text,
                aspect,
                model,
                fail,
                image_url=image_url,
                reference_image_urls=reference_image_urls,
            )
        except Exception as exc:
            return fail(
                "Unexpected error while generating the image with Mistral Vibe: "
                f"{_truncate(str(exc), 200)}. Try again; if it keeps happening, "
                "check the Hermes logs.",
                "provider_error",
            )

    def _generate(
        self,
        prompt: str,
        prompt_text: str,
        aspect: str,
        model: str,
        fail: Any,
        *,
        image_url: Optional[str],
        reference_image_urls: Optional[list[str]],
    ) -> dict[str, Any]:
        settings = _client_settings(self._client)
        key = _resolve_api_key(self._client, settings)
        if not key:
            hint = _client_attr(
                self._client,
                "MISSING_KEY_HINT",
                "Set a Vibe/Mistral credential via the plugin settings, `hermes auth add vibe`, or MISTRAL_API_KEY.",
            )
            return fail(f"No Mistral/Vibe credentials found. {hint}", "auth_error")

        sources = collect_source_images(image_url, reference_image_urls)
        user_agent = _user_agent(self._client)
        image_chunks: list[dict[str, Any]] = []
        try:
            for source in sources:
                image_chunks.append(load_source_image(source, user_agent=user_agent))
        except _ImageGenError as exc:
            return fail(exc.message, "invalid_input")

        base_url = _base_url(self._client)
        metadata = (
            _attribution_metadata(self._client, self._session_id)
            if _is_native_key(self._client, settings, key)
            else None
        )
        payload = build_conversation_payload(
            prompt_text,
            aspect,
            model=model,
            image_chunks=image_chunks,
            metadata=metadata,
        )

        try:
            result = self._post_conversation(base_url, payload, key)
        except _ImageGenError as exc:
            fallback = self._fallback_key_after_budget(settings, key, exc)
            if not fallback:
                if exc.status == 402 and exc.body and _budget_exhausted(self._client, exc.body):
                    if not _env_key_allowed(self._client, settings):
                        reason = "disabled"
                    elif not _fallback_api_key(self._client):
                        reason = "missing"
                    else:
                        reason = "same"
                    return fail(
                        _quota_exhausted_message(exc, fallback=reason), exc.error_type
                    )
                return fail(exc.message, exc.error_type)
            key = fallback
            # Vibe's attribution metadata routes requests to the Vibe allowance,
            # even with the pay-as-you-go key; drop it on the fallback attempt.
            retry_payload = dict(payload)
            retry_payload.pop("metadata", None)
            try:
                result = self._post_conversation(base_url, retry_payload, key)
            except _ImageGenError as retry_exc:
                if (
                    retry_exc.status == 402
                    and retry_exc.body
                    and _budget_exhausted(self._client, retry_exc.body)
                ):
                    return fail(
                        _quota_exhausted_message(retry_exc, fallback="both"),
                        retry_exc.error_type,
                    )
                return fail(retry_exc.message, retry_exc.error_type)

        outputs = result.get("outputs")
        files = extract_tool_files(outputs)
        if not files:
            text = extract_text(outputs)
            if text:
                message = (
                    "Mistral did not return an image file for this request. "
                    f"Mistral said: {_truncate(text, 300)}"
                )
            else:
                message = (
                    "Mistral did not return an image file for this request. "
                    "Try rephrasing the prompt or retrying."
                )
            return fail(message, "empty_response")

        download_headers = _request_headers(self._client, key, self._session_id, json_body=False)
        saved: list[str] = []
        file_ids: list[str] = []
        for file_info in files:
            file_id = file_info["file_id"]
            try:
                raw = download_file(base_url, file_id, headers=download_headers)
            except _ImageGenError as exc:
                return fail(exc.message, exc.error_type)
            extension = extension_for(file_info.get("file_type") or file_info.get("file_name"), raw)
            try:
                path = save_b64_image(
                    base64.b64encode(raw).decode("ascii"), prefix="vibe", extension=extension
                )
            except Exception as exc:
                return fail(
                    "Generated the image, but could not save it to the Hermes cache: "
                    f"{_truncate(str(exc), 200)}",
                    "io_error",
                )
            saved.append(str(path))
            file_ids.append(file_id)

        extra: dict[str, Any] = {}
        conversation_id = result.get("conversation_id")
        if isinstance(conversation_id, str) and conversation_id:
            extra["mistral_conversation_id"] = conversation_id
        if file_ids:
            extra["mistral_file_ids"] = file_ids
        usage = result.get("usage")
        if isinstance(usage, dict):
            extra["usage"] = usage
        if len(saved) > 1:
            extra["all_images"] = saved

        return success_response(
            image=saved[0],
            model=model,
            prompt=prompt_text,
            aspect_ratio=aspect,
            provider=PROVIDER_NAME,
            modality="image" if sources else "text",
            extra=extra,
        )
