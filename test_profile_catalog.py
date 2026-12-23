"""The model-list seam the ``/model`` picker and the Desktop list actually read, plus the
profile wiring: direct mode by default, the ACP client behind ``settings.mode = "acp"``.

Runs against stub host modules, so it needs no Hermes install.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent


class FakeACPClient:
    """Stands in for ``agent.acp_client.ACPClient``: records spawns, returns canned ids."""

    label = "fake"
    marker_base_url = "acp://fake"
    placeholder_model = "fake-default"
    missing_command_hint = "install it"
    auth_required_hint = "sign in"

    spawns = 0
    ids = ("alpha", "beta")
    fail = False
    calls: list = []
    prompts: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def list_models(self):
        FakeACPClient.spawns += 1
        if FakeACPClient.fail:
            raise RuntimeError("vibe-acp is not signed in")
        return list(FakeACPClient.ids)

    def _create_chat_completion(self, **kwargs):
        FakeACPClient.calls.append(kwargs)
        return "completion"

    def _run_prompt(self, prompt_text, *, timeout_seconds, model=None):
        FakeACPClient.prompts.append(prompt_text)
        return ("sent", "")


class FakeProfile:
    """The host base class: ``fetch_models`` returns None when there is no HTTP catalog."""

    fallback_models = ()

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
        return None


def _load_plugin():
    """Import the plugin with stub host modules, returning (module, registered profiles)."""
    registered = []

    agent = types.ModuleType("agent")
    acp = types.ModuleType("agent.acp_client")
    acp.ACPClient = FakeACPClient
    agent.acp_client = acp

    providers = types.ModuleType("providers")
    base = types.ModuleType("providers.base")
    base.ProviderProfile = FakeProfile
    providers.base = base
    providers.register_provider = registered.append

    stubs = {"agent": agent, "agent.acp_client": acp, "providers": providers, "providers.base": base}
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("vibe_plugin_under_test", HERE / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
    return module, registered


class CatalogSeamTest(unittest.TestCase):
    def setUp(self):
        FakeACPClient.spawns = 0
        FakeACPClient.fail = False
        FakeACPClient.ids = ("alpha", "beta")
        FakeACPClient.calls = []
        FakeACPClient.prompts = []
        self.plugin, registered = _load_plugin()
        self.assertEqual(len(registered), 1)
        self.profile = registered[0]
        self.plugin._models_cache = []
        self.plugin._models_cached_at = 0.0
        self.plugin._notes_cache = {}

    def _direct(self, ids=("alpha", "beta")):
        client = mock.Mock()
        client.list_models.return_value = list(ids)
        client.model_notes.return_value = {"alpha": "1M ctx · vision · reasoning"}
        return mock.patch.object(self.plugin._client, "VibeClient", return_value=client)

    def test_picker_reads_the_live_ids_in_direct_mode(self):
        with self._direct():
            self.assertEqual(self.profile.fetch_models(), ["alpha", "beta"])

    def test_setup_flow_shares_the_same_read(self):
        with self._direct() as factory:
            self.profile.fetch_models()
            rows = self.profile.discover_models()
        self.assertEqual([row["id"] for row in rows], ["alpha", "beta"])
        self.assertEqual(factory.call_count, 1)

    def test_cache_expires_so_a_new_model_is_seen(self):
        with self._direct() as factory:
            self.profile.fetch_models()
            self.plugin._models_cached_at -= self.plugin._MODELS_TTL_SECONDS + 1
            factory.return_value.list_models.return_value = ["alpha", "beta", "gamma"]
            self.assertEqual(self.profile.fetch_models(), ["alpha", "beta", "gamma"])
        self.assertEqual(factory.call_count, 2)

    def test_a_failing_client_degrades_to_no_rows_not_an_exception(self):
        with mock.patch.object(self.plugin._client, "VibeClient", side_effect=RuntimeError("no key")):
            self.assertIsNone(self.profile.fetch_models())
            self.assertIsNone(self.profile.discover_models())

    def test_default_client_is_direct_and_drops_host_command(self):
        client = self.profile.create_client(command="stale", args=["--x"], model="m")
        self.assertIsInstance(client, self.plugin._client.VibeClient)
        self.assertEqual(client.base_url, self.plugin._client.DEFAULT_BASE_URL)

    def test_host_api_key_is_dropped_when_a_vibe_native_credential_exists(self):
        # Hermes resolves an api_key provider from .env / MISTRAL_API_KEY, which is the
        # ordinary API key and draws on the smaller API allowance.
        with mock.patch.object(self.plugin._client, "vibe_native_key", return_value="vibe-key"):
            client = self.profile.create_client(api_key="plain-api-key", base_url="https://api.mistral.ai/v1")
        self.assertIsNone(client._api_key)

    def test_host_api_key_is_kept_when_it_is_the_only_credential(self):
        with mock.patch.object(self.plugin._client, "vibe_native_key", return_value=""):
            client = self.profile.create_client(api_key="plain-api-key", base_url="https://api.mistral.ai/v1")
        self.assertEqual(client._api_key, "plain-api-key")

    def test_host_api_key_is_dropped_when_the_env_fallback_is_off(self):
        with mock.patch.object(self.plugin._client, "vibe_native_key", return_value=""), \
             mock.patch.object(self.plugin._client, "env_key_allowed", return_value=False):
            client = self.profile.create_client(api_key="plain-api-key", base_url="https://api.mistral.ai/v1")
        self.assertIsNone(client._api_key)

    def test_manifest_declares_the_settings_schema(self):
        """The Desktop/TUI Plugins hub and `hermes plugins config` render config_schema."""
        import pathlib

        text = (pathlib.Path(__file__).parent / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("config_schema:", text)
        self.assertIn("label: Mistral Vibe Provider", text)
        self.assertIn("choices: [direct, acp]", text)
        self.assertIn("env_key_fallback:", text)
        self.assertIn("env: VIBE_API_KEY", text)
        self.assertIn("secret: true", text)

    def test_credential_source_names_what_would_be_used(self):
        with mock.patch.object(self.plugin, "_settings", return_value={}), \
             mock.patch.object(self.plugin._oauth, "load_console_key", return_value="vibe-key"), \
             mock.patch.object(self.plugin._oauth, "load_tokens", return_value={"id_token": "i"}):
            label, key = self.plugin._credential_source()
        self.assertEqual(label, "Vibe API key (console sign-in)")
        self.assertEqual(key, "vibe-key")
        with mock.patch.object(self.plugin, "_settings", return_value={"api_key": "setting-key"}):
            self.assertEqual(self.plugin._credential_source(), ("plugin api_key setting", "setting-key"))

    def test_acp_mode_returns_the_acp_client(self):
        with mock.patch.object(self.plugin, "_mode", return_value="acp"):
            client = self.profile.create_client(command="stale", args=["--x"], model="m")
        self.assertIsInstance(client, self.plugin.VibeACPClient)
        self.assertEqual(client.kwargs, {"model": "m"})

    def test_acp_picker_still_reads_the_cli(self):
        with mock.patch.object(self.plugin, "_mode", return_value="acp"):
            self.assertEqual(self.profile.fetch_models(), ["alpha", "beta"])
        self.assertEqual(FakeACPClient.spawns, 1)

    def test_host_tool_schemas_never_reach_the_acp_prompt(self):
        # A forwarded name like "terminal" is what the harness refuses as
        # InvalidToolCall: unsupported top-level tool "terminal".
        client = self.plugin.VibeACPClient()
        client._create_chat_completion(
            model="m",
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "terminal"}}],
            tool_choice="auto",
        )
        self.assertEqual(len(FakeACPClient.calls), 1)
        call = FakeACPClient.calls[0]
        self.assertIsNone(call["tools"])
        self.assertIsNone(call["tool_choice"])
        self.assertEqual(call["model"], "m")

    def test_host_tool_call_instructions_are_stripped_from_the_acp_prompt(self):
        preamble = "Emit tool calls as <tool_call>{...}</tool_call> blocks."
        stub = types.ModuleType("agent.acp_client")
        stub.ACPClient = FakeACPClient
        stub._PROMPT_PREAMBLE = (preamble,)
        saved = sys.modules.get("agent.acp_client")
        sys.modules["agent.acp_client"] = stub
        try:
            rest = "Conversation transcript:" + chr(10) + chr(10) + "User:" + chr(10) + "hello"
            self.plugin.VibeACPClient()._run_prompt(preamble + chr(10) + chr(10) + rest, timeout_seconds=5)
        finally:
            if saved is None:
                sys.modules.pop("agent.acp_client", None)
            else:
                sys.modules["agent.acp_client"] = saved
        sent = FakeACPClient.prompts[-1]
        self.assertNotIn("tool_call", sent)
        self.assertIn("Conversation transcript", sent)

    def test_prompt_survives_when_the_host_changes_its_wording(self):
        text = "User:" + chr(10) + "hello"
        self.plugin.VibeACPClient()._run_prompt(text, timeout_seconds=5)
        self.assertEqual(FakeACPClient.prompts[-1], text)

    def test_declaration_matches_what_the_host_expects(self):
        self.assertEqual(self.profile.name, "vibe")
        self.assertEqual(self.profile.auth_type, "api_key")
        self.assertEqual(self.profile.base_url, "https://api.mistral.ai/v1")
        self.assertEqual(tuple(self.profile.env_vars), ("MISTRAL_API_KEY", "VIBE_API_KEY"))
        self.assertTrue(self.profile.supports_vision)
        self.assertTrue(self.profile.strict_client)
        self.assertTrue(callable(self.profile.auth_handler))
        self.assertIn("mistral-vibe-cli-latest", self.profile.fallback_models)
        self.assertEqual(self.profile.model_aliases["large"], "mistral-large-4-0")
        self.assertTrue(callable(self.profile.setup_reasoning_efforts))

    def test_setup_picker_rows_carry_the_model_notes(self):
        with self._direct():
            rows = self.profile.discover_models()
        self.assertEqual(rows[0]["note"], "1M ctx · vision · reasoning")
        self.assertEqual(rows[1]["note"], "")

    def test_reasoning_efforts_are_declared_once_learned(self):
        self.assertIsNone(self.profile.supported_reasoning_efforts("m"))
        with mock.patch.dict(self.plugin._client._effort_vocab, {"m": ("low", "high")}):
            self.assertEqual(self.profile.supported_reasoning_efforts("m"), ("low", "high"))
            self.assertEqual(self.profile.setup_reasoning_efforts("m"), ("low", "high"))

    def test_accounts_card_is_declared_for_the_desktop_providers_page(self):
        card = self.profile.account_card
        self.assertEqual(card["flow"], "pkce")
        self.assertTrue(card["cli_command"])
        self.assertTrue(callable(self.profile.start_pkce_login))
        self.assertTrue(callable(self.profile.account_status))
        self.assertTrue(callable(self.profile.disconnect_account))

    def test_account_status_reports_oauth_then_api_key_then_signed_out(self):
        with mock.patch.object(self.plugin._oauth, "load_tokens", return_value={"id_token": "i", "refresh_token": "r"}):
            status = self.profile.account_status()
        self.assertTrue(status["logged_in"])
        self.assertEqual(status["source"], "oauth")
        with mock.patch.object(self.plugin._oauth, "load_tokens", return_value=None), \
             mock.patch.object(self.plugin._client, "resolve_api_key", return_value="k"):
            status = self.profile.account_status()
        self.assertEqual(status["source"], "api_key")
        with mock.patch.object(self.plugin._oauth, "load_tokens", return_value=None), \
             mock.patch.object(self.plugin._client, "resolve_api_key", return_value=""):
            self.assertFalse(self.profile.account_status()["logged_in"])

    def test_start_pkce_login_saves_the_console_key_on_complete(self):
        with mock.patch.object(self.plugin._oauth, "ConsoleLoginSession") as session_cls, \
             mock.patch.object(self.plugin._oauth, "save_console_key") as save:
            started = self.profile.start_pkce_login()
            started["on_complete"]({"api_key": "vibe-key"})
        save.assert_called_once_with("vibe-key")
        self.assertIs(started["session"], session_cls.return_value)

    def test_console_login_stores_the_key_and_prints_who(self):
        with mock.patch.object(self.plugin._oauth, "console_login",
                               return_value={"api_key": "vibe-key", "identity": {"email": "a@b.c"}}), \
             mock.patch.object(self.plugin._oauth, "save_console_key") as save, \
             mock.patch.object(self.plugin.webbrowser, "open", return_value=True), \
             mock.patch("builtins.print") as printed:
            self.assertTrue(self.plugin._console_login())
        save.assert_called_once_with("vibe-key")
        self.assertTrue(any("a@b.c" in str(call) for call in printed.call_args_list))

    def test_auth_add_defaults_to_the_console_sign_in_and_honours_type_oauth(self):
        args = types.SimpleNamespace(type="")
        with mock.patch.object(self.plugin, "_console_login", return_value=True) as console, \
             mock.patch.object(self.plugin, "_oauth_login", return_value=True) as oauth:
            self.assertTrue(self.plugin._auth_handler("add", args))
            self.assertTrue(self.plugin._auth_handler("add", types.SimpleNamespace(type="oauth")))
        console.assert_called_once()
        oauth.assert_called_once()

    def test_account_status_reports_the_console_key_first(self):
        with mock.patch.object(self.plugin._oauth, "load_console_key", return_value="vibe-key"), \
             mock.patch.object(self.plugin._oauth, "load_tokens", return_value={"id_token": "i"}):
            status = self.profile.account_status()
        self.assertEqual(status["source_label"], "Vibe API key (console sign-in)")

    def test_headless_login_falls_back_to_the_device_code(self):
        with mock.patch.object(self.plugin.webbrowser, "open", return_value=False), \
             mock.patch.object(self.plugin, "_device_login", return_value=True) as device, \
             mock.patch.object(self.plugin._oauth, "PKCELoginSession") as session_cls:
            self.assertTrue(self.plugin._oauth_login())
        device.assert_called_once()
        session_cls.return_value.close.assert_called()

    def test_device_login_prints_the_code_and_saves_tokens(self):
        metadata = {"device_authorization_endpoint": "https://auth.mistral.ai/oauth2/device/auth",
                    "token_endpoint": "https://auth.mistral.ai/oauth2/token"}
        device = {"device_code": "d", "user_code": "ABCD-1234", "verification_uri": "https://auth.mistral.ai/device",
                  "interval": 0, "expires_in": 10}
        with mock.patch.object(self.plugin._oauth, "discover", return_value=metadata), \
             mock.patch.object(self.plugin._oauth, "device_authorize", return_value=device), \
             mock.patch.object(self.plugin._oauth, "poll_device_token", return_value={"id_token": "i", "expires_in": 60}), \
             mock.patch.object(self.plugin._oauth, "_tokens_from_response", return_value={"id_token": "i"}), \
             mock.patch.object(self.plugin._oauth, "save_tokens") as save, \
             mock.patch("builtins.print") as printed:
            self.assertTrue(self.plugin._device_login())
        save.assert_called_once()
        self.assertTrue(any("ABCD-1234" in str(call) for call in printed.call_args_list))

    def test_auth_handler_owns_logout_and_status(self):
        with mock.patch.object(self.plugin._oauth, "clear_tokens") as clear:
            self.assertTrue(self.plugin._auth_handler("logout"))
        clear.assert_called_once()
        with mock.patch.object(self.plugin._oauth, "load_tokens", return_value=None):
            self.assertTrue(self.plugin._auth_handler("status"))
        self.assertFalse(self.plugin._auth_handler("refresh"))


if __name__ == "__main__":
    unittest.main()
