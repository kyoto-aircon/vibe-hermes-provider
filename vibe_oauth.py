"""Vibe's OIDC sign-in, run by the plugin and stored in Hermes' own auth store.

Stdlib only. Uses the same registration Vibe's CLI uses (issuer ``https://auth.mistral.ai``,
client id ``829da7e7-628f-4795-829a-8cca609c76d4``, audience ``https://api.mistral.ai``,
loopback redirect ``http://127.0.0.1:8766/callback``) so the token is a Vibe credential.
The ID token is the Bearer sent to the API — that is what Vibe's CLI sends for its OIDC
credential. Nothing here reads or writes Vibe's keyring or ``~/.vibe``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ISSUER = "https://auth.mistral.ai"
CLIENT_ID = "829da7e7-628f-4795-829a-8cca609c76d4"
AUDIENCE = "https://api.mistral.ai"
SCOPE = "openid offline_access email profile"
REDIRECT_URI = "http://127.0.0.1:8766/callback"
PROVIDER_ID = "vibe"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_EXPIRY_SKEW_SECONDS = 60.0

_discovery_cache: dict[str, dict[str, Any]] = {}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    """``(verifier, challenge)`` for PKCE S256."""
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def discover(issuer: str = ISSUER, *, timeout: float = 15.0) -> dict[str, Any]:
    """The issuer's OpenID configuration, cached per process."""
    if issuer in _discovery_cache:
        return _discovery_cache[issuer]
    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout) as response:
        metadata = json.loads(response.read().decode("utf-8", "replace"))
    if not isinstance(metadata, dict) or not metadata.get("token_endpoint"):
        raise RuntimeError(f"OIDC discovery at {url} returned no token_endpoint")
    _discovery_cache[issuer] = metadata
    return metadata


def authorization_url(
    *,
    state: str,
    challenge: str,
    authorize_endpoint: str | None = None,
    issuer: str = ISSUER,
    client_id: str = CLIENT_ID,
    redirect_uri: str = REDIRECT_URI,
    scope: str = SCOPE,
    audience: str = AUDIENCE,
) -> str:
    endpoint = authorize_endpoint or discover(issuer).get("authorization_endpoint")
    if not endpoint:
        raise RuntimeError("OIDC discovery returned no authorization_endpoint")
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "audience": audience,
        }
    )
    return f"{endpoint}?{query}"


def _post_form(url: str, fields: dict[str, str], *, timeout: float = 30.0) -> dict[str, Any]:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(body)
        except Exception:
            payload = {"error": "http_error", "error_description": body[:300]}
        payload["_status"] = exc.code
        return payload


def exchange_code(
    code: str,
    verifier: str,
    *,
    token_endpoint: str,
    client_id: str = CLIENT_ID,
    redirect_uri: str = REDIRECT_URI,
) -> dict[str, Any]:
    return _post_form(
        token_endpoint,
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
        },
    )


def device_authorize(
    *,
    device_endpoint: str,
    client_id: str = CLIENT_ID,
    scope: str = SCOPE,
    audience: str = AUDIENCE,
) -> dict[str, Any]:
    return _post_form(device_endpoint, {"client_id": client_id, "scope": scope, "audience": audience})


def poll_device_token(
    device: dict[str, Any],
    *,
    token_endpoint: str,
    client_id: str = CLIENT_ID,
    interval: float | None = None,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Poll until the user approves the device code, or raise on failure/timeout."""
    wait = float(interval if interval is not None else device.get("interval") or 5.0)
    deadline = time.monotonic() + float(device.get("expires_in") or timeout)
    while time.monotonic() < deadline:
        result = _post_form(
            token_endpoint,
            {"grant_type": DEVICE_GRANT, "device_code": device.get("device_code", ""), "client_id": client_id},
        )
        error = result.get("error")
        if not error:
            return result
        if error == "authorization_pending":
            time.sleep(wait)
            continue
        if error == "slow_down":
            wait += 5.0
            time.sleep(wait)
            continue
        raise RuntimeError(f"Vibe sign-in failed: {error}: {result.get('error_description', '')}".strip())
    raise TimeoutError("Timed out waiting for the Vibe sign-in to be approved.")


def refresh_tokens(refresh_token: str, *, token_endpoint: str, client_id: str = CLIENT_ID) -> dict[str, Any]:
    return _post_form(
        token_endpoint,
        {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
    )


# ── token store (Hermes-local) ────────────────────────────────────────────────


def _fallback_path() -> Path:
    home = os.getenv("HERMES_HOME", "").strip()
    if home:
        base = Path(home)
    elif sys.platform == "win32":
        base = Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "hermes"
    else:
        base = Path.home() / ".hermes"
    return base / "plugin-data" / "hermes-vibe" / "oauth.json"


def _read_fallback() -> dict[str, Any] | None:
    try:
        data = json.loads(_fallback_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("id_token") else None


def _write_fallback(tokens: dict[str, Any]) -> None:
    path = _fallback_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_tokens() -> dict[str, Any] | None:
    """The stored Vibe sign-in: Hermes' auth store first, then the plugin data file."""
    try:
        from hermes_cli.auth import get_provider_auth_state

        state = get_provider_auth_state(PROVIDER_ID)
        if isinstance(state, dict) and state.get("id_token"):
            return state
    except Exception:
        pass
    return _read_fallback()


def save_tokens(tokens: dict[str, Any]) -> None:
    """Store the sign-in in Hermes' auth store when available, else the plugin data file."""
    try:
        from hermes_cli.auth import _save_active_provider_state

        _save_active_provider_state(PROVIDER_ID, tokens)
        return
    except Exception:
        pass
    _write_fallback(tokens)


def clear_tokens() -> None:
    try:
        from hermes_cli.auth import clear_provider_auth

        clear_provider_auth(PROVIDER_ID)
    except Exception:
        pass
    try:
        _fallback_path().unlink()
    except OSError:
        pass


def _tokens_from_response(response: dict[str, Any], *, token_endpoint: str) -> dict[str, Any]:
    if response.get("error"):
        raise RuntimeError(f"Vibe sign-in failed: {response['error']}: {response.get('error_description', '')}".strip())
    expires_in = response.get("expires_in")
    tokens: dict[str, Any] = {
        "id_token": response.get("id_token") or "",
        "access_token": response.get("access_token") or "",
        "refresh_token": response.get("refresh_token") or "",
        "token_endpoint": token_endpoint,
        "issuer": ISSUER,
        "client_id": CLIENT_ID,
    }
    if isinstance(expires_in, (int, float)):
        tokens["expires_at"] = time.time() + float(expires_in)
    return tokens


def _expiring(tokens: dict[str, Any]) -> bool:
    expires_at = tokens.get("expires_at")
    if not isinstance(expires_at, (int, float)):
        return False
    return time.time() >= float(expires_at) - _EXPIRY_SKEW_SECONDS


def bearer_token(*, force_refresh: bool = False) -> str:
    """A valid Vibe Bearer token (the ID token), refreshed when expiring. "" when signed out."""
    tokens = load_tokens()
    if not tokens:
        return ""
    if force_refresh or _expiring(tokens):
        refresh = str(tokens.get("refresh_token") or "")
        endpoint = str(tokens.get("token_endpoint") or "")
        if not endpoint:
            try:
                endpoint = str(discover(str(tokens.get("issuer") or ISSUER)).get("token_endpoint") or "")
            except Exception:
                endpoint = ""
        if refresh and endpoint:
            try:
                refreshed = refresh_tokens(
                    refresh, token_endpoint=endpoint, client_id=str(tokens.get("client_id") or CLIENT_ID)
                )
                if not refreshed.get("error"):
                    merged = _tokens_from_response(refreshed, token_endpoint=endpoint)
                    if not merged["refresh_token"]:
                        merged["refresh_token"] = refresh
                    save_tokens(merged)
                    tokens = merged
            except Exception:
                pass
    return str(tokens.get("id_token") or tokens.get("access_token") or "")
