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
  OpenRouter and Nous model IDs must end in `:free`. There is no paid-model fallback.
- **Quota aware.** Per-provider requests-per-minute and daily limits, persistent token
  buckets, reset timezones and a local SQLite ledger. Failed upstream attempts count.
- **Measured routing.** `auto` picks the best-ranked model from observed success rate and
  latency, and fails over before a stream starts. You can also pin one explicit model.
- **Autoscaler.** Sizes a worker pool from queue depth, available RAM, swap pressure and
  remaining free quota. Starts in **dry run** and changes nothing until you configure an
  adapter (command, HTTP or Python plugin).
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
   ~/.local/bin/megacook check-config
   ```

   `install.sh` creates a private venv under `~/.local/share/megacook`, installs two
   systemd **user** services (`megacook-router`, `megacook-autoscaler`), and writes
   `~/.config/megacook/config.toml` if one does not already exist.
4. Point your OpenAI-compatible client at `http://127.0.0.1:8787/v1` with model `auto`.
5. Keep every provider account on its free or unbilled plan. megacook enforces its own
   request limits but cannot see usage from other clients or change provider billing.

`uninstall.sh` removes the services and venv; it keeps `~/.config/megacook` and the quota
database in `~/.local/state/megacook`.

See [PROVIDERS.md](PROVIDERS.md) for the configured providers, endpoints and limits.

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
