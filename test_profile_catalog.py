"""The model-list seam the ``/model`` picker and the Desktop list actually read, plus the
profile wiring: direct mode by default, the ACP client behind ``settings.mode = "acp"``.

Runs against stub host modules, so it needs no Hermes install.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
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
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = pathlib.Path(self.temp.name)
        # With Hermes importable, sign-out tests would otherwise delete the developer's real key.
        for isolation in (
            mock.patch.dict(sys.modules, {name: None for name in (
                "hermes_cli", "hermes_cli.auth", "hermes_cli.config", "hermes_cli.models",
                "agent.credential_pool", "hermes_constants")}),
            mock.patch.dict("os.environ", {"HERMES_HOME": self.temp.name, "MISTRAL_API_KEY": "", "VIBE_API_KEY": ""}),
        ):
            isolation.start()
            self.addCleanup(isolation.stop)
        self.cache_path = self.home / "cache" / "vibe" / "models-test.json"
        self.unpatched_catalog_scope = self.plugin._catalog_scope
        for name, value in (
            ("_catalog_scope", (self.cache_path, "credential-a")),
            ("_core_credential_fingerprint", "core-fp"),
            ("_hermes_home_dir", self.home),
        ):
            patcher = mock.patch.object(self.plugin, name, return_value=value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("_active_catalog_store", "_active_catalog_scope"):
            if hasattr(self.plugin, name):
                setattr(self.plugin, name, None)

    def _rows(self, ids=("alpha", "beta")):
        rows = []
        for model_id in ids:
            row = {"id": model_id, "capabilities": {"completion_chat": True}}
            if model_id == "alpha":
                row.update(
                    max_context_length=1_000_000,
                    capabilities={"completion_chat": True, "vision": True, "reasoning": True},
                )
            rows.append(row)
        return rows

    def _direct(self, ids=("alpha", "beta")):
        client = mock.Mock()
        client.list_models.return_value = list(ids)
        client.model_catalog.return_value = self._rows(ids)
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

    def test_explicit_refresh_sees_new_models_and_removes_deleted_ones(self):
        with self._direct() as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["alpha", "beta"])
            factory.return_value.model_catalog.return_value = self._rows(("beta", "gamma"))
            self.assertEqual(self.profile.picker_catalog(True), ["beta", "gamma"])
        self.assertEqual(factory.call_count, 2)
        from model_catalog import ModelCatalogStore
        self.assertEqual(ModelCatalogStore(*self.plugin._catalog_scope()).load().ids(), ["beta", "gamma"])

    def test_normal_open_uses_disk_without_constructing_a_client(self):
        from model_catalog import ModelCatalogStore
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(self._rows(("cached-a", "cached-b")))
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["cached-a", "cached-b"])
            self.assertEqual(self.profile.fetch_models(), ["cached-a", "cached-b"])
        factory.assert_not_called()

    def test_failed_or_empty_refresh_retains_the_last_good_catalog(self):
        with self._direct() as factory:
            self.profile.picker_catalog(False)
            for result in ([], [{"note": "missing id"}], RuntimeError("offline")):
                with self.subTest(result=result):
                    if isinstance(result, Exception):
                        factory.return_value.model_catalog.side_effect = result
                    else:
                        factory.return_value.model_catalog.side_effect = None
                        factory.return_value.model_catalog.return_value = result
                    self.profile.invalidate_catalog_cache()
                    self.assertEqual(self.profile.picker_catalog(True), ["alpha", "beta"])

    def test_no_fallback_ids_are_merged_into_a_successful_live_result(self):
        with self._direct(("new-model",)):
            self.assertEqual(self.profile.picker_catalog(True), ["new-model"])
        for model_id in self.plugin._STATIC_FALLBACK_MODELS:
            self.assertNotIn(model_id, self.profile.picker_catalog(False))

    def test_invalidate_clears_memory_but_not_disk(self):
        with self._direct():
            self.profile.picker_catalog(False)
        self.profile.invalidate_catalog_cache()
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["alpha", "beta"])
        factory.assert_not_called()

    def test_core_disk_row_seeds_a_cold_plugin_cache_without_network(self):
        now = time.time()
        (self.home / "provider_models_cache.json").write_text(json.dumps({
            "vibe": {"fp": "core-fp", "at": now, "models": ["alpha", "beta:fast"]},
        }), encoding="utf-8")
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["alpha"])
        factory.assert_not_called()
        self.assertFalse(any("beta" in model for model in self.profile.picker_catalog(False)))

    def test_foreign_or_fallback_core_rows_are_not_seeded(self):
        for entry in (
            {"fp": "other", "at": time.time(), "models": ["wrong"]},
            {"fp": "core-fp", "at": time.time(), "models": ["wrong"], "fallback": True},
        ):
            with self.subTest(entry=entry):
                (self.home / "provider_models_cache.json").write_text(json.dumps({"vibe": entry}), encoding="utf-8")
                self.profile.invalidate_catalog_cache()
                with mock.patch.object(self.plugin._client, "VibeClient") as factory:
                    self.assertIsNone(self.plugin.read_core_disk_models())
                factory.assert_not_called()

    def test_concurrent_cold_reads_share_one_live_fetch(self):
        import threading
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        with self._direct() as factory:
            def slow_catalog(**kwargs):
                fetch_started.set()
                self.assertTrue(release_fetch.wait(timeout=5))
                return self._rows()
            factory.return_value.model_catalog.side_effect = slow_catalog
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = [pool.submit(self.profile.picker_catalog, False) for _ in range(4)]
                self.assertTrue(fetch_started.wait(timeout=5))
                release_fetch.set()
                self.assertEqual([future.result(timeout=10) for future in results], [["alpha", "beta"]] * 4)
        self.assertEqual(factory.call_count, 1)

    def test_core_refresh_sequence_is_live_add_remove_then_failure_retention(self):
        with self._direct() as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["alpha", "beta"])
            self.profile.invalidate_catalog_cache()
            factory.return_value.model_catalog.return_value = self._rows(("beta", "gamma"))
            self.assertEqual(self.profile.picker_catalog(True), ["beta", "gamma"])
            self.profile.invalidate_catalog_cache()
            factory.return_value.model_catalog.return_value = []
            self.assertEqual(self.profile.picker_catalog(True), ["beta", "gamma"])

    def test_a_failing_client_degrades_to_no_rows_not_an_exception(self):
        with mock.patch.object(self.plugin._client, "VibeClient", side_effect=RuntimeError("no key")):
            self.assertIsNone(self.profile.fetch_models())
            self.assertIsNone(self.profile.discover_models())

    def test_default_client_is_direct_and_drops_host_command(self):
        client = self.profile.create_client(command="stale", args=["--x"], model="m")
        self.assertIsInstance(client, self.plugin._client.VibeClient)
        self.assertEqual(client.base_url, self.plugin._client.DEFAULT_BASE_URL)

    def test_standalone_client_does_not_read_process_learned_levels(self):
        self.plugin._client._effort_vocab["shared-model"] = ("low", "high")
        client = self.plugin._client.VibeClient(api_key="test")
        payload = client._payload(model="shared-model", messages=[], tools=None, tool_choice=None,
                                  stream=False, temperature=None, reasoning_effort="max", extra={})
        self.assertEqual(payload["reasoning_effort"], "max")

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
        self.assertNotIn("api_key:", text)
        self.assertNotIn("env: VIBE_API_KEY", text)
        self.assertNotIn("secret: true", text)

    def test_desktop_settings_page_links_to_api_keys(self):
        """The Desktop half replaces the old key field with a redirect button."""
        import pathlib

        plugin_js = (pathlib.Path(__file__).parent / "desktop" / "plugin.js").read_text(encoding="utf-8")
        self.assertIn("from '@hermes/plugin-sdk'", plugin_js)
        self.assertIn("jsx", plugin_js)
        self.assertIn("id: 'hermes-vibe'", plugin_js)
        self.assertIn("registerSettingsPage", plugin_js)
        self.assertIn("/settings?tab=keys&key=MISTRAL_API_KEY", plugin_js)
        self.assertIn("Open API keys", plugin_js)
        self.assertNotIn("document", plugin_js)
        self.assertNotIn("window", plugin_js)
        self.assertNotIn("eval(", plugin_js)
        self.assertNotIn("new Function", plugin_js)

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
        self.plugin.remember_model_efforts("m", ("low", "high"))
        self.assertEqual(self.profile.supported_reasoning_efforts("m"), ("low", "high"))
        self.assertEqual(self.profile.setup_reasoning_efforts("m"), ("low", "high"))

    def test_cached_reasoning_levels_are_per_model_and_never_fetch(self):
        from model_catalog import ModelCatalogStore
        rows = self._rows(("alpha", "beta", "plain"))
        rows[0]["reasoning_efforts"] = ["low", "high"]
        rows[1]["reasoning_efforts"] = ["high", "max"]
        rows[2]["reasoning_efforts"] = []
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(rows)
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("low", "high"))
            self.assertEqual(self.profile.setup_reasoning_efforts("beta"), ("high", "max"))
            self.assertEqual(self.profile.supported_reasoning_efforts("plain"), ())
            self.assertIsNone(self.profile.supported_reasoning_efforts("unknown"))
        factory.assert_not_called()

    def test_core_seeded_rows_enrich_on_explicit_refresh(self):
        (self.home / "provider_models_cache.json").write_text(json.dumps({
            "vibe": {"fp": "core-fp", "at": time.time() - 60, "models": ["alpha"]},
        }), encoding="utf-8")
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["alpha"])
        factory.assert_not_called()
        with self._direct(("alpha", "beta")):
            self.assertEqual(self.profile.picker_catalog(True), ["alpha", "beta"])
        self.assertNotIn("seeded_from_core", self.plugin._get_catalog_store().entries()[0])

    def test_mixed_valid_and_invalid_rows_do_not_replace_a_good_cache(self):
        with self._direct() as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["alpha", "beta"])
            factory.return_value.model_catalog.return_value = self._rows(("gamma",)) + [{"note": "missing id"}]
            self.assertEqual(self.profile.picker_catalog(True), ["alpha", "beta"])

    def test_credential_switch_cannot_read_the_previous_accounts_cache(self):
        from model_catalog import ModelCatalogStore
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(self._rows(("private-a",)))
        other_path = self.home / "cache" / "vibe" / "other.json"
        with mock.patch.object(self.plugin, "_catalog_scope", return_value=(other_path, "credential-b")):
            self.plugin.invalidate_catalog_cache()
            with self._direct(("account-b",)):
                self.assertEqual(self.profile.picker_catalog(False), ["account-b"])
        self.plugin.invalidate_catalog_cache()
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.picker_catalog(False), ["private-a"])
        factory.assert_not_called()

    def test_learned_levels_survive_restart_and_are_used_by_requests(self):
        with self._direct() as factory:
            self.profile.picker_catalog(False)
            self.plugin.remember_model_efforts("alpha", ("low", "high", "max"))
        self.profile.invalidate_catalog_cache()
        self.plugin._client._effort_vocab.clear()
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("low", "high", "max"))
        factory.assert_not_called()
        client = self.profile.create_client(api_key="test")
        payload = client._payload(model="alpha", messages=[], tools=None, tool_choice=None,
                                  stream=False, temperature=None, reasoning_effort="xhigh", extra={})
        self.assertEqual(payload["reasoning_effort"], "high")

    def test_efforts_learned_before_the_first_picker_read_survive_reload(self):
        from model_catalog import ModelCatalogStore
        store = ModelCatalogStore(*self.plugin._catalog_scope())
        store.replace(self._rows())
        store.remember_efforts("alpha", ("low", "high"))
        self.plugin._client._effort_vocab.clear()
        self.plugin.invalidate_catalog_cache()
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("low", "high"))
            self.assertEqual(self.profile.picker_catalog(False), ["alpha", "beta"])
        factory.assert_not_called()
        self.plugin._client._effort_vocab.clear()
        self.plugin.invalidate_catalog_cache()
        self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("low", "high"))

    def test_refreshed_published_levels_replace_stale_learned_lookup(self):
        with self._direct() as factory:
            self.profile.picker_catalog(False)
            self.plugin.remember_model_efforts("alpha", ("low",))
            rows = self._rows(("alpha",))
            rows[0]["reasoning_efforts"] = ["high", "max"]
            factory.return_value.model_catalog.return_value = rows
            self.profile.picker_catalog(True)

            self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("high", "max"))

    def test_process_learned_levels_do_not_leak_across_credentials(self):
        self.plugin.remember_model_efforts("shared-model", ("low", "high"))
        other_path = self.home / "cache" / "vibe" / "other.json"
        with mock.patch.object(self.plugin, "_catalog_scope", return_value=(other_path, "credential-b")):
            self.plugin.invalidate_catalog_cache()
            with mock.patch.object(self.plugin._client, "VibeClient") as factory:
                self.assertIsNone(self.profile.supported_reasoning_efforts("shared-model"))
            factory.assert_not_called()

    def test_real_client_rejects_whole_malformed_refresh_before_metadata_changes(self):
        from model_catalog import ModelCatalogStore
        scenarios = {
            "missing id": [
                {"id": "alpha", "capabilities": {"completion_chat": True}, "reasoning_efforts": ["high"]},
                {"note": "missing id"},
            ],
            "duplicate id": [
                {"id": "alpha", "capabilities": {"completion_chat": True}, "reasoning_efforts": ["high"]},
                {"id": "alpha", "capabilities": {"completion_chat": True}, "reasoning_efforts": ["max"]},
            ],
            "invalid capabilities": [
                {"id": "alpha", "capabilities": [], "reasoning_efforts": ["high"]},
            ],
        }
        for label, live_rows in scenarios.items():
            with self.subTest(label=label):
                cached = self._rows(("alpha", "beta"))
                cached[0]["reasoning_efforts"] = ["low"]
                ModelCatalogStore(*self.plugin._catalog_scope()).replace(cached)
                self.plugin.invalidate_catalog_cache()
                response = mock.MagicMock()
                response.__enter__.return_value.read.return_value = json.dumps({"data": live_rows}).encode()
                with mock.patch.object(self.plugin._client.urllib.request, "urlopen", return_value=response), \
                     mock.patch.object(self.plugin._client, "resolve_api_key", return_value="test-key"):
                    self.assertEqual(self.profile.picker_catalog(True), ["alpha", "beta"])
                    self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("low",))

    def test_real_client_valid_refresh_persists_published_levels(self):
        from model_catalog import ModelCatalogStore
        cached = self._rows(("alpha", "beta"))
        cached[0]["reasoning_efforts"] = ["low"]
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(cached)
        self.plugin.invalidate_catalog_cache()
        live = self._rows(("alpha", "beta"))
        live[0]["reasoning_efforts"] = ["high", "max"]
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"data": live}).encode()
        with mock.patch.object(self.plugin._client.urllib.request, "urlopen", return_value=response), \
             mock.patch.object(self.plugin._client, "resolve_api_key", return_value="test-key"):
            self.assertEqual(self.profile.picker_catalog(True), ["alpha", "beta"])
        self.plugin.invalidate_catalog_cache()
        self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("high", "max"))

    def test_cold_fetch_does_not_import_process_levels_from_another_credential(self):
        self.plugin._client._remember_efforts("alpha", ("low", "high"))
        other_path = self.home / "cache" / "vibe" / "other.json"
        with mock.patch.object(self.plugin, "_catalog_scope", return_value=(other_path, "credential-b")):
            self.plugin.invalidate_catalog_cache()
            with self._direct(("alpha",)):
                self.assertEqual(self.profile.picker_catalog(False), ["alpha"])
                self.assertIsNone(self.profile.supported_reasoning_efforts("alpha"))

    def test_non_chat_row_does_not_persist_metadata_before_plugin_validation(self):
        live = self._rows(("alpha", "embed"))
        live[0]["reasoning_efforts"] = ["high"]
        live[1]["capabilities"] = {"completion_chat": False}
        live[1]["reasoning_efforts"] = ["max"]
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"data": live}).encode()
        with mock.patch.object(self.plugin._client.urllib.request, "urlopen", return_value=response), \
             mock.patch.object(self.plugin._client, "resolve_api_key", return_value="test-key"):
            self.assertEqual(self.profile.picker_catalog(True), ["alpha"])
        self.plugin.invalidate_catalog_cache()
        self.assertEqual(self.profile.supported_reasoning_efforts("alpha"), ("high",))
        self.assertIsNone(self.profile.supported_reasoning_efforts("embed"))

    def test_client_metadata_learning_stays_with_the_client_credential(self):
        from model_catalog import ModelCatalogStore
        original_path, original_scope = self.plugin._catalog_scope()
        ModelCatalogStore(original_path, original_scope).replace(self._rows(("alpha",)))
        client = self.profile.create_client(api_key="test")
        other_path = self.home / "cache" / "vibe" / "other.json"
        ModelCatalogStore(other_path, "credential-b").replace(self._rows(("alpha",)))
        with mock.patch.object(self.plugin, "_catalog_scope", return_value=(other_path, "credential-b")):
            self.plugin.invalidate_catalog_cache()
            self.assertTrue(client._remember_efforts("alpha", ("low", "high")))
        self.plugin.invalidate_catalog_cache()
        self.assertEqual(ModelCatalogStore(original_path, original_scope).load().efforts("alpha"), ("low", "high"))
        self.assertIsNone(ModelCatalogStore(other_path, "credential-b").load().efforts("alpha"))

    def test_client_write_after_refresh_retains_the_refreshed_catalog(self):
        from model_catalog import ModelCatalogStore
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(self._rows(("alpha", "beta")))
        client = self.profile.create_client(api_key="test")
        with self._direct(("beta", "gamma")):
            self.assertEqual(self.profile.picker_catalog(True), ["beta", "gamma"])
        self.assertTrue(client._remember_efforts("beta", ("low", "high")))
        loaded = ModelCatalogStore(*self.plugin._catalog_scope()).load()
        self.assertEqual(loaded.ids(), ["beta", "gamma"])
        self.assertEqual(loaded.efforts("beta"), ("low", "high"))

    def test_client_survives_core_invalidation_and_refresh(self):
        from model_catalog import ModelCatalogStore
        cached = self._rows(("alpha", "beta"))
        cached[0]["reasoning_efforts"] = ["low", "high"]
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(cached)
        client = self.profile.create_client(api_key="test")
        self.plugin.invalidate_catalog_cache()
        refreshed = self._rows(("beta", "gamma"))
        refreshed[0]["reasoning_efforts"] = ["low", "high"]
        with self._direct(("beta", "gamma")) as factory:
            factory.return_value.model_catalog.return_value = refreshed
            self.assertEqual(self.profile.picker_catalog(True), ["beta", "gamma"])

        payload = client._payload(model="beta", messages=[], tools=None, tool_choice=None,
                                  stream=False, temperature=None, reasoning_effort="xhigh", extra={})
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertTrue(client._remember_efforts("beta", ("low", "high")))
        loaded = ModelCatalogStore(*self.plugin._catalog_scope()).load()
        self.assertEqual(loaded.ids(), ["beta", "gamma"])
        self.assertEqual(loaded.efforts("beta"), ("low", "high"))

    def test_client_and_effort_lookup_do_not_wait_for_catalog_fetch(self):
        import threading
        from concurrent.futures import wait
        from model_catalog import ModelCatalogStore
        cached = self._rows(("alpha",))
        cached[0]["reasoning_efforts"] = ["low"]
        ModelCatalogStore(*self.plugin._catalog_scope()).replace(cached)
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        with self._direct() as factory:
            def slow_catalog(**kwargs):
                fetch_started.set()
                if not release_fetch.wait(timeout=10):
                    raise RuntimeError("test fetch was not released")
                return self._rows(("beta",))
            factory.return_value.model_catalog.side_effect = slow_catalog
            pool = ThreadPoolExecutor(max_workers=3)
            try:
                refreshing = pool.submit(self.profile.picker_catalog, True)
                self.assertTrue(fetch_started.wait(timeout=5))
                creating = pool.submit(self.profile.create_client, api_key="test")
                looking_up = pool.submit(self.profile.supported_reasoning_efforts, "alpha")
                try:
                    done, pending = wait((creating, looking_up), timeout=1)
                    self.assertEqual(done, {creating, looking_up}, "request path waited for catalog network I/O")
                    self.assertEqual(pending, set())
                    self.assertEqual(looking_up.result(), ("low",))
                finally:
                    release_fetch.set()
                self.assertEqual(refreshing.result(timeout=10), ["beta"])
                creating.result(timeout=5)
            finally:
                release_fetch.set()
                pool.shutdown(wait=True)

    def test_credential_switch_during_refresh_commit_cannot_cross_cache_boundaries(self):
        from model_catalog import ModelCatalogStore
        account_a = self.plugin._catalog_scope()
        account_b = (self.home / "cache" / "vibe" / "other.json", "credential-b")
        real_scope = self.plugin._catalog_scope
        checks = 0
        def switch_after_commit_check():
            nonlocal checks
            checks += 1
            scope = real_scope()
            if checks == 4:
                scope_patcher.stop()
                mock.patch.object(self.plugin, "_catalog_scope", return_value=account_b).start()
            return scope
        scope_patcher = mock.patch.object(self.plugin, "_catalog_scope", side_effect=switch_after_commit_check)
        with scope_patcher, self._direct(("private-a",)):
            self.assertEqual(self.profile.picker_catalog(True), ["private-a"])
        self.assertEqual(ModelCatalogStore(*account_a).load().ids(), ["private-a"])
        self.assertFalse(ModelCatalogStore(*account_b).load().ids())

    def test_oidc_scope_uses_stable_issuer_and_subject_across_token_rotation(self):
        import base64
        def token(subject="user-1", issued=1):
            payload = base64.urlsafe_b64encode(json.dumps({
                "iss": "https://auth.mistral.ai", "sub": subject, "iat": issued,
            }).encode()).rstrip(b"=").decode("ascii")
            return f"e30.{payload}.signature"
        first = token(issued=1)
        rotated = token(issued=2)
        with mock.patch.object(self.plugin, "_catalog_scope", self.unpatched_catalog_scope), \
             mock.patch.object(self.plugin, "_credential_source",
                               side_effect=[("Vibe OIDC sign-in (ID token)", first),
                                            ("Vibe OIDC sign-in (ID token)", rotated),
                                            ("Vibe OIDC sign-in (ID token)", token(subject="user-2")),
                                            ("Vibe OIDC sign-in (ID token)", "opaque-one"),
                                            ("Vibe OIDC sign-in (ID token)", "opaque-two")]):
            first_scope = self.plugin._catalog_scope()
            rotated_scope = self.plugin._catalog_scope()
            other_subject_scope = self.plugin._catalog_scope()
            opaque_one_scope = self.plugin._catalog_scope()
            opaque_two_scope = self.plugin._catalog_scope()
        self.assertEqual(first_scope, rotated_scope)
        self.assertNotEqual(first_scope, other_subject_scope)
        self.assertNotEqual(opaque_one_scope, opaque_two_scope)
        self.assertNotIn(first, str(first_scope[0]))
        self.assertNotIn(rotated, str(rotated_scope[0]))
        self.assertNotIn("user-1", str(first_scope[0]))
        self.assertNotIn("user-1", first_scope[1])
        self.assertNotIn("https://auth.mistral.ai", first_scope[1])
        from model_catalog import ModelCatalogStore
        store = ModelCatalogStore(*first_scope)
        self.assertTrue(store.replace(self._rows(("alpha",))))
        payload = first_scope[0].read_text(encoding="utf-8")
        self.assertNotIn(first, payload)
        self.assertNotIn("user-1", payload)
        self.assertNotIn("https://auth.mistral.ai", payload)

    def test_friendly_labels_keep_exact_ids_and_metadata(self):
        with self._direct() as factory:
            rows = self._rows(("mistral-large-latest", "old-model"))
            rows[0].update(name="Mistral Large", max_context_length=1_000_000,
                           capabilities={"completion_chat": True, "vision": True, "reasoning": True})
            rows[1].update(max_context_length=131_072, deprecation="2027-01-01")
            factory.return_value.model_catalog.return_value = rows
            discovered = self.profile.discover_models()
        self.assertEqual([row["id"] for row in discovered], ["mistral-large-latest", "old-model"])
        self.assertEqual(discovered[0]["label"], "Mistral Large")
        self.assertEqual(discovered[0]["note"], "1M ctx · vision · reasoning")
        self.assertEqual(discovered[1]["label"], "Old Model")
        self.assertEqual(discovered[1]["note"], "131k ctx · deprecated")

    def test_unnamed_model_label_is_conservative_and_id_remains_exact(self):
        with self._direct(("zai-glm-5-3",)):
            row = self.profile.discover_models()[0]
        self.assertEqual(row["id"], "zai-glm-5-3")
        self.assertEqual(row["label"], "Zai Glm 5 3")

    # ── parity with native providers ──────────────────────────────────────

    def _cache(self, rows):
        from model_catalog import ModelCatalogStore
        self.assertTrue(ModelCatalogStore(*self.plugin._catalog_scope()).replace(rows))
        self.plugin.invalidate_catalog_cache()

    def test_core_fallback_floor_is_the_cached_account_catalog(self):
        # Core serves this floor whenever auth.json changes; it must not shrink to four ids.
        self.assertEqual(self.profile.fallback_models, self.plugin._STATIC_FALLBACK_MODELS)
        self._cache(self._rows(("alpha", "beta", "gamma", "delta", "epsilon")))
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.fallback_models, ("alpha", "beta", "gamma", "delta", "epsilon"))
        factory.assert_not_called()

    def test_picker_and_setup_show_one_row_per_model(self):
        rows = self._rows(("mistral-large-4-0", "mistral-large-latest", "solo"))
        rows[0]["aliases"] = ["mistral-large-latest"]
        rows[1]["aliases"] = ["mistral-large-4-0"]
        self._cache(rows)
        self.assertEqual(self.profile.picker_catalog(False), ["mistral-large-latest", "solo"])
        self.assertEqual([row["id"] for row in self.profile.discover_models()], ["mistral-large-latest", "solo"])

    def test_capabilities_cover_hidden_aliases_too(self):
        rows = self._rows(("big-1", "big-latest"))
        for row in rows:
            row.update(max_context_length=1_048_576, reasoning_efforts=["low", "high"],
                       capabilities={"completion_chat": True, "reasoning": True, "vision": True, "function_calling": True})
        rows[0]["aliases"], rows[1]["aliases"] = ["big-latest"], ["big-1"]
        self._cache(rows)
        expected = {"context_window": 1_048_576, "supports_reasoning": True, "supports_vision": True,
                    "supports_tools": True, "reasoning_efforts": ["low", "high"]}
        self.assertIsInstance(self.profile.model_capabilities, dict)
        self.assertEqual(self.profile.model_capabilities["big-1"], expected)
        self.assertEqual(self.profile.model_capabilities["big-latest"], expected)
        self.assertEqual(self.profile.get_model_context_length("big-1"), 1_048_576)
        self.assertIsNone(self.profile.get_model_context_length("unknown"))

    def test_each_model_declares_its_own_levels_to_core(self):
        rows = self._rows(("flash", "medium", "rejects", "unknown", "plain"))
        rows[0].update(capabilities={"reasoning": True}, reasoning_efforts=["low", "high", "max"])
        rows[1].update(capabilities={"reasoning": True}, reasoning_efforts=["none", "high"])
        rows[2].update(capabilities={"reasoning": True}, reasoning_efforts=[])
        rows[3].update(capabilities={"reasoning": True})
        rows[4].update(capabilities={"reasoning": False})
        self._cache(rows)
        declared = self.profile.model_capabilities
        self.assertEqual(declared["flash"]["reasoning_efforts"], ["low", "high", "max"])
        self.assertEqual(declared["medium"]["reasoning_efforts"], ["none", "high"])
        # Mistral refused the field for this one, whatever its catalog row says.
        self.assertEqual(declared["rejects"], {"supports_reasoning": False})
        self.assertEqual(declared["unknown"], {"supports_reasoning": True})
        self.assertEqual(declared["plain"], {"supports_reasoning": False})

    def test_every_level_maps_to_one_the_model_accepts(self):
        ladder = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
        expected = {
            ("low", "high", "max"): ("low", "low", "low", "low", "high", "high", "max"),
            ("low", "medium", "high"): ("low", "low", "low", "medium", "high", "high", "high"),
            ("none", "high"): ("none", "high", "high", "high", "high", "high", "high"),
            ("none", "low", "high", "xhigh", "max"): ("none", "low", "low", "low", "high", "xhigh", "max"),
        }
        rows = self._rows(tuple(f"m{i}" for i in range(len(expected))))
        for row, levels in zip(rows, expected):
            row["reasoning_efforts"] = list(levels)
        self._cache(rows)
        for row, sent in zip(rows, expected.values()):
            for asked, wire in zip(ladder, sent):
                with self.subTest(levels=row["reasoning_efforts"], asked=asked):
                    config = {"enabled": asked != "none", "effort": asked}
                    self.assertEqual(
                        self.profile.build_api_kwargs_extras(reasoning_config=config, model=row["id"]),
                        ({}, {"reasoning_effort": wire}))

    def test_the_picked_effort_reaches_the_request(self):
        rows = self._rows(("alpha", "plain"))
        rows[0]["reasoning_efforts"] = ["low", "high", "max"]
        rows[1]["capabilities"] = {"completion_chat": True, "reasoning": False}
        self._cache(rows)
        extras = self.profile.build_api_kwargs_extras
        def sent(model, config):
            return extras(reasoning_config=config, model=model, supports_reasoning=False)
        self.assertEqual(sent("alpha", {"enabled": True, "effort": "high"}), ({}, {"reasoning_effort": "high"}))
        self.assertEqual(sent("alpha", {"enabled": True, "effort": "medium"}), ({}, {"reasoning_effort": "low"}))
        self.assertEqual(sent("alpha", {"enabled": False}), ({}, {"reasoning_effort": "low"}))
        self.assertEqual(sent("unknown", {"enabled": True, "effort": "high"}), ({}, {"reasoning_effort": "high"}))
        self.assertEqual(sent("alpha", None), ({}, {}))
        self.assertEqual(sent("alpha", {"enabled": True}), ({}, {}))
        self.assertEqual(sent("plain", {"enabled": True, "effort": "high"}), ({}, {}))

    def test_cache_home_follows_the_profile_core_is_bound_to(self):
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: self.home / "profiles" / "work"
        with mock.patch.dict(sys.modules, {"hermes_constants": constants}):
            self.assertEqual(_load_plugin()[0]._hermes_home_dir(), self.home / "profiles" / "work")

    def test_accounts_card_is_declared_for_the_desktop_providers_page(self):
        card = self.profile.account_card
        self.assertEqual(card["flow"], "pkce")
        self.assertTrue(card["cli_command"])
        self.assertTrue(callable(self.profile.start_pkce_login))
        self.assertTrue(callable(self.profile.account_status))
        self.assertTrue(callable(self.profile.disconnect_account))

    def test_account_status_reports_oauth_then_api_key_then_signed_out(self):
        with mock.patch.object(self.plugin, "_credential_source", return_value=("Vibe OIDC sign-in (ID token)", "i")), \
             mock.patch.object(self.plugin._oauth, "load_tokens", return_value={"id_token": "i", "refresh_token": "r"}):
            status = self.profile.account_status()
        self.assertTrue(status["logged_in"])
        self.assertEqual(status["source"], "oauth")
        with mock.patch.object(self.plugin, "_credential_source", return_value=("MISTRAL_API_KEY environment", "k")):
            status = self.profile.account_status()
        self.assertEqual(status["source"], "api_key")
        with mock.patch.object(self.plugin, "_credential_source", return_value=("", "")):
            self.assertFalse(self.profile.account_status()["logged_in"])

    def test_account_status_reports_the_fallback_after_vibe_budget_exhaustion(self):
        env = {"MISTRAL_API_KEY": "ordinary-key"}
        with mock.patch.object(self.plugin, "_settings", return_value={"env_key_fallback": True}), \
             mock.patch.object(self.plugin._oauth, "load_console_key", return_value="vibe-key"), \
             mock.patch.object(self.plugin._client, "os") as os_mock, \
             mock.patch.object(self.plugin._client, "vibe_budget_exhausted", return_value=True):
            os_mock.getenv.side_effect = lambda name, default="": env.get(name, default)
            status = self.profile.account_status()
        self.assertEqual(status["source"], "api_key")
        self.assertEqual(status["source_label"], "MISTRAL_API_KEY environment")

    def test_start_pkce_login_saves_the_console_key_on_complete(self):
        with mock.patch.object(self.plugin._oauth, "ConsoleLoginSession") as session_cls, \
             mock.patch.object(self.plugin._oauth, "save_console_key") as save:
            started = self.profile.start_pkce_login()
            started["on_complete"]({"api_key": "vibe-key"})
        save.assert_called_once_with("vibe-key")
        self.assertIs(started["session"], session_cls.return_value)

    def test_signing_in_loads_the_catalog_before_the_first_picker_open(self):
        with self._direct(("alpha", "beta")), mock.patch.object(self.plugin._oauth, "save_console_key"):
            self.plugin._save_console_key({"api_key": "vibe-key"})
        with mock.patch.object(self.plugin._client, "VibeClient") as factory:
            self.assertEqual(self.profile.fallback_models, ("alpha", "beta"))
        factory.assert_not_called()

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
