This plan was AI-generated with minimal to no oversight.

# Vibe Image Generation Provider Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Support image generation through Mistral/Vibe in Hermes as an `image_generate` backend, selectable as `image_gen.provider: vibe`, as part of the existing `hermes-vibe` plugin (same plugin, same install, same credentials) with no separate image-generation plugin.

**Architecture:** Extend the existing root plugin. Change its manifest from `kind: model-provider` to `kind: backend` so Hermes' PluginManager lets it register other providers through `register(ctx)`. Keep the module-level `providers.register_provider(VibeProfile(...))` side effect so the model provider still registers at import in Hermes' default in-process mode. Add a new sibling module `vibe_image_gen.py` implementing `ImageGenProvider`; root `__init__.py`'s new `register(ctx)` lazily loads it and calls `ctx.register_image_gen_provider(VibeImageGenProvider(_client))`. The provider reuses the existing `vibe_client.py` credential and attribution helpers directly (no duplicated auth module), calls Mistral's Agents/Conversations API with the built-in `image_generation` tool, extracts `tool_file` `file_id`s, downloads bytes from the Files API, and saves them under Hermes' generated-images cache.

**Tech Stack:** Python 3.11+ (stdlib only), `urllib.request`, `json`, `base64`, `mimetypes`, `unittest`, Hermes image-gen provider contract (`agent.image_gen_provider`), Hermes plugin manifest (`plugin.yaml` with `kind: backend`), existing repo modules `vibe_client.py`, `vibe_oauth.py`, `model_catalog.py`.

**Spec:** none (plan only; no separate design spec requested).

## Scope Contract

**In scope (from the request: "lets make a plan for supporting image generation through mistral in hermes as an 'image generation' provider for the image generation tool", plus "separate plugin is wrong, it should just be a part of this plugin, no reason to make a separate one"):**

- A plan for a Hermes image-generation provider backed by Mistral/Vibe, shipped as part of this repository's single `hermes-vibe` plugin and selected by `image_gen.provider: vibe`.
- Single-plugin packaging and registration: root `plugin.yaml` kind change, root `register(ctx)` for image generation, module-level model-provider registration preserved.
- Reuse of the existing plugin's credential/attribution contract, model resolution, aspect-ratio handling, edit/reference image input, output materialization, error handling, tests, CI, and docs.

**Out of scope:**

- Adding a separate `image_gen/` or `image_gen/vibe/` subdirectory plugin, a companion plugin, or a second install/update path.
- Editing Hermes core or any bundled `plugins/image_gen/*` plugin.
- Changing the existing model provider's behavior, transport, catalog, or credential contract (apart from the manifest kind and adding `register(ctx)`).
- Implementing the code now (this task is a plan; implementation is a follow-up).
- Adding non-stdlib Python dependencies, new services, or live-network tests to CI.
- Live smoke-test execution against Mistral/Vibe (requires user credentials and is manual).

---

## Key Findings (verified against Hermes and Mistral docs)

### Hermes discovery and single-plugin registration

- `hermes_cli/plugins_discovery.py:gate_manifest` (lines ~266-331) handles `kind: model-provider` by returning an enabled placeholder and **skipping** PluginManager loading ("handled by providers/ discovery"). `providers/__init__.py` lazily imports flat `$HERMES_HOME/plugins/<name>/` only when the manifest declares exactly `kind: model-provider` (`_declares_model_provider_kind`, lines ~602-630), and that import only captures that module's `providers.register_provider(...)` side effect. A model-provider plugin therefore never receives `register(ctx)`, so it cannot call `ctx.register_image_gen_provider`.
- A plugin manifest supports one kind only (`hermes_cli/plugins_manifest.py:_VALID_PLUGIN_KINDS = {standalone, backend, exclusive, platform, model-provider}`; there is no multi-kind or `provides_image_gen_providers` field).
- A `kind: backend` plugin is loaded by PluginManager: in-process plugin load imports the module (running its module-level side effects) and then calls `register(ctx)`. The image-gen registrar is `ctx.register_image_gen_provider(provider)` (`hermes_cli/plugins_context.py:963`), backed by `PluginContext._register_scoped_provider` and the plugin ownership ledger. The model-provider module-level `register_provider(profile)` still runs when the backend plugin is loaded in-process; Hermes' `providers` registry does not clear pre-existing registrations during its later lazy discovery (`_discover_providers`, lines ~966-1057).
- Hermes default plugin isolation is `in_process` (`hermes_cli/plugin_isolation.py:110-120`). Under the opt-in `plugins.isolation: host`, a user backend plugin's Python module runs in the plugin-host child process; `register_image_gen_provider` is proxied back via `HOST_OBJECT_BASES`, but the module-level `providers.register_provider` side effect stays in the child and does not register the model profile in the main process. This is a documented limitation for this single-plugin approach; users on host isolation would need an in-process-capable approach or a separate Hermes core enhancement.
- Switching a user plugin from `kind: model-provider` to `kind: backend` means it is no longer default-on for user installs (`hermes_cli/plugins_cmd.py:_default_on`): new and existing installs need `hermes-vibe` in `plugins.enabled` (`hermes plugins enable hermes-vibe`). The current machine's `~/.hermes/config.yaml` already lists `hermes-vibe` under `plugins.enabled`. README/install docs must state this explicitly.
- The existing root plugin is a directory import whose `__init__.py` loads siblings by file path via `_load_sibling(name)`; keeping the image-gen implementation in root `vibe_image_gen.py` lets it reuse `_client` (the loaded `vibe_client` module) directly. Existing tests stub `providers`, `agent`, etc. and load sibling modules by path.
- Image-gen provider contract (`agent/image_gen_provider.py`): `ImageGenProvider` requires `name` and `generate(prompt, aspect_ratio=DEFAULT_ASPECT_RATIO, *, image_url=None, reference_image_urls=None, **kwargs)`; aspect ratios are `landscape`, `square`, `portrait`; helpers `success_response`, `error_response`, `save_b64_image`, `save_url_image`, `resolve_aspect_ratio`, `normalize_reference_images`. Optional hooks: `display_name`, `is_available()`, `list_models()`, `default_model()`, `get_setup_schema()`, `capabilities()`.
- `tools/image_generation_tool.py`: `image_gen.provider` selects the provider by `provider.name`; `_get_plugin_provider` triggers PluginManager discovery (`_ensure_plugins_discovered`) before `agent.image_gen_registry.get_provider`, which fits a backend plugin's `register(ctx)` path. Dispatch passes `prompt`, `aspect_ratio`, optional `model` (only top-level `image_gen.model` when set, verbatim), declared creative controls, `image_url`, `reference_image_urls`, and `upscale`; unknown kwargs must be ignored. Dynamic schema reads `capabilities()` keys `modalities`, `max_reference_images`, `max_source_images`, `supports_upscale`, `creative_controls`, `source_image_role`; declaring `modalities: ["text", "image"]` advertises `image_url` and (when `max_reference_images > 1`) `reference_image_urls`.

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
  - The `POST /v1/conversations` request body supports top-level `model`, `tools` (including `ImageGenerationTool` `{"type": "image_generation"}`), `inputs` (`MessageInputEntry` content chunks: text and `image_url`, including data URLs per docs example `{"type":"image_url","image_url":"data:image/png;base64,iVBORw0"}`), `store`, `metadata`, `stream`, `completion_args`, `instructions`, `name` (per API reference).
  - Docs example also creates a persistent agent (`POST /v1/agents` with `tools: [{"type":"image_generation"}]`) then starts a conversation with `agent_id`. Prefer the one-shot `model` + `tools` form; if live verification shows `model`/`tools` are rejected or ignored for image generation, fall back to creating an agent (see Task 2 note) — do not silently invent unsupported fields.
- Response: `{"conversation_id": "...", "outputs": [ ... tool.execution entries ..., {"type": "message.output", "content": [{"type": "text", ...}, {"type": "tool_file", "tool": "image_generation", "file_id": "...", "file_name": "image_generated_0", "file_type": "png"}]} ...], "usage": {...}}`.
- Download bytes: `GET https://api.mistral.ai/v1/files/{file_id}/content` with the same bearer token (binary body). Push down through `save_b64_image(b64, prefix="vibe", extension=<file_type/sniffed>)` (or write bytes directly under the same cache if extension is known; reusing `save_b64_image` keeps the cache contract).
- Docs notes: Mistral's image tool has no documented aspect-ratio/size field, and `ToolConfiguration` only has `include` / `requires_confirmation`. Aspect ratio must be communicated in the prompt. The generated image comes from a third-party provider and carries its own AI marking. Image generation is subject to plan-specific daily limits.

### Credential and attribution contract to reuse

The image provider lives in the same plugin directory and reuses `vibe_client.py` (`_client`) directly instead of duplicating auth logic:

1. Plugin setting `plugins.entries.hermes-vibe.settings.api_key` (`VIBE_API_KEY`, written by the existing config schema; `plugin_settings()` reads config fail-open).
2. Vibe console key (`vibe_oauth.load_console_key`, called inside `vibe_native_key`).
3. `VIBE_API_KEY` environment variable.
4. Vibe OIDC sign-in token (`vibe_oauth.bearer_token`).
5. `MISTRAL_API_KEY` environment variable only when `plugins.entries.hermes-vibe.settings.env_key_fallback` is not false (default true; parsed by `env_key_allowed`).

Call `client.resolve_api_key(settings)` / `client.vibe_native_key(settings)` / `client.env_key_allowed(settings)` rather than re-implementing precedence. Attribution:
- `User-Agent: client.user_agent()` (`mistral-client-python/Mistral-Vibe/<installed version or fallback>`)
- `x-affinity: <per-provider session id>`
- `metadata: client.attribution_metadata(session_id, message_id=...)` (`agent_entrypoint: "programmatic"`, `client_name: "vibe_programmatic"`, `call_source: "vibe_code"`, `session_id`, etc.). The conversations schema lists `metadata`; include it; if the API rejects it in smoke testing, drop only that field and record why while keeping the headers.
- Budget-exhaustion parity: if a Vibe-native credential (not `MISTRAL_API_KEY`) hits an allowance/budget-exhausted response and `env_key_allowed` is true and `MISTRAL_API_KEY` exists, retry once with `MISTRAL_API_KEY`; otherwise surface a clear error with guidance. Reuse `vibe_client` budget-detection helpers if suitable; never log or include keys in error strings.

---

## Repo Layout / Packaging Decision

- **No separate plugin.** Do not create `image_gen/vibe/`. The existing root plugin is extended in place:
  ```
  plugin.yaml               # kind: backend; version 0.7.0; description mentions image generation
  __init__.py               # existing model profile + new module-level register(ctx)
  vibe_image_gen.py         # VibeImageGenProvider(ImageGenProvider) + helpers
  test_vibe_image_gen.py    # new offline stdlib tests
  ```
- `plugin.yaml` changes:
  - `kind: model-provider` → `kind: backend`
  - `version: "0.7.0"` (minor feature)
  - description mentions image generation alongside model provider (no schema/credential behavior change; existing `config_schema` unchanged)
  - keep `requires_hermes: ">=0.23.4"` unless validation shows image-gen contract needs a newer floor; do not add `requires_env` (credentials can come from config/Vibe sign-in/env/fallback).
- Root `__init__.py`:
  - Keep top-level imports and `providers.register_provider(VibeProfile(...))` at module scope unchanged.
  - Add a module-level `register(ctx)` that lazily calls `_load_sibling("vibe_image_gen")` and `ctx.register_image_gen_provider(image_gen.VibeImageGenProvider(_client))`. Lazy loading keeps existing tests that import root `__init__.py` without stubbing `agent.image_gen_provider` working.
- Install/update remains a single plugin: `hermes plugins install kyoto-aircon/vibe-hermes-provider` or update the existing install, then `hermes plugins enable hermes-vibe` (user-plugin backend is not default-on; current machine config already includes it). Select the image provider with `hermes config set image_gen.provider vibe` or `hermes tools` → Image Generation → Mistral Vibe.
- Provider id: `name = "vibe"`; `display_name = "Mistral Vibe"`. The image-gen provider id matches the model provider id; `image_gen.provider: vibe` names it.

---

## Provider Behavior Specification

### Identity and catalog

- `name`: `"vibe"`
- `display_name`: `"Mistral Vibe"`
- Catalog (`list_models()`): one row for the documented orchestrator model:
  - id `mistral-medium-latest`, display `Mistral Medium (Image Generation)`, strengths/tag describing image generation via Mistral's `image_generation` tool; no invented model ids.
- `default_model()`: `"mistral-medium-latest"`.
- `get_setup_schema()`: name `"Mistral Vibe"`, badge `"paid"`, tag about image generation via Mistral with Vibe credentials; env_vars entry `VIBE_API_KEY` (prompt "Mistral / Vibe API key", url `https://console.mistral.ai/api-keys`), with alias `MISTRAL_API_KEY` noted/documented.
- `capabilities()`: `{"modalities": ["text", "image"], "max_reference_images": 4, "max_source_images": 4}`. No `supports_upscale`, no `creative_controls`, no `source_image_role`.
- `is_available()`: `True` iff the injected client's `resolve_api_key()` returns a non-empty key. Must not perform network I/O.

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
  - `http://`/`https://` URL: fetch client-side (timeout, 25 MB cap, same content-type allowlist) and inline as a data URL, matching the codex plugin precedent for providers that cannot reach local/signed URLs. Fetch failure → clear error with URL and reason; no silent bare-URL fallback.
  - `data:` URLs: validate scheme/type and pass through as-is.
  - Any other scheme → `invalid_input` error.
- Request body: `{"model": model, "tools": [{"type": "image_generation"}], "inputs": [{"role": "user", "content": [{"type": "text", "text": effective_prompt}, <image chunks...>]}], "store": false}` plus attribution `metadata` (if accepted; see above). Do not create/persist an agent in the one-shot form. If live verification requires an agent, create one with `POST /v1/agents` using the same model/instructions/tools and pass `agent_id` in the conversation request; keep the same code path behind a small helper so tests can cover both shapes.

### Response handling and materialization

- Parse JSON; handle HTTP error status with status code and body `message`/truncated text (bounded length), JSON decode error, timeout, connection error.
- Traverse `outputs` in order; within `message.output` entries, collect content chunks where `type == "tool_file"` and (`tool == "image_generation"` or image-like `file_type` in `png/jpg/jpeg/webp/gif`). Keep order; dedupe `file_id`s.
- If no image chunk (e.g., model replied with text only, refusal, or tool error): return `error_response` with `error_type="empty_response"` and include a short excerpt of any text output (bounded) to aid diagnosis.
- For each file chunk: `GET {base}/v1/files/{file_id}/content` with bearer auth and `User-Agent`/`x-affinity` headers; check non-2xx; require non-empty bytes; save via `save_b64_image(base64.b64encode(data).decode(), prefix="vibe", extension=file_type_or_sniffed)`. File bytes are not persisted to disk before save; no temp files needed.
- Primary result: first saved path as `image` in `success_response(image=str(path), model=model, prompt=prompt, aspect_ratio=aspect, provider="vibe", modality=modality, extra={...})`.
  - `extra`: `all_images` (list of paths if >1), usage/attachments if useful, `mistral_conversation_id`, `mistral_file_ids`; avoid overriding standard keys. Keep `modality` `"text"` for text-to-image, `"image"` when source images were supplied.
- Errors use `error_response` with `provider="vibe"`, resolved `model`, original `prompt`, `aspect_ratio` and sensible `error_type` values: `invalid_input`, `auth_error`, `provider_error`, `timeout`, `connection_error`, `empty_response`, `io_error`. Never include the API key, auth headers, or full raw response bodies with secrets.

### HTTP implementation

- Stdlib `urllib.request` with injectable opener/`urlopen` seam for tests (module-level function or class attribute), configurable base URL (default `https://api.mistral.ai/v1`, override via `VIBE_IMAGE_BASE_URL` for manual proxy/testing, documented as optional).
- Timeouts: conversation request default 180s (image orchestration can be slow), file download 60s; constants documented.
- Max response size cap for JSON / image bytes (e.g. 25 MB image; bounded JSON).
- Session id per provider instance (uuid4) for `x-affinity`/`metadata.session_id`; generated lazily (no network).
- Reuse `client.DEFAULT_BASE_URL`, `client.user_agent()`, `client.attribution_metadata(session_id)`, `client.resolve_api_key()`, `client.env_key_allowed()`, `client.plugin_settings()` by injecting the loaded `vibe_client` module into `VibeImageGenProvider`. If a helper is missing in an older test stub, pass explicit callables/module mocks rather than importing root `__init__.py`.

---

## Global Constraints

- Do not modify Hermes core or bundled plugins; only this repository's files.
- Do not add a separate plugin directory or change install topology: one root plugin, one install.
- Preserve the existing model-provider profile, its credentials, catalog, and tests. The only root behavior changes are `plugin.yaml` kind/version/description and the added `register(ctx)` image-gen registration.
- All new runtime code stdlib-only; no `requests`/`httpx` dependency. Tests stdlib-only, no network (use local stub server like `test_vibe_client.py` or injected fake transport).
- Do not print/log/commit secrets. Error messages must not echo Authorization headers or keys.
- Preserve existing docs/tests; new tests must run in the CI matrix (`ubuntu-latest`, `macos-latest`, `windows-latest`, Python 3.11/3.13) and be listed in `.github/workflows/tests.yml`.
- No live-network CI tests. Live verification is manual and documented.
- README must document the backend-kind switch: user plugins need `hermes plugins enable hermes-vibe`; default `plugins.isolation: in_process` is required for the model-provider side effect (host isolation is a known limitation).

## Review Focus

- Single plugin: no `image_gen/` subdirectory plugin; root `plugin.yaml` is `kind: backend`, root module still registers `VibeProfile` at import, and root `register(ctx)` registers exactly one `ImageGenProvider` named `vibe`.
- `register(ctx)` is safe for existing module-import tests: lazily loads `vibe_image_gen.py`; if the image-gen contract/import fails, model-provider behavior is considered; no accidental double-registration when PluginManager and providers discovery paths interact.
- Credential precedence and `env_key_fallback=false` honor the existing Vibe contract by calling `vibe_client` helpers rather than duplicating them; no secret leakage; auth failure produces actionable errors.
- Request shape matches Mistral docs: one-shot conversations with `image_generation` tool; no invented endpoint/fields; fallback agent path tested if added.
- Aspect ratio is passed via prompt instruction and original prompt echoed; capability declaration matches what `generate()` actually accepts (4 source images).
- Multiple images / no image / malformed response / HTTP 4xx/5xx / timeout / missing local file / too-large image are handled without crashing the tool.
- Output files land under Hermes generated images cache with safe extension; no temp/partial files left behind.
- Tests cover RED failures first, run offline, and pass on Windows/macOS/Linux with Python 3.11/3.13.
- README documents in-place plugin install/update, enabling (`hermes plugins enable hermes-vibe`), provider selection, credentials, model config, limitations (orientation instruction-only, third-party AI marking, plan limits, host-isolation caveat), and uninstall/disable.

---

### Task 1: Convert manifest to backend and add plugin registration scaffold

**Files:**
- Modify: `plugin.yaml`
- Modify: `__init__.py`
- Create: `vibe_image_gen.py`
- Create: `test_vibe_image_gen.py`

**Interfaces:**
- `plugin.yaml`: `kind: backend`, version `0.7.0`, description mentions image generation, existing `config_schema` retained.
- `__init__.py`: `register(ctx)` calls `ctx.register_image_gen_provider(VibeImageGenProvider)` after lazy sibling load; module-level `register_provider(VibeProfile(...))` unchanged.
- `vibe_image_gen.py` stub initially exposes `VibeImageGenProvider` with required `name` property only; full implementation in Task 2.
- Test helper pattern: stub `providers`, `agent.acp_client`, etc. as `test_profile_catalog.py` does, then load root `__init__.py` by path (or use existing test loader if reusable) and call `plugin.register(fake_ctx)`. Verify manifest parses kind `backend` and root `register` exists.

- [ ] **Step 1: Write failing manifest/registration tests**

  In `test_vibe_image_gen.py`, test:
  - `plugin.yaml` contains `kind: backend`, `version: "0.7.0"`, and keeps `config_schema` keys `mode`, `env_key_fallback`, `api_key`.
  - Loading root plugin module with `providers.register_provider` stubbed still registers the model profile `VibeProfile(name="vibe", ...)` at import.
  - `plugin.register(fake_ctx)` calls `fake_ctx.register_image_gen_provider` once with an object whose `.name == "vibe"`; no network call and no credential requirement at registration time.
  - Existing `test_profile_catalog` manifest assertions still pass (config_schema text intact).

- [ ] **Step 2: Run tests to verify RED**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: FAIL because manifest still says `model-provider`, root lacks `register(ctx)`, and `vibe_image_gen.py` does not exist.

- [ ] **Step 3: Implement manifest change and root registration**

  - Edit `plugin.yaml` kind/version/description only.
  - Add root `register(ctx)` in `__init__.py`:
    ```python
    def register(ctx):
        image = _load_sibling("vibe_image_gen")
        ctx.register_image_gen_provider(image.VibeImageGenProvider(_client))
    ```
  - Create minimal `vibe_image_gen.py` provider class accepting `client` and exposing `name = "vibe"` so registration test passes; leave full behavior for Task 2.
  - Confirm existing `test_profile_catalog.py` still loads root plugin; update its test stubs only if the new module import requires a missing host stub, without weakening its assertions.

- [ ] **Step 4: Run tests to verify GREEN**

  Run: `python -m unittest test_vibe_image_gen test_profile_catalog -v`
  Expected: PASS.

- [ ] **Step 5: Commit**

  ```bash
  git add plugin.yaml __init__.py vibe_image_gen.py test_vibe_image_gen.py
  git commit -m "feat: register image generation provider in hermes-vibe plugin" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 2: Implement VibeImageGenProvider and HTTP flow

**Files:**
- Modify: `vibe_image_gen.py`
- Modify: `test_vibe_image_gen.py`

**Interfaces:**
- `VibeImageGenProvider(ImageGenProvider)` with `name == "vibe"`, `display_name`, `list_models()`, `default_model()`, `get_setup_schema()`, `capabilities()`, `is_available()`, `generate(...)`.
- Constructor `VibeImageGenProvider(client_module)` stores the injected `vibe_client` module (`_client` from root plugin); tests can inject a fake client module with `resolve_api_key`, `env_key_allowed`, `user_agent`, `attribution_metadata`, etc.
- Internal helpers (testable): `resolve_model(...)`, `build_conversation_payload(...)`, `load_source_image(...)`, `extract_tool_files(outputs)`, `download_file(...)`, `generate(...)`.
- HTTP seam: module-level `_request_json` / `_request_bytes` (or opener parameter) so tests can inject or use a local HTTP stub server; base URL configurable for tests.

- [ ] **Step 1: Write failing provider tests**

  Cover with stubbed host `agent.image_gen_provider` helpers (location-aware save into `tempfile` dir) and a local HTTP stub or fake opener:
  - catalog/setup/capabilities: `default_model() == "mistral-medium-latest"`, `list_models()` contains it, `capabilities()` declares `["text","image"]` and 4 source images, `is_available()` false without credentials and true with `VIBE_API_KEY` (no network).
  - model resolution precedence: scoped config passthrough, env passthrough, top-level `image_gen.model` ignored when unknown and accepted when catalog id, default fallback.
  - payload: `POST /v1/conversations` body has `model`, `tools: [{"type":"image_generation"}]`, `store: false`, user message with text containing original prompt + orientation instruction for each aspect ratio, and no image chunks for text-only; with `image_url` absolute local path produces a base64 data URL chunk and `modality == "image"`; with `reference_image_urls` chunks/order and 4-image clamp; unsupported/missing local path returns `invalid_input` error.
  - remote URL source is fetched and inlined as data URL (stub server), too-large response rejected.
  - auth/attribution headers on both conversation and file download requests: `Authorization: Bearer <resolved key>`, `User-Agent` starts with `mistral-client-python/Mistral-Vibe/`, `x-affinity` present; request metadata includes attribution fields from injected client.
  - credential precedence is delegated to injected `vibe_client.resolve_api_key` / `env_key_allowed` (test that provider calls those helpers, including `env_key_fallback=false` behavior via fake client; no duplicated credential parsing in `vibe_image_gen.py`).
  - response handling: parses `tool_file` chunks from `message.output`, ignores unrelated tool/execution entries, dedupes file ids; GETs `/v1/files/<id>/content`; saves bytes via `save_b64_image` with `prefix="vibe"` and extension from `file_type` (default png); returns `success_response` dict with `image` path, original prompt, model, aspect ratio, modality, `provider == "vibe"`, and `extra` listing extras when multiple images.
  - errors: empty prompt → `invalid_input`; no tool_file/text-only → `empty_response` (with bounded text excerpt); HTTP 401/429/500 with JSON error body → `provider_error`/`auth_error` without key leakage; invalid JSON; timeout/connection error mapping; empty file bytes → error; missing credential → auth error with guidance. Budget-exhausted response with `env_key_fallback` enabled retries once with `MISTRAL_API_KEY`; with fallback disabled does not.
  - agent fallback shape: if a `create_agent` path exists, test that `POST /v1/agents` payload includes model/instructions/tools and conversation uses `agent_id`; otherwise leave a focused TODO test skipped only if truly not implemented (prefer covering both code paths).

- [ ] **Step 2: Run tests to verify RED**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: FAIL because provider implementation is incomplete.

- [ ] **Step 3: Implement `vibe_image_gen.py`**

  Implement provider and helpers per "Provider Behavior Specification" above. Import only stdlib + `agent.image_gen_provider` (`ImageGenProvider`, `DEFAULT_ASPECT_RATIO`, `success_response`, `error_response`, `save_b64_image`, `resolve_aspect_ratio`, `normalize_reference_images`). Do not import root `__init__.py` (avoids circular import); use the injected client module. Keep `generate` robust to unknown kwargs (ignore extra controls/upscale). Ensure `generate` never raises for expected input/network failures; wrap unexpected exceptions into `error_response`.

- [ ] **Step 4: Run tests to verify GREEN**

  Run: `python -m unittest test_vibe_image_gen -v`
  Expected: PASS.

- [ ] **Step 5: Commit**

  ```bash
  git add vibe_image_gen.py test_vibe_image_gen.py
  git commit -m "feat: implement Vibe image generation provider" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 3: CI and offline integration verification

**Files:**
- Modify: `.github/workflows/tests.yml`
- Modify: `test_vibe_image_gen.py` (if additional integration coverage is needed)

- [ ] **Step 1: Add the new test module to CI**

  Update the unit-test command to include `test_vibe_image_gen` alongside the existing modules so all three OSes and Python 3.11/3.13 run it. Ensure tests skip gracefully (or are written so no Hermes install is needed) exactly like existing host-stub tests.

- [ ] **Step 2: Verify the single plugin loads under a Hermes-shaped harness offline**

  In a temporary `HERMES_HOME` (or via the newest Hermes plugin-manager workspace/venv, as prior plans did), point PluginManager at the repo root as a `kind: backend` plugin and verify in-process load imports the module and calls `register(ctx)` with a recording context: exactly one image-gen provider named `vibe` registered. Also verify a recording `providers.register_provider` sees `VibeProfile(name="vibe")` at import time. Do not require Hermes installed for unit tests; this harness step is documentation/reproduction only, no network. Record the exact harness command in the plan/README.

- [ ] **Step 3: Validate plugin manifest**

  Run: `hermes plugins validate .` and fix any manifest/plugin validation issues. Report any pre-existing unrelated warnings separately. Confirm validation reports `kind: backend` and accepts `register(ctx)`.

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

- [ ] **Step 1: Add README "Image generation" section**

  Document:
  - What it is: Hermes `image_generate` provider `vibe` using Mistral's `image_generation` tool through the Conversations API, built into the same `hermes-vibe` plugin (no separate plugin/install).
  - Install/update: same repo/plugin install (`hermes plugins install kyoto-aircon/vibe-hermes-provider` or update existing), then `hermes plugins enable hermes-vibe` if not already enabled (required because the plugin is now `kind: backend`; user backends are not default-on). Select via `hermes config set image_gen.provider vibe` or `hermes tools` → Image Generation → Mistral Vibe.
  - Migration note for existing users: the plugin manifest kind changes, but it remains the same plugin directory/name/credentials; ensure `hermes-vibe` is in `plugins.enabled`.
  - Credentials: reuses `hermes-vibe`'s Vibe credential chain and `env_key_fallback`; list precedence (plugin setting/`VIBE_API_KEY` → console key → `VIBE_API_KEY` env → OIDC → `MISTRAL_API_KEY` only when fallback allowed); explain how to turn off `MISTRAL_API_KEY` fallback.
  - Config: `image_gen.vibe.model` (or `VIBE_IMAGE_MODEL`) to pick another tool-capable Mistral model; default `mistral-medium-latest`.
  - Capabilities/limitations: text-to-image and image edit/reference via up to 4 source images; aspect ratio is an orientation instruction in the prompt (no hard size parameter); Mistral's image tool may involve a third-party image provider and adds its own AI marking; daily plan limits may apply; downloads require the Files API and are cached under `$HERMES_HOME/cache/generated/images/`. Note `plugins.isolation: host` caveat: the image-gen provider is proxied, but the model-provider registration relies on in-process import (Hermes default `in_process`); users who opt into host isolation should not expect the combined plugin's model profile to load under that mode.
  - Tests: `python -m unittest test_vibe_image_gen -v` and full discovery command.

- [ ] **Step 2: Manual live smoke test (documented, not run in CI)**

  With a test credential and temporary `HERMES_HOME`:
  - update/enable the plugin and set `image_gen.provider: vibe`;
  - run `hermes -z "Generate an image of a corgi in a spacesuit"` (or call the provider directly with a stub-free client);
  - verify a saved image path exists under `$HERMES_HOME/cache/generated/images/` and the response reports `provider: vibe`;
  - test one edit with a local reference image;
  - record the observed API behavior (whether one-shot `model`+`tools` works vs requiring an agent; whether Vibe credentials/OIDC tokens are accepted for Conversations/Files endpoints; whether `metadata` is accepted). If the API requires the agent flow, implement/verify the fallback path in Task 2 before shipping.

- [ ] **Step 3: Commit**

  ```bash
  git add README.md
  git commit -m "docs: document Vibe image generation provider" -m "This commit was AI-generated with minimal to no oversight."
  ```

### Task 5: Final review and cleanup

**Files:**
- Modify only if verification/review exposes defects; each fix gets a failing test first.

- [ ] **Step 1: Run full test suite and validation again**

  Run: `python -m unittest discover -p 'test_*.py'` and the plugin validation command. Expected: exit 0, no regressions in existing model-provider tests.

- [ ] **Step 2: Self-review the diff against the Review Focus list**

  Check single-plugin registration, manifest kind, model-provider import registration, image-provider registration, credential reuse (no duplicated auth), request shape, error paths, cache output, docs, and that root model-provider tests/behavior are unchanged.

- [ ] **Step 3: Record any deferred findings**

  If live smoke testing cannot be done (no credentials), clearly note the unverified assumptions in the plan/ledger: one-shot conversation tool support, Vibe credential acceptance for Agents/Files endpoints, metadata acceptance, and image orientation adherence. Also record the host-isolation/multiplex scoping limitation if unresolved.

---

## Open Questions / Risks to Resolve During Implementation

1. **Single manifest kind (`backend`):** Hermes has no multi-kind plugin manifest; switching root to `kind: backend` is required so `register(ctx)` runs, while the model profile relies on the module-level `providers.register_provider` side effect at in-process import. Confirm in a real Hermes harness that PluginManager discovering the backend plugin also leaves the model profile registered and selectable, and that enabling works via `plugins.enabled`. If a user's `plugins.isolation: host` loses the model provider, document that limitation; changing Hermes core for dual-kind plugins is out of scope here.
2. **Model-profile home scoping:** registering `VibeProfile` from PluginManager import instead of providers' `$HERMES_HOME` layer may make the profile process-global rather than per-profile-home. Test/observe in a single-profile install; note multiplex/gateway multi-profile scope as a caveat if it matters.
3. **One-shot conversation vs agent:** Mistral's image-generation guide creates an agent with `POST /v1/agents` then starts a conversation; the Conversations API reference lists `model` and `tools` (including `ImageGenerationTool`) directly in `POST /v1/conversations`. Prefer one-shot; confirm with live smoke test. If rejected, implement the agent path (create agent per request or cache an agent id in memory/config — avoid leaving stale agents unless acceptable; document).
4. **Vibe credential scope:** The Vibe console key / OIDC token may or may not be authorized for the Agents/Conversations + Files APIs (different scopes/workspaces). The provider should try the same credential order via `vibe_client.resolve_api_key()` and surface clear errors; fallback to `MISTRAL_API_KEY` only when `env_key_fallback` is enabled. If OIDC tokens fail but console API keys work, document the limitation.
5. **Background service / billing limits:** Image generation may be billed per generation or through daily plan limits, and responses include `connectors`/`connector_tokens` usage rather than per-image cost. Do not surface invented pricing; document plan limits and include usage/extra metadata if useful.
6. **`metadata` field acceptance:** API reference lists `metadata` on conversation start; if Mistral rejects unknown metadata values/shape, send the attribution block as best-effort only after confirming, or drop with a documented note while retaining the headers (`User-Agent`, `x-affinity`).
7. **Aspect ratio fidelity:** No size parameter exists; orientation is prompt-only. Tests must assert the instruction text, not actual pixel dimensions.

---

## References

- Hermes image-gen provider guide: `hermes-agent/apps/docs/content/en/developer-guide/image-gen-provider-plugin.md`
- Hermes contract/helpers: `hermes-agent/agent/image_gen_provider.py`, `agent/image_gen_registry.py`, `plugins/image_gen/_common.py`, `plugins/image_gen/openai-codex/__init__.py`
- Hermes discovery/install: `hermes-agent/hermes_cli/plugins_discovery.py`, `plugins_loader.py`, `plugins_manifest.py`, `plugins_context.py`, `plugins_registrars.py`, `plugin_validate.py`, `tools/image_generation_tool.py`, `providers/__init__.py`
- Mistral image-generation guide: https://docs.mistral.ai/studio/agents/agent-tools/image-generation
- Mistral API reference: https://docs.mistral.ai/api/endpoint/beta/conversations, https://docs.mistral.ai/api/endpoint/beta/agents, https://docs.mistral.ai/api/endpoint/files
- Existing Vibe credential/attribution code in this repo: `vibe_client.py` (`plugin_settings`, `vibe_native_key`, `env_key_allowed`, `resolve_api_key`, `user_agent`, `attribution_metadata`), `vibe_oauth.py`
- Existing host-stub test patterns: `test_profile_catalog.py`, `test_vibe_client.py`
