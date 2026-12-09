# vibe-hermes-provider

Mistral Vibe for Hermes Agent: a model provider that runs **your own installed
`vibe-acp`** — stock, unpatched Vibe over ACP.

Repo `vibe-hermes-provider`, plugin package `hermes-vibe`, provider id `vibe`. Only the
repo name moved; every id your commands already use still works.

No shim. No pinned Vibe version. No POSIX-only launcher. No patching of Vibe's tools,
prompts or credential files.

```
Hermes (approvals, display, tool policy)  ──stdio ACP──▶  vibe-acp  ──▶  Mistral
```

## Why

From the December 2026 billing cycle, Mistral counts usage made through "non-Mistral
products, such as third-party coding tools or harnesses" against the monthly API
allowance instead of the Vibe allowance, while leaving "Mistral harnesses via ACP with
third-party tools" on the Vibe side. Support confirmed the split follows *who makes the
model call*: an ACP session served by `vibe-acp` keeps drawing from the Vibe allowance,
and "the client name and version your editor declares don't change that."

So the billing-safe shape is: let Vibe be the agent, over ACP, signed in as itself. That
is exactly what this plugin does — and nothing else. It holds no API key, reads no
credential file, and does not disable Vibe's tools or agent loop.

## Install

Requires Hermes Agent `>=0.23.4` and a signed-in Vibe CLI:

```sh
uv tool install mistral-vibe        # or the official installer
vibe --setup                        # sign in once
```

Then either install from git:

```sh
hermes plugins install kyoto-aircon/vibe-hermes-provider --enable
```

or drop the directory in as a user provider (picked up without a restart):

```sh
git clone https://github.com/kyoto-aircon/vibe-hermes-provider \
  "$HOME/.hermes/plugins/model-providers/hermes-vibe"
```

On Windows `$HOME/.hermes` is `%LOCALAPPDATA%\hermes`.

Select it:

```sh
hermes -z 'Reply with OK.' --provider vibe
```

Provider id: `vibe`. Aliases kept so older commands keep working: `vibe-acp`,
`mistral-vibe`, `mistral-vibe-stock`, `vibe-stock`.

## Portability

The profile resolves the binary when the plugin loads, on whichever machine and OS is
loading it, so the source stores no path and nothing needs editing per platform. The
sign-in hint Hermes shows still prints an absolute path, e.g.
`C:\Users\you\...\vibe-acp.EXE --setup`: that is the host rendering a paste-able command
from whatever it resolved, not a path kept here. `VIBE_ACP_BIN` overrides the resolution
when you want a specific binary.


Vibe is found in this order, on every platform:

1. `VIBE_ACP_BIN` — explicit full path, trusted even if it does not exist (so the error
   names your path, not a guess)
2. `vibe-acp` on `PATH`
3. uv's tool layouts, including the scoop and Windows `Scripts` spellings:
   `…/uv/tools/mistral-vibe/bin/vibe-acp`, `…/Scripts/vibe-acp.exe`, `…/uv/tools/shims/…`
4. `~/.local/bin/vibe-acp`

Resolution happens again on every spawn, so upgrading Vibe or moving the tool dir mid-
session is picked up rather than frozen at import. Any Vibe version that speaks ACP
works: model ids, thinking levels and context limits are read live from the CLI
(`configOptions` in ACP v1, or the older `models.availableModels` payload), never from a
list baked into this plugin.

## Which models you can pick

The list comes from your CLI, not from this repo: `mistral-large-4-0`, `zai-glm-5-3`,
whatever your install and account offer right now. Two host seams read it —
`fetch_models()` for the `/model` picker and the Desktop model list, `discover_models()`
for `hermes model` setup — and both share one read, cached for 60 seconds. A picker
refresh therefore costs one subprocess spawn, and a Vibe upgrade with new ids appears a
minute later instead of after a plugin update.

When `vibe-acp` cannot be started the list is empty rather than invented: there are no
pinned ids to go stale here. `hermes -z 'Reply with OK.' --provider vibe` is the check
that the binary, not just the catalogue, is wired up.

## What the safe route costs

Two agents in the path means two startups. Measured here (Vibe 3.2.1, Hermes 1.0.0,
Windows, one-line prompt):

| path | wall clock |
| --- | --- |
| `vibe -p "…"` — Vibe alone | 5.2 s |
| `hermes -z "…" --provider vibe` | 10–13 s |
| the same turn where one tool call is needed | 27 s |

The delta is not model latency. It is `vibe-acp` starting and negotiating an ACP session
(~3 s over the 0.6 s the binary alone needs), Hermes starting, and the prompt crossing a
process boundary — and every extra model round trip inside a turn pays the session cost
again, which is what a tool-heavy turn shows. Model listing is not part of it: the host
caches that list for an hour, and this plugin adds only the read that fills it.

So the tradeoff is real and worth stating: this route keeps the usage on the Vibe
allowance and costs several seconds of setup per turn. Direct-API providers are quicker
precisely because they skip the second agent. If interactive latency matters more than
which allowance the tokens come from, use one of those; if you want the Vibe bucket, this
is the honest price. Shrinking the context Hermes sends — a fresh session, fewer loaded
skills and plugins — is the lever that actually moves the number.

## One known limitation: flat tool names

Observed in Hermes Desktop with this provider selected, on 2026-12-09 (Hermes 1.0.0,
`vibe-acp` 3.2.1):

```
terminal        → InvalidToolCall: unsupported top-level tool "terminal"
run_typescript  → accepted, ran, returned a real tool error
```

The rejection happens client-side, in the bridge that validates a tool call before any
request reaches the provider — a provider fault would read as auth, quota, 5xx or
`provider_unavailable`. The accepted call proves the ACP channel and the model's
tool-calling both work; what fails is a name skew, because Vibe's own tool is flat
(`terminal`) while the bridge accepts its own curated names plus the namespaced
`tools.*` ones.

Nothing here can correct that: `ProviderProfile` exposes no tool-name mapping, and the
alternatives — patching Vibe's tool names, or declaring fewer tools — are exactly the
things this project refuses to do. Until the bridge or the ACP adapter maps the names,
tool-heavy work in the Desktop is better served by a direct-API provider, and this
provider by chat, code reading and file edits.

## Verify your own billing

Both allowances reset on the 1st and differ by roughly 10×, so one small run after a
reset is unambiguous:

1. Note both figures in `Code › Vibe CLI → View organization usage`.
2. Run a few turns through this provider.
3. Re-read. The **Vibe** figure should move; an API figure moving means the
   classification changed and this route no longer gives you the Vibe bucket.

`vibe -p "…"` in headless mode was placed on the Vibe side too, so it is a useful
control.

## What this plugin deliberately does not do

- **No client impersonation.** No forged `User-Agent`, no `metadata.call_source`. The
  traffic is what it is: a local Vibe harness over ACP.
- **No Vibe patching.** It does not touch `~/.vibe`, Vibe's config, or its credentials.
- **No version pin.** A future Vibe release that changes ACP surfaces will surface as a
  protocol error, not a hard-coded refusal to start.
- **No structure injection.** Hermes' tools and approvals stay on the Hermes side; the
  prompt is sent as one ACP prompt.

## Tests

```sh
python -m unittest test_vibe_binary test_profile_catalog
```

Both suites are standard-library only, so they run without Hermes, without Vibe and
without network. `test_profile_catalog` stubs the host modules to pin the model-list
seam — the base `fetch_models` returns `None` for an `acp://` base URL, which is how a
registered provider ends up listing nothing in the picker. Provider wiring is also
covered by Hermes' own gate:

```sh
hermes plugins validate .
```

## Roadmap

- Optional direct-API mode: send the same Vibe API key at `api.mistral.ai/v1` with Vibe
  client markers, as other plugins do. Off by default; the billing bucket for that mode
  is not something this project claims.
- Structured tool calls through the ACP bridge where the CLI exposes them natively.

## License

MIT
