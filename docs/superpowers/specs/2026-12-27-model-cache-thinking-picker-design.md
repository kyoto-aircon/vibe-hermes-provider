# Mistral Vibe model cache, thinking, and picker UX

Date: 2026-12-27  
Status: Approved for implementation; plugin-side scope  
Branch: `draft/model-picker-cache`

## Intent

Make the Vibe model list stable across picker opens and refreshes, keep cached models available between sessions, reconcile additions and removals on explicit refresh, and make model metadata and thinking behavior clearer without guessing capabilities.

## Current behavior and root causes

- `VibeProfile.fetch_models()` uses a process-local 60-second list. It disappears after restart and cannot serve a cold picker from disk.
- Core's generic profile-catalog merge combines live IDs with `fallback_models`; therefore an explicit refresh can merge stale fallback IDs back into an authoritative live response.
- Desktop `model.options(refresh=true)` clears core's provider cache before rebuilding. During that read the Vibe row can temporarily fall back to static IDs, then change again when the live fetch completes.
- `VibeClient` learns reasoning levels only after a model rejects a request with HTTP 400. The process-local vocabulary is not available before the first rejection or after restart.
- Hermes Desktop's thinking menu reads core's declared per-model `reasoning_efforts`; it does not call `ProviderProfile.supported_reasoning_efforts()`. A provider plugin cannot directly replace that menu through the existing profile hook.

## Goals

1. Serve the last known good Vibe chat-model catalog immediately from memory or disk.
2. On explicit refresh, replace the cached catalog with the complete successful live result: add new IDs and remove IDs no longer returned.
3. On failed or empty live fetches, retain the last good cache rather than blanking the picker or inventing replacement models.
4. Scope cached data to the Hermes profile and credential fingerprint; never persist credentials.
5. Reuse one catalog snapshot for IDs, display notes, and known reasoning metadata.
6. Keep unsupported thinking levels from being sent by clamping to the learned per-model vocabulary and retrying safely.
7. Improve picker rows through existing metadata hooks: human-friendly labels, concise capability/context notes, deterministic ordering, and no non-chat models.
8. Verify the behavior with offline regression tests and a live-runtime reproduction where credentials permit.

## Non-goals

- No direct edits to the live installed plugin until implementation is verified and installation is separately approved.
- No gateway or Desktop restart during this session.
- No credential, OAuth, billing, attribution, ACP transport, or vision behavior changes.
- No monkeypatching Hermes core or claiming plugin control over Desktop widgets that core owns.
- No background network polling that surprises the user; normal opens are cache-first and explicit Refresh performs reconciliation.

## Approaches considered

### A. Plugin-owned persistent catalog plus core cache seeding (recommended)

Add a small stdlib-only catalog cache module, implement `picker_catalog(force_refresh)`, and mirror successful results into Hermes' existing provider-model cache when the core API is available. Return the authoritative live list without fallback merging. This fixes the plugin-owned causes and uses supported core seams.

### B. Rely only on Hermes core's disk cache

Smaller plugin change, but cold plugin metadata and refresh fallback merging remain, and the plugin cannot guarantee rich notes or per-model reasoning metadata. It also leaves the stale-fallback merge in the generic path.

### C. Patch Hermes Desktop/core directly

Could redesign the Thinking menu and refresh transaction, but it is a separate core project, affects every provider, and is outside the approved plugin scope.

## Design

### Catalog cache

Create `model_catalog.py` with an atomic JSON cache under the active Hermes home's cache directory. The payload contains a schema version, credential fingerprint hash, fetched-at timestamp, and model entries. Entries retain only non-secret catalog metadata: ID, label, context length, chat/vision/reasoning flags, deprecation, aliases, and learned reasoning levels.

Normal reads return the cached catalog without network access. A stale cache may trigger a deduplicated background warm only when core's read path requests it. `force_refresh=True` performs one live fetch and atomically replaces the cached entries only after a validated, non-empty successful response. A failed refresh returns the previous good entries and records non-secret status for diagnostics. A different credential fingerprint cannot read or overwrite the prior credential's entries.

Implement `VibeProfile.picker_catalog(force_refresh=False)` as the authoritative list. Seed from Hermes' existing same-fingerprint core cache when the plugin cache is cold, preserving the source timestamp and marking the seed so rich metadata is warmed later. Do not seed fallback rows or unknown fingerprints. Strip routing suffixes before treating mirrored IDs as catalog entries.

Keep `fallback_models` only for first-run setup when no live or cached catalog exists; never merge them into a successful live/catalog result.

### Thinking behavior

Derive known per-model reasoning information from the same catalog snapshot when Mistral exposes it, and retain levels learned from HTTP 400 responses in the persistent entry. Unknown remains `None`; an explicit empty tuple means no reasoning parameter; a tuple is the clamp vocabulary. Preserve the existing nearest-weaker-level request clamp and single retry.

Expose dynamic declarations only through a verified Hermes core hook. If current core cannot consume plugin-provided per-model declarations for its Thinking menu, document that limitation and provide the exact core follow-up rather than mutating core structures from the plugin.

### Picker UX

Use `discover_models()` rows from the cached rich catalog:

- `id`: exact model ID used for selection;
- `label`: readable model name while retaining the exact ID in the row;
- `note`: short context/capability summary, including reasoning and deprecation where present;
- deterministic ordering with current aliases stable and no duplicate IDs.

Desktop search/grouping/refresh-animation changes require core UI work if the existing payload cannot express them; report those separately instead of simulating them in the plugin.

## Verification

- New tests fail before implementation for cold disk reads, restart persistence, add/remove reconciliation, failed-refresh retention, credential isolation, authoritative live lists without fallback merging, and per-model thinking tri-state/clamping.
- Run the complete plugin suite with the correct Hermes environment; baseline is 79 passing tests via stdlib `unittest`.
- Validate the plugin manifest and check for prohibited core overrides.
- Reproduce refresh through the actual running Hermes runtime using a temporary cache/home or mocked transport where possible. Do not print credentials or interrupt the active gateway.
- Report exactly what was verified live and what remains a core UI limitation.
