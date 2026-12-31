# Archived copy of posted GitHub issue #12

Target: `nebneo/hermes-mistral-vibe`
Posted: https://github.com/nebneo/hermes-mistral-vibe/issues/12
Suggested title: **Proposal: catalog-driven native vision support**
Companion design: `docs/superpowers/specs/2026-12-23-mistral-vibe-vision-design.md`

---

## Summary

`mistral-vibe` currently discovers chat models from `GET /v1/models`, but discards the
catalog's `capabilities.vision` value. The provider profile declares neither exact-model
vision metadata nor an auxiliary vision default. As a result, Hermes cannot reliably
route user images natively to models that the current key's catalog identifies as
vision-capable.

I'd like to coordinate a focused vision-only proposal with #1, #2, and #11 rather than
add another overlapping provider implementation.

## Proposed behavior

1. Preserve the existing dedicated-key, fixed-origin, request-guard, and plugin-identity
   behavior.
2. Reuse the existing key- and Hermes-home-scoped `/v1/models` request and cache.
3. Declare `supports_vision: true` only for exact chat model IDs whose current catalog
   entry explicitly has `capabilities.vision: true`.
4. Leave text-only and unknown models undeclared; malformed or unavailable catalog data
   fails closed.
5. Add `default_vision_model()` that selects only an entry with both
   `completion_chat: true` and `vision: true`, returning `None` when no eligible model
   can be verified.
6. Enable provider-wide `supports_vision` for image-bearing tool-result messages only
   after that separate message shape is verified. This flag does not replace exact-model
   metadata for user attachments.

Hermes resolves these as two separate contracts: per-model `model_capabilities` controls
user-image routing, while provider-wide `supports_vision` covers image content in tool
results. Setting only the latter would not fix attachment routing.

## Coordination

- **#1:** reuse its catalog work if it merges first; this proposal does not duplicate its
  context/reasoning metadata work.
- **#2:** preserve the guarded client's origin, credential, and header protections.
- **#11:** verify multimodal content and sync/async streaming still work with the exposed
  client attributes and client rebuild behavior.

The implementation should be rebased or split so these changes remain independently
reviewable.

## Suggested tests

- Strict catalog parsing, including malformed `vision` values.
- Exact-model capability resolution without leaking vision to text-only/unknown models.
- Native user-image routing versus existing fallback behavior.
- Vision-default selection and fail-closed behavior for missing keys, malformed payloads,
  network failures, and catalogs with no eligible model.
- Cache isolation across API keys and Hermes homes, without logging raw credentials.
- Multimodal message passthrough through the guarded client.
- Combined regression tests with #1, #2, and #11.

Fully dynamic mutation of `model_capabilities` needs a maintainer decision on cache
invalidation and key/profile isolation. A small maintainer-verified static allowlist may
be a safer first step; model-name guessing should not be used.

## Scope and verification limits

This proposal does not request changes to authentication, client attribution, reasoning
behavior, model substitution, quota routing, or billing behavior. Catalog visibility does
not prove subscription/PAYG coverage.

No live Mistral inference has been run for this proposal. Exact supported model IDs and
tool-result image compatibility still require upstream verification; automated tests
should use fixtures with real network access blocked.

Is this separation of per-model attachment metadata, auxiliary vision discovery, and
tool-result image support consistent with the direction you want for #1/#2/#11?
