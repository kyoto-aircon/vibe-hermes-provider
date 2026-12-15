# vibe-hermes-provider

Mistral Vibe for Hermes Agent: a model provider that sends Hermes' requests to Mistral
with **Vibe's credential and Vibe's attribution**, so Hermes keeps its own loop, tools,
approvals and compaction.

Repo `vibe-hermes-provider`, plugin package `hermes-vibe`, provider id `vibe`.

```
Hermes (loop, tools, approvals, context)  ──HTTPS──▶  api.mistral.ai/v1  (as Vibe)
```

## Why

From the December 2026 billing cycle, Mistral counts usage made through "non-Mistral
products, such as third-party coding tools or harnesses" against the monthly API
allowance instead of the Vibe allowance, while leaving "Mistral harnesses via ACP with
third-party tools" on the Vibe side. Support confirmed the split follows *who makes the
model call*.

So this plugin makes the call the way Vibe's CLI does: same endpoint, same headers
(`User-Agent: mistral-client-python/Mistral-Vibe/<version>`, `x-affinity`), same
`metadata` block (`call_source: "vibe_code"`, `client_name: "vibe_programmatic"`, …),
captured from a real `vibe -p` request. Hermes stays the agent.

## Modes

- **`direct` (default)** — a stdlib-only client (`vibe_client.py`) posts Hermes'
  OpenAI-shaped request to `https://api.mistral.ai/v1/chat/completions` and turns the
  SSE stream back into OpenAI chunks. Native tool calls, real token streaming, real
  usage (so `/context` and compaction work), vision. No subprocess, no Vibe session,
  no Vibe state touched. Mistral's `thinking` content chunks are surfaced as
  `reasoning_content` (so Hermes shows the model's reasoning) and replayed back as
  thinking chunks, since Mistral rejects `reasoning_content` on input.
- **`acp` (fallback)** — the original stock `vibe-acp` over stdio. Set it with
  `hermes config set plugins.entries.hermes-vibe.settings.mode acp`.

## Install

```sh
hermes plugins install kyoto-aircon/vibe-hermes-provider --enable
```

or drop the directory in as a user provider (picked up without a restart):

```sh
git clone https://github.com/kyoto-aircon/vibe-hermes-provider \
  "$HOME/.hermes/plugins/model-providers/hermes-vibe"
```

On Windows `$HOME/.hermes` is `%LOCALAPPDATA%\hermes`.

## Credential — Hermes-local

The plugin holds its own credential and never reads Vibe's keyring or `~/.vibe`. In
direct mode it does not need the Vibe CLI installed at all. Lookup order:

1. `plugins.entries.hermes-vibe.settings.api_key`
   (`hermes config set plugins.entries.hermes-vibe.settings.api_key <key>`)
2. A Vibe OAuth sign-in stored in Hermes' auth store (below)
3. `MISTRAL_API_KEY` in the environment

### OAuth sign-in

The same OIDC registration Vibe's CLI uses — issuer `https://auth.mistral.ai`, client
id `829da7e7-628f-4795-829a-8cca609c76d4`, audience `https://api.mistral.ai`, scope
`openid offline_access email profile`, loopback redirect
`http://127.0.0.1:8766/callback` — run by the plugin and stored in Hermes' own auth
store (`~/.hermes/auth.json`, provider `vibe`). The ID token is the Bearer sent to the
API; the refresh token renews it.

```sh
hermes auth add vibe      # opens the browser, waits for the callback
hermes auth status vibe
hermes auth logout vibe
```

The provider also declares an **Accounts card**, so it appears on Hermes Desktop's
Providers page with a *Sign in with Vibe* button that runs the same PKCE flow in-app
(loopback listener on `127.0.0.1:8766`, pasted-code fallback if the port is busy).

**Headless server** (no browser): `hermes auth add vibe` prints the URL, and when no
browser can be opened it falls back to Vibe's **device code** — it prints
`https://auth.mistral.ai/oauth2/device/verify?user_code=…` and polls until you approve
it from any other machine. No loopback port is needed for that path. With a terminal
attached you can also paste the redirect URL or the bare code.

## Select it

```sh
hermes -z 'Reply with OK.' --provider vibe
```

Provider id: `vibe`. Aliases kept so older commands keep working: `vibe-acp`,
`mistral-vibe`, `mistral-vibe-stock`, `vibe-stock`.

## Which models you can pick

The list comes from your account, not from this repo: `mistral-large-4-0`,
`zai-glm-5-3`, whatever your key offers right now. Two host seams read it —
`fetch_models()` for the `/model` picker and the Desktop model list, `discover_models()`
for `hermes model` setup — and both share one read, cached for 60 seconds. When the
list cannot be fetched it is empty rather than invented.

## Verify your own billing

Both allowances reset on the 1st and differ by roughly 10×, so one small run after a
reset is unambiguous:

1. Note both figures in `Code › Vibe CLI → View organization usage`.
2. Run a few turns through this provider.
3. Re-read. The **Vibe** figure should move; an API figure moving means the
   classification changed and this route no longer gives you the Vibe bucket.

`vibe -p "…"` in headless mode is a useful control.

## What this plugin deliberately does not do

- **No Vibe patching.** It does not touch `~/.vibe`, Vibe's config, or its credentials.
- **No version pin.** The `User-Agent` version is read from the installed `mistral-vibe`
  when present, else a constant.
- **No credential writes.** OAuth tokens live in Hermes' auth store; the API key lives
  in Hermes' config.

## Tests

```sh
python -m unittest test_vibe_binary test_profile_catalog test_vibe_client test_vibe_oauth
```

All suites are standard-library only, so they run without Hermes, without Vibe and
without network. Provider wiring is also covered by Hermes' own gate:

```sh
hermes plugins validate .
```

## Roadmap

- Headless `vibe -p` as a third mode (for when the direct call is rejected).
- Device-code OAuth flow as an automatic fallback when no browser can be opened.

## License

MIT
