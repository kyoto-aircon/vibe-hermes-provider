# hermes-vibe

Mistral Vibe for Hermes Agent: a model provider that runs **your own installed
`vibe-acp`** — stock, unpatched Vibe over ACP.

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
hermes plugins install kyoto-aircon/hermes-vibe --enable
```

or drop the directory in as a user provider (picked up without a restart):

```sh
git clone https://github.com/kyoto-aircon/hermes-vibe \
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

The sign-in hint Hermes shows resolves the name to an absolute path, e.g.
`C:\Users\you\...\vibe-acp.EXE --setup`. That is the host rendering a paste-able
command, not a path stored here: the profile carries only the name `vibe-acp`, and
`VIBE_ACP_BIN` overrides it when you want a specific binary.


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
python -m unittest test_vibe_binary
```

Binary discovery is standard-library only, so the suite runs without Hermes, without
Vibe and without network. Provider wiring is covered by Hermes' own gate:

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
