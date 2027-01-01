This plan was AI-generated with minimal to no oversight.

## Goal

In the `hermes-vibe` plugin settings, stop showing an editable Mistral API key field.
Instead show a button that opens the Hermes desktop **Settings → API keys** page, where
`MISTRAL_API_KEY` and every other Hermes API key are managed.

## Scope contract

In scope:

- `plugin.yaml`: remove the `api_key` secret field from `config_schema`.
- Add `desktop/plugin.js` (unified desktop half) registering a settings page with a
  button that navigates to `/settings?tab=keys&key=MISTRAL_API_KEY`.
- `vibe_client.py`: update user-facing missing-key guidance and stale comments; keep
  reading legacy `settings.api_key` / `VIBE_API_KEY` for backwards compatibility.
- `README.md`: update settings/credentials documentation.
- `test_profile_catalog.py` and a static test for `desktop/plugin.js`.

Out of scope:

- Any change to Hermes core or the desktop app.
- Removing backwards-compatible credential resolution for old configs.
- New dependencies or live network tests.

## Steps

1. Remove `api_key` from `plugin.yaml`; keep `mode` and `env_key_fallback`.
2. Add `desktop/plugin.js` using `@hermes/plugin-sdk` `Button`, `ListRow`, `host` and
   `react/jsx-runtime` `jsx`; keep clear of forbidden DOM/window usage.
3. Update `MISSING_KEY_HINT` in `vibe_client.py` to point at Settings → API keys.
4. Update README settings and credential docs.
5. Update/add offline tests; run `python -m unittest discover -p "test_*.py"` and
   `hermes plugins validate .`.
