# Install megacook

Free-only local LLM router and Hermes worker autoscaler. Use one existing account per provider. Keep provider accounts on free/unbilled plans: megacook limits its own requests, but cannot see usage from other clients or change provider billing.

## 1. Prerequisites

Linux Mint, bash, systemd user session, Python 3.11+, curl. Runtime dependencies: Python standard library only. Installation is offline.

Download the source archive for a tagged release from the releases page and check its
SHA-256 against the value published in the release notes:

```bash
tar -xzf megacook-0.2.0.tar.gz
cd megacook-0.2.0
```

Release `v0.2.0` corresponds to build `r2`. Do not install earlier builds.

## 2. Add keys

Before installing, create the key file, or edit it afterwards and restart both services:

```bash
install -d -m 700 ~/.config/megacook
(umask 077; touch ~/.config/megacook/env)
chmod 600 ~/.config/megacook/env
nano ~/.config/megacook/env
```

Fill only the providers you already have. Leave unused providers absent or empty.

```ini
OPENROUTER_API_KEY=
GROQ_API_KEY=
CLOUDFLARE_API_TOKEN=
CLOUDFLARE_ACCOUNT_ID=
GEMINI_API_KEY=
MEGACOOK_HEARTBEAT_SECRET=
COHERE_API_KEY=
ZAI_API_KEY=
```

Never commit or upload this file. systemd loads it for the services, and megacook reads it at startup for values not already in the environment. A provider whose key is absent is skipped — never listed, never routed.

## 3. Owner activation (sudo)

The router refuses to start if the service user can write the config file, its directory,
or the kill-switch directory. After `install.sh`, the owner activates the root-owned files:

```bash
sudo install -d -o root -g root -m 755 /etc/megacook
sudo install -o root -g root -m 644 megacook/config.toml /etc/megacook/config.toml
# Create /etc/megacook/kill-switch only when you intend to stop external calls.
sudoedit /etc/megacook/config.toml
```

Override paths with `--config` or `MEGACOOK_CONFIG` only for tests and development.

## 4. Install

From the extracted source directory, as your normal user:

```bash
bash install.sh
~/.local/bin/megacook --config /etc/megacook/config.toml check-config
```

This installs a venv in `~/.local/share/megacook/venv`, enables linger, and enables and starts the user services plus the backup timer. The services read `/etc/megacook/config.toml` after the owner activation step. If linger requires privileges, run the command printed by the installer. The autoscaler starts in **dry-run** and does nothing to Hermes until its adapter is configured. Heartbeat stays disabled until you configure it.

## 5. Point Hermes at megacook

Record Hermes' current model endpoint, model and worker cap first so you can restore them.
In Hermes, choose its custom/OpenAI-compatible provider setting:

- Base URL: `http://127.0.0.1:8787/v1`
- Model: `auto`
- Client API key: if Hermes requires a non-empty value, use any dummy value such as `local`. The loopback server does not use that client key.

`auto` chooses the highest-ranked available free model and fails over on errors. An explicit model such as `groq/openai/gpt-oss-20b` uses only that model. Streaming SSE is supported; failover is possible only before streaming begins.

Groq has token-per-minute limits. megacook skips Groq and Cloudflare for requests larger than the configured `max_request_bytes`; Hermes' large contexts may therefore use other providers. Adjust those limits only after checking your free quotas. Don't send private data to free providers whose data terms you don't accept.

## 5. TODO: fill in the Hermes adapter

The exact Hermes kanban API/CLI was not known when this was built. Verify the following for your Hermes version, then edit `/etc/megacook/config.toml`:

```toml
[autoscaler.adapter]
type = "command"

[autoscaler.adapter.queue_depth]
command = ""   # TODO: command printing the number of runnable Hermes tasks (waiting + running preferred)

[autoscaler.adapter.current_workers]
command = ""   # TODO: command printing the current Hermes worker cap

[autoscaler.adapter.set_workers]
command = ""   # TODO: command setting the worker cap; use {n} or $MEGACOOK_WORKERS
```

Commands are shell strings or argument arrays. Read commands must print a non-negative integer, or JSON selected by `json_path` (for example `json_path = "data.count"`).

Alternatively set `type = "http"` and fill each section's `url`, `method`, optional `json_path` and optional `token_env` (name of an environment variable containing a bearer token). `set_workers` sends `{"workers": n}`; change `body_field` if needed. No default Hermes URLs are assumed.

For a custom Python adapter, set `type = "plugin"` and `plugin = "module:Class"`. The class receives the autoscaler config dictionary and implements `queue_depth()`, `current_workers()` and `set_workers(n)`.

## 6. Check dry-run, then enable scaling

```bash
~/.local/bin/megacook check-config
systemctl --user restart megacook-router megacook-autoscaler
journalctl --user -u megacook-autoscaler -n 20 --no-pager
```

When the logged decisions are correct, set `dry_run = false` under `[autoscaler]` in the config and restart `megacook-autoscaler`.

The autoscaler checks every 60 seconds. Normal range is 1–8 workers. It scales up after 2 consecutive cycles and down after 3. RAM or quota pressure reduces workers immediately. If daily quota is exhausted or memory is critically low, it can set **0 workers**; the router still enforces its own request limits.

## 7. Verify

```bash
curl -s http://127.0.0.1:8787/health
curl -s http://127.0.0.1:8787/v1/models
curl -s http://127.0.0.1:8787/stats
curl -s http://127.0.0.1:8787/v1/status   # compact read-only dashboard JSON: providers, models, workers, queue, cooldowns, last errors
~/.local/bin/megacook rank
journalctl --user -u megacook-router -u megacook-autoscaler -f
loginctl show-user "$USER" -p Linger
```

Add `~/.local/bin` to PATH to use `megacook` directly. A manual CLI call reads statistics from the running router when available. If the router is stopped, `?` means the CLI cannot determine whether a provider key is configured.

To send one real completion (consumes one free request):

```bash
curl -s http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Reply with OK"}]}'
```

## 8. Rollback

1. Set `dry_run = true` and stop scaling:
   `systemctl --user stop megacook-autoscaler`
2. Restore Hermes' previous worker cap using the same verified Hermes control.
3. Restore Hermes' previous model endpoint and model.
4. Remove megacook:
   `bash ~/.local/share/megacook/uninstall.sh`

Uninstall preserves `~/.config/megacook/` and `~/.local/state/megacook/`, including daily quota counters. Do not delete the state database to reset limits. If `megacook.sqlite3` is deleted or emptied after first start, the services refuse to start (exit 2) rather than reset today's counters; restore the database with `megacook restore --latest --i-am-owner`, or delete `~/.local/state/megacook/quota.initialized` only if you intentionally want fresh counters. Linger remains enabled for any other user services; disable it with `loginctl disable-linger "$USER"` if unused.

## Two machines, watchdog, backups

Each machine keeps its own loopback router. Do not point the router at a LAN address.

To watch a peer, set `[heartbeat] enabled = true` on both machines, give each a distinct
`node_id` / `peer_id`, and put the **same** `MEGACOOK_HEARTBEAT_SECRET` in each env file.
Use `transport = "file"` with a shared directory, or `transport = "http"` with `bind` set
to the local LAN address and `peer_url` set to the peer (placeholders: `http://sentinel.local:8788`,
`http://bigz.local:8788`). Then enable the unit:
`systemctl --user enable --now megacook-heartbeat`. Restart it after later edits.

Missed-heartbeat response, in order: mark the peer degraded, then down; write one
deduplicated local alert. Keep `on_peer_down` and `takeover_command` empty (the default).
A node never kills, restarts, or otherwise acts on its peer.

If the owner opts in to `takeover_command`, set `takeover_priority = "primary"` on
exactly one node and `"secondary"` on the other. Only the primary may run takeover,
and only after `down_threshold` consecutive confirmed misses. Heartbeats carry each
node's role. If a node sees the peer also claim primary or also enable takeover, it
disables local takeover and raises one alert. That disablement is persisted and
stays in force until the owner clears it. Takeover is refused until the peer's
role has been verified from an HMAC heartbeat at least once; an unknown role
means no takeover. A pair that has never exchanged heartbeats cannot fail over.
Identical configs leave both nodes secondary, so a partition cannot make both
take over. `check-config` prints a split-brain warning when `takeover_command`
is set.

Only one node should run a router that holds any given provider key. Put each key on
one machine and leave that provider disabled (`enabled = false`) on the other node.
This matters especially for Cohere and Z.ai: two routers sharing one key would each
enforce a separate local quota and could exceed the free tier.

On the gaming rig, set `autoscaler.max_workers = 6` and keep `worker_mb = 512`. After any
autoscaler restart the pool starts at `min_workers` and ramps up. The router does not
store or replay client completions.

```bash
~/.local/bin/megacook health
~/.local/bin/megacook backup
~/.local/bin/megacook verify
sudo ~/.local/bin/megacook restore --latest --i-am-owner
```

`verify` is safe for anyone: it restores the latest backup into a temporary directory
and checks SQLite integrity plus row equality. It does not change the live database.

`restore` rolls quota counters back to an earlier snapshot, so it can hide usage that
already happened today. Live restore, in the library and the CLI, requires euid 0
(`sudo` by the owner). Under sudo the process uid is 0, so restore accepts a
backups directory owned by `SUDO_UID` or by root. After a live restore under sudo the
database, marker, state directory and config are chowned back to `SUDO_UID:SUDO_GID`,
so the user units keep write access. `SUDO_UID` and `SUDO_GID` are read from the
environment sudo sets; they prove nothing on their own, but nothing that is not
already root can act on them, and sudo's default `env_reset` also drops
`MEGACOOK_AGENT` and `INVOCATION_ID`, so euid 0 is the boundary on that path. Agents
have no sudo. A TTY check is not a security boundary
because an agent running as the same Unix user can fake a TTY. Restore still refuses
when `MEGACOOK_AGENT` is set or when systemd markers such as `INVOCATION_ID` are
present; those checks run first. This matches a root-owned config model. `verify`
stays unprivileged and restores only to a temporary directory. Stop the services and
move the live database aside first. Backups never include the env file, refuse config
symlinks, and retention never deletes the last verified-good snapshot.
Crash reasons are appended to `~/.local/state/megacook/crash.log`. A unit that hits
the start limit enters the failed state and raises one local alert (`[alert] hook`,
default log only).

## Provider notes

See `PROVIDERS.md` for verified endpoints, limits and assumptions.
