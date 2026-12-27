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
import http.server
import json
import os
import secrets
import sys
import threading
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
# auth.mistral.ai sits behind a WAF that answers 403 to urllib's default
# "Python-urllib/3.x" User-Agent, so every request names Vibe's client.
USER_AGENT = "mistral-client-python/Mistral-Vibe/3.2.3"

_discovery_cache: dict[str, dict[str, Any]] = {}


def _hermes_home() -> Path:
    """Hermes' own directory on this OS: HERMES_HOME, else %LOCALAPPDATA%\\hermes, else ~/.hermes."""
    home = os.getenv("HERMES_HOME", "").strip()
    if home:
        return Path(home)
    if sys.platform == "win32":
        return Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "hermes"
    return Path.home() / ".hermes"


def _log_callback(path: str) -> None:
    """Append every loopback request to a small log, so a failed sign-in can be read back."""
    try:
        logs = _hermes_home() / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / "vibe-oauth.log").open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {path}\n")
    except Exception:
        pass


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
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}),
        timeout=timeout,
    ) as response:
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
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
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
    return _hermes_home() / "plugin-data" / "hermes-vibe" / "oauth.json"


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


def save_tokens(tokens: dict[str, Any], *, activate: bool = True) -> None:
    """Store the sign-in in Hermes' auth store when available, else the plugin data file.

    ``activate=False`` for a background refresh: it renews a credential, it is not the user
    choosing this provider.
    """
    try:
        from hermes_cli import auth

        if activate:
            auth._save_active_provider_state(PROVIDER_ID, tokens)
        else:
            auth._persist_provider_state_to_store(PROVIDER_ID, tokens, auth._auth_file_path(), set_active=False)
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
                    save_tokens(merged, activate=False)
                    tokens = merged
            except Exception:
                pass
    return str(tokens.get("id_token") or tokens.get("access_token") or "")


class PKCELoginSession:
    """One in-flight browser sign-in: loopback listener + code exchange.

    Implements Hermes' ``PKCESession`` protocol (``auth_url``, ``expires_in``,
    ``poll_interval``, ``wait_for_callback``, ``submit_code``, ``close``) so the Desktop
    Accounts card can run the whole sign-in in-app.
    """

    expires_in = 600
    poll_interval = 2

    def __init__(
        self,
        *,
        authorize_endpoint: str | None = None,
        token_endpoint: str | None = None,
        redirect_uri: str = REDIRECT_URI,
        client_id: str = CLIENT_ID,
    ) -> None:
        self._verifier, challenge = pkce_pair()
        self._state = secrets.token_urlsafe(16)
        self._client_id = client_id
        self._redirect_uri = redirect_uri
        self._token_endpoint = token_endpoint or str(discover().get("token_endpoint") or "")
        self.auth_url = authorization_url(
            state=self._state, challenge=challenge, authorize_endpoint=authorize_endpoint,
            redirect_uri=redirect_uri, client_id=client_id,
        )
        self._result: dict[str, str] | None = None
        self._exchanged = False
        self._lock = threading.Lock()
        self._server: http.server.HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._start_listener()

    def _start_listener(self) -> None:
        parsed = urllib.parse.urlsplit(self._redirect_uri)
        host, port = parsed.hostname or "127.0.0.1", parsed.port or 8766
        session = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:  # noqa: N802
                parts = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parts.query)
                code = (query.get("code") or [""])[0]
                error = (query.get("error") or [""])[0]
                _log_callback(self.path)
                if not code and not error:
                    # A favicon or a bare /callback: not the redirect. Ignore it so it
                    # cannot be mistaken for the answer.
                    self.send_response(204)
                    self.end_headers()
                    return
                session._result = {
                    "code": code,
                    "state": (query.get("state") or [""])[0],
                    "error": error,
                }
                body = b"<html><body>Signed in to Vibe for Hermes. You can close this tab.</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        try:
            self._server = http.server.HTTPServer((host, port), Handler)
        except OSError:
            self._server = None  # port busy: the pasted-code path still works
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
        )
        self._thread.start()

    def _exchange(self, code: str) -> dict[str, Any]:
        with self._lock:
            if self._exchanged:
                raise RuntimeError("oauth_already_exchanged")
            self._exchanged = True
        result = exchange_code(
            code, self._verifier, token_endpoint=self._token_endpoint,
            client_id=self._client_id, redirect_uri=self._redirect_uri,
        )
        if result.get("error"):
            raise RuntimeError(
                f"Vibe sign-in failed: {result['error']}: {result.get('error_description', '')}".strip()
            )
        return result

    def wait_for_callback(self, *, cancelled: Any = None) -> dict[str, Any] | None:
        deadline = time.monotonic() + self.expires_in
        while time.monotonic() < deadline:
            if callable(cancelled) and cancelled():
                return None
            if self._result is not None:
                break
            time.sleep(0.2)
        else:
            raise TimeoutError("Timed out waiting for the Vibe sign-in callback.")
        result = self._result
        if result.get("error"):
            raise RuntimeError(f"Vibe sign-in failed: {result['error']}")
        if not result.get("code"):
            raise RuntimeError(f"Vibe sign-in returned no code (callback: {result}).")
        if result.get("state") and result["state"] != self._state:
            raise RuntimeError("Vibe sign-in state mismatch.")
        return self._exchange(result["code"])

    def submit_code(self, raw_code_or_url: str) -> dict[str, Any]:
        text = str(raw_code_or_url or "").strip()
        code = text
        if "code=" in text:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query)
            code = (query.get("code") or [""])[0]
        if not code:
            raise RuntimeError("No authorization code in the pasted value.")
        return self._exchange(code)

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass


# ── Vibe console sign-in: provisions the Vibe API key itself ──────────────────
#
# The other credential Vibe hands out. ``console.mistral.ai/api/vibe/sign-in``
# runs a poll-based PKCE flow (no loopback redirect, so it works from any machine)
# and exchanges the approval for the API key the Vibe CLI itself uses. That key is
# a different credential from the OIDC ID token above, and may sit in a different
# billing bucket, so the plugin supports both.

CONSOLE_BASE = "https://console.mistral.ai"


def _json_request(url: str, *, method: str = "GET", body: dict[str, Any] | None = None,
                  headers: dict[str, str] | None = None, timeout: float = 20.0) -> dict[str, Any]:
    merged = {"Accept": "application/json", "User-Agent": USER_AGENT}
    merged.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        merged["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=merged)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Vibe console sign-in HTTP {exc.code}: {text[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach {url}: {exc.reason}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"Vibe console sign-in returned an unexpected payload from {url}")
    return payload


def console_sign_in_start(*, timeout: float = 20.0) -> dict[str, Any]:
    """``POST /api/vibe/sign-in`` → ``{process_id, sign_in_url, poll_url, expires_at}``."""
    verifier, challenge = pkce_pair()
    started = _json_request(
        f"{CONSOLE_BASE}/api/vibe/sign-in",
        method="POST",
        body={"code_challenge": challenge, "code_challenge_method": "S256"},
        timeout=timeout,
    )
    for field in ("sign_in_url", "poll_url", "process_id"):
        if not started.get(field):
            raise RuntimeError(f"Vibe console sign-in returned no {field}")
    started["code_verifier"] = verifier
    return started


def console_sign_in_poll(poll_url: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """``GET <poll_url>`` → ``{status: pending|completed|denied, exchange_token}``."""
    return _json_request(poll_url, timeout=timeout)


def console_sign_in_exchange(process_id: str, exchange_token: str, code_verifier: str,
                             *, timeout: float = 20.0) -> str:
    """``POST /api/vibe/sign-in/<process_id>/exchange`` → the Vibe API key."""
    result = _json_request(
        f"{CONSOLE_BASE}/api/vibe/sign-in/{process_id}/exchange",
        method="POST",
        body={"exchange_token": exchange_token, "code_verifier": code_verifier},
        timeout=timeout,
    )
    key = str(result.get("api_key") or "").strip()
    if not key:
        raise RuntimeError("Vibe console sign-in returned no api_key")
    return key


def console_whoami(api_key: str, *, timeout: float = 20.0) -> dict[str, Any]:
    """``GET /api/vibe/whoami`` with the new key: the account it belongs to."""
    return _json_request(
        f"{CONSOLE_BASE}/api/vibe/whoami",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
    )


def console_login(*, on_url: Any = None, timeout: float = 300.0, poll_interval: float = 2.0) -> dict[str, Any]:
    """Run the whole console flow. Returns ``{"api_key": ..., "identity": {...}}``.

    No loopback listener: the approval happens on console.mistral.ai and this side
    polls, so it works on a headless server and from a remote browser alike.
    """
    started = console_sign_in_start()
    if callable(on_url):
        on_url(str(started["sign_in_url"]))
    deadline = time.monotonic() + timeout
    result: dict[str, Any] = {}
    while time.monotonic() < deadline:
        result = console_sign_in_poll(str(started["poll_url"]))
        status = str(result.get("status") or "")
        if status == "completed":
            break
        if status and status != "pending":
            raise RuntimeError(f"Vibe console sign-in was not approved ({status})")
        time.sleep(poll_interval)
    else:
        raise TimeoutError("Timed out waiting for the Vibe console sign-in to be approved.")
    token = str(result.get("exchange_token") or "")
    if not token:
        raise RuntimeError("Vibe console sign-in returned no exchange_token")
    api_key = console_sign_in_exchange(str(started["process_id"]), token, str(started["code_verifier"]))
    try:
        identity = console_whoami(api_key)
    except Exception:
        identity = {}
    return {"api_key": api_key, "identity": identity}


# ── the console key's own store (Hermes credential pool, then plugin data) ────


def _console_fallback_path() -> Path:
    return _hermes_home() / "plugin-data" / "hermes-vibe" / "console_key.json"


def load_console_key() -> str:
    """The Vibe API key from the Hermes credential pool, else the plugin data file.

    The pool also holds rows Hermes derives from ``MISTRAL_API_KEY`` / ``VIBE_API_KEY``;
    the key the console sign-in stored is the ``manual`` one, so it is preferred.
    """
    try:
        from hermes_cli.auth import read_credential_pool

        rows = [row for row in (read_credential_pool(PROVIDER_ID) or []) if isinstance(row, dict)]
        manual = [row for row in rows if str(row.get("source") or "") == "manual"]
        for row in manual + rows:
            if row.get("access_token") and str(row.get("auth_type") or "api_key") == "api_key":
                return str(row["access_token"]).strip()
    except Exception:
        pass
    try:
        data = json.loads(_console_fallback_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("api_key"):
            return str(data["api_key"]).strip()
    except Exception:
        pass
    return ""


def save_console_key(api_key: str, *, label: str = "Vibe plan key") -> None:
    """Store the Vibe API key in the Hermes credential pool, else the plugin data file."""
    key = str(api_key or "").strip()
    if not key:
        return
    try:
        from agent.credential_pool import PooledCredential, load_pool

        pool = load_pool(PROVIDER_ID)
        for index, entry in enumerate(pool.entries(), start=1):
            if getattr(entry, "access_token", "") == key:
                return
        pool.add_entry(
            PooledCredential(
                provider=PROVIDER_ID,
                id=secrets.token_hex(4),
                label=label,
                auth_type="api_key",
                priority=0,
                source="manual",
                access_token=key,
                base_url="https://api.mistral.ai/v1",
            )
        )
        return
    except Exception:
        pass
    path = _console_fallback_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"api_key": key}, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def clear_console_key() -> None:
    """Drop the Vibe API key from the pool and the plugin data file."""
    try:
        from agent.credential_pool import load_pool

        pool = load_pool(PROVIDER_ID)
        for index in range(len(pool.entries()), 0, -1):
            entry = pool.entries()[index - 1]
            if getattr(entry, "auth_type", "") == "api_key":
                pool.remove_index(index)
    except Exception:
        pass
    try:
        _console_fallback_path().unlink()
    except OSError:
        pass


class ConsoleLoginSession:
    """The console sign-in in Hermes' ``PKCESession`` shape, for the Desktop card.

    No loopback listener: ``wait_for_callback`` polls the console, so the card works
    from a remote browser as well as a local one.
    """

    expires_in = 300
    poll_interval = 2

    def __init__(self) -> None:
        started = console_sign_in_start()
        self._process_id = str(started["process_id"])
        self._poll_url = str(started["poll_url"])
        self._verifier = str(started["code_verifier"])
        self.auth_url = str(started["sign_in_url"])

    def wait_for_callback(self, *, cancelled: Any = None) -> dict[str, Any] | None:
        deadline = time.monotonic() + self.expires_in
        while time.monotonic() < deadline:
            if callable(cancelled) and cancelled():
                return None
            result = console_sign_in_poll(self._poll_url)
            status = str(result.get("status") or "")
            if status == "completed":
                token = str(result.get("exchange_token") or "")
                if not token:
                    raise RuntimeError("Vibe console sign-in returned no exchange_token")
                key = console_sign_in_exchange(self._process_id, token, self._verifier)
                return {"api_key": key}
            if status and status != "pending":
                raise RuntimeError(f"Vibe console sign-in was not approved ({status})")
            time.sleep(self.poll_interval)
        raise TimeoutError("Timed out waiting for the Vibe console sign-in to be approved.")

    def submit_code(self, raw_code_or_url: str) -> dict[str, Any]:
        raise RuntimeError("The Vibe console sign-in has no code to paste; approve it in the browser.")

    def close(self) -> None:
        return None
