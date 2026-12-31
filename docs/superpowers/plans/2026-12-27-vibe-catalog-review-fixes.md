# Vibe Catalog Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the five Important defects reproduced by the independent review of `311545a`, verify them with regression tests, and push the result to `main`.

**Architecture:** Keep one `ModelCatalogStore` per active credential scope so existing clients observe refreshes, while credential switches preserve creation-time ownership. Serialize read-merge-write transactions across threads and processes. Keep network fetches outside state locks and derive OIDC cache scope from stable token claims.

**Tech Stack:** Python stdlib, `unittest`, Windows/POSIX file locking, Hermes provider hooks.

**Spec:** Independent Opus review of `eab92ef..311545a`; existing design at `docs/superpowers/specs/2026-12-27-model-cache-thinking-picker-design.md`.

## Global Constraints

- No subagents for this project at the user's request; implement and review inline.
- No live-install edits, gateway restart, credential changes, or core monkeypatches.
- No network in unit tests; no secrets in cache files, test output, or logs.
- Normal model requests and thinking lookups must not perform network I/O or wait for catalog network I/O.
- A failed/empty refresh retains the last good catalog; only a validated non-empty live response reconciles removals.
- Preserve the two unrelated untracked vision documents and existing authentication/client behavior.
- Push to `main` only after the full suite and plugin validation pass; do not update the installed gateway plugin in this task.

## Review Focus

- A live client must retain request clamping and catalog membership after core invalidation and Refresh; test the full create → invalidate → refresh → learn sequence.
- Independent store instances must not restore stale catalog rows; test interleaved `replace` and `remember_efforts`, with a real cross-process interleaving where practical.
- `create_client` and effort lookups must finish while a live catalog fetch is blocked; test with events rather than timing sleeps.
- Two OIDC ID tokens with the same issuer and subject must select the same scope; different subjects and malformed tokens must remain isolated.
- Outgoing payloads must distinguish unknown `None`, explicit empty `()`, and known tuples; assert the actual payload, not only lookup results.

---

### Task 1: Reproduce all Important findings

**Files:**
- Modify: `test_model_catalog.py`
- Modify: `test_profile_catalog.py`
- Modify: `test_vibe_client.py`

- [x] **Step 1: Add store regressions**

Add tests requiring `invalidate_memory()` to reload disk on the next read and requiring a stale store's `remember_efforts()` to preserve rows written by another store.

- [x] **Step 2: Add profile regressions**

Add tests for create → invalidate → refresh → client clamp/learn, nonblocking client/effort lookup during a blocked fetch, and stable OIDC issuer+subject scope across two different tokens.

- [x] **Step 3: Add payload regression**

Add a `VibeClient` test asserting `supported_efforts=lambda model: ()` omits `reasoning_effort`, while `None` preserves the existing pass-through behavior.

- [x] **Step 4: Verify RED**

Run: `py -3.14 -m unittest test_model_catalog test_profile_catalog test_vibe_client`
Expected: each new test fails for the reviewed behavior; fix test errors until the failures are assertions about the defects.

- [x] **Step 5: Commit the reproducing tests**

```bash
git add test_model_catalog.py test_profile_catalog.py test_vibe_client.py
git commit -m "test: reproduce catalog review failures"
```

### Task 2: Preserve live stores and serialize writes

**Files:**
- Modify: `model_catalog.py`
- Modify: `__init__.py`

**Interfaces:**
- `ModelCatalogStore.invalidate_memory()` marks state unloaded without erasing authoritative disk data.
- Store mutations use a sidecar lock and reload current disk state before merging/writing.
- `_get_catalog_store()` retains per-scope store identity; `invalidate_catalog_cache()` does not mutate a store still referenced by clients.

- [x] **Step 1: Implement minimal store and invalidation fixes**

Use stdlib `msvcrt`/`fcntl` locking with a bounded wait and fail the write if the lock cannot be acquired. Reload under the lock, merge only the intended mutation, write atomically, and update memory from the committed snapshot. Keep credential fingerprint checks fail-closed.

- [x] **Step 2: Verify GREEN**

Run: `py -3.14 -m unittest test_model_catalog test_profile_catalog`
Expected: store and live-client regressions pass.

- [x] **Step 3: Commit**

```bash
git add model_catalog.py __init__.py
git commit -m "fix: preserve live Vibe catalog stores and writes"
```

### Task 3: Remove network I/O from the state lock

**Files:**
- Modify: `__init__.py`
- Test: `test_profile_catalog.py`

- [x] **Step 1: Implement scoped fetch coordination**

Hold `_catalog_lock` only for store selection and commit. Use a separate per-scope single-flight mechanism so concurrent cold reads still share one fetch, while `create_client` and `supported_model_efforts` remain independent of an in-progress network request.

- [x] **Step 2: Verify GREEN**

Run: `py -3.14 -m unittest test_profile_catalog`
Expected: blocked-fetch and existing concurrent-cold-read tests pass.

- [x] **Step 3: Commit**

```bash
git add __init__.py test_profile_catalog.py
git commit -m "fix: keep Vibe requests independent of catalog fetches"
```

### Task 4: Stabilize OIDC scope and omit unsupported reasoning

**Files:**
- Modify: `__init__.py`
- Modify: `vibe_client.py`
- Test: `test_profile_catalog.py`
- Test: `test_vibe_client.py`

- [x] **Step 1: Implement stable OIDC identity**

Decode the JWT payload without treating it as authentication; use issuer+subject for cache identity when both are nonempty strings. Do not write claims or raw tokens to disk. Retain a credential-specific fallback for tokens without usable claims.

- [x] **Step 2: Implement explicit-empty reasoning behavior**

In `VibeClient._payload`, omit `reasoning_effort` when supported levels are exactly `()`, retain pass-through for `None`, and clamp known nonempty tuples as before.

- [x] **Step 3: Verify GREEN**

Run: `py -3.14 -m unittest test_profile_catalog test_vibe_client`
Expected: OIDC rotation and payload regressions pass.

- [x] **Step 4: Commit**

```bash
git add __init__.py vibe_client.py test_profile_catalog.py test_vibe_client.py
git commit -m "fix: stabilize Vibe identity and reasoning payloads"
```

### Task 5: Verify and push

**Files:**
- Modify: `README.md` if behavior documentation needs correction.

- [x] **Step 1: Run full verification**

Run: `py -3.14 -m unittest discover -p 'test_*.py'`
Run: `hermes plugins validate C:/Users/Spheraz/code/github.com/kyoto-aircon/vibe-hermes-provider`
Run: `git diff --check`
Expected: all tests pass, validation passes, and diff check exits 0.

- [x] **Step 2: Run offline real-core integration**

Reuse `C:/Users/Spheraz/AppData/Local/hermes/cache/scratch/vibe_core_offline_repro.py` with the bundled Hermes Python and temporary fake credentials/home. Extend only in scratch if needed to cover invalidation and live-client behavior. Expected: exit 0 and no real credential/cache use.

- [x] **Step 3: Review and commit final documentation**

Inspect the complete diff, confirm no unrelated files or secrets changed, update README only for verified behavior, and commit any final changes.

- [x] **Step 4: Push `main` and verify**

Fast-forward local `main` to the verified HEAD, push `HEAD:main`, and compare `git rev-parse HEAD` with `git ls-remote origin refs/heads/main`. Expected: identical SHAs. Do not update the installed plugin or restart the gateway.

## Execution Record

- Tasks 1–4 completed inline without subagents, as requested. The reviewed defects were reproduced RED before production fixes; the additional mid-commit credential-switch regression was also reverted to prove RED, then restored to GREEN.
- Final pre-documentation verification: 131/131 tests passed; plugin validation passed with the existing private-core-import warnings; working-tree and committed-range diff checks passed.
- Offline real-core integration passed with synthetic models and fake credentials: A+B → B+C → B+C, normal cache hit B+C, three transports, matching plugin/core caches, and no credentials in caches.
- Final inline diff review covered store rollback, lock scope, credential ownership, OIDC claim redaction, and explicit-empty reasoning behavior. No gateway files or credentials were changed.
- The two unrelated untracked vision documents remain untouched and uncommitted.
