"""The mini Vibe client against a local HTTP stub: request shape, SSE, tool calls, usage."""

from __future__ import annotations

import io
import json
import urllib.error
import pathlib
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import vibe_client  # noqa: E402


class _Stub:
    """A tiny Mistral-shaped server: records requests, replays a scripted response."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.status = 200
        self.body = b""
        self.sse: list[bytes] = []
        self.models: list[dict] = []
        self.responses: list[tuple[int, bytes]] = []
        self.request_barrier: threading.Barrier | None = None
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                pass

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length)
                stub.requests.append(
                    {"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": json.loads(raw)}
                )
                barrier = stub.request_barrier
                if barrier is not None:
                    barrier.wait(timeout=5)
                status, body = stub.responses.pop(0) if stub.responses else (stub.status, stub.body)
                if status != 200:
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if stub.sse:
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    for line in stub.sse:
                        self.wfile.write(line)
                        self.wfile.flush()
                    return
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                stub.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": None})
                payload = json.dumps({"data": stub.models}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _sse(obj: dict) -> bytes:
    return ("data: " + json.dumps(obj) + "\n\n").encode()


class VibeClientTest(unittest.TestCase):
    def setUp(self) -> None:
        vibe_client._EXHAUSTED_VIBE_CREDENTIALS.clear()
        self.stub = _Stub()
        self.addCleanup(self.stub.close)

    def _client(self, **kwargs) -> vibe_client.VibeClient:
        kwargs.setdefault("api_key", "test-key")
        return vibe_client.VibeClient(base_url=self.stub.base_url, **kwargs)

    def test_request_carries_vibe_headers_and_metadata(self):
        self.stub.body = json.dumps(
            {"model": "m", "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}]}
        ).encode()
        client = self._client()
        client.chat.completions.create(
            model="m",
            messages=[{"role": "user", "content": "hello"}],
            tools=[{"type": "function", "function": {"name": "todo"}}],
            tool_choice="auto",
            reasoning_effort="high",
        )
        request = self.stub.requests[-1]
        self.assertEqual(request["path"], "/v1/chat/completions")
        headers = request["headers"]
        self.assertEqual(headers["authorization"], "Bearer test-key")
        self.assertTrue(headers["user-agent"].startswith("mistral-client-python/Mistral-Vibe/"))
        self.assertEqual(headers["x-affinity"], client.session_id)
        body = request["body"]
        self.assertEqual(body["model"], "m")
        self.assertEqual(body["tools"][0]["function"]["name"], "todo")
        self.assertEqual(body["tool_choice"], "auto")
        self.assertEqual(body["reasoning_effort"], "high")
        metadata = body["metadata"]
        self.assertEqual(metadata["call_source"], "vibe_code")
        self.assertEqual(metadata["client_name"], "vibe_programmatic")
        self.assertEqual(metadata["agent_entrypoint"], "programmatic")
        self.assertEqual(metadata["session_id"], client.session_id)
        self.assertTrue(metadata["message_id"])

    def test_stream_assembles_text_and_tool_call_deltas(self):
        self.stub.sse = [
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hel"}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"content": "lo"}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function", "function": {"name": "todo", "arguments": "{\"action\":"}}]}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "\"read\"}"}}]}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                  "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15,
                            "prompt_tokens_details": {"cached_tokens": 4}}}),
            b"data: [DONE]\n\n",
        ]
        chunks = list(self._client().chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}], stream=True))
        text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
        self.assertEqual(text, "Hello")
        calls = [tc for c in chunks if c.choices and c.choices[0].delta.tool_calls for tc in c.choices[0].delta.tool_calls]
        self.assertEqual(calls[0].id, "call_1")
        self.assertEqual(calls[0].function.name, "todo")
        arguments = "".join(tc.function.arguments or "" for tc in calls)
        self.assertEqual(json.loads(arguments), {"action": "read"})
        self.assertEqual(chunks[-1].choices[0].finish_reason, "tool_calls")
        self.assertEqual(chunks[-1].usage.prompt_tokens, 12)
        self.assertEqual(chunks[-1].usage.prompt_tokens_details.cached_tokens, 4)

    def test_stream_without_done_or_finish_raises(self):
        self.stub.sse = [_sse({"model": "m", "choices": [{"index": 0, "delta": {"content": "partial"}}]})]
        with self.assertRaises(vibe_client.VibeAPIError):
            list(self._client().chat.completions.create(model="m", messages=[], stream=True))

    def test_non_stream_completion_shape(self):
        self.stub.body = json.dumps(
            {
                "model": "m",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {"id": "call_9", "type": "function", "function": {"name": "todo", "arguments": "{\"action\":\"read\"}"}}
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }
        ).encode()
        completion = self._client().chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
        message = completion.choices[0].message
        self.assertEqual(message.tool_calls[0].function.name, "todo")
        self.assertEqual(completion.choices[0].finish_reason, "tool_calls")
        self.assertEqual(completion.usage.total_tokens, 7)

    def test_stream_splits_thinking_chunks_into_reasoning(self):
        self.stub.sse = [
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"content": [
                {"type": "thinking", "thinking": [{"type": "text", "text": "17*23"}]}]}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"content": [
                {"type": "thinking", "thinking": [{"type": "text", "text": " is 391"}]}]}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {"content": [
                {"type": "text", "text": "391"}]}}]}),
            _sse({"model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        ]
        chunks = list(self._client().chat.completions.create(model="m", messages=[], stream=True))
        text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
        thinking = "".join(c.choices[0].delta.reasoning_content or "" for c in chunks if c.choices)
        self.assertEqual(text, "391")
        self.assertEqual(thinking, "17*23 is 391")
        self.assertTrue(all(isinstance(c.choices[0].delta.content, (str, type(None))) for c in chunks if c.choices))

    def test_a_400_persists_levels_through_the_client_callback(self):
        learned = []
        client = self._client()
        client._effort_persistence = lambda model, levels: learned.append((model, levels)) or True
        self.stub.status = 400
        self.stub.body = json.dumps({"message": "reasoning_effort max is not supported for this model, "
                                                "supported values: ['low', 'high']"}).encode()
        with self.assertRaises(vibe_client.VibeAPIError):
            client.chat.completions.create(model="alpha", messages=[], reasoning_effort="max")
        self.assertEqual(learned, [("alpha", ("low", "high"))])

    def test_reasoning_replay_is_sent_as_thinking_chunks(self):
        self.stub.body = json.dumps(
            {"model": "m", "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        ).encode()
        self._client().chat.completions.create(
            model="m",
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello", "reasoning_content": "they greeted me"},
                {"role": "user", "content": "say ok"},
            ],
        )
        sent = self.stub.requests[-1]["body"]["messages"][1]
        self.assertNotIn("reasoning_content", sent)
        self.assertEqual(sent["content"][0]["type"], "thinking")
        self.assertEqual(sent["content"][0]["thinking"][0]["text"], "they greeted me")
        self.assertEqual(sent["content"][1], {"type": "text", "text": "hello"})

    def test_non_stream_thinking_chunks_become_reasoning(self):
        self.stub.body = json.dumps(
            {"model": "m", "choices": [{"message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": [{"type": "text", "text": "hmm"}]},
                {"type": "text", "text": "answer"}]}, "finish_reason": "stop"}]}
        ).encode()
        message = self._client().chat.completions.create(model="m", messages=[]).choices[0].message
        self.assertEqual(message.content, "answer")
        self.assertEqual(message.reasoning_content, "hmm")

    def test_exhausted_vibe_budget_falls_back_to_api_key_when_enabled(self):
        exhausted = json.dumps({"type": "billing_vibe_budget_exhausted", "code": "2304"}).encode()
        success = json.dumps({"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()
        self.stub.body = success
        self.stub.sse = [
            _sse({"model": "m", "choices": [{"delta": {"role": "assistant", "content": "ok"}}]}),
            _sse({"model": "m", "choices": [{"delta": {}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        ]
        self.stub.responses = [(402, exhausted), (200, success)]
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "ordinary-api-key"}, clear=False):
            client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": True})
            chunks = list(client.chat.completions.create(model="m", messages=[], stream=True))
            self.assertEqual("".join(chunk.choices[0].delta.content or "" for chunk in chunks), "ok")
            self.stub.sse = []
            client.chat.completions.create(model="m", messages=[])
            fresh_client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": True})
            self.assertEqual(fresh_client._key(), "ordinary-api-key")
            fresh_client.chat.completions.create(model="m", messages=[])
        self.assertEqual(
            [request["headers"]["authorization"] for request in self.stub.requests],
            ["Bearer vibe-plan-key", "Bearer ordinary-api-key", "Bearer ordinary-api-key", "Bearer ordinary-api-key"],
        )

    def test_reasoning_400_after_fallback_still_learns_and_retries(self):
        exhausted = json.dumps({"type": "billing_vibe_budget_exhausted"}).encode()
        unsupported = json.dumps({"message": "reasoning_effort 'high' is not supported for this model; supported values: ['low']"}).encode()
        success = json.dumps({"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()
        self.stub.body = success
        self.stub.responses = [(402, exhausted), (400, unsupported), (200, success)]
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "ordinary-api-key"}, clear=False):
            client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": True})
            reply = client.chat.completions.create(model="m", messages=[], reasoning_effort="high")
        self.assertEqual(reply.choices[0].message.content, "ok")
        self.assertEqual([row["headers"]["authorization"] for row in self.stub.requests], [
            "Bearer vibe-plan-key", "Bearer ordinary-api-key", "Bearer ordinary-api-key",
        ])
        self.assertEqual([row["body"].get("reasoning_effort") for row in self.stub.requests], ["high", "high", "low"])

    def test_concurrent_exhausted_vibe_requests_both_retry_with_api_key(self):
        exhausted = json.dumps({"type": "billing_vibe_budget_exhausted"}).encode()
        success = json.dumps({"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()
        self.stub.body = success
        self.stub.responses = [(402, exhausted), (402, exhausted), (200, success), (200, success)]
        self.stub.request_barrier = threading.Barrier(2)
        errors = []
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "ordinary-api-key"}, clear=False):
            client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": True})
            def run_request():
                try:
                    client.chat.completions.create(model="m", messages=[])
                except Exception as exc:  # captured so the test can report thread failures
                    errors.append(exc)
            workers = [threading.Thread(target=run_request) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)
        self.assertFalse(any(worker.is_alive() for worker in workers), "requests did not finish")
        self.assertEqual(errors, [])
        auth = [row["headers"]["authorization"] for row in self.stub.requests]
        self.assertEqual(auth.count("Bearer vibe-plan-key"), 2)
        self.assertEqual(auth.count("Bearer ordinary-api-key"), 2)

    def test_exhausted_vibe_budget_does_not_fallback_when_disabled(self):
        self.stub.responses = [
            (402, json.dumps({"type": "billing_vibe_budget_exhausted"}).encode()),
            (402, json.dumps({"type": "billing_vibe_budget_exhausted"}).encode()),
        ]
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "ordinary-api-key"}, clear=False):
            for setting in (False, "false"):
                client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": setting})
                with self.assertRaises(vibe_client.VibeAPIError):
                    client.chat.completions.create(model="m", messages=[])
        self.assertEqual(len(self.stub.requests), 2)
        self.assertEqual(
            [row["headers"]["authorization"] for row in self.stub.requests],
            ["Bearer vibe-plan-key", "Bearer vibe-plan-key"],
        )

    def test_fallback_key_exhaustion_does_not_retry_again(self):
        exhausted = json.dumps({"type": "billing_vibe_budget_exhausted"}).encode()
        self.stub.responses = [(402, exhausted), (402, exhausted)]
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "ordinary-api-key"}, clear=False):
            client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": True})
            with self.assertRaises(vibe_client.VibeAPIError):
                client.chat.completions.create(model="m", messages=[])
        self.assertEqual(
            [row["headers"]["authorization"] for row in self.stub.requests],
            ["Bearer vibe-plan-key", "Bearer ordinary-api-key"],
        )

    def test_other_402_errors_do_not_trigger_api_key_fallback(self):
        self.stub.status = 402
        self.stub.body = json.dumps({"type": "billing_payment_required", "code": "2304"}).encode()
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "ordinary-api-key"}, clear=False):
            client = self._client(api_key="vibe-plan-key", settings={"env_key_fallback": True})
            with self.assertRaises(vibe_client.VibeAPIError):
                client.chat.completions.create(model="m", messages=[])
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(self.stub.requests[0]["headers"]["authorization"], "Bearer vibe-plan-key")

    def test_401_raises_auth_error_with_hint(self):
        self.stub.status = 401
        self.stub.body = b'{"message": "Unauthorized"}'
        with self.assertRaises(vibe_client.VibeAuthError) as caught:
            self._client().chat.completions.create(model="m", messages=[])
        self.assertIn("MISTRAL_API_KEY", str(caught.exception))

    def test_missing_credential_raises_hint_not_traceback(self):
        with mock.patch.object(vibe_client, "resolve_api_key", return_value=""):
            client = vibe_client.VibeClient(base_url=self.stub.base_url)
            with self.assertRaises(vibe_client.VibeAuthError) as caught:
                client.chat.completions.create(model="m", messages=[])
        self.assertIn("hermes auth add vibe", str(caught.exception))
        self.assertIn("Settings → API keys", str(caught.exception))
        self.assertIn("MISTRAL_API_KEY", str(caught.exception))

    def test_client_exposes_the_attributes_hermes_reads(self):
        client = self._client()
        self.assertEqual(client.api_key, "test-key")
        client.api_key = "other-key"
        self.assertEqual(client.api_key, "other-key")
        self.assertEqual(client.base_url, self.stub.base_url)
        client.close()
        self.assertTrue(client.is_closed)

    def test_api_key_property_falls_back_to_resolution(self):
        with mock.patch.object(vibe_client, "resolve_api_key", return_value="resolved-key"):
            client = vibe_client.VibeClient(api_key=None)
            self.assertEqual(client.api_key, "resolved-key")

    def test_list_models_reads_the_catalog(self):
        self.stub.models = [{"id": "mistral-large-4-0"}, {"id": "zai-glm-5-3"}]
        self.assertEqual(self._client().list_models(), ["mistral-large-4-0", "zai-glm-5-3"])
        self.assertEqual(self.stub.requests[-1]["path"], "/v1/models")

    def test_list_models_offers_chat_models_only(self):
        self.stub.models = [
            {"id": "mistral-large-4-0", "capabilities": {"completion_chat": True}},
            {"id": "mistral-embed", "capabilities": {"completion_chat": False}},
            {"id": "voxtral-mini-tts-latest", "capabilities": {"completion_chat": False}},
            {"id": "mystery"},
        ]
        self.assertEqual(self._client().list_models(), ["mistral-large-4-0", "mystery"])
        self.assertEqual(len(self._client().list_models(chat_only=False)), 4)

    def test_model_notes_describe_context_vision_and_reasoning(self):
        self.stub.models = [
            {"id": "mistral-large-4-0", "max_context_length": 1048576,
              "capabilities": {"completion_chat": True, "vision": True, "reasoning": True}},
            {"id": "old-model", "max_context_length": 131072, "deprecation": "2027-01-01T00:00:00Z",
              "capabilities": {"completion_chat": True}},
        ]
        notes = self._client().model_notes()
        self.assertEqual(notes["mistral-large-4-0"], "1M ctx · vision · reasoning")
        self.assertEqual(notes["old-model"], "131k ctx · deprecated")

    def test_catalog_reasoning_levels_are_read_without_inference(self):
        self.stub.models = [
            {"id": "alpha", "capabilities": {"completion_chat": True, "reasoning": True},
             "reasoning_efforts": ["high", "low", "unsupported", "high"]},
            {"id": "plain", "capabilities": {"completion_chat": True}, "reasoning_efforts": []},
        ]
        client = self._client()
        rows = client.model_catalog()
        self.assertEqual(rows[0]["reasoning_efforts"], ["low", "high"])
        self.assertEqual(rows[1]["reasoning_efforts"], [])

    def test_empty_supported_levels_omit_reasoning_effort(self):
        client = self._client()
        client.supported_efforts = lambda model: ()
        payload = client._payload(model="plain", messages=[], tools=None, tool_choice=None,
                                  stream=False, temperature=None, reasoning_effort="high", extra={})
        self.assertNotIn("reasoning_effort", payload)

    def test_unknown_supported_levels_keep_reasoning_effort_pass_through(self):
        client = self._client()
        client.supported_efforts = lambda model: None
        payload = client._payload(model="unknown", messages=[], tools=None, tool_choice=None,
                                  stream=False, temperature=None, reasoning_effort="high", extra={})
        self.assertEqual(payload["reasoning_effort"], "high")

    def test_supported_efforts_are_parsed_from_both_mistral_messages(self):
        enum_shape = (
            "reasoning_effort none is not supported for this model, supported values: "
            "[<ReasoningEffort.high: 'high'>, <ReasoningEffort.low: 'low'>, <ReasoningEffort.medium: 'medium'>]"
        )
        list_shape = "reasoning_effort 'medium' is not supported for this model; supported values: ['low', 'high', 'max']"
        self.assertEqual(vibe_client.parse_supported_efforts(enum_shape), ("low", "medium", "high"))
        self.assertEqual(vibe_client.parse_supported_efforts(list_shape), ("low", "high", "max"))
        self.assertEqual(vibe_client.parse_supported_efforts("some other 400"), ())

    def test_clamp_effort_never_escalates_and_skips_none(self):
        self.assertEqual(vibe_client.clamp_effort("xhigh", ("low", "medium", "high")), "high")
        self.assertEqual(vibe_client.clamp_effort("medium", ("low", "high", "max")), "low")
        self.assertEqual(vibe_client.clamp_effort("minimal", ("low", "high")), "low")
        self.assertEqual(vibe_client.clamp_effort("none", ("low", "high")), "low")
        self.assertEqual(vibe_client.clamp_effort("high", ("low", "high")), "high")
        self.assertEqual(vibe_client.clamp_effort("weird", ("low", "high")), "weird")

    def test_a_model_without_reasoning_drops_the_field_and_retries(self):
        body = json.dumps({"message": "reasoning_effort is not enabled for this model", "code": "3051"}).encode()
        sent = []

        def urlopen(request, timeout=None):
            sent.append(json.loads(request.data))
            if "reasoning_effort" in sent[-1]:
                raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}).encode())

        client = vibe_client.VibeClient(api_key="k")
        with mock.patch.object(vibe_client.urllib.request, "urlopen", urlopen):
            for _ in range(2):
                reply = client.chat.completions.create(model="code", messages=[], reasoning_effort="high")
                self.assertEqual(reply.choices[0].message.content, "ok")
        self.assertEqual(["reasoning_effort" in payload for payload in sent], [True, False, False])

    def test_a_400_teaches_the_levels_clamps_and_retries_once(self):
        self.stub.status = 400
        self.stub.body = json.dumps({"message": "reasoning_effort 'medium' is not supported for this model; "
                                                "supported values: ['low', 'high', 'max']"}).encode()
        client = self._client()
        with mock.patch.dict(vibe_client._effort_vocab, {}, clear=True):
            with self.assertRaises(vibe_client.VibeAPIError):
                client.chat.completions.create(model="zai-glm-5-3", messages=[], reasoning_effort="medium")
            self.assertEqual(client.supported_efforts("zai-glm-5-3"), ("low", "high", "max"))
            self.assertEqual(self.stub.requests[-1]["body"]["reasoning_effort"], "low")
            self.stub.status = 200
            self.stub.body = json.dumps(
                {"model": "zai-glm-5-3", "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
            ).encode()
            client.chat.completions.create(model="zai-glm-5-3", messages=[], reasoning_effort="medium")
        self.assertEqual(self.stub.requests[-1]["body"]["reasoning_effort"], "low")

    def test_429_is_retried_then_succeeds(self):
        self.stub.status = 429
        self.stub.body = b'{"message": "rate limited"}'
        client = self._client()
        with mock.patch.object(vibe_client.time, "sleep") as sleep:
            with self.assertRaises(vibe_client.VibeAPIError):
                client.chat.completions.create(model="m", messages=[])
        self.assertEqual(sleep.call_count, vibe_client._MAX_RETRIES)
        self.assertEqual(len(self.stub.requests), vibe_client._MAX_RETRIES + 1)

    def test_vibe_api_key_env_is_a_fallback_behind_the_console_key(self):
        with mock.patch.dict("os.environ", {"VIBE_API_KEY": "desktop-key"}, clear=False), \
             mock.patch.object(vibe_client, "_sibling") as sibling:
            sibling.return_value.load_console_key.return_value = "console-key"
            self.assertEqual(vibe_client.vibe_native_key({}), "console-key")
            sibling.return_value.load_console_key.return_value = ""
            self.assertEqual(vibe_client.vibe_native_key({}), "desktop-key")
            self.assertEqual(vibe_client.resolve_api_key({}), "desktop-key")

    def test_env_key_fallback_can_be_switched_off(self):
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "env-key", "VIBE_API_KEY": ""}, clear=False):
            with mock.patch.object(vibe_client, "_sibling", side_effect=ImportError):
                self.assertEqual(vibe_client.resolve_api_key({"env_key_fallback": False}), "")
                self.assertEqual(vibe_client.resolve_api_key({"env_key_fallback": "false"}), "")
                self.assertEqual(vibe_client.resolve_api_key({"env_key_fallback": "0"}), "")
                self.assertEqual(vibe_client.resolve_api_key({"env_key_fallback": True}), "env-key")
                self.assertEqual(vibe_client.resolve_api_key({}), "env-key")
            # A Vibe-native credential still wins even with the env fallback off.
            with mock.patch.object(vibe_client, "_sibling") as sibling:
                sibling.return_value.load_console_key.return_value = "console-key"
                self.assertEqual(vibe_client.resolve_api_key({"env_key_fallback": False}), "console-key")

    def test_resolve_api_key_order(self):
        with mock.patch.dict("os.environ", {"MISTRAL_API_KEY": "env-key", "VIBE_API_KEY": ""}, clear=False):
            self.assertEqual(vibe_client.resolve_api_key({"api_key": "setting-key"}), "setting-key")
            with mock.patch.object(vibe_client, "_sibling") as sibling:
                sibling.return_value.load_console_key.return_value = "console-key"
                sibling.return_value.bearer_token.return_value = "oauth-token"
                self.assertEqual(vibe_client.resolve_api_key({}), "console-key")
                sibling.return_value.load_console_key.return_value = ""
                self.assertEqual(vibe_client.resolve_api_key({}), "oauth-token")
            with mock.patch.object(vibe_client, "_sibling", side_effect=ImportError):
                self.assertEqual(vibe_client.resolve_api_key({}), "env-key")


if __name__ == "__main__":
    unittest.main()
