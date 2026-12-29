# megacook

> **North star.** "It can be used on anything and any rig, and it gets shit DONE, very
> fast, as fast as the resources you give it."
>
> Every change is judged against four criteria:
>
> - **Any rig** — one-command install on any Linux/Mac/WSL; auto-detects CPU/RAM/GPU/VRAM
>   and available keys, sets worker counts and local-model use. Raspberry Pi to big server.
> - **Any task** — research, docs, data jobs, sign-up-free automations and builds through
>   the same pipeline: spec, DAG, parallel workers, verify, prove.
> - **As fast as the resources allow** — scales up to the hardware and the free quotas,
>   and scales down safely with brakes.
> - **Gets it DONE** — nothing counts without proof; the eval harness keeps score rising.

A small, **free-only** local LLM router and quota-aware worker autoscaler for Linux.
It puts one OpenAI-compatible endpoint on `127.0.0.1:8787` in front of several free
provider tiers and decides how many local agent workers the machine can afford to run.

- **Free only by design.** Every configured model must be declared `free = true`, and
  OpenRouter model IDs must end in `:free`. Providers outside the built-in free
  allowlist (e.g. Nous, whose `:free` ids still bill a paid balance) are refused
  outright — enabling one is a config error and the router never lists or routes it.
- **Quota aware.** Per-provider requests-per-minute and daily limits, persistent token
  buckets, reset timezones and a local SQLite ledger. Failed upstream attempts count.
- **Rate-limit aware.** A 429 puts only that model on a jittered exponential cooldown
  (honouring `Retry-After`) and the request rotates to the next free model on the same
  provider; counts and last-hit times appear in `/stats` under `rate_limits`.
- **Key-gated free providers.** Groq, Gemini, Cloudflare and OpenRouter are only listed
  and routed when their key is present; a provider with no key is skipped (never called,
  absent from `/v1/models` and `auto`). Missing environment values are read from
  `~/.config/megacook/env` (`MEGACOOK_ENV_FILE` overrides); values already set in the
  environment win.
- **Measured routing.** `auto` picks the best-ranked model from observed success rate and
  latency, and fails over before a stream starts. You can also pin one explicit model.
- **Autoscaler.** Sizes a worker pool from queue depth, available RAM, swap pressure and
  remaining free quota. Starts in **dry run** and changes nothing until you configure an
  adapter (command, HTTP or Python plugin). After a service restart it starts at
  `min_workers` and ramps up, so a restart storm cannot immediately restore a large pool.
- **Two-machine reliability.** Optional mutual heartbeats (shared directory or LAN HTTP,
  HMAC from the env file), local health checks, systemd watchdogs, crash logs, deduplicated
  failure alerts, and rotated SQLite/config backups. A node never kills or restarts its peer.
  Keep `takeover_command` off: a partition can make both nodes take over. Only one node
  should hold any given provider key.
- **OpenCode CLI workers.** Zen free models (`opencode/*` — DeepSeek V4.1 Flash Free,
  Big Pickle, Flint, Iceman, Hy4.1, Nemotron, MiMo, Muse Ember) are free only through
  the OpenCode CLI, not the raw API. `megacook opencode` runs them as `opencode run`
  worker processes from a JSONL job queue, rotates across the live free list, backs the
  shared per-IP bucket off on a 429, records every attempt's tokens in the same usage
  ledger as router calls, and can be driven by the autoscaler as a plugin adapter.
- **No runtime dependencies.** Python 3.11+ standard library only; installation downloads
  no packages.

## Install from a tagged release

1. Open the [releases page](https://github.com/woozyrabbit123/megacook/releases) and
   download `megacook-0.2.0.tar.gz` from the latest release (`v0.2.0`).
2. Check its SHA-256 against the value printed in the release notes.
3. Extract it, then follow [INSTALL.md](INSTALL.md). In short:

   ```bash
   tar -xzf megacook-0.2.0.tar.gz
   cd megacook-0.2.0
   install -d -m 700 ~/.config/megacook
   (umask 077; touch ~/.config/megacook/env)   # add your free-tier keys, chmod 600
   bash install.sh
   ~/.local/bin/megacook --config /etc/megacook/config.toml check-config
   ```

   `install.sh` creates a private venv under `~/.local/share/megacook`, installs the
   systemd **user** services and backup timer. Runtime configuration is the
   root-owned `/etc/megacook/config.toml` described in INSTALL.md.
4. Point your OpenAI-compatible client at `http://127.0.0.1:8787/v1` with model `auto`.
5. Keep every provider account on its free or unbilled plan. megacook enforces its own
   request limits but cannot see usage from other clients or change provider billing.

`uninstall.sh` removes the services and venv; it keeps `~/.config/megacook` and the quota
database in `~/.local/state/megacook`.

See [PROVIDERS.md](PROVIDERS.md) for the configured providers, endpoints and limits.
Cohere and Z.ai ship disabled. SambaNova is excluded because it requires payment.

## OpenCode CLI workers (Zen free models)

The Zen free models are free only through the OpenCode CLI; the raw Zen API answers
`403 FreeTierError` for them. megacook therefore runs them as `opencode run` worker
processes instead of routing them through `/v1/chat/completions`:

    megacook opencode models                     # live opencode/* list, resolved order
    megacook opencode run 'Reply with OK' --json # one worker run, usage recorded
    megacook opencode submit 'do the task'       # queue a job (JSONL file)
    megacook opencode pool --once --workers 8    # drain the queue with 8 workers
    megacook opencode status                     # queue depth, tokens, backoff, workers

Only `opencode/<id>` ids are accepted (`[opencode_workers] models = []` selects the
live `opencode models` free list, the named families first); metered `opencode-go/*`
ids are refused. The free tier is one per-IP limit shared by every worker on the rig,
so the first 429 cools the whole pool (exponential backoff, honouring `Retry-After`)
and leaves the rest of the queue for after the cooldown. Each attempt is a usage row
under `opencode/<id>` with `role = opencode-worker`, so `megacook usage` and `/stats`
count those tokens next to router calls.

To let the autoscaler size the opencode pool, use the plugin adapter:

```toml
[autoscaler.adapter]
type = "plugin"
plugin = "megacook.opencode_workers:OpenCodeWorkerAdapter"
```

The pool reads the desired concurrency the adapter writes into the state directory
(`MEGACOOK_STATE_DIR` or `autoscaler.state_dir`, else `~/.local/state/megacook`).
An autoscaler has one adapter; a plugin adapter replaces the command/HTTP adapter.

The default `max_concurrency = 8` was measured on the rig (8 concurrent short jobs on
8 different free models, 8/8 OK, no 429); lower it if other clients share the IP.

## Adding another free provider

The five built-in providers are validated against fixed endpoints. To add another
OpenAI-compatible free tier without changing code, declare its base URL in the optional
`[extra_providers]` table and configure it under `[providers.<name>]`:

```toml
[extra_providers]
zai = "https://api.z.ai/api/paas/v4"

[providers.zai]
enabled = true
base_url = "https://api.z.ai/api/paas/v4"
api_key_env = "ZAI_API_KEY"

[[providers.zai.models]]
id = "glm-4.7-flash"
free = true
rpm = 5
daily = 20
```

The extra provider's `base_url` must match the declared URL exactly (trailing slash
ignored), and the URL must be `https` with no credentials, query or fragment. Extra
providers cannot reuse a built-in name. The hard paid deny applies here too: a paid
provider (Nous today) is refused whether it is declared as a built-in or under
`[extra_providers]`. Every model still needs `free = true`; the `:free` model-id suffix
rule remains specific to OpenRouter and Nous. Only declare endpoints you trust with the
key in `api_key_env` — megacook sends that key with every request to the URL you name.

## Jarvis shared awareness (`zc`)

`zc` (installed next to `megacook`) is a small shared-state CLI for the three Jarvis bots
(`atlas`, `sentinel`, `bigz`) over one coordination directory — default `~/zenith-coord`,
override with `ZC_DIR` or `--dir`. Identity comes from `--bot` or `ZC_BOT`; `active` and
`status` take the bot as an argument. There is **no lead Jarvis**: every bot is Jarvis;
whichever bot holds the live `active.json` token is simply the one Zenith is talking to at
that moment and answers "Jarvis" until the token expires or moves.

- `zc keygen [bot]` — generate this bot's Ed25519 keypair on its own machine: private key
  in `~/.config/zc/keys/<bot>.ed25519` (0600, never copied to the shared directory or a
  repo), public key in `<dir>/keys/<bot>.pub`, fingerprint recorded in `board.json`
  `keys.<bot>`. `zc register-key <bot> <pub>` registers a public key generated elsewhere
  (base64 or hex, 32 bytes; `-` or omitted reads stdin). `zc rotate-key [bot]` makes a new
  key, marks the old one retired in `board.json` (old public/private files are kept, never
  deleted; old signatures still verify), and logs the rotation.
- Every write — `active`, `claim/done/release`, `event`, `handoff`, `review` — is signed
  when this machine holds the bot's private key matching the registered current key.
  The entry gains `key` (fingerprint = first 16 hex of sha256(public key)) and `sig`
  (base64 Ed25519 over canonical JSON: sorted keys, no whitespace, entry without `sig`,
  UTF-8). A bot whose key lives on another machine signs locally and passes `--ts`,
  `--key-id`, `--sig` (and `--since` for `active`) so the exact bytes are reproducible.
- Remote signer (two-step): `zc [--bot B] sign <write args...>` runs on the bot's own
  machine where its private key lives; it builds the exact entry (same cleaning as the
  write path, timestamp now), signs it and prints one JSON line without touching any
  ledger. Pipe or pass that line to `zc append-signed [- | 'JSON']` on the machine with
  the shared directory: it requires the signature to verify against the bot's current
  registered key — a forgery, unknown key or tampered field is refused exit 12 and
  nothing is written — then appends under the flock with the usual guard, token
  (`--on-behalf`, exit 11/3) rules. `sign` supports `claim`, `done`, `release`, `event`,
  `handoff`, `review`, `active` (pass `--since <existing since>` when renewing a live
  token; a new token's since must be within 5 minutes of now). `claim --force` cannot be
  pre-signed because the server rewrites its note. The JSON entry is written verbatim,
  so `verify` shows it `signed-ok` without a grace-period flag.
- Verification is **advisory and never blocks**: `zc verify [--json]` labels every entry
  in `claims.jsonl`, `timeline.jsonl`, `reviews.jsonl` and `active.json` as `signed-ok`,
  `unsigned` or `BAD-SIG` (forged bot name, unknown key, or tampered content), exits 0
  regardless, and appends one `verify` timeline line when the flagged set changes;
  `zc brief`/`zc status` carry a `ledger:` summary line. Unsigned writes stay accepted
  during the grace period and are flagged on the timeline and in the brief/self-review.
  `verify` lines themselves are tool audit notes and are skipped when verifying.
  Optional builder flags (`--ts`, `--since`, `--key-id`, `--sig`) are hidden from `--help`.

- `zc active <bot> [--channel C] [--handoff TEXT]` — take or renew the 20-minute token
  (`active.json`: holder, since, expires, channel). Renewing the same holder keeps `since`.
  When the holder changes, the outgoing bot's 5-line context note (if given) and a token
  line go to `timeline.jsonl`; another live holder is refused with exit code 3.
- `zc claim|done|release <item> <note>` — append to `claims.jsonl`
  (`claimed` / `done` / `released`). `claim` enforces the guard inside its own lock:
  exit 10 (nothing written) when the item has any `done` in the last 48h or another
  bot's latest line is `claimed`. Re-claiming your own live claim is fine. `--force` is
  a deliberate takeover: writes the claim with a `takeover:` note and a `takeover` line
  in `timeline.jsonl`. `--force-own-done` is the narrow rerun form: it reopens a `done`
  this same bot wrote inside the 48h window (same takeover note and timeline line) and
  still refuses when another bot's `done` or another bot's live claim is what blocks.
  `--on-behalf` also requires the token (exit 11 when another bot holds a live token).
  `done` and `release` are unconditional.
- `zc guard <item> [--on-behalf]` — read-only pre-check with the same rules: exit 10 on
  any `done` in the last 48h (sticky — a later release does not erase it) or another
  bot's latest line being `claimed` (the caller's own live claim passes; with no caller
  identity any live claim blocks); `--on-behalf` first exits 11 when another bot holds a
  live token. Useful before send/submit/call; `claim` re-checks atomically.
- `zc token-check` — exit 11 when another bot holds a live token, 0 when none is live or
  the caller holds it.
- `zc status <bot> <doing> [next]` — update `board.json` (per bot: doing, since, next,
  last_seen; `since` only moves when `doing` changes).
- `zc event <text>` / `zc handoff <text>` — append to `timeline.jsonl` (handoff keeps at
  most 5 lines).
- `zc review <did> <failed> <improvement>` — append today's self-review to `reviews.jsonl`.
- `zc brief` — at most 15 lines: token state, each bot's board row (2h unseen = STALE),
  open claims, and the last 10 timeline events.

Every mutation takes an exclusive `flock` on `.claims.lock` (the lock file already used by the other bot helpers); JSON files are replaced
atomically. Every call updates the caller's `last_seen` when an identity is known.

`GET /stats` includes a read-only `jarvis` block (`token`, `board`, `stale`,
`open_claims`, `claims_last_48h`, last 10 `events`) read from `MEGACOOK_ZC_DIR` if set,
else `~/zenith-coord`; `null` when that directory does not exist.

Do not store secrets, codes or personal identifiers (NI, NHS numbers) in any file the
directory holds; callers keep them out of notes and event text. As a backstop, free text
(claim notes, events, handoffs, reviews, status) is collapsed to one line, capped at 400
chars, and refused (exit 2) when it looks like a password, API key, bearer token or card
number.

## Crew role pack

`megacook crew run "<goal>"` runs a small free-only crew of thirteen specialist roles.
Each role is a prompt/profile in `megacook/crew_roles/`: Helm (chief/decide), Ledger
(state), Cartographer (orient), Raven (outside-world sense), Wraith (challenge), Hand
(authorised acts only), Forge (chief engineer), Circuit (app), Kernel (Linux/runtime),
Breaker (falsify/debug), Ship (release), Receipt (reality check) and Parallax (second
opinions). `megacook crew roles` lists them with their current free routes.

The orchestrator runs Helm's plan, Forge's smallest useful build, then Wraith, Breaker and
Receipt. All three must emit `VERDICT: PASS`; any `BLOCK` sends the findings back to Forge
for one more round (default 2 rounds), and a blocked run is never called done. When all
pass, Helm gives `DECISION: GO` or `DECISION: STOP`. Every reply is saved under the run
directory (`00-goal.md`, `01-helm-plan.md`, `02-forge-build-rN.md`, checker files,
`06-helm-decision.md`, `crew-report.md`, `state.json`) - crew outputs are files, never
chat or messages.

Models are free-only: a role's `[roles.<role>].model` route in `config.toml` is tried first
when it is a configured free model, then the role's built-in preferences, then other
configured free models on failure. Wraith, Breaker and Receipt are required to run on a
different model family (from the model id, e.g. `openai-gpt-oss`, `google-gemini`,
`recursive-flint`) than Helm/Forge; checkers also avoid each other's families when the
configuration offers enough distinct free families. Both candidate selection and the model
actually reported by the router are checked, the plan and build are framed to checkers as
untrusted data under test, and a reply's verdict counts only on its final non-empty line
(else the gate fails closed). Before starting, the crew claims a stable item
`crew-<goal-hash>` on the shared `zc` board under the `bigz` identity (`--coord-dir DIR`,
or the `bigz-zc` wrapper when present), so another bot's live claim or `done` on the same
goal blocks the run. A rerun of the same goal by the same bot reopens its own `done` with
a `--force-own-done` takeover (recorded on the timeline), so the fix-and-rerun loop works;
it is cross-bot coordination plus an audit trail, not a mutex. The item is marked `done`
only on a complete run and `release`d otherwise, and a failed final update is printed in
the report.

Every role's system prompt carries the same hard limits: no sending to anyone (crew runs
send nothing; outputs stay in local files), no spending or paid tiers, no GP/DWP/council
or third-party contact, no secrets in logs/board/outputs, no captcha/stealth/cookie
scraping, nothing deleted, and Hand acts only where Helm explicitly approved a concrete
non-engineering step.

## Development

    uv venv .venv
    uv pip install --python .venv/bin/python -r requirements-dev.txt
    .venv/bin/python -m pytest -q
    python3 scripts/build_bundle.py

Tests use a local fake upstream and block external network connections. They never call a
real provider and never read real keys.

## License and security

MIT — see [LICENSE](LICENSE). Do not open a public issue for a security problem; follow
[SECURITY.md](SECURITY.md). Contributions are covered in [CONTRIBUTING.md](CONTRIBUTING.md).
