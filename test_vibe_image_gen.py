"""Offline tests for the hermes-vibe image-generation backend and plugin registration.

Runs against stub host modules and a loopback HTTP server: no Hermes install, no
network, no live Mistral credentials.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import types
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-image-bytes"
SAVE_STATE: dict = {"root": None, "calls": []}


def _success_response(*, image, model, prompt, aspect_ratio, provider, modality="text", extra=None):
    payload = {
        "success": True,
        "image": image,
        "model": model,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "modality": modality,
        "provider": provider,
    }
    for key, value in (extra or {}).items():
        payload.setdefault(key, value)
    return payload


def _error_response(*, error, error_type="provider_error", provider="", model="", prompt="", aspect_ratio="landscape"):
    return {
        "success": False,
        "image": None,
        "error": error,
        "error_type": error_type,
        "model": model,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "provider": provider,
    }


def _resolve_aspect_ratio(value):
    valid = ("landscape", "square", "portrait")
    v = value.strip().lower() if isinstance(value, str) else ""
    return v if v in valid else "landscape"


def _normalize_reference_images(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return None
    return [item.strip() for item in value if isinstance(item, str) and item.strip()] or None


def _save_b64_image(b64_data, *, prefix="image", extension="png"):
    raw = base64.b64decode(b64_data)
    SAVE_STATE["calls"].append((prefix, extension, raw))
    root = pathlib.Path(SAVE_STATE["root"])
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{prefix}-{len(SAVE_STATE['calls'])}.{extension}"
    path.write_bytes(raw)
    return path


def _image_gen_stub_module():
    module = types.ModuleType("agent.image_gen_provider")

    class ImageGenProvider:
        pass

    module.DEFAULT_ASPECT_RATIO = "landscape"
    module.VALID_ASPECT_RATIOS = ("landscape", "square", "portrait")
    module.ImageGenProvider = ImageGenProvider
    module.resolve_aspect_ratio = _resolve_aspect_ratio
    module.normalize_reference_images = _normalize_reference_images
    module.success_response = _success_response
    module.error_response = _error_response
    module.save_b64_image = _save_b64_image
    return module


def load_image_gen_module():
    stubs = {
        "agent": types.ModuleType("agent"),
        "agent.image_gen_provider": _image_gen_stub_module(),
    }
    stubs["agent"].image_gen_provider = stubs["agent.image_gen_provider"]
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        name = f"vibe_image_gen_test_{uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(name, HERE / "vibe_image_gen.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


class FakeClient:
    DEFAULT_BASE_URL = "https://api.mistral.ai/v1"
    ENV_KEY = "MISTRAL_API_KEY"
    MISSING_KEY_HINT = "sign in to Vibe or set MISTRAL_API_KEY"

    def __init__(self, key="vibe-key", *, env_allowed=True, native_key=None, settings=None):
        self.key = key
        self.env_allowed = env_allowed
        self.native_key_value = key if native_key is None else native_key
        self.settings = settings if settings is not None else {}
        self.calls = []

    def plugin_settings(self):
        return dict(self.settings)

    def resolve_api_key(self, settings=None):
        self.calls.append(("resolve_api_key", settings))
        return self.key

    def env_key_allowed(self, settings=None):
        self.calls.append(("env_key_allowed", settings))
        return self.env_allowed

    def vibe_native_key(self, settings=None):
        return self.native_key_value

    def user_agent(self):
        return "mistral-client-python/Mistral-Vibe/9.9.9"

    def attribution_metadata(self, session_id, *, message_id=None):
        return {
            "agent_entrypoint": "programmatic",
            "agent_version": "9.9.9",
            "client_name": "vibe_programmatic",
            "client_version": "9.9.9",
            "os": "linux",
            "arch": "amd64",
            "os_version": "test",
            "version": "9.9.9",
            "terminal_emulator": "unknown",
            "session_id": session_id,
            "call_type": "main_call",
            "call_source": "vibe_code",
            "host_kind": "local",
            "message_id": message_id or "msg-1",
        }

    def _is_vibe_budget_exhausted(self, body):
        try:
            return json.loads(body).get("type") == "billing_vibe_budget_exhausted"
        except Exception:
            return False


class _StubHandler(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        record = {
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        }
        self.server.records.append(record)
        status, headers, payload = self.server.responder(record)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def log_message(self, *args):
        pass


class StubServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        self.httpd.records = []
        self.httpd.responder = lambda record: (404, {"Content-Type": "application/json"}, '{"message":"not found"}')
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def set_responder(self, responder):
        self.httpd.responder = responder

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


def _json_response(payload, status=200):
    return status, {"Content-Type": "application/json"}, json.dumps(payload)


def _conversation_response(file_ids=(("file-1", "png"),), *, text="Here is your image", conversation_id="conv-1"):
    content = []
    if text:
        content.append({"type": "text", "text": text})
    for file_id, file_type in file_ids:
        content.append({
            "type": "tool_file",
            "tool": "image_generation",
            "file_id": file_id,
            "file_name": "image_generated_0",
            "file_type": file_type,
        })
    return {
        "conversation_id": conversation_id,
        "outputs": [
            {"type": "tool.execution", "name": "image_generation"},
            {"type": "message.output", "role": "assistant", "content": content},
        ],
        "usage": {"connectors": {"image_generation": 1}},
    }


class VibeImageGenTests(unittest.TestCase):
    def setUp(self):
        self.server = StubServer()
        self.addCleanup(self.server.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.temp_path = pathlib.Path(self.temp.name)
        SAVE_STATE["root"] = str(self.temp_path / "images")
        SAVE_STATE["calls"] = []
        self.mod = load_image_gen_module()
        env_patch = mock.patch.dict(
            "os.environ",
            {
                "VIBE_IMAGE_BASE_URL": self.server.base + "/v1",
                "VIBE_IMAGE_MODEL": "",
                "MISTRAL_API_KEY": "",
                "VIBE_API_KEY": "",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _client(self, **kwargs):
        client = FakeClient(**kwargs)
        self.client = client
        self.provider = self.mod.VibeImageGenProvider(client)
        return client

    def _success_responder(self, *, conversation=None, files=None):
        conversation = conversation if conversation is not None else _conversation_response()
        files = files if files is not None else {"file-1": PNG_BYTES}

        def respond(record):
            if record["method"] == "POST" and record["path"] == "/v1/conversations":
                return _json_response(conversation)
            for file_id, raw in files.items():
                if record["method"] == "GET" and record["path"] == f"/v1/files/{file_id}/content":
                    return 200, {"Content-Type": "image/png"}, raw
            if record["method"] == "GET" and record["path"] == "/source.png":
                return 200, {"Content-Type": "image/png"}, PNG_BYTES
            return 404, {"Content-Type": "application/json"}, '{"message":"not found"}'

        self.server.set_responder(respond)

    def _assert_clean_error(self, result, *, error_type=None, contains=()):
        """Every failure must be one readable paragraph whose UI context dedups."""
        self.assertFalse(result["success"])
        self.assertIsNone(result["image"])
        if error_type is not None:
            self.assertEqual(result["error_type"], error_type)
        error = result["error"]
        self.assertIsInstance(error, str)
        self.assertTrue(error)
        self.assertEqual(result.get("context"), error)
        self.assertNotIn("\n", error)
        self.assertNotIn("\r", error)
        self.assertLessEqual(len(error), 700)
        self.assertIn(error[-1], ".!?")
        for fragment in contains:
            self.assertIn(fragment, error)
        return error

    def test_manifest_registers_both_model_and_image_providers(self):
        self.assertEqual(self.mod.resolve_model(None, config={}, env={}), "mistral-medium-latest")
        manifest = (HERE / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("kind: backend", manifest)
        self.assertIn('version: "0.7.0"', manifest)
        self.assertIn("config_schema:", manifest)
        self.assertIn("label: Mistral Vibe Provider", manifest)

        registered = []
        ctx = types.SimpleNamespace(image_providers=[])
        ctx.register_image_gen_provider = ctx.image_providers.append
        acp = types.ModuleType("agent.acp_client")

        class FakeACPClient:
            pass

        acp.ACPClient = FakeACPClient
        agent = types.ModuleType("agent")
        agent.acp_client = acp
        agent.image_gen_provider = _image_gen_stub_module()
        providers = types.ModuleType("providers")
        base = types.ModuleType("providers.base")

        class FakeProfile:
            def __init__(self, **fields):
                self.__dict__.update(fields)

        base.ProviderProfile = FakeProfile
        providers.base = base
        providers.register_provider = registered.append
        stubs = {
            "agent": agent,
            "agent.acp_client": acp,
            "agent.image_gen_provider": agent.image_gen_provider,
            "providers": providers,
            "providers.base": base,
        }
        saved = {name: sys.modules.get(name) for name in stubs}
        root_name = f"vibe_plugin_test_{uuid.uuid4().hex}"
        sys.modules.update(stubs)
        try:
            spec = importlib.util.spec_from_file_location(root_name, HERE / "__init__.py")
            root = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(root)
            self.assertTrue(callable(root.register))
            self.assertEqual([p.name for p in registered], ["vibe"])
            root.register(ctx)
            self.assertEqual(len(ctx.image_providers), 1)
            self.assertEqual(ctx.image_providers[0].name, "vibe")
        finally:
            for name, original in saved.items():
                if original is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = original
            for name in list(sys.modules):
                if name == root_name or name.startswith(root_name + "."):
                    sys.modules.pop(name, None)

    def test_identity_catalog_setup_and_availability(self):
        provider = self.mod.VibeImageGenProvider(FakeClient(key="vibe-key"))
        self.assertEqual(provider.name, "vibe")
        self.assertEqual(provider.display_name, "Mistral Vibe")
        self.assertEqual(provider.default_model(), "mistral-medium-latest")
        rows = provider.list_models()
        self.assertEqual([row["id"] for row in rows], ["mistral-medium-latest"])
        self.assertEqual(
            provider.capabilities(),
            {"modalities": ["text", "image"], "max_reference_images": 4, "max_source_images": 4},
        )
        setup = provider.get_setup_schema()
        self.assertEqual(setup["name"], "Mistral Vibe")
        self.assertEqual(setup["env_vars"][0]["key"], "VIBE_API_KEY")
        self.assertTrue(provider.is_available())
        self.assertFalse(self.mod.VibeImageGenProvider(FakeClient(key="")).is_available())
        self.assertEqual(self.server.httpd.records, [])

    def test_model_resolution_precedence(self):
        resolve = self.mod.resolve_model
        self.assertEqual(resolve("unknown", config={}, env={}), "mistral-medium-latest")
        self.assertEqual(resolve("mistral-medium-latest", config={}, env={}), "mistral-medium-latest")
        self.assertEqual(resolve("unknown", config={"vibe": {"model": " custom-model "}}, env={}), "custom-model")
        self.assertEqual(resolve("unknown", config={}, env={"VIBE_IMAGE_MODEL": "env-model"}), "env-model")
        self.assertEqual(
            resolve("unknown", config={"vibe": {"model": "scoped"}}, env={"VIBE_IMAGE_MODEL": "env-model"}),
            "scoped",
        )
        self.assertEqual(resolve(None, config={"model": "unknown-other"}, env={}), "mistral-medium-latest")
        self.assertEqual(
            resolve("unknown", config={"vibe": {}, "model": "mistral-medium-latest"}, env={}),
            "mistral-medium-latest",
        )

    def test_aspect_ratio_prompt_instructions_in_payload(self):
        self.assertEqual(
            self.mod.orientation_instruction("landscape"),
            "Image orientation: landscape (16:9 wide).",
        )
        self.assertEqual(self.mod.orientation_instruction("square"), "Image orientation: square (1:1).")
        self.assertEqual(self.mod.orientation_instruction("portrait"), "Image orientation: portrait (9:16 tall).")
        for aspect, needle in (
            ("landscape", "16:9"),
            ("square", "1:1"),
            ("portrait", "9:16"),
        ):
            payload = self.mod.build_conversation_payload("A corgi", aspect)
            content = payload["inputs"][0]["content"]
            self.assertEqual(content[0]["type"], "text")
            self.assertIn("A corgi", content[0]["text"])
            self.assertIn(needle, content[0]["text"])
            self.assertEqual(payload["model"], "mistral-medium-latest")
            self.assertEqual(payload["tools"], [{"type": "image_generation"}])
            self.assertIs(payload["store"], False)

    def test_text_to_image_success_attribution_and_materialization(self):
        client = self._client(key="vibe-secret-key")
        conversation = _conversation_response()
        content = conversation["outputs"][1]["content"]
        content.append({
            "type": "tool_file",
            "tool": "image_generation",
            "file_id": "file-1",
            "file_name": "duplicate",
            "file_type": "png",
        })
        content.append({"type": "tool_file", "tool": "other_tool", "file_id": "file-other", "file_type": "bin"})
        self._success_responder(conversation=conversation)

        result = self.provider.generate("an orange cat", "portrait")

        self.assertTrue(result["success"])
        self.assertEqual(result["provider"], "vibe")
        self.assertEqual(result["model"], "mistral-medium-latest")
        self.assertEqual(result["prompt"], "an orange cat")
        self.assertEqual(result["aspect_ratio"], "portrait")
        self.assertEqual(result["modality"], "text")
        self.assertEqual(result["mistral_conversation_id"], "conv-1")
        self.assertEqual(result["mistral_file_ids"], ["file-1"])
        self.assertEqual(result["usage"], {"connectors": {"image_generation": 1}})
        saved_path = pathlib.Path(result["image"])
        self.assertTrue(saved_path.exists())
        self.assertEqual(saved_path.read_bytes(), PNG_BYTES)
        self.assertEqual(SAVE_STATE["calls"][0][:2], ("vibe", "png"))

        posts = [r for r in self.server.httpd.records if r["method"] == "POST"]
        gets = [r for r in self.server.httpd.records if r["method"] == "GET"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(gets), 1)  # duplicate + unrelated tool_file ignored
        request = posts[0]
        self.assertEqual(request["path"], "/v1/conversations")
        self.assertEqual(request["headers"]["authorization"], "Bearer vibe-secret-key")
        self.assertTrue(request["headers"]["user-agent"].startswith("mistral-client-python/Mistral-Vibe/"))
        self.assertTrue(request["headers"]["x-affinity"])
        payload = json.loads(request["body"])
        self.assertEqual(payload["model"], "mistral-medium-latest")
        self.assertEqual(payload["tools"], [{"type": "image_generation"}])
        self.assertIs(payload["store"], False)
        self.assertEqual(payload["metadata"]["call_source"], "vibe_code")
        self.assertEqual(payload["metadata"]["client_name"], "vibe_programmatic")
        self.assertEqual(payload["metadata"]["session_id"], request["headers"]["x-affinity"])
        text = payload["inputs"][0]["content"][0]["text"]
        self.assertIn("an orange cat", text)
        self.assertIn("9:16", text)
        download = gets[0]
        self.assertEqual(download["path"], "/v1/files/file-1/content")
        self.assertEqual(download["headers"]["authorization"], "Bearer vibe-secret-key")
        self.assertEqual(download["headers"]["x-affinity"], request["headers"]["x-affinity"])
        self.assertIn("resolve_api_key", [call[0] for call in client.calls])

    def test_multiple_images_are_saved_and_reported(self):
        self._success_responder(
            conversation=_conversation_response((("file-a", "png"), ("file-b", "jpeg"))),
            files={"file-a": PNG_BYTES, "file-b": b"\xff\xd8\xff" + b"jpeg"},
        )
        self._client()
        result = self.provider.generate("two images")
        self.assertTrue(result["success"])
        self.assertEqual(len(result["all_images"]), 2)
        self.assertEqual(len(SAVE_STATE["calls"]), 2)
        self.assertEqual([call[1] for call in SAVE_STATE["calls"]], ["png", "jpg"])

    def test_local_sources_are_inlined_ordered_and_clamped(self):
        files = []
        for index in range(6):
            path = self.temp_path / f"ref-{index}.png"
            path.write_bytes(PNG_BYTES + bytes([index]))
            files.append(path)
        self._success_responder()
        self._client()
        result = self.provider.generate(
            "edit this", "square", image_url=str(files[0]), reference_image_urls=[str(p) for p in files[1:]]
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["modality"], "image")
        post = [r for r in self.server.httpd.records if r["method"] == "POST"][0]
        content = json.loads(post["body"])["inputs"][0]["content"]
        image_chunks = [chunk for chunk in content if chunk["type"] == "image_url"]
        self.assertEqual(len(image_chunks), 4)
        decoded = [
            base64.b64decode(chunk["image_url"].split(",", 1)[1]) for chunk in image_chunks
        ]
        self.assertEqual(decoded, [PNG_BYTES + bytes([i]) for i in range(4)])
        self.assertTrue(image_chunks[0]["image_url"].startswith("data:image/png;base64,"))

    def test_remote_source_is_fetched_and_inlined(self):
        self._success_responder()
        self._client()
        result = self.provider.generate("use ref", image_url=self.server.base + "/source.png")
        self.assertTrue(result["success"])
        post = [r for r in self.server.httpd.records if r["method"] == "POST"][0]
        chunk = json.loads(post["body"])["inputs"][0]["content"][1]
        self.assertEqual(chunk["type"], "image_url")
        self.assertEqual(base64.b64decode(chunk["image_url"].split(",", 1)[1]), PNG_BYTES)
        source_get = [r for r in self.server.httpd.records if r["path"] == "/source.png"][0]
        self.assertNotIn("authorization", source_get["headers"])

    def test_remote_source_too_large_is_rejected(self):
        self.server.set_responder(
            lambda r: (200, {"Content-Type": "image/png"}, PNG_BYTES + b"x" * 100)
            if r["path"] == "/source.png"
            else (404, {}, "")
        )
        self._client()
        with mock.patch.object(self.mod, "MAX_SOURCE_BYTES", 8):
            result = self.provider.generate("use ref", image_url=self.server.base + "/source.png")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "invalid_input")

    def test_data_url_and_bad_source_inputs(self):
        data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        chunk = self.mod.load_source_image(data_url)
        self.assertEqual(chunk["image_url"], data_url)
        text_file = self.temp_path / "notes.txt"
        text_file.write_text("hello", encoding="utf-8")
        for source in (
            "file:///nope.png",
            "data:image/png;notbase64,abc",
            "data:text/plain;base64,aGk=",
            "data:image/png;base64,!!!",
            str(self.temp_path / "missing.png"),
            str(text_file),
        ):
            with self.assertRaises(self.mod._ImageGenError) as caught:
                self.mod.load_source_image(source)
            self.assertEqual(caught.exception.error_type, "invalid_input")
        self._client()
        result = self.provider.generate("x", image_url="file:///nope.png")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "invalid_input")
        self.assertEqual(self.server.httpd.records, [])

    def test_empty_prompt_and_missing_credential_do_not_hit_network(self):
        self._client()
        result = self.provider.generate("   ")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "invalid_input")
        self.provider = self.mod.VibeImageGenProvider(FakeClient(key=""))
        result = self.provider.generate("an orange cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "auth_error")
        self.assertIn("credentials", result["error"])
        self.assertEqual(self.server.httpd.records, [])

    def test_http_errors_and_invalid_json_are_mapped_without_leaking_key(self):
        self._client(key="vibe-secret-key")
        cases = (
            (401, {"error": {"message": "bad token"}}, "auth_error"),
            (500, {"message": "boom"}, "provider_error"),
        )
        for status, body, expected in cases:
            with self.subTest(status=status):
                self.server.httpd.records.clear()
                self.server.set_responder(lambda record, s=status, b=body: _json_response(b, s))
                result = self.provider.generate("cat")
                self.assertFalse(result["success"])
                self.assertEqual(result["error_type"], expected)
                self.assertNotIn("vibe-secret-key", result["error"])
                self.assertIn(str(status), result["error"])
        self.server.set_responder(lambda record: (200, {"Content-Type": "application/json"}, "{not json"))
        result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "provider_error")
        self.assertIn("invalid JSON", result["error"])

    def test_text_only_response_is_empty_response(self):
        self._success_responder(
            conversation=_conversation_response((), text="I cannot generate that image."),
        )
        self._client(key="vibe-key")
        result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "empty_response")
        self.assertIn("I cannot generate that image.", result["error"])

    def test_timeout_connection_and_empty_download_errors(self):
        self._client()
        with mock.patch.object(self.mod, "_open_url", side_effect=TimeoutError("timed out")):
            result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "timeout")
        with mock.patch.object(self.mod, "_open_url", side_effect=OSError("connection refused")):
            result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "connection_error")
        self._success_responder(files={"file-1": b""})
        result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "empty_response")
        self.assertIn("0 bytes", result["error"])

    def test_unexpected_exception_is_wrapped(self):
        self._client()
        with mock.patch.object(
            self.provider, "_post_conversation", side_effect=RuntimeError("boom")
        ):
            result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="provider_error",
            contains=("Unexpected", "boom", "Hermes logs"),
        )

    def test_known_http_errors_have_clear_single_paragraph_ui_copy(self):
        self._client(key="vibe-secret-key")
        cases = (
            (401, {"error": {"message": "bad token"}}, "auth_error", ("Mistral rejected", "API key")),
            (402, {"message": "unrelated payment error"}, "provider_error", ("HTTP 402", "billing")),
            (429, {"message": "too many requests"}, "provider_error", ("rate-limited", "try again")),
            (400, {"message": "bad model"}, "provider_error", ("rejected", "prompt")),
            (404, {"message": "model not found"}, "provider_error", ("HTTP 404", "configured model")),
            (500, {"message": "boom"}, "provider_error", ("HTTP 500", "Try again")),
        )
        for status, body, expected, fragments in cases:
            with self.subTest(status=status):
                self.server.httpd.records.clear()
                self.server.set_responder(
                    lambda record, s=status, b=body: _json_response(b, s)
                )
                result = self.provider.generate("cat")
                error = self._assert_clean_error(
                    result, error_type=expected, contains=fragments
                )
                self.assertIn(str(status), error)
                self.assertNotIn("vibe-secret-key", error)
                self.assertNotIn('{"', error)

    def test_transport_empty_and_input_errors_have_clear_ui_copy(self):
        self._client()
        with mock.patch.object(self.mod, "_open_url", side_effect=TimeoutError("timed out")):
            result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="timeout",
            contains=("Mistral image generation timed out", "Check your connection"),
        )

        with mock.patch.object(self.mod, "_open_url", side_effect=OSError("connection refused")):
            result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="connection_error",
            contains=("connection error", "connection refused", "Check your connection"),
        )

        self._success_responder(files={"file-1": b""})
        result = self.provider.generate("cat")
        self._assert_clean_error(
            result, error_type="empty_response", contains=("0 bytes", "Try again")
        )

        self._success_responder(
            conversation=_conversation_response((), text="I cannot generate that image.")
        )
        result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="empty_response",
            contains=("did not return an image file", "I cannot generate that image."),
        )

        self._success_responder(conversation=_conversation_response((), text=""))
        result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="empty_response",
            contains=("did not return an image file", "rephrasing the prompt"),
        )

        result = self.provider.generate("   ")
        self._assert_clean_error(
            result,
            error_type="invalid_input",
            contains=("Prompt is required", "Describe the image"),
        )
        self.provider = self.mod.VibeImageGenProvider(FakeClient(key=""))
        result = self.provider.generate("an orange cat")
        self._assert_clean_error(
            result,
            error_type="auth_error",
            contains=("No Mistral/Vibe credentials", "sign in to Vibe"),
        )

        self.server.httpd.records.clear()
        self._client()
        result = self.provider.generate("x", image_url="file:///nope.png")
        self._assert_clean_error(
            result, error_type="invalid_input", contains=("Source image file not found",)
        )
        self.assertEqual(self.server.httpd.records, [])

    def test_download_and_save_failures_have_clear_ui_copy(self):
        self._client(key="vibe-key")

        def respond(record):
            if record["method"] == "POST":
                return _json_response(_conversation_response())
            return _json_response({"message": "disk broke"}, 500)

        self.server.set_responder(respond)
        result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="provider_error",
            contains=("HTTP 500", "file download", "disk broke"),
        )

        self._success_responder()
        with mock.patch.object(self.mod, "save_b64_image", side_effect=OSError("disk full")):
            result = self.provider.generate("cat")
        self._assert_clean_error(
            result,
            error_type="io_error",
            contains=("could not save", "Hermes cache", "disk full"),
        )

    def test_long_error_messages_stay_single_paragraph(self):
        long_text = " ".join(["word"] * 400)
        normalized = self.mod._normalize_error_message("first line\n\n" + long_text)
        self.assertNotIn("\n", normalized)
        self.assertLessEqual(len(normalized), 700)
        self.assertTrue(normalized.endswith("..."))

        self._client(key="vibe-key")
        self.server.set_responder(
            lambda record: _json_response({"message": "x" * 2000}, 500)
        )
        result = self.provider.generate("cat")
        self._assert_clean_error(result, error_type="provider_error", contains=("HTTP 500",))

    def test_oversized_data_url_is_rejected(self):
        data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        with mock.patch.object(self.mod, "MAX_SOURCE_BYTES", 8):
            with self.assertRaises(self.mod._ImageGenError) as caught:
                self.mod.load_source_image(data_url)
        self.assertEqual(caught.exception.error_type, "invalid_input")

    def test_budget_exhausted_retries_once_with_mistral_api_key(self):
        self._client(key="vibe-key", env_allowed=True)
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "api-key"}):
            calls = {"n": 0}

            def respond(record):
                if record["method"] == "POST":
                    calls["n"] += 1
                    if record["headers"].get("authorization") == "Bearer vibe-key":
                        return _json_response({"type": "billing_vibe_budget_exhausted", "message": "empty"}, 402)
                    return _json_response(_conversation_response())
                return 200, {"Content-Type": "image/png"}, PNG_BYTES

            self.server.set_responder(respond)
            result = self.provider.generate("cat")
        self.assertTrue(result["success"])
        posts = [r for r in self.server.httpd.records if r["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["headers"]["authorization"], "Bearer vibe-key")
        self.assertEqual(posts[1]["headers"]["authorization"], "Bearer api-key")
        self.assertIn("metadata", json.loads(posts[0]["body"]))
        self.assertNotIn("metadata", json.loads(posts[1]["body"]))

        self.server.httpd.records.clear()
        self._client(key="vibe-key", env_allowed=False)
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "api-key"}):
            self.server.set_responder(
                lambda record: _json_response({"type": "billing_vibe_budget_exhausted", "message": "empty"}, 402)
            )
            result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "provider_error")
        self.assertEqual(len([r for r in self.server.httpd.records if r["method"] == "POST"]), 1)
        self._assert_clean_error(
            result,
            error_type="provider_error",
            contains=("env_key_fallback=false", "Vibe usage resets", "pay-as-you-go"),
        )

    def test_conversations_budget_402_shape_retries_without_metadata(self):
        self._client(key="vibe-key", env_allowed=True)
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "api-key"}):
            def respond(record):
                if record["method"] == "POST":
                    if record["headers"].get("authorization") == "Bearer vibe-key":
                        return _json_response(
                            {
                                "object": "Error",
                                "message": (
                                    "Your plan's monthly included Vibe usage is used up - "
                                    "resets 2027-01-01 00:00 UTC. Enable pay-as-you-go to keep going."
                                ),
                                "type": "invalid_request_error",
                                "code": 3304,
                            },
                            402,
                        )
                    return _json_response(_conversation_response())
                return 200, {"Content-Type": "image/png"}, PNG_BYTES

            self.server.set_responder(respond)
            result = self.provider.generate("cat")
        self.assertTrue(result["success"])
        posts = [r for r in self.server.httpd.records if r["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0]["headers"]["authorization"], "Bearer vibe-key")
        self.assertEqual(posts[1]["headers"]["authorization"], "Bearer api-key")
        self.assertIn("metadata", json.loads(posts[0]["body"]))
        self.assertNotIn("metadata", json.loads(posts[1]["body"]))

    def test_fallback_also_quota_exhausted_reports_clear_error(self):
        self._client(key="vibe-key", env_allowed=True)
        body = {
            "object": "Error",
            "message": (
                "Your plan's monthly included Vibe usage is used up - "
                "resets 2027-01-01 00:00 UTC. Enable pay-as-you-go to keep going."
            ),
            "type": "invalid_request_error",
            "code": 3304,
        }
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "api-key"}):
            self.server.set_responder(lambda record: _json_response(body, 402))
            result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "provider_error")
        self._assert_clean_error(
            result,
            error_type="provider_error",
            contains=(
                "Both the Vibe credential and MISTRAL_API_KEY",
                "resets 2027-01-01 00:00 UTC",
                "pay-as-you-go",
            ),
        )
        self.assertEqual(len([r for r in self.server.httpd.records if r["method"] == "POST"]), 2)

    def test_quota_error_without_mistral_api_key_reports_missing_fallback(self):
        self._client(key="vibe-key", env_allowed=True)
        body = {
            "object": "Error",
            "message": "Your plan's monthly included Vibe usage is used up - resets 2027-01-01 00:00 UTC.",
            "type": "invalid_request_error",
            "code": 3304,
        }
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": ""}):
            self.server.set_responder(lambda record: _json_response(body, 402))
            result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "provider_error")
        self._assert_clean_error(
            result,
            error_type="provider_error",
            contains=(
                "MISTRAL_API_KEY is not set",
                "Image generation will keep failing until the Vibe usage resets",
            ),
        )
        self.assertEqual(len([r for r in self.server.httpd.records if r["method"] == "POST"]), 1)

    def test_non_budget_402_does_not_retry(self):
        self._client(key="vibe-key", env_allowed=True)
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "api-key"}):
            self.server.set_responder(
                lambda record: _json_response(
                    {"object": "Error", "message": "unrelated payment error", "type": "payment_error", "code": 9999},
                    402,
                )
            )
            result = self.provider.generate("cat")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_type"], "provider_error")
        self.assertEqual(len([r for r in self.server.httpd.records if r["method"] == "POST"]), 1)

    def test_non_native_api_key_omits_vibe_metadata(self):
        self._client(key="api-key", native_key="")
        self._success_responder()
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "api-key"}):
            result = self.provider.generate("cat")
        self.assertTrue(result["success"])
        post = [r for r in self.server.httpd.records if r["method"] == "POST"][0]
        self.assertEqual(post["headers"]["authorization"], "Bearer api-key")
        self.assertNotIn("metadata", json.loads(post["body"]))


if __name__ == "__main__":
    unittest.main()
