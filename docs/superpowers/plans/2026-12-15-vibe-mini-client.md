# Vibe Mini Client Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the ACP subprocess path with a stdlib-only client that speaks Mistral's API the way Vibe's CLI does, with Hermes-local API key or OAuth credentials.

**Architecture:** `vibe_client.py` is the HTTP/SSE client (OpenAI-shaped facade, Vibe attribution headers/metadata, model listing). `vibe_oauth.py` runs Vibe's OIDC registration (PKCE browser flow + device-code fallback), stores tokens in Hermes' auth store, and refreshes them. `__init__.py` registers the profile in direct mode by default and keeps the ACP client behind `settings.mode = "acp"`.

**Tech Stack:** Python stdlib only (`urllib.request`, `http.server`, `hashlib`, `base64`, `json`). Tests: `unittest` with a local HTTP stub.

**Spec:** `docs/superpowers/specs/2026-12-15-vibe-headless-and-direct-api-design.md`

## Global Constraints

- Stdlib only at module load; no third-party imports.
- Never read Vibe's keyring or `~/.vibe`; credential is Hermes-local.
- Attribution metadata and `User-Agent: mistral-client-python/Mistral-Vibe/<ver>` on every request.
- API base `https://api.mistral.ai/v1`; OIDC issuer `https://auth.mistral.ai`, client id `829da7e7-628f-4795-829a-8cca609c76d4`, audience `https://api.mistral.ai`, scope `openid offline_access email profile`, redirect `http://127.0.0.1:8766/callback`.

## Review Focus

- A stream that ends without `[DONE]` or with an error event must raise, not return partial text silently.
- A 401 must refresh the OAuth token once and retry, then fail with the sign-in hint.
- Tool-call deltas split across SSE chunks must assemble into one call with valid JSON arguments.
- Missing credential must produce the hint, not a traceback.
- `stream=False` callers must get the same message shape as `stream=True`.

---

### Task 1: `vibe_client.py` — attribution, request, SSE, tool calls, usage, models

**Files:** Create `vibe_client.py`; Test `test_vibe_client.py`

**Interfaces:**
- `vibe_version() -> str`, `user_agent() -> str`, `attribution_metadata(session_id: str, *, message_id: str | None = None) -> dict[str, str]`
- `resolve_api_key(settings: dict | None = None) -> str`
- `class VibeClient`: `__init__(*, api_key=None, base_url=DEFAULT_BASE_URL, timeout=900.0)`, `.chat.completions.create(**kwargs)`, `list_models() -> list[str]`
- `class VibeAPIError(RuntimeError)`, `class VibeAuthError(VibeAPIError)`

- [ ] Write failing tests: request headers/metadata, SSE → chunks, tool-call delta assembly, usage mapping, 401 hint, missing key hint, `list_models`.
- [ ] Implement `vibe_client.py`.
- [ ] Run `python -m unittest test_vibe_client -v` → PASS.
- [ ] Commit.

### Task 2: `vibe_oauth.py` — OIDC PKCE + device flow, token store, refresh

**Files:** Create `vibe_oauth.py`; Test `test_vibe_oauth.py`

**Interfaces:**
- `pkce_pair() -> tuple[str, str]`
- `authorization_url(*, state: str, challenge: str) -> str`
- `discover(issuer: str = ISSUER) -> dict`
- `exchange_code(code: str, verifier: str, *, token_endpoint: str) -> dict`
- `device_authorize(*, device_endpoint: str) -> dict`, `poll_device_token(device: dict, *, token_endpoint: str, interval: float = 5.0, timeout: float = 300.0) -> dict`
- `refresh_tokens(refresh_token: str, *, token_endpoint: str) -> dict`
- `load_tokens() -> dict | None`, `save_tokens(tokens: dict) -> None`, `clear_tokens() -> None`
- `bearer_token(*, force_refresh: bool = False) -> str` (returns ID token, refreshing when expiring)

- [ ] Write failing tests: PKCE challenge is S256 of verifier, auth URL carries the registration values, token store round-trip, refresh on expiry, `bearer_token` returns id_token.
- [ ] Implement `vibe_oauth.py`.
- [ ] Run `python -m unittest test_vibe_oauth -v` → PASS.
- [ ] Commit.

### Task 3: Wire the profile (`__init__.py`), ACP fallback, login hook, docs

**Files:** Modify `__init__.py`, `plugin.yaml`, `README.md`; Test `test_profile_catalog.py`

**Interfaces:**
- `VibeProfile.create_client(**kwargs)` → `VibeClient` (direct) or `VibeACPClient` (mode `acp`)
- `VibeProfile.fetch_models()` / `discover_models()` → direct list via `VibeClient.list_models()`
- `VibeProfile.auth_handler(action, args)` → `add`/`status`/`logout` for OAuth

- [ ] Update tests in `test_profile_catalog.py` for the direct default and ACP fallback.
- [ ] Rewrite `__init__.py`; bump `plugin.yaml` to `0.5.0`; update README (modes, credential, OAuth, billing check).
- [ ] Run `python -m unittest test_vibe_binary test_profile_catalog test_vibe_client test_vibe_oauth -v` → PASS.
- [ ] Commit.
