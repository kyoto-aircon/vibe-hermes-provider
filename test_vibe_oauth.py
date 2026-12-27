"""Vibe OAuth: PKCE, the registration values, token store, refresh, bearer token."""

from __future__ import annotations

import base64
import hashlib
import json
import pathlib
import sys
import tempfile
import time
import types
import unittest
import urllib.parse
from unittest import mock
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import vibe_oauth  # noqa: E402


class OAuthTest(unittest.TestCase):
    def test_pkce_challenge_is_s256_of_verifier(self):
        verifier, challenge = vibe_oauth.pkce_pair()
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
        self.assertEqual(challenge, expected)
        self.assertGreaterEqual(len(verifier), 43)

    def test_authorization_url_carries_the_vibe_registration(self):
        url = vibe_oauth.authorization_url(
            state="st", challenge="ch", authorize_endpoint="https://auth.mistral.ai/oauth2/authorize"
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(query["client_id"], ["829da7e7-628f-4795-829a-8cca609c76d4"])
        self.assertEqual(query["audience"], ["https://api.mistral.ai"])
        self.assertEqual(query["redirect_uri"], ["http://127.0.0.1:8766/callback"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["scope"], ["openid offline_access email profile"])
        self.assertEqual(query["state"], ["st"])

    def test_token_store_round_trip_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {"HERMES_HOME": tmp}, clear=False):
                with mock.patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.auth": None}):
                    self.assertIsNone(vibe_oauth.load_tokens())
                    tokens = {"id_token": "id-1", "refresh_token": "r-1", "expires_at": time.time() + 3600}
                    vibe_oauth.save_tokens(tokens)
                    self.assertEqual(vibe_oauth.load_tokens()["id_token"], "id-1")
                    vibe_oauth.clear_tokens()
                    self.assertIsNone(vibe_oauth.load_tokens())

    def test_a_token_refresh_does_not_switch_the_active_provider(self):
        writes = []
        auth = types.ModuleType("hermes_cli.auth")
        auth.get_provider_auth_state = lambda provider: {
            "id_token": "old", "refresh_token": "r-1", "expires_at": time.time() - 10,
            "token_endpoint": "https://auth.mistral.ai/token"}
        auth._auth_file_path = lambda: "auth.json"
        auth._save_active_provider_state = lambda provider, state: writes.append("active")
        auth._persist_provider_state_to_store = (
            lambda provider, state, path, *, set_active=False: writes.append((state["id_token"], set_active)))
        cli = types.ModuleType("hermes_cli")
        cli.auth = auth
        with mock.patch.dict(sys.modules, {"hermes_cli": cli, "hermes_cli.auth": auth}), \
             mock.patch.object(vibe_oauth, "refresh_tokens", return_value={"id_token": "new", "expires_in": 3600}):
            self.assertEqual(vibe_oauth.bearer_token(), "new")
            self.assertEqual(writes, [("new", False)])
            vibe_oauth.save_tokens({"id_token": "signed-in"})
        self.assertEqual(writes[-1], "active")

    def test_bearer_token_refreshes_when_expiring(self):
        stored = {"id_token": "old", "refresh_token": "r-1", "expires_at": time.time() - 10, "token_endpoint": "https://auth.mistral.ai/token"}
        saved: list[dict] = []
        with mock.patch.object(vibe_oauth, "load_tokens", return_value=dict(stored)), \
             mock.patch.object(vibe_oauth, "save_tokens", side_effect=lambda tokens, **_: saved.append(tokens)), \
             mock.patch.object(vibe_oauth, "refresh_tokens", return_value={"id_token": "new", "expires_in": 3600}) as refresh:
            self.assertEqual(vibe_oauth.bearer_token(), "new")
        refresh.assert_called_once()
        self.assertEqual(saved[-1]["id_token"], "new")
        self.assertEqual(saved[-1]["refresh_token"], "r-1")

    def test_bearer_token_is_empty_when_signed_out(self):
        with mock.patch.object(vibe_oauth, "load_tokens", return_value=None):
            self.assertEqual(vibe_oauth.bearer_token(), "")

    def test_device_poll_waits_for_approval(self):
        responses = [
            {"error": "authorization_pending"},
            {"id_token": "id-2", "access_token": "a", "expires_in": 60},
        ]
        with mock.patch.object(vibe_oauth, "_post_form", side_effect=responses):
            result = vibe_oauth.poll_device_token(
                {"device_code": "d", "interval": 0, "expires_in": 10}, token_endpoint="https://auth.mistral.ai/token"
            )
        self.assertEqual(result["id_token"], "id-2")

    def test_tokens_from_response_sets_expiry(self):
        tokens = vibe_oauth._tokens_from_response(
            {"id_token": "i", "access_token": "a", "refresh_token": "r", "expires_in": 120},
            token_endpoint="https://auth.mistral.ai/token",
        )
        self.assertGreater(tokens["expires_at"], time.time() + 60)
        self.assertEqual(tokens["client_id"], vibe_oauth.CLIENT_ID)

    def test_tokens_from_response_raises_on_error(self):
        with self.assertRaises(RuntimeError):
            vibe_oauth._tokens_from_response({"error": "access_denied"}, token_endpoint="https://auth.mistral.ai/token")

    def test_discovery_names_vibe_in_the_user_agent(self):
        captured: list[Any] = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps({"token_endpoint": "https://auth.mistral.ai/oauth2/token",
                                   "authorization_endpoint": "https://auth.mistral.ai/oauth2/auth"}).encode()

        def fake_urlopen(request, timeout=None):
            captured.append(request)
            return FakeResponse()

        with mock.patch.object(vibe_oauth, "_discovery_cache", {}), \
             mock.patch.object(vibe_oauth.urllib.request, "urlopen", side_effect=fake_urlopen):
            metadata = vibe_oauth.discover()
        self.assertEqual(metadata["token_endpoint"], "https://auth.mistral.ai/oauth2/token")
        self.assertIn("Mistral-Vibe", captured[0].get_header("User-agent") or "")

    def test_console_login_walks_start_poll_exchange_whoami(self):
        started = {"process_id": "p1", "sign_in_url": "https://console.mistral.ai/x",
                   "poll_url": "https://console.mistral.ai/poll", "code_verifier": "v"}
        polls = [{"status": "pending"}, {"status": "completed", "exchange_token": "tok"}]
        with mock.patch.object(vibe_oauth, "console_sign_in_start", return_value=started), \
             mock.patch.object(vibe_oauth, "console_sign_in_poll", side_effect=polls), \
             mock.patch.object(vibe_oauth, "console_sign_in_exchange", return_value="vibe-key") as exchange, \
             mock.patch.object(vibe_oauth, "console_whoami", return_value={"email": "a@b.c"}), \
             mock.patch.object(vibe_oauth.time, "sleep"):
            result = vibe_oauth.console_login(poll_interval=0)
        self.assertEqual(result["api_key"], "vibe-key")
        self.assertEqual(result["identity"]["email"], "a@b.c")
        exchange.assert_called_once_with("p1", "tok", "v")

    def test_console_login_raises_when_denied(self):
        started = {"process_id": "p1", "sign_in_url": "https://console.mistral.ai/x",
                   "poll_url": "https://console.mistral.ai/poll", "code_verifier": "v"}
        with mock.patch.object(vibe_oauth, "console_sign_in_start", return_value=started), \
             mock.patch.object(vibe_oauth, "console_sign_in_poll", return_value={"status": "denied"}):
            with self.assertRaises(RuntimeError):
                vibe_oauth.console_login(poll_interval=0)

    def test_console_session_polls_until_completed(self):
        started = {"process_id": "p1", "sign_in_url": "https://console.mistral.ai/x",
                   "poll_url": "https://console.mistral.ai/poll", "code_verifier": "v"}
        with mock.patch.object(vibe_oauth, "console_sign_in_start", return_value=started), \
             mock.patch.object(vibe_oauth, "console_sign_in_poll",
                               side_effect=[{"status": "pending"}, {"status": "completed", "exchange_token": "t"}]), \
             mock.patch.object(vibe_oauth, "console_sign_in_exchange", return_value="vibe-key"), \
             mock.patch.object(vibe_oauth.time, "sleep"):
            session = vibe_oauth.ConsoleLoginSession()
            self.assertEqual(session.auth_url, "https://console.mistral.ai/x")
            self.assertEqual(session.wait_for_callback(), {"api_key": "vibe-key"})
            with self.assertRaises(RuntimeError):
                session.submit_code("x")

    def test_console_key_round_trips_through_the_fallback_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict("os.environ", {"HERMES_HOME": tmp}, clear=False), \
                 mock.patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.auth": None,
                                               "agent": None, "agent.credential_pool": None}):
                self.assertEqual(vibe_oauth.load_console_key(), "")
                vibe_oauth.save_console_key("vibe-key")
                self.assertEqual(vibe_oauth.load_console_key(), "vibe-key")
                vibe_oauth.clear_console_key()
                self.assertEqual(vibe_oauth.load_console_key(), "")

    def test_console_key_prefers_the_hermes_credential_pool(self):
        fake_auth = types.ModuleType("hermes_cli.auth")
        fake_auth.read_credential_pool = lambda provider: [{"auth_type": "api_key", "access_token": "pool-key"}]
        fake_cli = types.ModuleType("hermes_cli")
        fake_cli.auth = fake_auth
        with mock.patch.dict(sys.modules, {"hermes_cli": fake_cli, "hermes_cli.auth": fake_auth}):
            self.assertEqual(vibe_oauth.load_console_key(), "pool-key")

    def test_pkce_session_completes_from_the_loopback_callback(self):
        import socket
        import threading
        import urllib.request

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        redirect = f"http://127.0.0.1:{port}/callback"
        session = vibe_oauth.PKCELoginSession(
            authorize_endpoint="https://auth.mistral.ai/oauth2/authorize",
            token_endpoint="https://auth.mistral.ai/token",
            redirect_uri=redirect,
        )
        self.addCleanup(session.close)
        self.assertIn("code_challenge_method=S256", session.auth_url)
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(session.auth_url).query)["state"][0]
        with mock.patch.object(vibe_oauth, "exchange_code", return_value={"id_token": "id-3", "expires_in": 60}) as exchange:
            def hit():
                urllib.request.urlopen(f"{redirect}?code=abc&state={state}", timeout=5).read()
            threading.Thread(target=hit, daemon=True).start()
            tokens = session.wait_for_callback()
        assert tokens is not None
        self.assertEqual(tokens["id_token"], "id-3")
        exchange.assert_called_once()

    def test_pkce_session_ignores_a_bare_callback_and_favicon(self):
        import socket
        import threading
        import urllib.request

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        redirect = f"http://127.0.0.1:{port}/callback"
        session = vibe_oauth.PKCELoginSession(
            authorize_endpoint="https://auth.mistral.ai/oauth2/auth",
            token_endpoint="https://auth.mistral.ai/oauth2/token",
            redirect_uri=redirect,
        )
        self.addCleanup(session.close)
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(session.auth_url).query)["state"][0]
        with mock.patch.object(vibe_oauth, "exchange_code", return_value={"id_token": "id-5"}) as exchange:
            def hit():
                urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=5).read()
                urllib.request.urlopen(redirect, timeout=5).read()
                urllib.request.urlopen(f"{redirect}?code=abc&state={state}", timeout=5).read()
            threading.Thread(target=hit, daemon=True).start()
            tokens = session.wait_for_callback()
        assert tokens is not None
        self.assertEqual(tokens["id_token"], "id-5")
        exchange.assert_called_once()

    def test_pkce_session_submit_code_accepts_a_pasted_url(self):
        session = vibe_oauth.PKCELoginSession(
            authorize_endpoint="https://auth.mistral.ai/oauth2/authorize",
            token_endpoint="https://auth.mistral.ai/token",
            redirect_uri="http://127.0.0.1:8799/callback",
        )
        self.addCleanup(session.close)
        with mock.patch.object(vibe_oauth, "exchange_code", return_value={"id_token": "id-4"}) as exchange:
            tokens = session.submit_code("http://127.0.0.1:8799/callback?code=xyz&state=s")
        self.assertEqual(tokens["id_token"], "id-4")
        self.assertEqual(exchange.call_args[0][0], "xyz")


if __name__ == "__main__":
    unittest.main()
