# vibe-hermes-provider: mini Vibe client (direct Mistral API)

Date: 2026-12-15
Status: approved — implemented (see docs/superpowers/plans/2026-12-15-vibe-mini-client.md)

## Intent

Make `hermes-vibe` behave like a first-class Hermes model provider — parity with the
built-in Anthropic provider and `claude-subscription-directsdk`: **Hermes owns the loop,
the tools, the approvals and the context; Vibe is only the model backend.** Keep the
reason this plugin exists: the call is made with the user's own Vibe credential and
carries Vibe's attribution, so usage stays on the Vibe allowance.

## Why not the current ACP path

Read from `agent/acp_client.py` + `agent/acp_openai_bridge.py` in Hermes and this
plugin's `__init__.py`:

- **Hermes' tools never run.** `_create_chat_completion` sets `tools=None` and
  `_run_prompt` strips `_PROMPT_PREAMBLE`, so Hermes never receives a tool call. Memory,
  skills, MCP, browser, todo, delegate are invisible to the model; only Vibe's own
  bash/read/write/grep run, with Vibe's approvals.
- **Permission requests are cancelled.** `ACPClient._handle_server_message` answers
  `session/request_permission` with `{"outcome":"cancelled"}`. Vibe's default policy is
  `ask`, so any tool that asks is denied — the tool-call failures seen in use.
- **Fresh process + fresh session every turn.** `_session()` spawns `vibe-acp` per
  request and calls `session/new`; the whole Hermes transcript is flattened to one text
  blob and re-read from scratch — no prompt cache, growing cost.
- **Context is blind and lossy.** `usage` is hardcoded zeros (Hermes' `/context` and
  compaction cannot see it), images dropped, no real streaming.
- **`vibe-acp` takes no flags**, so Vibe's own system prompt and tools cannot be turned
  off in ACP mode.

## Approaches considered

| | How | Trade-off | Verdict |
|---|---|---|---|
| A | Fix the ACP bridge | `vibe-acp` has no flags; Vibe's prompt and tools stay in the session and fight Hermes' | keep as-is, fallback |
| B | Drive `vibe -p` headless as a request-scoped model client | one Vibe session saved per model call (~1 MB each); journal-entry streaming, not token deltas; AGENTS.md still appended to the prompt; Vibe's own system prompt needs replacing | **fallback mode** |
| C | Direct API with Vibe's key | billing attribution unverified | superseded by D |
| D | **Our own mini Vibe client**: speak Mistral's API directly, using Vibe's credential and Vibe's attribution signals | billing attribution unverified; we own the request shape | **chosen — default mode** |

Vibe is open source (Python, `mistral-vibe`), so D is just doing by hand what
`vibe -p` does on the wire — minus the agent loop, the journal, the system prompt and
the subprocess.

## Part 1 — The mini Vibe client (default)

A stdlib-only module (`vibe_client.py`) that returns an OpenAI-shaped response to
Hermes. No subprocess, no Vibe session, no files written.

### Credential — Hermes-local, independent of the Vibe CLI

The plugin holds its own credential; it never reads Vibe's keyring, `~/.vibe/.env` or
any other Vibe state, and does not require the Vibe CLI to be installed at all in this
mode. Lookup, in order:

1. The plugin's own API key setting in Hermes' config
   (`plugins.entries.hermes-vibe.settings.api_key`)
2. A Vibe OAuth sign-in stored in Hermes' auth store (see below)
3. `MISTRAL_API_KEY` in the environment (for CI / one-off runs)

Declared as `env_vars=("MISTRAL_API_KEY",)` on the profile so Hermes' own setup and
auth flow can collect it. If none is set → a "set your Mistral API key or sign in"
hint.

### OAuth — Vibe sign-in, Hermes-local

The same OIDC registration Vibe's CLI uses, run by the plugin and stored in Hermes'
own auth store (`~/.hermes/auth.json`, provider `vibe`) — nothing touches Vibe's
keyring or `~/.vibe`.

- Issuer `https://auth.mistral.ai`, client id `829da7e7-628f-4795-829a-8cca609c76d4`,
  audience `https://api.mistral.ai`, scope `openid offline_access email profile`,
  loopback redirect `http://127.0.0.1:8766/callback`.
- **Browser flow** (authorization code + PKCE, the default) with the **device-code
  flow** (RFC 8628) as the fallback when no browser can be opened or the port is busy.
- The **ID token** (audience `api.mistral.ai`) is the Bearer sent to the API — that is
  what Vibe's CLI sends for its OIDC credential. The refresh token renews it: refresh
  before expiry, and on a 401 refresh once and retry the request.
- Entry points: the plugin's login hook (what `hermes auth add vibe` / `hermes model`
  call) and `hermes vibe login` / `hermes vibe logout`.
- Tokens are stored with the same private-file handling Hermes uses for its other
  OAuth providers; logout clears them and revokes the refresh token if the issuer
  advertises a revocation endpoint.

### Request

`POST https://api.mistral.ai/v1/chat/completions`

- Headers: `Authorization: Bearer <key>`, `Content-Type: application/json`,
  `Accept: text/event-stream`, `User-Agent: mistral-client-python/Mistral-Vibe/<ver>`,
  `x-affinity: <uuid>`
- Body: Hermes' `model`, `messages` (Hermes' system prompt as a normal system message),
  `tools` and `tool_choice` **natively** (no `<tool_call>` text bridge), `stream: true`,
  `temperature`, `reasoning_effort` when Hermes sets one, and the attribution
  `metadata` block below.
- `<ver>` is read from the installed `mistral-vibe` package
  (`importlib.metadata.version`) when present, else the last known version constant.

### Attribution (captured from a real Vibe 3.2.3 request)

```json
{"agent_entrypoint":"programmatic","agent_version":"3.2.3",
 "client_name":"vibe_programmatic","client_version":"3.2.3",
 "os":"windows","arch":"amd64","os_version":"10.0.26200",
 "version":"3.2.3","terminal_emulator":"unknown",
 "session_id":"<uuid>","call_type":"main_call",
 "call_source":"vibe_code","host_kind":"local","message_id":"<uuid>"}
```

`call_source: "vibe_code"` is what Vibe labels its calls with everywhere in its source;
`client_name` varies per surface (`vibe_programmatic` headless, `vibe_acp` ACP,
`vibe_client` interactive). Which field Mistral's billing split keys on is server-side
and not observable from the client — so all of them are sent, and the README's billing
check (Vibe figure moves, API figure does not) is the test.

### Response

- Parse the SSE stream into OpenAI chunks as tokens arrive (real token deltas),
  including `tool_calls` deltas, `finish_reason`, and `usage` (prompt, completion,
  cached tokens) so Hermes' context accounting and compaction work.
- Non-streaming fallback for callers that pass `stream=False`.
- Errors mapped to the existing hints: 401 → `vibe --setup`, 429 → rate limit text.

### Models

`GET /v1/models` (or `/v1/model-catalog?surface=vibe-code`, which Vibe itself calls and
carries context limits, thinking levels and pricing) → `fetch_models()` and
`discover_models()`, plus context length for Hermes' context window. Cached 60 s as
today.

### Vision

`supports_vision=True`: images in Hermes messages go out as Mistral image content
blocks (the API takes them; the old ACP path dropped them).

## Part 2 — Fallback: headless `vibe -p`

If the direct call is rejected or the billing check shows the wrong bucket, a setting
switches to the headless mode: `vibe -p --output streaming --max-turns 1
--system-prompt-file <hermes prompt> --enabled-tools __hermes_none__ --model <alias>
--output-dir <tmp> --prompt-file <tmp>`, parsing the NDJSON journal and `export.json`.
Same Hermes-owned loop; costs one Vibe session per call and journal-level streaming.
ACP stays as it is for anyone already on it.

## Non-goals

- No Vibe patching, no version pin, no credential writes.
- No ACP work.
- No OAuth (OIDC) token support in v1 — API key only; the keyring OIDC entry
  (`ai.mistral.vibe.oidc`) is a follow-up.

## Testing

- Unit tests against a local HTTP stub: request shape (headers, metadata, tools,
  reasoning_effort), SSE → OpenAI chunk mapping, usage mapping, tool_calls deltas,
  error mapping, credential lookup order (env → .env → credential store).
- Live check: `hermes -z 'Reply with OK.' --provider vibe` and one turn that needs a
  Hermes tool (e.g. `todo`), confirming the tool call arrives in Hermes and its result
  goes back.
- Billing check from the README after the first live run.

## Calls made (check these while reading)

1. Mini client is stdlib-only; the credential is Hermes-local (API key setting, then
   OAuth tokens in `~/.hermes/auth.json`, then `MISTRAL_API_KEY` env) — never read
   from Vibe's keyring or `~/.vibe`.
2. OAuth reuses Vibe's own OIDC client id and loopback redirect, and sends the ID
   token as the Bearer (what Vibe's CLI does).
3. Attribution sends every signal Vibe sends, since the billing key is server-side.
4. Headless `vibe -p` kept as a switchable fallback; ACP untouched.
5. `User-Agent` version read from the installed `mistral-vibe` when present, else a
   constant (the direct mode does not require Vibe to be installed).
