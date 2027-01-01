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

The plugin is `kind: backend` so it can register both the model profile and the
`image_generate` provider. User backends are not default-on: after a manual clone
or if you are updating an existing install, make sure it is enabled:

```sh
hermes plugins enable hermes-vibe
```

The isolated host mode (`plugins.isolation: host`) proxies backend plugins across a
process boundary, which loses the in-process model-provider registration. The default
`in_process` isolation keeps both providers in one plugin.

## Credential — Hermes-local

The plugin holds its own credential and never reads Vibe's keyring or `~/.vibe`. In
direct mode it does not need the Vibe CLI installed at all. Lookup order:

1. Legacy `plugins.entries.hermes-vibe.settings.api_key` (older configs only)
2. **The Vibe API key** from the console sign-in - the key the Vibe CLI itself uses,
   stored in Hermes' credential pool (`auth.json`, provider `vibe`)
3. Legacy `VIBE_API_KEY` in `.env` (older Desktop secret-field installs, still read)
4. A Vibe OIDC sign-in (ID token) stored in Hermes' auth store
5. `MISTRAL_API_KEY` (set from **Settings → API keys**), unless `env_key_fallback` is off

When `env_key_fallback` is on (the default) in **direct mode**, an explicit Mistral
`billing_vibe_budget_exhausted` response also triggers an immediate retry of that request
with `MISTRAL_API_KEY`. The provider process then keeps using the API key for later
requests; after a gateway restart it tries the Vibe credential again and switches back
only if Mistral reports the Vibe allowance is exhausted. Other
HTTP 402 errors do not switch credentials; if the API key request fails, its error is
returned normally. Turn the setting off to prohibit both this fallback and using
`MISTRAL_API_KEY` as the initial credential.

**Why the order matters.** The Vibe allowance is roughly 10× the API allowance, and
`MISTRAL_API_KEY` is the ordinary Mistral API key. Hermes resolves an `api_key`
provider from `.env` / `MISTRAL_API_KEY` and hands that key to the client, so the
plugin drops the host's key whenever a Vibe-native credential (1-4) exists - the Vibe
key always wins. `hermes auth status vibe` names the credential in use and its last
four characters, so you can tell at a glance which bucket you are on.

**Keeping the provider off `MISTRAL_API_KEY`.** That variable is usually shared with
other tools (TTS, embeddings, scripts), so you may not want the provider spending it:

```sh
hermes config set plugins.entries.hermes-vibe.settings.env_key_fallback false
```

With it off, step 4 is skipped entirely and the host's key is not even handed to the
client — the provider can only use a Vibe credential, and reports "not signed in" when
there is none.

### Settings, on every surface

`plugin.yaml` declares a `config_schema`, so the same two settings are editable from
the Desktop/TUI **Plugins hub**, from `hermes plugins config hermes-vibe`, and from
`hermes config set`:

| Setting | Type | Default | Notes |
|---|---|---|---|
| `mode` | `direct` \| `acp` | `direct` | `acp` runs the stock `vibe-acp` binary instead |
| `env_key_fallback` | bool | `true` | allow `MISTRAL_API_KEY` as the last-resort credential and on exhausted Vibe allowance |

API keys are not edited in the plugin settings. The plugin's Desktop settings page has
an **Open API keys** button that goes to **Settings → API keys**, where
`MISTRAL_API_KEY` and every other Hermes API key are managed. Legacy
`plugins.entries.hermes-vibe.settings.api_key` and `VIBE_API_KEY` entries from older
installs are still read for backwards compatibility.

### Two sign-ins

```sh
hermes auth add vibe               # Vibe console sign-in → Vibe API key (default)
hermes auth add vibe --type oauth  # OIDC sign-in → ID token
hermes auth add vibe --no-browser  # print the URL, don't launch a browser
hermes auth status vibe
hermes auth logout vibe
```

**Console sign-in (default).** `POST console.mistral.ai/api/vibe/sign-in` starts a
poll-based PKCE flow, the browser approves on `console.mistral.ai`, and the plugin
exchanges the approval for the Vibe API key (`/api/vibe/sign-in/<id>/exchange`) and
reads the account back with `/api/vibe/whoami`. No loopback listener, so it works from
a headless server and from a browser on another machine. The key lands in Hermes'
credential pool, so `hermes auth list` shows it and it can be rotated like any other
pooled credential.

**OIDC sign-in (`--type oauth`).** The same registration Vibe's CLI uses — issuer
`https://auth.mistral.ai`, client id `829da7e7-628f-4795-829a-8cca609c76d4`, audience
`https://api.mistral.ai`, scope `openid offline_access email profile`, loopback
redirect `http://127.0.0.1:8766/callback`. The ID token is the Bearer sent to the API;
the refresh token renews it. When no browser can be opened it falls back to Vibe's
**device code** (`https://auth.mistral.ai/oauth2/device/verify?user_code=…`), which
also needs no loopback.

The provider also declares an **Accounts card**, so it appears on Hermes Desktop's
Providers page with a *Sign in with Vibe* button that runs the console sign-in in-app.

## Select it

```sh
hermes -z 'Reply with OK.' --provider vibe
```

Provider id: `vibe`. Aliases kept so older commands keep working: `vibe-acp`,
`mistral-vibe`, `mistral-vibe-stock`, `vibe-stock`.

## Image generation

The same `hermes-vibe` plugin also registers an image-generation backend for Hermes'
`image_generate` tool, provider id `vibe` (display name **Mistral Vibe**). There is no
separate plugin or second install. Mistral has no standalone image endpoint, so the
provider sends a one-shot Conversations request with Mistral's built-in
`image_generation` tool, downloads the returned file ids from the Files API, and saves
them through Hermes' generated-image cache.

Enable it in Hermes:

```sh
hermes config set image_gen.provider vibe
# or: hermes tools -> Image Generation -> Mistral Vibe
```

It reuses the plugin's existing credential chain above (the same Vibe console key,
`VIBE_API_KEY`, OIDC token, and `MISTRAL_API_KEY` only when `env_key_fallback` is on).
The budget-exhausted 402 retry with `MISTRAL_API_KEY` applies here too. No second key
is needed.

Provider failures (quota/billing, rejected credentials, rate limits, timeouts, empty
responses, bad reference images, download/save errors) return one concise actionable
paragraph and a matching `context` field, so Hermes Desktop shows a readable error row
instead of appending the raw result fields. Quota errors say whether `MISTRAL_API_KEY`
fallback was disabled, missing, identical, or also exhausted, and include the reset
window from Mistral's error.

Model selection, in order: `image_gen.vibe.model`, the `VIBE_IMAGE_MODEL` environment
variable, an explicit model if it is `mistral-medium-latest`, `image_gen.model` if it
names `mistral-medium-latest`, otherwise the default `mistral-medium-latest`.
`image_gen.vibe.model` and `VIBE_IMAGE_MODEL` are passed through verbatim to the
Conversations API, so any tool-capable Mistral model works.

Capabilities and limits:

- Text-to-image and image editing/reference input using up to 4 source images (local
  paths, `http(s)` URLs, or base64 data URLs; source URLs are fetched without Mistral
  credentials).
- Aspect ratio (`landscape`, `square`, `portrait`) is expressed as an orientation
  instruction in the prompt. Mistral's tool has no size/aspect parameter, so this is
  best-effort, not a guarantee of pixel dimensions.
- Generated files come from Mistral's third-party image provider and may carry its own
  AI marking. Daily generation limits depend on your Mistral plan.
- Images are saved under `$HERMES_HOME/cache/generated/images/` (`%LOCALAPPDATA%\hermes\cache\generated\images` on Windows).
- The provider is proxied by the host in `plugins.isolation: host`, but the model
  profile registration relies on in-process import; stick with the default
  `in_process` if you use both.

Manual live smoke test (not run in CI): with a test credential and temporary
`HERMES_HOME`, set `image_gen.provider: vibe` and ask Hermes to generate a simple image,
then check that a file appeared in the cache path and that the result reports
`provider: vibe`. Also try one edit with a local reference image.

## Which models you can pick

The list comes from your account, not from this repo: `mistral-large-4-0`,
`zai-glm-5-3`, whatever your key offers right now. Normal picker opens use a
credential-scoped persistent cache under Hermes' cache directory, so the last
known-good list survives restarts and performs no network request. Explicit
**Refresh** fetches the complete chat catalog and atomically replaces that cache:
new models appear and deleted models are removed. Failed, empty, or malformed
refreshes retain the last good list. Core removes its provider row before an explicit
Refresh, so core seeding applies to a cold ordinary open, not to Refresh itself. A cold
cache can seed from Hermes' own same-credential, non-fallback provider cache; static
fallback models are only a first-run fallback and are never merged into a successful
catalog.

`fetch_models()` and `discover_models()` share the same snapshot. Only models
whose `capabilities.completion_chat` is not false are offered (the endpoint also
lists embeddings, OCR, TTS and transcription models). Picker rows retain exact
model IDs and add readable labels plus concise context/vision/reasoning/deprecation
notes. Cache files contain only a hashed credential identity and non-secret model
metadata, never the credential itself. OIDC token rotation keeps the same cache when
issuer and subject are unchanged; different accounts and malformed tokens remain isolated.

Mistral lists every alias as a separate model (Mistral Medium alone has nine ids). The
picker shows one row per model, preferring its `-latest` id, with reasoning models and
larger context windows first. Every other id still works when typed or set in config.
Models with less than 64k context are left out because Hermes will not start on them.

Core shows a provider's `fallback_models` whenever its own cache is cold, which any
provider's token refresh causes. Here that list is the saved account catalog, so the
picker does not shrink. The same catalog gives core each model's context window, vision,
tool and reasoning support.

Short aliases work in `/model`: `vibe`, `large`, `glm`, `glm-flash`, `deepseek`.

### Reasoning effort

Mistral validates `reasoning_effort` per model and answers a 400 that names the levels
it accepts. The client clamps the requested level to the nearest weaker supported one
(never escalating, `none` never a downgrade target) and retries once. Levels published
by the catalog and levels learned from those 400 responses are cached per model across
restarts. Normal thinking lookups and requests read only that cache; they do not fetch
model capabilities or perform network I/O beyond the model request itself.
`supported_reasoning_efforts` and `setup_reasoning_efforts` expose the tri-state result:
unknown (`None`), no reasoning parameter (`()`), or known levels. An explicit empty
result omits `reasoning_effort` from the outgoing request; an unknown result preserves
the requested value for the existing pass-through/retry behavior.

The effort picked in Hermes is sent on every request, at a level the model accepts. Models
without reasoning get no `reasoning_effort` and no Thinking control. With no effort set,
Mistral's own default applies.

**Menus:** `hermes model` offers only the levels the chosen model accepts. The Desktop
Thinking menu and `/reasoning` still list every level, because core does not yet read levels
from a provider plugin. This plugin publishes them as `model_capabilities[model]["reasoning_efforts"]`,
the field [hermes-agent#169005](https://github.com/NousResearch/hermes-agent/pull/169005)
reads, so both menus should narrow without a plugin update if that PR is merged as proposed.

Do not declare the levels under `providers.vibe` in `config.yaml` to get there sooner: with a
`base_url` that entry replaces this provider with a plain custom endpoint, without the Vibe
client, headers or attribution.

## How it compares

The other Mistral Vibe providers for Hermes, as of December 2026:

| | **this plugin** | nebneo/hermes-mistral-vibe | Thorballer/hermes-mistral-acp | WyliGr (archived) |
|---|---|---|---|---|
| How it talks to Mistral | direct HTTP, stdlib only | direct HTTP via `httpx` + `openai` | local `vibe-acp` subprocess | docs + sign-in script |
| Vibe attribution (`metadata`, `x-affinity`, Vibe UA) | yes | no | via Vibe itself | no |
| Credential | Vibe OIDC sign-in (ID token) or API key | Vibe console API key | Vibe's own sign-in | Vibe console API key |
| Headless sign-in | device code, automatic | `--no-browser` flag | n/a | script |
| Desktop Providers card | yes, in-app PKCE | no | no | no |
| Model picker | live, chat models only, annotated | live, chat models only | 4 fixed models | n/a |
| `reasoning_effort` | learned per model from Mistral's 400, clamped, retried | hardcoded table | n/a | n/a |
| Reasoning display | `thinking` chunks → `reasoning_content` | not documented | n/a | n/a |
| Retries on 429/5xx | yes, honours `Retry-After` | retries disabled | n/a | n/a |
| Vision | yes | not documented | no | n/a |
| Platforms | Windows, macOS, Linux (CI matrix) | macOS/Linux/Windows | macOS only | any |
| Needs Vibe installed | no (direct mode) | no | yes, pinned 2.24.5 | no |

## Verify your own billing

Both allowances reset on the 1st and differ by roughly 10×, so one small run after a
reset is unambiguous:

1. Note both figures in `Code › Vibe CLI → View organization usage`.
2. Run a few turns through this provider.
3. Re-read. The **Vibe** figure should move; an API figure moving means the
   classification changed and this route no longer gives you the Vibe bucket.

`vibe -p "…"` in headless mode is a useful control.

**Observed (December 2026, EDU plan, console-provisioned Vibe API key):** the Vibe
allowance moved and the API allowance did not — the direct route with Vibe's headers
and `metadata` block lands on the Vibe bucket. The OIDC ID token has not been measured
separately.

## What this plugin deliberately does not do

- **No Vibe patching.** It does not touch `~/.vibe`, Vibe's config, or its credentials.
- **No version pin.** The `User-Agent` version is read from the installed `mistral-vibe`
  when present, else a constant.
- **No credential writes.** The console Vibe API key lives in Hermes' credential pool
  (`auth.json`), the OIDC tokens in Hermes' auth store; `MISTRAL_API_KEY` is managed on
  the Desktop's **Settings → API keys** page, and older `VIBE_API_KEY` entries are still
  read. Nothing is written to `~/.vibe`.

## Tests

```sh
python -m unittest discover -p 'test_*.py'
```

All suites are standard-library only, so they run without Hermes, without Vibe and
without network. The image-generation suite can also be run alone:

```sh
python -m unittest test_vibe_image_gen -v
```

Provider wiring is also covered by Hermes' own gate:

```sh
hermes plugins validate .
```

## Troubleshooting

**The provider is in the model picker but not on the Providers page.** Restart Hermes
Desktop after installing or updating the plugin — its web server loads plugin code at
startup. The card comes from the profile's `account_card`.

**`hermes status` does not list Mistral Vibe.** It only lists providers with a
credential Hermes can see. Sign in (`hermes auth add vibe`) or put `MISTRAL_API_KEY`
in `~/.hermes/.env`.

**`Invalid model` / 422 on the first turn.** Hermes' default model (`claude-sonnet-5-5`)
is not a Mistral model. Pick one from the provider's list, e.g.
`-m mistral-large-4-0` or `-m mistral-vibe-cli-latest`.

**`reasoning_effort X is not supported for this model`.** The client learns the levels
from that very 400 and clamps on the next call; if you see it twice, the model rejects
the field entirely — unset `agent.reasoning_effort` for that model.

**`HTTP Error 403: Forbidden` during sign-in.** `auth.mistral.ai` answers 403 to
urllib's default User-Agent; the plugin sends Vibe's. If you see it, check for a proxy
rewriting headers.

**"Vibe sign-in returned no code".** A stray loopback request (favicon, a reloaded
`/callback` tab) used to be read as the answer. Fixed; every loopback hit is logged to
`~/.hermes/logs/vibe-oauth.log` (`%LOCALAPPDATA%\hermes\logs` on Windows).

**Sign-in hangs on a headless server.** Use the default console sign-in (poll-based, no
loopback) or `--type oauth` with no browser, which falls back to the device code.

**Reasoning does not show.** Only models that stream `thinking` chunks show it
(`mistral-large-4-0`, `zai-glm-5-3`). `mistral-medium-3-5` and `magistral-*` put their
reasoning inline in the answer text.

**Session titles stay as `@folder:…` / compaction fails with `'list' object has no
attribute 'strip'`.** The auxiliary api-key chain skips a profile that is not
`strict_client` and builds a plain OpenAI client, which passes Mistral's typed content
chunks through raw. The profile sets `strict_client = True`, so auxiliary calls
(titling, compaction, summaries) go through the Vibe client too.

**429 / 5xx.** Retried twice with backoff, honouring `Retry-After`. Persistent 429s mean
the account's rate limit, not the plugin.

**Billing looks wrong.** `GET /v1/models` proves visibility, not quota coverage. Run the
billing check above after a reset.

## Roadmap

- Desktop Thinking menu and `/reasoning` that list only the levels each model supports. The
  plugin side is done; waiting on
  [hermes-agent#169005](https://github.com/NousResearch/hermes-agent/pull/169005). Until then
  the menus show every level and the plugin adjusts the pick to one the model accepts.
- Headless `vibe -p` as a third mode (for when the direct call is rejected).
- Multiple Vibe accounts in the pool with rotation (the pool already stores the console
  key; selection is still first-entry).

## License

MIT
