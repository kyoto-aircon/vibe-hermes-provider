# mistral-vibe: native vision support

Date: 2026-12-23
Status: Approved proposal; archived with implementation still pending upstream
Upstream target: `nebneo/hermes-mistral-vibe`
Posted as: [Issue #12](https://github.com/nebneo/hermes-mistral-vibe/issues/12)
Last status check: 2026-12-31 (PR #11 merged; PRs #1 and #2 open)

## Scope

Document a vision-only contribution to the existing `mistral-vibe` provider plugin. This
proposal does not modify or resubmit `vibe-hermes-provider`, which remains a standalone
project outside the Hermes Marketplace.

The proposal covers user-image routing, image-bearing tool-result messages, and selection
of an auxiliary vision model. It does not cover authentication, client attribution,
subscription eligibility, quota routing, billing, reasoning-effort behavior, or model
substitution.

## Current behavior and evidence

Reviewed on 2026-12-23:

- `mistral-vibe/main` at `vibe_provider.py` strictly filters `GET /v1/models` to entries
  whose `capabilities.completion_chat` is `true`, but discards `capabilities.vision`.
- Its `VibeProfile` currently declares neither `model_capabilities` nor
  `supports_vision`, and implements no `default_vision_model()` method.
- Its README describes chat-model filtering but does not document native image support.
- `GuardedClient._create()` forwards `kwargs` to the upstream Chat Completions client;
  no code strips `image_url` content from messages.
- Existing open PR #2 changes guarded-client attributes and request headers; PR #11 has
  since merged support for streamed calls and trace headers. Neither adds image content or
  declares vision capabilities.
- PR #1 concerns catalog metadata and reasoning declarations, not native vision support.
- Hermes core resolves user attachments through exact-model
  `ProviderProfile.model_capabilities` in `agent/models_dev.py`; this metadata reaches
  image routing, picker badges, model information, and context lookup.
- Hermes separately uses provider-wide `ProviderProfile.supports_vision` for image
  content in tool-result messages. Setting that flag alone therefore does not enable
  per-model user-image routing.
- Auxiliary vision selection can call a provider profile's `default_vision_model()`.
  The existing DeepInfra implementation demonstrates live catalog discovery, credential
  gating, and fail-closed behavior.

No live Mistral inference was run for this proposal. A catalog entry or forwarded image
payload is not evidence that the selected account/model accepts images or that any
particular billing plan covers the request.

## Requirements

1. Preserve the plugin's existing dedicated credential lookup, fixed API origin, request
   guards, and `hermes-mistral-vibe/1.0` identity.
2. Reuse the existing key- and Hermes-home-scoped `/v1/models` catalog request and cache;
   do not introduce another credential store or network endpoint.
3. Mark only exact chat model IDs whose current catalog entry explicitly reports
   `capabilities.vision: true` as supporting user image input.
4. Keep text-only and unknown models undeclared; malformed or unavailable catalog data
   must fail closed rather than enabling vision globally.
5. Do not let vision metadata from one API key or Hermes profile leak into another.
6. Enable provider-wide image-bearing tool-result support only after the upstream
   endpoint and representative models are verified to accept that message shape.
7. Select an auxiliary vision default only from current catalog entries having both
   `completion_chat: true` and `vision: true`, with a stable deterministic tie-breaker.
8. Return no auxiliary vision default when the dedicated key is absent, the catalog is
   unavailable or malformed, or no eligible chat-vision model exists.
9. Avoid changing existing reasoning, authentication, attribution, quota, or billing
   behavior.
10. Coordinate implementation with open PRs #2 and #11, and reuse PR #1's catalog work if
    it merges first, rather than maintaining competing copies.

## Recommended design

### Phase 1: catalog-derived exact-model capabilities

Extend the existing catalog normalization to retain a validated boolean `vision` value
alongside `completion_chat`. Keep the public model list limited to chat models.

Expose exact-model declarations through the Hermes `ProviderProfile.model_capabilities`
seam using the canonical override shape, for example:

```python
profile = VibeProfile(
    # Existing arguments unchanged.
    model_capabilities={
        "verified-chat-vision-model": {"supports_vision": True},
    },
)
```

The actual keys must come from verified catalog entries, not from the placeholder above,
model-name guessing, or a provider-wide default. Where Hermes supports dynamic provider
metadata, populate the mapping from the same key-scoped catalog snapshot used by
`fetch_models()`. Otherwise, begin with a small maintainer-verified static allowlist and
treat dynamic population as a separate design task.

This distinction matters: Hermes currently reads
`profile.model_capabilities.get(model, {})` as an exact-model mapping. Mutating a shared
mapping from live catalog responses would require explicit cache invalidation and
cross-key/profile isolation tests. That broader dynamic design is deferred rather than
implicitly assumed to work.

### Phase 2: auxiliary vision default

Add `default_vision_model()` to `VibeProfile`:

1. Return `None` if `dedicated_key()` is empty.
2. Reuse the validated, key-scoped catalog snapshot and its existing TTL.
3. Filter for entries with both `completion_chat is True` and `vision is True`.
4. Preserve catalog order or apply another deterministic ordering agreed with the
   maintainer; do not select embedding, image-generation, audio, or other non-chat models.
5. Return the first eligible model ID, or `None` without raising when discovery fails.

Do not infer vision support from model names and do not fall back to an unverified model.

### Phase 3: tool-result image messages

Set `supports_vision=True` on the provider profile only after maintainers verify that the
fixed Mistral endpoint accepts native image content in tool-result messages for the
supported chat models. Add offline request-shape tests before the flag is enabled.

This flag is independent of Phase 1. Both contracts must be tested; one must not be used
as evidence for the other.

## Coordination with existing work

- **PR #1:** reuse its catalog/context/reasoning metadata structure if it lands first, but
  keep this proposal limited to vision. Do not duplicate its reasoning work.
- **PR #2:** coordinate on `GuardedClient` construction and request-header guards. Vision
  support should not bypass the fixed origin, dedicated-key, or header protections.
- **PR #11:** coordinate on client attribute exposure and streaming behavior. Confirm the
  combined client still forwards multimodal content and closes/rebuilds clients safely
  when the scoped key changes.
- Rebase or split the eventual implementation so each PR remains independently reviewable.

## Verification plan

All automated tests must use fixtures and block real network access.

1. **Catalog parsing:** accept chat-vision entries; reject malformed IDs, capabilities,
   and vision values; preserve the existing strict chat filtering.
2. **Exact-model metadata:** a declared chat-vision model resolves to
   `supports_vision=True`; text-only and unknown models do not inherit that declaration.
3. **Image routing:** Hermes sends user images natively for a declared model and retains
   its existing text/fallback behavior for undeclared models.
4. **Auxiliary selection:** choose only a model with both chat and vision capabilities;
   return `None` for no key, network failure, malformed payload, empty catalog, or no
   eligible model.
5. **Cache isolation:** identical model IDs under different keys and Hermes homes cannot
   contaminate one another; raw credentials never appear in cache keys or logs.
6. **Request shape:** multimodal user messages and, only when enabled, image-bearing tool
   results survive the guarded client unchanged.
7. **Regression composition:** run the plugin suite against the combined changes from PRs
   #1, #2, and #11, including sync/async streaming and client rebuild behavior.
8. **Documentation:** describe capability discovery, fail-closed behavior, and the fact
   that catalog visibility does not establish quota or billing coverage.
9. **Manual verification, separately authorized:** with a test account and explicit
   maintainer approval, verify one small image request and one tool-result image request.
   Record only non-secret results. No live verification has been performed for this
   proposal.

## Non-goals and deferred questions

- No changes to Vibe sign-in, client IDs, User-Agent values, attribution metadata, or
  allowance/quota routing.
- No reasoning-effort changes or dynamic rejection learning.
- No implicit model substitution.
- No claim that catalog visibility proves subscription or PAYG coverage.
- Fully dynamic mutation of `model_capabilities` remains deferred until cache
  invalidation and profile/key isolation are designed with the maintainer.
- Exact supported model IDs and tool-result image compatibility require upstream/live
  verification before implementation is considered complete.

## Reference links

- Upstream plugin: https://github.com/nebneo/hermes-mistral-vibe
- Catalog/metadata PR: https://github.com/nebneo/hermes-mistral-vibe/pull/1
- Guarded-client/header PR: https://github.com/nebneo/hermes-mistral-vibe/pull/2
- Client attribute/streaming PR: https://github.com/nebneo/hermes-mistral-vibe/pull/11
- Hermes provider capability resolution:
  https://github.com/NousResearch/hermes-agent/blob/main/agent/models_dev.py
- Hermes user-image routing:
  https://github.com/NousResearch/hermes-agent/blob/main/agent/image_routing.py
- Hermes auxiliary client:
  https://github.com/NousResearch/hermes-agent/blob/main/agent/auxiliary_client.py
