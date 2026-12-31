This plan was AI-generated with minimal to no oversight.

# Vibe Image Generation Provider Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Support image generation through Mistral/Vibe in Hermes as an `image_generate` backend, selectable as `image_gen.provider: vibe`, reusing the existing Hermes Vibe credential and attribution contract.

**Architecture:** Add a self-contained `image_gen/vibe/` Hermes backend plugin (`kind: backend`) to this repository, installed as a subdirectory plugin next to the existing root model-provider plugin. The provider calls Mistral's Agents/Conversations API with the built-in `image_generation` tool (there is no standalone `/v1/images/generations` endpoint in Mistral's public API), receives `tool_file` chunks with `file_id`s, downloads the bytes from the Files API, and saves them under Hermes' generated-images cache. Text prompts become conversation inputs; source images (`image_url` / `reference_image_urls`) are inlined as `image_url` chunks (data URLs). Aspect ratio is expressed as an explicit orientation instruction in the prompt because Mistral's image tool exposes no size/aspect parameter.

**Tech Stack:** Python 3.11+ (stdlib only), `urllib.request`, `json`, `base64`, `mimetypes`, `unittest`, Hermes image-gen provider contract (`agent.image_gen_provider`), Hermes plugin manifest (`plugin.yaml` with `kind: backend`).

**Spec:** none (plan only; no separate design spec requested).

## Scope Contract

**In scope (from the request: "lets make a plan for supporting image generation through mistral in hermes as an 'image generation' provider for the image generation tool"):**

- A plan for a Hermes image-generation provider backed by Mistral/Vibe, registered via the documented image-gen plugin API and selected by `image_gen.provider`.
- Plan for packaging in this repo, credential/attribution reuse, model resolution, aspect-ratio handling, edit/reference image input, output materialization, error handling, tests, and docs.

**Out of scope:**

- Editing Hermes core, its bundled `plugins/image_gen/*`, or any Hermes Python source.
- Changing the existing `hermes-vibe` model-provider plugin's behavior or credentials.
- Implementing the code now (this task is a plan; implementation is a follow-up).
- Adding non-stdlib Python dependencies, new services, or live-network tests to CI.
- Live smoke-test execution against Mistral/Vibe (requires user credentials and is manual).

---

## Key Findings (verified against Hermes and Mistral docs)

### Hermes image-gen provider contract

- An image-gen backend is a Hermes plugin with `kind: backend`; its module-level `register(ctx)` calls `ctx.register_image_gen_provider(provider_instance)` (`hermes_cli/plugins_context.py:963`).
- Bundled providers live at `<repo>/plugins/image_gen/<name>/`; user plugins live at `~/.hermes/plugins/image_gen/<name>/`. `hermes plugins install` also supports subdirectory sources via `owner/repo#subdir` (sparse clone; see `hermes_cli/plugins_cmd.py:_resolve_git_url`, `plugins_cmd_git.py`), which installs the subdirectory as a flat user plugin under `$HERMES_HOME/plugins/<leaf>/`. A flat user `kind: backend` plugin is gated by `plugins.enabled` and loaded by the general plugin loader, so its `register(ctx)` still registers into the image-gen registry.
- Provider subclass: `agent.image_gen_provider.ImageGenProvider`; required `name` property and `generate(prompt, aspect_ratio, *, image_url=None, reference_image_urls=None, **kwargs)`.
- Helpers: `success_response`, `error_response`, `save_b64_image` (writes to `$HERMES_HOME/cache/generated/images/`), `resolve_aspect_ratio`, `normalize_reference_images`, `DEFAULT_ASPECT_RATIO`. Aspect ratios are only `landscape`, `square`, `portrait`.
- Optional hooks: `display_name`, `is_available()`, `list_models()`, `default_model()`, `get_setup_schema()`, `capabilities()`.
- `capabilities()` keys the tool reads (`tools/image_generation_tool.py:_active_image_capabilities`, `_build_dynamic_image_schema`): `modalities` (`text`, `image`), `max_reference_images`, optional `max_source_images` (combined cap including `image_url`), `supports_upscale`, `creative_controls`, `source_image_role`. Only declared capabilities are advertised in the dynamic tool schema. Declaring `modalities: ["text", "image"]` adds `image_url` and (when `max_reference_images > 1`) `reference_image_urls`. Only declare `supports_upscale` if implemented.
- Dispatch: `tools/image_generation_tool.py:_dispatch_to_plugin_provider` passes `prompt`, `aspect_ratio`, optional `model` (only when top-level `image_gen.model` is configured), declared creative controls, `image_url`, `reference_image_urls`, and `upscale`. Unknown kwargs must be ignored.
- Selection: `image_gen.provider` in `config.yaml`; the configured name must match `provider.name`. The picker/setup rows come from `agent.image_gen_registry.list_providers()` and `get_setup_schema()`.
- Model selection pattern: reference plugins use `plugins.image_gen._common.resolve_static_model` with `explicit → env → image_gen.<provider>.model → image_gen.model → default`; only known catalog ids are accepted from explicit/top-level, while provider-scoped model values may pass through verbatim.

### Mistral image-generation API

Mistral's public API has no standalone `images/generations` endpoint (verified in Mistral docs `llms.txt`, API reference, and the image-generation guide). Image generation is the built-in `image_generation` tool on the Agents/Conversations API:

- Request (one-shot conversation; `POST https://api.mistral.ai/v1/conversations`, `Authorization: Bearer <key>`):
  ```json
  {
    "model": "mistral-medium-latest",
    "tools": [{"type": "image_generation"}],
    "inputs": [
      {"role": "user", "content": [
        {"type": "text", "text": "<prompt + orientation instruction>"},
        {"type": "image_url", "image_url": "data:image/png;base64,..."}
      ]}
    ],
    "store": false
  }
  ```
  - The `POST /v1/conversations` request body supports top-level `model`, `tools` (including `ImageGenerationTool` `{"type": "image_generation"}`), `inputs` (`MessageInputEntry` content chunks: `text` and `image_url`, including data URLs per docs example `{"type":"image_url","image_url":"data:image/png;base64,iVBORw0"}`), `store`, `metadata`, `stream`, `completion_args`, `instructions`, `name` (per API reference).
  - Docs example also creates a persistent agent (`POST /v1/agents` with `tools: [{"type":"image_generation"}]`) then starts a conversation with `agent_id`. Prefer the one-shot `model` + `tools` form; if live verification shows `model`/`tools` are rejected or ignored for image generation, fall back to creating an agent (see Task 2 note) — do not silently invent unsupported fields.
- Response: `{"conversation_id": "...", "outputs": [ ... tool.execution entries ..., {"type": "message.output", "content": [{"type": "text", ...}, {"type": "tool_file", "tool": "image_generation", "file_id": "...", "file_name": "image_generated_0", "file_type": "png"}]} ...], "usage": {...}}`.
- Download bytes: `GET https://api.mistral.ai/v1/files/{file_id}/content` with the same bearer token (binary body). Push down through `save_b64_image(b64, prefix="vibe", extension=<file_type/sniffed>)` (or write bytes directly under the same cache if extension is known; reusing `save_b64_image` keeps the cache contract).
- Docs notes: Mistral's image tool has no documented aspect-ratio/size field, and `ToolConfiguration` only has `include` / `requires_confirmation`. Aspect ratio must be communicated in the prompt. The generated image comes from a third-party provider and carries its own AI marking. Image generation is subject to plan-specific daily limits.

### Credential and attribution contract to reuse

From `vibe_client.py` (`plugin_settings`, `vibe_native_key`, `env_key_allowed`, `resolve_api_key`, `user_agent`, `attribution_metadata`):

1. Plugin setting `plugins.entries.hermes-vibe.settings.api_key` (stored as `VIBE_API_KEY` by the existing plugin).
2. Vibe console key (same source the Vibe CLI uses; see `vibe_oauth.load_console_key`). The image-gen plugin is self-contained (subdir install only copies the subdir), so it must read the same Vibe CLI credential path directly or replicate `vibe_oauth`'s token lookup minimally.
3. `VIBE_API_KEY` environment variable.
4. Vibe OIDC sign-in token (ID token from the Vibe OAuth store; replicate the minimal lookup if needed).
5. `MISTRAL_API_KEY` env var only when `plugins.entries.hermes-vibe.settings.env_key_fallback` is not false (default true).

Attribution headers/metadata to send on every request (same as the model provider):
- `User-Agent: mistral-client-python/Mistral-Vibe/<installed mistral-vibe version, default fallback>`
- `x-affinity: <per-client session id>`
- `Accept: application/json`, `Content-Type: application/json`, `Authorization: Bearer <key>`
- Request-level `metadata` attribution block from `attribution_metadata(session_id)`: `agent_entrypoint: "programmatic"`, `client_name: "vibe_programmatic"`, `call_source: "vibe_code"`, `session_id`, etc. The conversations schema lists `metadata`, so include it; if the API rejects it in smoke testing, drop only that field and record why.

Budget-exhaustion parity: if a Vibe-native credential (not `MISTRAL_API_KEY`) fails with an allowance/budget-exhausted response and `env_key_fallback` is true and `MISTRAL_API_KEY` exists, retry once with `MISTRAL_API_KEY`; otherwise surface a clear error with guidance. Never log or include the key in error strings.

---

## Repo Layout / Packaging Decision

- Keep the existing root `plugin.yaml` (`kind: model-provider`, `name: hermes-vibe`) and root modules unchanged.
- Add a self-contained subdirectory plugin:
  ```
  image_gen/vibe/
  ├── plugin.yaml          # kind: backend, name: hermes-vibe-imagegen, version: 0.1.0
  ├── __init__.py          # VibeImageGenProvider + register(ctx)
  └── vibe_auth.py         # credential resolution + attribution/version helpers
  ```
- Because a subdirectory install (`hermes plugins install kyoto-aircon/vibe-hermes-provider#image_gen/vibe`) sparse-clones only `image_gen/vibe/`, the plugin must not import root files (`vibe_client.py`, `vibe_oauth.py`, `__init__.py`). Shared conventions are duplicated minimally in `vibe_auth.py`.
- Install/selection (to be validated in Task 5):
  - `hermes plugins install kyoto-aircon/vibe-hermes-provider#image_gen/vibe`
  - `hermes plugins enable <installed key>` (confirm the key/name from `hermes plugins list`; manifest name is `hermes-vibe-imagegen`, install directory leaf is `vibe`)
  - `hermes config set image_gen.provider vibe` (or `hermes tools` → Image Generation → Mistral Vibe)
- Provider id: `name = "vibe"`; `display_name = "Mistral Vibe"`. Keeping the provider id short matches the model provider id and is what `image_gen.provider: vibe` names.
- Do not add `requires_env` to `plugin.yaml` (the Vibe credential can come from config, Vibe console/OIDC sign-in, `VIBE_API_KEY`, or fallback `MISTRAL_API_KEY`; forcing a key prompt at install would imply an env var is mandatory). `get_setup_schema()` documents `VIBE_API_KEY` for the picker.

---

## Provider Behavior Specification

### Identity and catalog

- `name`: `"vibe"`
- `display_name`: `"Mistral Vibe"`
- Catalog (`list_models()`): one row for the documented orchestrator model:
  - id `mistral-medium-latest`, display `Mistral Medium (Image Generation)`, strengths/tag describing image generation via Mistral's `image_generation` tool; no invented model ids.
- `default_model()`: `"mistral-medium-latest"`.
- `get_setup_schema()`: name `"Mistral Vibe"`, badge `"paid"`, tag about image generation via Mistral with Vibe credentials; env_vars entry `VIBE_API_KEY` (prompt "Mistral / Vibe API key", url `https://console.mistral.ai/api-keys`), with alias `MISTRAL_API_KEY` noted or documented.
- `capabilities()`: `{"modalities": ["text", "image"], "max_reference_images": 4, "max_source_images": 4}`. No `supports_upscale`, no `creative_controls`, no `source_image_role`.
- `is_available()`: `True` iff `resolve_api_key()` returns a non-empty key (or a Vibe credential is present). Must not perform network I/O.

### Model resolution

1. Provider-scoped config `image_gen.vibe.model` (string, passthrough) → use verbatim.
2. Env `VIBE_IMAGE_MODEL` (string, passthrough) → use verbatim.
3. Explicit `kwargs.get("model")` or top-level `image_gen.model` only if it is a known catalog id; otherwise ignore it (it may belong to another provider, since the tool passes top-level `image_gen.model` verbatim).
4. Default `mistral-medium-latest`.
- Return the chosen model id in success and error responses.

### Prompt + aspect ratio

- Validate non-empty prompt; empty/whitespace-only prompt → `error_response(error="Prompt is required", error_type="invalid_input", ...)`.
- `aspect_ratio = resolve_aspect_ratio(aspect_ratio)`.
- Append a deterministic orientation instruction to the prompt sent to Mistral:
  - landscape → `"Image orientation: landscape (16:9 wide)."`
  - square → `"Image orientation: square (1:1)."`
  - portrait → `"Image orientation: portrait (9:16 tall)."`
- Echo the original user prompt (not the appended instruction) in the success/error response `prompt` field. Document that aspect ratio is instruction-based, not a hard size parameter.

### Image inputs (edit / reference)

- Sources = `image_url` (primary) + `normalize_reference_images(reference_image_urls)`, clamped to `max_source_images = 4`.
- If there are sources, modality = `"image"`; otherwise `"text"`.
- Convert each source to an `ImageURLChunk` in the user message content, in order:
  - Absolute local file path (Hermes passes local paths per the tool schema): read bytes (cap e.g. 25 MB), detect MIME from extension / sniff header (`image/png`, `image/jpeg`, `image/webp`, `image/gif`; fall back to `application/octet-stream`), encode as `data:<mime>;base64,<...>`. Missing/unreadable file → clear `invalid_input` error naming the path (do not leak file contents).
  - `http://`/`https://` URL: fetch client-side (timeout, 25 MB cap, same content-type allowlist) and inline as a data URL, matching the codex plugin precedent for providers that cannot reach local/signed URLs. Fetch failure → clear error with URL and reason (consider falling back to passing the bare URL only if it is a public https URL and inlining failed for a transient reason? Keep v1 deterministic: fail with a clear error, or pass bare URL if fetch fails with a non-2xx? Plan: pass the bare URL as fallback only when it is `http(s)` and response was not an HTTP error, and note this; simplest is to fail cleanly. Choose: inline with fetch; on fetch error return `invalid_input`/`provider_error` — no silent fallback.)
  - `data:` URLs: validate scheme/type and pass through as-is.
  - Any other scheme → `invalid_input` error.
- Request body: `{"model": model, "tools": [{"type": "image_generation"}], "inputs": [{"role": "user", "content": [{"type": "text", "text": effective_prompt}, <image chunks...>]}], "store": false}` plus attribution `metadata` (if accepted; see above). Do not create/persist an agent in the one-shot form. If live verification requires an agent, create one with `POST /v1/agents` using the same model/instructions/tools and pass `agent_id` in the conversation request; keep the same code path behind a small helper so tests can cover both shapes.

### Response handling and materialization

- Parse JSON; handle HTTP error status with status code and body `message`/truncated text (bounded length), JSON decode error, timeout, connection error.
- Traverse `outputs` in order; within `message.output` entries, collect content chunks where `type == "tool_file"` and (`tool == "image_generation"` or image-like `file_type` in `png/jpg/jpeg/webp/gif`). Keep order; dedupe `file_id`s.
- If no image chunk (e.g., model replied with text only, refusal, or tool error): return `error_response` with `error_type="empty_response"` and include a short excerpt of any text output (bounded) to aid diagnosis.
- For each file chunk: `GET {base}/v1/files/{file_id}/content` with bearer auth and User-Agent/x-affinity headers; check non-2xx; require non-empty bytes; save via `save_b64_image(base64.b64encode(data).decode(), prefix="vibe", extension=file_type_or_sniffed)`. File bytes are not persisted to disk before save; no temp files needed.
- Primary result: first saved path as `image` in `success_response(image=str(path), model=model, prompt=prompt, aspect_ratio=aspect, provider="vibe", modality=modality, extra={...})`.
  - `extra`: `all_images` (list of paths if >1), `attachments`/usage if useful, `mistral_conversation_id`, `mistral_file_ids`; avoid overriding standard keys. Keep `modality` `"text"` for text-to-image, `"image"` when source images were supplied.
- Errors use `error_response` with `provider="vibe"`, resolved `model`, original `prompt`, `aspect_ratio` and sensible `error_type` values: `invalid_input`, `auth_error`, `provider_error`, `timeout`, `connection_error`, `empty_response`, `io_error`. Never include the API key, auth headers, or full raw response bodies with secrets.

### HTTP implementation

- Stdlib `urllib.request` with injectable opener/`urlopen` seam for tests (module-level function or class attribute), configurable base URL (`MISTRAL_API_BASE_URL` or `VIBE_IMAGE_BASE_URL`? Keep `MISTRAL_BASE_URL`? Default `https://api.mistral.ai/v1`; allow `VIBE_IMAGE_BASE_URL` for testing/manual proxy, documented as optional).
- Timeouts: conversation request default 180s (image orchestration can be slow), file download 60s; allow env override? Keep sensible constants, documented.
- Max response size cap for JSON / image bytes (e.g. 25 MB image; bounded JSON).
- Session id per provider instance (uuid4) for `x-affinity`/`metadata.session_id`; generated lazily (no network).
- `metadata` string values per `attribution_metadata` (`agent_entrypoint`, `agent_version` = installed `mistral-vibe` version or `0.0.0` fallback matching `vibe_client.DEFAULT_VIBE_VERSION`, `client_name: vibe_programmatic`, `call_source: vibe_code`, `os`, `arch`, `os_version`, `session_id`, `call_type: main_call`, `host_kind: local`, `message_id` per request). Keep values identical to `vibe_client.py` to preserve attribution.

---

## Global Constraints

- Do not modify Hermes core or bundled plugins; only this repo's files.
- Do not modify or break the existing root model-provider plugin, its credentials, or its tests.
- All new runtime code stdlib-only; no `requests`/`httpx` dependency for the plugin (Hermes plugins may run without third-party deps). Tests stdlib-only, no network (use local stub server like `test_vibe_client.py` or an injected fake transport).
- Do not print/log/commit secrets. Error messages must not echo Authorization headers or keys.
- Preserve existing docs/tests; new tests must run in the CI matrix (`ubuntu-latest`, `macos-latest`, `windows-latest`, Python 3.11/3.13) and be listed in `.github/workflows/tests.yml`.
- No live-network CI tests. Live verification is manual and documented.

## Review Focus

- Subdir plugin is truly self-contained: no imports from repo-root modules; works when installed via sparse subdir clone into `$HERMES_HOME/plugins/...`.
- `register(ctx)` registers exactly one `ImageGenProvider` named `vibe`; manifest `kind: backend`; no accidental double-registration.
- Credential precedence and `env_key_fallback=false` honor the existing Vibe contract; no secret leakage; auth failure produces actionable errors.
- Request shape matches Mistral docs: one-shot conversations with `image_generation` tool; no invented endpoint/fields; fallback agent path tested if added.
- Aspect ratio is passed via prompt instruction and original prompt echoed; capability declaration matches what generate() actually accepts (4 source images).
- Multiple images / no image / malformed response / HTTP 4xx/5xx / timeout / missing local file / too-large image are handled without crashing the tool.
- Output files land under Hermes generated images cache with safe extension; no temp/partial files left behind.
- Tests cover RED failures first, run offline, and pass on Windows/macOS/Linux with Python 3.11/3.13.
- README documents install subdir, enabling, provider selection, credentials, model config, limitations (orientation instruction-only, third-party AI marking, plan limits), and uninstall/disable.

---

### Task 1: Self-contained plugin scaffold and auth module

**Files:**
- Create: `image_gen/vibe/plugin.yaml`
- Create: `image_gen/vibe/vibe_auth.py`
- Create: `test_vibe_image_gen.py`

**Interfaces:**
- Produces `vibe_auth.resolve_api_key(settings=None) -> str`, `vibe_auth.vibe_native_key(settings=None) -> str`, `vibe_auth.env_key_allowed(settings=None) -> bool`, `vibe_auth.vibe_version() -> str`, `vibe_auth.user_agent() -> str`, `vibe_auth.attribution_metadata(session_id) -> dict`, `vibe_auth.plugin_settings() -> dict`.
- Credential order matches root `vibe_client.py` (existing `hermes-vibe` plugin settings → Vibe console key → `VIBE_API_KEY` env → Vibe OIDC token → `MISTRAL_API_KEY` if `env_key_fallback` allows). Fail-open on missing Hermes/Vibe files.
- Manifest:
  ```yaml
  name: hermes-vibe-imagegen
  label: Mistral Vibe Image Generation
  kind: backend
  version: 0.1.0
  description: >-
    Mistral Vibe image generation for Hermes Agent: image_generate through
    Mistral's image_generation tool with Vibe's credential and attribution.
  author: kyoto-aircon
  license: MIT
  requires_hermes: ">=0.23.4"
  ```
  (Exact `requires_hermes` compatibility check against the image_gen provider contract; adjust if validated otherwise.)

- [ ] **Step 1: Write failing auth/manifest tests**

  In `test_vibe_image_gen.py`, stub host modules as `test_profile_catalog.py` does (no Hermes install). Load `image_gen/vibe/vibe_auth.py` by path. Test:
  - manifest parses with `kind: backend` and expected `name`/`version`.
  - `resolve_api_key` precedence: existing `plugins.entries.hermes-vibe.settings.api_key` wins over env; `VIBE_API_KEY` used when no settings key; `MISTRAL_API_KEY` used only when `env_key_fallback` is absent/true; `env_key_fallback: false` returns empty when only `MISTRAL_API_KEY` exists (including string `"false"`/`"0"` forms).
  - missing config / unreadable Vibe credential files fail open without raising.
  - `user_agent()` includes `mistral-client-python/Mistral-Vibe/` and version; `attribution_metadata` includes `call_source: vibe_code`, `client_name: vibe_programmatic`, `client_source` fields matching root implementation.

- [ ] **Step 2: Run tests to verify RED**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: FAIL because `image_gen/vibe/` files do not exist.

- [ ] **Step 3: Create manifest and `vibe_auth.py`**

  Implement minimal self-contained settings loading (`hermes_cli.config.load_config_readonly()` with fail-open fallback), Vibe console/OIDC token lookup replicating the root plugin's credential locations without importing root modules, env fallback flag parsing identical to `env_key_allowed`, and attribution helpers with a version fallback.

- [ ] **Step 4: Run tests to verify GREEN**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: PASS.

- [ ] **Step 5: Commit**

  ```bash
  git add image_gen/vibe/plugin.yaml image_gen/vibe/vibe_auth.py test_vibe_image_gen.py
  git commit -m "feat: scaffold Vibe image generation plugin auth" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 2: ImageGenProvider implementation and HTTP flow

**Files:**
- Create: `image_gen/vibe/__init__.py`
- Modify: `test_vibe_image_gen.py`

**Interfaces:**
- Produces `VibeImageGenProvider(ImageGenProvider)` with `name == "vibe"`, `display_name`, `list_models()`, `default_model()`, `get_setup_schema()`, `capabilities()`, `is_available()`, `generate(...)`, and module-level `register(ctx)` calling `ctx.register_image_gen_provider(VibeImageGenProvider())`.
- Internal helpers (testable): `resolve_model(...)`, `build_conversation_payload(...)`, `load_source_image(...)`, `extract_tool_files(outputs)`, `download_file(...)`, `generate(...)`.
- HTTP seam: module-level `_request_json` / `_request_bytes` (or opener parameter) so tests can inject or use a local HTTP stub server; base URL configurable for tests.

- [ ] **Step 1: Write failing provider tests**

  Cover with stubbed host `agent.image_gen_provider` helpers (location-aware save into `tempfile` dir) and a local HTTP stub or fake opener:
  - registration: `register(ctx)` calls `ctx.register_image_gen_provider` once with a provider whose `name == "vibe"`.
  - catalog/setup/capabilities: `default_model() == "mistral-medium-latest"`, `list_models()` contains it, `capabilities()` declares `["text","image"]` and 4 source images, `is_available()` false without credentials and true with `VIBE_API_KEY` (no network).
  - model resolution precedence: scoped config passthrough, env passthrough, top-level `image_gen.model` ignored when unknown and accepted when catalog id, default fallback.
  - payload: `POST /v1/conversations` body has `model`, `tools: [{"type":"image_generation"}]`, `store: false`, user message with text containing original prompt + orientation instruction for each aspect ratio, and no image chunks for text-only; with `image_url` absolute local path produces a base64 data URL chunk and `modality == "image"`; with `reference_image_urls` chunks/order and 4-image clamp; unsupported/missing local path returns `invalid_input` error.
  - remote URL source is fetched and inlined as data URL (stub server), too-large response rejected.
  - auth/attribution headers on both conversation and file download requests: `Authorization: Bearer <resolved key>`, `User-Agent` starts with `mistral-client-python/Mistral-Vibe/`, `x-affinity` present; request metadata includes attribution fields.
  - response handling: parses `tool_file` chunks from `message.output`, ignores unrelated tool/execution entries, dedupes file ids; GETs `/v1/files/<id>/content`; saves bytes via `save_b64_image` with `prefix="vibe"` and extension from `file_type` (default png); returns `success_response` dict with `image` path, original prompt, model, aspect ratio, modality, `provider == "vibe"`, and `extra` listing extras when multiple images.
  - errors: empty prompt → `invalid_input`; no tool_file/text-only → `empty_response` (with bounded text excerpt); HTTP 401/429/500 with JSON error body → `provider_error`/`auth_error` without key leakage; invalid JSON; timeout/connection error mapping; empty file bytes → error; missing credential → auth error with guidance. Budget-exhausted response with `env_key_fallback` enabled retries once with `MISTRAL_API_KEY`; with fallback disabled does not.
  - agent fallback shape: if a `create_agent` path exists, test that `POST /v1/agents` payload includes model/instructions/tools and conversation uses `agent_id`; otherwise leave a focused TODO test skipped only if truly not implemented (prefer covering both code paths).

- [ ] **Step 2: Run tests to verify RED**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: FAIL because provider implementation is absent.

- [ ] **Step 3: Implement `image_gen/vibe/__init__.py`**

  Implement provider and helpers per "Provider Behavior Specification" above. Import only stdlib + `agent.image_gen_provider` (`ImageGenProvider`, `DEFAULT_ASPECT_RATIO`, `success_response`, `error_response`, `save_b64_image`, `resolve_aspect_ratio`, `normalize_reference_images`). Keep `generate` robust to unknown kwargs (ignore extra controls/upscale). Ensure `generate` never raises for expected input/network failures; wrap unexpected exceptions into `error_response`.

- [ ] **Step 4: Run tests to verify GREEN**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: PASS.

- [ ] **Step 5: Commit**

  ```bash
  git add image_gen/vibe/__init__.py test_vibe_image_gen.py
  git commit -m "feat: implement Vibe image generation provider" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 3: CI and offline integration verification

**Files:**
- Modify: `.github/workflows/tests.yml`
- Modify: `test_vibe_image_gen.py` (if additional integration coverage is needed)

- [ ] **Step 1: Add the new test module to CI**

  Update the unit-test command to include `test_vibe_image_gen` alongside the existing modules so all three OSes and Python 3.11/3.13 run it. Ensure tests skip gracefully (or are written so no Hermes install is needed) exactly like existing host-stub tests.

- [ ] **Step 2: Verify the provider loads under a Hermes-shaped harness offline**

  In a temporary `HERMES_HOME` (or via the newest Hermes plugin-manager workspace/venv, as prior plans did), place `image_gen/vibe/{__init__.py,plugin.yaml,vibe_auth.py}` under `plugins/image_gen/vibe/` and invoke the plugin loader/registry with a fake transport; assert `agent.image_gen_registry.get_active_provider()` resolves `vibe` when `image_gen.provider: vibe` and `provider.generate` works against a stub server. Record the exact harness command in the plan/README (no real credential, no network).

- [ ] **Step 3: Validate plugin manifest**

  Run: `hermes plugins validate <installed plugin dir>` (or the repo validation path that accepts the subdir manifest) and fix any manifest issues. Report any pre-existing unrelated warnings separately.

- [ ] **Step 4: Run the complete suite**

  Run: `python -m unittest discover -p 'test_*.py'`
  Expected: exit 0, all tests pass (existing tests unaffected).

- [ ] **Step 5: Commit**

  ```bash
  git add .github/workflows/tests.yml test_vibe_image_gen.py
  git commit -m "ci: run Vibe image generation tests" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 4: Documentation and installation instructions

**Files:**
- Modify: `README.md`
- Optionally modify: root `plugin.yaml` description if it should mention the companion image-gen plugin (no behavior change).

- [ ] **Step 1: Add README "Image generation" section**

  Document:
  - What it is: Hermes `image_generate` provider `vibe` using Mistral's `image_generation` tool through the Conversations API.
  - Install: `hermes plugins install kyoto-aircon/vibe-hermes-provider#image_gen/vibe` (confirm exact command/name after Task 3 validation), `hermes plugins enable <name>`, then select via `hermes config set image_gen.provider vibe` or `hermes tools` → Image Generation → Mistral Vibe.
  - Existing users of the model-provider plugin: installing the image-gen subdir is separate; enabling the provider adds `image_gen.provider` config only, not a model-provider change.
  - Credentials: reuses `hermes-vibe`'s Vibe credential chain and `env_key_fallback`; list precedence and `VIBE_API_KEY` / `MISTRAL_API_KEY`; explain how to turn off `MISTRAL_API_KEY` fallback.
  - Config: `image_gen.vibe.model` (or `VIBE_IMAGE_MODEL`) to pick another tool-capable Mistral model; default `mistral-medium-latest`.
  - Capabilities/limitations: text-to-image and image edit/reference via up to 4 source images; aspect ratio is an orientation instruction in the prompt (no hard size parameter); Mistral's image tool may involve a third-party image provider and adds its own AI marking; daily plan limits may apply; downloads require the Files API and are cached under `$HERMES_HOME/cache/generated/images/`.
  - Tests: `python -m unittest test_vibe_image_gen -v` and full discovery command.

- [ ] **Step 2: Manual live smoke test (documented, not run in CI)**

  With a test credential and temporary `HERMES_HOME`:
  - install/enable the plugin and set `image_gen.provider: vibe`;
  - run `hermes -z "Generate an image of a corgi in a spacesuit"` (or call the provider directly with a stub-free client);
  - verify a saved image path exists under `$HERMES_HOME/cache/generated/images/` and the response reports `provider: vibe`;
  - test one edit with a local reference image;
  - record the observed API behavior (whether one-shot `model`+`tools` works vs requiring an agent; whether Vibe credentials/OIDC tokens are accepted for Conversations/Files endpoints; whether `metadata` is accepted). If the API requires the agent flow, implement/verify the fallback path in Task 2 before shipping.

- [ ] **Step 3: Commit**

  ```bash
  git add README.md plugin.yaml
  git commit -m "docs: document Vibe image generation provider" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 5: Final review and cleanup

**Files:**
- Modify only if verification/review exposes defects; each fix gets a failing test first.

- [ ] **Step 1: Run full test suite and validation again**

  Run: `python -m unittest discover -p 'test_*.py'` and the plugin validation command. Expected: exit 0, no regressions in existing model-provider tests.

- [ ] **Step 2: Self-review the diff against the Review Focus list**

  Check self-containment (no root-module imports), credential handling, request shape, error paths, cache output, docs, and that root model-provider tests/behavior are unchanged.

- [ ] **Step 3: Record any deferred findings**

  If live smoke testing cannot be done (no credentials), clearly note the unverified assumptions in the plan/ledger: one-shot conversation tool support, Vibe credential acceptance for Agents/Files endpoints, metadata acceptance, and image orientation adherence.

---

## Open Questions / Risks to Resolve During Implementation

1. **One-shot conversation vs agent:** Mistral's image-generation guide creates an agent with `POST /v1/agents` then starts a conversation; the Conversations API reference lists `model` and `tools` (including `ImageGenerationTool`) directly in `POST /v1/conversations`. Prefer one-shot; confirm with live smoke test. If rejected, implement the agent path (create agent per request or cache an agent id in memory/config — avoid leaving stale agents unless acceptable; document).
2. **Vibe credential scope:** The Vibe console key / OIDC token may or may not be authorized for the Agents/Conversations + Files APIs (different scopes/workspaces). The provider should try the same credential order and surface clear errors; fallback to `MISTRAL_API_KEY` only when `env_key_fallback` is enabled (parity with model provider). If OIDC tokens fail but console API keys work, document the limitation.
3. **Background service / billing limits:** Image generation may be billed per generation or through daily plan limits, and responses include `connectors`/`connector_tokens` usage rather than per-image cost. Do not surface invented pricing; document plan limits and include usage/extra metadata if useful.
4. **`metadata` field acceptance:** API reference lists `metadata` on conversation start; if Mistral rejects unknown metadata values/shape, send the attribution block as best-effort only after confirming, or drop with a documented note while retaining the headers (`User-Agent`, `x-affinity`) and `client_name` attribution.
5. **Aspect ratio fidelity:** No size parameter exists; orientation is prompt-only. Tests must assert the instruction text, not actual pixel dimensions.
6. **Installed plugin naming/enable key:** Subdir install leaf name (`vibe`) vs manifest name (`hermes-vibe-imagegen`) may affect the key used by `hermes plugins enable`; confirm with `hermes plugins list` and document the exact command.

---

## References

- Hermes image-gen provider guide: `hermes-agent/apps/docs/content/en/developer-guide/image-gen-provider-plugin.md`
- Hermes contract/helpers: `hermes-agent/agent/image_gen_provider.py`, `agent/image_gen_registry.py`, `plugins/image_gen/_common.py`, `plugins/image_gen/openai-codex/__init__.py`
- Hermes discovery/install: `hermes-agent/hermes_cli/plugins_discovery.py`, `plugins_cmd.py`, `plugins_cmd_git.py`, `plugins_loader.py`, `tools/image_generation_tool.py`
- Mistral image-generation guide: https://docs.mistral.ai/studio/agents/agent-tools/image-generation
- Mistral API reference: https://docs.mistral.ai/api/endpoint/beta/conversations, https://docs.mistral.ai/api/endpoint/beta/agents, https://docs.mistral.ai/api/endpoint/files
- Existing Vibe credential/attribution code in this repo: `vibe_client.py` (`plugin_settings`, `vibe_native_key`, `env_key_allowed`, `resolve_api_key`, `user_agent`, `attribution_metadata`), `vibe_oauth.py`
- Existing host-stub test patterns: `test_profile_catalog.py`, `test_vibe_client.py`
