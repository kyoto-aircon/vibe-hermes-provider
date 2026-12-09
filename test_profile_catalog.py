"""The model-list seam the ``/model`` picker and the Desktop list actually read.

``hermes_cli.models._profile_live_catalog`` calls ``profile.fetch_models()`` for an
``external_process`` provider and merges the result with ``fallback_models``. The base
implementation GETs ``<base_url>/models``; for an ACP provider that is
``acp://mistral-vibe/models``, which does not exist — so without an override the provider
registers fine and lists nothing. That was a real bug here, hence these tests: they run
against stub host modules, so they need no Hermes install.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
import unittest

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

    def test_picker_reads_the_live_ids(self):
        # This is the assertion the empty Desktop picker would have failed.
        self.assertEqual(self.profile.fetch_models(), ["alpha", "beta"])

    def test_setup_flow_shares_the_same_read(self):
        self.profile.fetch_models()
        rows = self.profile.discover_models()
        self.assertEqual([row["id"] for row in rows], ["alpha", "beta"])
        self.assertEqual(FakeACPClient.spawns, 1)

    def test_cache_expires_so_an_upgrade_is_seen(self):
        self.profile.fetch_models()
        self.plugin._models_cached_at -= self.plugin._MODELS_TTL_SECONDS + 1
        FakeACPClient.ids = ("alpha", "beta", "gamma")
        self.assertEqual(self.profile.fetch_models(), ["alpha", "beta", "gamma"])
        self.assertEqual(FakeACPClient.spawns, 2)

    def test_a_failing_cli_degrades_to_no_rows_not_an_exception(self):
        FakeACPClient.fail = True
        self.assertIsNone(self.profile.fetch_models())
        self.assertIsNone(self.profile.discover_models())

    def test_client_drops_host_resolved_command_so_it_can_rediscover(self):
        client = self.profile.create_client(command="stale", args=["--x"], model="m")
        self.assertEqual(client.kwargs, {"model": "m"})

    def test_host_tool_schemas_never_reach_the_prompt(self):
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

    def test_host_tool_call_instructions_are_stripped_from_the_prompt(self):
        # Hermes tells the agent to answer in <tool_call> blocks; Vibe then calls a tool
        # named "tool_call", which its harness refuses. Keep the transcript, drop the
        # instruction.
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
        # No matching preamble in the text: the prompt must pass through untouched.
        text = "User:" + chr(10) + "hello"
        self.plugin.VibeACPClient()._run_prompt(text, timeout_seconds=5)
        self.assertEqual(FakeACPClient.prompts[-1], text)

    def test_declaration_matches_what_the_host_expects(self):
        self.assertEqual(self.profile.name, "vibe")
        self.assertEqual(self.profile.auth_type, "external_process")
        self.assertTrue(self.profile.process_command)
        self.assertEqual(tuple(self.profile.fallback_models), ())


if __name__ == "__main__":
    unittest.main()
