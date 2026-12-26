# Vibe Model Cache and Picker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep Vibe's model picker stable and persistent, reconcile live additions/removals on explicit refresh, and expose cached per-model thinking metadata without blocking requests.

**Architecture:** Add a stdlib-only, credential-scoped JSON catalog store. Register it through `picker_catalog(force_refresh)` so core uses authoritative Vibe results instead of merging static fallbacks. Normal opens read memory/disk; explicit refresh atomically replaces the snapshot only after a valid non-empty live response. Share the snapshot with picker annotations and cache-only reasoning lookups.

**Tech Stack:** Python 3.11+, stdlib `unittest`, JSON, atomic file replacement, Hermes provider profile hooks.

**Spec:** `docs/superpowers/specs/2026-12-27-model-cache-thinking-picker-design.md`

## Global Constraints

- No subagents for this project at the user's request; implement and review inline.
- No live-install edits, gateway restart, credential changes, or core monkeypatches.
- No network in unit tests; no secrets in cache files, test output, or logs.
- Normal model requests and thinking lookups must not perform network I/O.
- A failed/empty refresh retains the last good catalog; only a validated non-empty live response reconciles removals.
- Preserve the two unrelated untracked vision documents and all existing authentication/client behavior.
- Existing baseline: 79 tests pass with `py -3.14 -m unittest discover -p 'test_*.py'`.

## Review Focus

- Credential/profile switches must not expose another account's cached models: test different fingerprints and homes.
- Refresh failure and malformed/empty responses must not blank or partially replace a good cache: test exceptions, empty lists, and malformed rows.
- Core clears its cache before calling the plugin: test `invalidate_catalog_cache()` preserves disk data and `picker_catalog(True)` returns the complete authoritative list.
- Thinking metadata must remain tri-state and hot-path safe: test unknown `None`, explicit `()`, known tuples, and no client construction.
- Concurrent picker/setup reads must not duplicate or tear writes: test shared snapshots and atomic persistence.

---

### Task 1: Persistent catalog store

**Files:**
- Create: `model_catalog.py`
- Create: `test_model_catalog.py`

**Interfaces:**
- Produces: `ModelCatalogStore(cache_path, fingerprint)`, `.load()`, `.replace(rows, learned_efforts=None)`, `.remember_efforts(model, levels)`, `.entries()`, `.ids()`, `.invalidate_memory()`.
- Rows are normalized dictionaries containing `id`, `label`, `note`, `capabilities`, `reasoning_efforts`, and optional source metadata; public readers return copies.

- [x] **Step 1: Write failing store tests**

Test that a store persists rows across instances, returns defensive copies, isolates different fingerprints, rejects malformed cache data, replaces rather than merges rows, and retains the prior snapshot when replacement input is invalid. Test that learned efforts survive reload and unknown models return `None`.

- [x] **Step 2: Run tests to verify RED**

Run: `py -3.14 -m unittest test_model_catalog.py -v`
Expected: FAIL because `model_catalog.py` does not exist.

- [x] **Step 3: Implement `ModelCatalogStore`**

Use a versioned JSON payload with `fingerprint`, `fetched_at`, and `models`. Hash the fingerprint before storing it. Validate row IDs and metadata, filter non-chat rows at the integration boundary, deduplicate while preserving order, and write via a same-directory temporary file plus `Path.replace()`. Keep a lock around memory/disk state. Never raise into picker callers for cache I/O errors.

- [x] **Step 4: Run tests to verify GREEN**

Run: `py -3.14 -m unittest test_model_catalog.py -v`
Expected: PASS.

- [x] **Step 5: Commit**

```bash
git add model_catalog.py test_model_catalog.py
git commit -m "feat: add persistent Vibe model catalog store"
```

### Task 2: Authoritative cache-first picker and refresh

**Files:**
- Modify: `__init__.py`
- Modify: `vibe_client.py`
- Modify: `test_profile_catalog.py`
- Modify: `test_vibe_client.py`

**Interfaces:**
- Consumes: `ModelCatalogStore` from Task 1.
- Produces: module-level `picker_catalog(force_refresh=False)`, profile `picker_catalog` registration, `invalidate_catalog_cache()`, and rich `discover_models()` rows.

- [x] **Step 1: Write failing integration tests**

Test cold disk hits without constructing a client, restart persistence, one shared live fetch for `fetch_models()` and `discover_models()`, authoritative `picker_catalog(True)` results, add/remove reconciliation, failed-refresh retention, fingerprint isolation, and no fallback IDs merged into successful live results. Test that invalidating memory does not delete disk state.

- [x] **Step 2: Run tests to verify RED**

Run: `py -3.14 -m unittest test_profile_catalog.py -v`
Expected: FAIL because `picker_catalog` and persistent behavior are absent.

- [x] **Step 3: Implement catalog integration**

Resolve the active credential and compute a non-secret fingerprint. Load the store lazily under the active Hermes home. On normal cold reads, seed from core's same-fingerprint, non-fallback `provider_models_cache.json` row when available; otherwise perform the existing live fetch. On `force_refresh=True`, call `VibeClient.model_catalog(refresh=True)` and persist the complete validated chat catalog. Return cached IDs on failure. Make `invalidate_catalog_cache()` clear only process memory. Register the hook as a dataclass field, not a same-named method.

- [x] **Step 4: Run tests to verify GREEN**

Run: `py -3.14 -m unittest test_profile_catalog.py test_vibe_client.py -v`
Expected: PASS.

- [x] **Step 5: Commit**

```bash
git add __init__.py vibe_client.py test_profile_catalog.py test_vibe_client.py
git commit -m "fix: reconcile Vibe picker refresh through persistent cache"
```

### Task 3: Cached per-model thinking and friendly rows

**Files:**
- Modify: `__init__.py`
- Modify: `vibe_client.py`
- Modify: `model_catalog.py`
- Modify: `test_profile_catalog.py`
- Modify: `test_vibe_client.py`
- Modify: `README.md`
- Modify: `plugin.yaml`

**Interfaces:**
- Consumes: catalog entries and learned effort vocabulary from Tasks 1–2.
- Produces: cache-only `supported_reasoning_efforts(model)` and `setup_reasoning_efforts(model)`; friendly `discover_models()` labels/notes; persisted learned levels after a 400.

- [x] **Step 1: Write failing behavior tests**

Test per-model tuples differ, unknown returns `None`, explicit no-reasoning returns `()`, lookups do not construct a client or fetch, learned levels persist across store instances, labels are readable while IDs remain exact, notes include context/capabilities/deprecation, and ordering is deterministic without duplicates.

- [x] **Step 2: Run tests to verify RED**

Run: `py -3.14 -m unittest test_profile_catalog.py test_vibe_client.py test_model_catalog.py -v`
Expected: FAIL for missing persisted/catalog-derived behavior.

- [x] **Step 3: Implement thinking and row metadata**

Normalize only recognized effort levels from catalog fields when Mistral actually publishes them; do not infer levels from model names. Merge learned 400 vocabularies into the scoped store. Keep lookups cache-only. Generate labels from explicit catalog names when present, otherwise a conservative readable form of the exact ID; retain the exact ID separately. Bump the plugin version consistently and document cache/refresh/thinking behavior plus the Desktop Thinking-menu core limitation.

- [x] **Step 4: Run tests to verify GREEN**

Run: `py -3.14 -m unittest discover -p 'test_*.py' -v`
Expected: all tests PASS.

- [x] **Step 5: Commit**

```bash
git add __init__.py vibe_client.py model_catalog.py test_profile_catalog.py test_vibe_client.py test_model_catalog.py README.md plugin.yaml
git commit -m "feat: cache model-specific thinking and improve picker rows"
```

### Task 4: Full verification and runtime reproduction

**Files:**
- Modify only if verification exposes a defect; each fix gets a failing test first.

- [x] **Step 1: Run the complete suite**

Run: `py -3.14 -m unittest discover -p 'test_*.py'`
Expected: exit 0 and every test passes.

- [x] **Step 2: Validate the plugin**

Run: `hermes plugins validate C:/Users/Spheraz/code/github.com/kyoto-aircon/vibe-hermes-provider`
Expected: validation passes; report any pre-existing warning separately.

- [x] **Step 3: Exercise core's real catalog path offline**

Using the newest plugin-manager workspace/venv and temporary `HERMES_HOME`, load the source plugin with a fake transport. Call `hermes_cli.models.cached_provider_model_ids('vibe', force_refresh=True)` with live rows A+B, then rows B+C, then a failure. Assert A+B → B+C → B+C and inspect both plugin and core cache rows. Do not use the real credential or real cache.

- [x] **Step 4: Self-review the complete diff**

Check every spec requirement, credential isolation, failure retention, hot-path behavior, and unrelated-file preservation. Record findings and fixes in the plan ledger. Do not dispatch a reviewer for this project.

- [x] **Step 5: Commit verification fixes only**

If needed, commit each verified fix separately. Otherwise record that no additional commit was needed.
