This plan was AI-generated with minimal to no oversight.

## Goal

Make every known `hermes-vibe` image-generation provider error show in the Hermes
desktop UI as a clear, readable error instead of a raw details block, with
friendly, actionable copy (Anthropic ErrorCard style). Tool failures render via
`ToolFallback`; when the result carries a `context` string identical to `error`,
the desktop dedups `detail` to a single paragraph and shows only the red summary.

## Scope contract

In scope:

- `vibe_image_gen.py`:
  - Normalize every error message to one concise paragraph (<= 700 chars, no
    newlines, no raw JSON/body dumps).
  - Attach `context` equal to the normalized error text on every error result
    so desktop `ToolFallback` shows a single red paragraph with no `<pre>` block.
  - Map known HTTP/transport failures (401/403, 402 billing vs quota, 429, 4xx,
    404, 5xx, timeout, connection, invalid JSON/shape, empty image response,
    file download, save/io, missing credentials, bad source input, unexpected
    exception) to clear, actionable messages.
  - Keep existing `error`, `error_type`, and quota fallback behavior contract.
- `test_vibe_image_gen.py`: offline tests for the context contract and each
  known error path (single paragraph, clear text, no raw JSON).
- `README.md`: brief note on error presentation if needed.

Out of scope:

- Any change to Hermes core or the desktop app (`hermes-agent`), new plugins,
  new dependencies, or live network/Mistral calls in tests.

## Steps

1. Add message normalization and HTTP status copy helpers in `vibe_image_gen.py`.
2. Update `_request_json`, `_request_bytes`, quota message, empty-response copy,
   download/save errors, and `fail()` (context field).
3. Add tests for all known error paths and the `context` contract.
4. Run full unittest suite and `hermes plugins validate .`.
5. Delegate tester and review subagents; fix findings; commit with disclaimer.
