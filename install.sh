#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -eq 0 ]]; then
  echo "Run install.sh as your normal user, not root." >&2
  exit 1
fi

SRC="$(cd -- "$(dirname -- "$0")" && pwd)"
USER_NAME="$(id -un)"
SHARE="$HOME/.local/share/megacook"
CONF="$HOME/.config/megacook"
UNITS="$HOME/.config/systemd/user"
BIN="$HOME/.local/bin/megacook"
VENV="$SHARE/venv"

for cmd in python3 systemctl loginctl; do
  command -v "$cmd" >/dev/null || { echo "Missing prerequisite: $cmd" >&2; exit 1; }
done
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11 or newer is required")'

umask 077
mkdir -p "$SHARE" "$CONF" "$UNITS" "$HOME/.local/bin" "$HOME/.local/state/megacook"
chmod 700 "$CONF" "$HOME/.local/state/megacook"

# Runtime config lives in root-owned /etc/megacook. The owner activates that
# path with sudo after install; see INSTALL.md. Do not leave a user-writable
# config as the service default.

if [[ ! -e "$CONF/env" ]]; then
  cat > "$CONF/env" <<'ENV'
# megacook provider keys. Keep this file chmod 600.
# Use one existing account per provider. Leave unused providers empty.
OPENROUTER_API_KEY=
NOUS_API_KEY=
GROQ_API_KEY=
CLOUDFLARE_API_TOKEN=
CLOUDFLARE_ACCOUNT_ID=
GEMINI_API_KEY=
# Shared by both machines when heartbeat is enabled. Never commit this value.
MEGACOOK_HEARTBEAT_SECRET=
COHERE_API_KEY=
ZAI_API_KEY=
ENV
fi
chmod 600 "$CONF/env"

cd "$SRC"
if [[ -f /etc/megacook/config.toml ]]; then
  PYTHONPATH="$SRC" python3 -m megacook --config /etc/megacook/config.toml check-config
else
  echo "Owner activation required: install root-owned /etc/megacook/config.toml (see INSTALL.md)."
fi

# Zero runtime dependencies: installation does not download packages.
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv --without-pip "$VENV"
fi
SITE="$("$VENV/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
rm -rf "$SITE/megacook.new"
cp -R "$SRC/megacook" "$SITE/megacook.new"
rm -rf "$SITE/megacook"
mv "$SITE/megacook.new" "$SITE/megacook"

{
  printf '#!%s/bin/python -I\n' "$VENV"
  printf 'from megacook.cli import main\nraise SystemExit(main())\n'
} > "$VENV/bin/megacook"
chmod 755 "$VENV/bin/megacook"

if [[ -e "$BIN" || -L "$BIN" ]]; then
  if [[ "$(readlink "$BIN" 2>/dev/null || true)" != "$VENV/bin/megacook" ]]; then
    echo "Not replacing existing $BIN; use $VENV/bin/megacook" >&2
  fi
else
  ln -s "$VENV/bin/megacook" "$BIN"
fi

cp "$SRC/systemd/megacook-router.service" "$SRC/systemd/megacook-autoscaler.service" \
  "$SRC/systemd/megacook-heartbeat.service" "$SRC/systemd/megacook-backup.service" \
  "$SRC/systemd/megacook-backup.timer" "$SRC/systemd/megacook-alert@.service" "$UNITS/"
cp "$SRC/uninstall.sh" "$SHARE/uninstall.sh"
chmod 644 "$UNITS/megacook-router.service" "$UNITS/megacook-autoscaler.service" \
  "$UNITS/megacook-heartbeat.service" "$UNITS/megacook-backup.service" \
  "$UNITS/megacook-backup.timer" "$UNITS/megacook-alert@.service"

systemctl --user daemon-reload
systemctl --user enable megacook-router.service megacook-autoscaler.service \
  megacook-backup.timer
systemctl --user restart megacook-router.service megacook-autoscaler.service
systemctl --user start megacook-backup.timer
# Heartbeat stays installed but disabled until [heartbeat] enabled = true.

linger_ok=1
if ! loginctl enable-linger "$USER_NAME"; then
  linger_ok=0
  echo "Could not enable linger. Retry: sudo loginctl enable-linger $USER_NAME" >&2
fi

echo "Installed. Config: $CONF/config.toml"
echo "Keys: $CONF/env (after editing, restart both services)"
echo "Read INSTALL.md to connect Hermes. Autoscaler defaults to dry-run."
[[ "$linger_ok" -eq 1 ]]
