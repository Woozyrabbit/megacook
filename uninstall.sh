#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -eq 0 ]]; then
  echo "Run uninstall.sh as your normal user, not root." >&2
  exit 1
fi

SHARE="$HOME/.local/share/megacook"
UNITS="$HOME/.config/systemd/user"
BIN="$HOME/.local/bin/megacook"

systemctl --user disable --now megacook-backup.timer megacook-heartbeat.service \
  megacook-autoscaler.service megacook-router.service 2>/dev/null || true
rm -f "$UNITS/megacook-router.service" "$UNITS/megacook-autoscaler.service" \
  "$UNITS/megacook-heartbeat.service" "$UNITS/megacook-backup.service" \
  "$UNITS/megacook-backup.timer" "$UNITS/megacook-alert@.service"
systemctl --user daemon-reload || true
systemctl --user reset-failed megacook-autoscaler.service megacook-router.service \
  megacook-heartbeat.service 2>/dev/null || true

if [[ -L "$BIN" && "$(readlink "$BIN")" == "$SHARE/venv/bin/megacook" ]]; then
  rm -f "$BIN"
fi
rm -rf "$SHARE"

echo "megacook removed. Preserved ~/.config/megacook and ~/.local/state/megacook"
echo "(preserving state keeps today's quota counts if you reinstall)."
echo "Restore Hermes' previous model endpoint and worker cap manually."
echo "Linger was left unchanged; disable only if no other user service needs it:"
echo "  loginctl disable-linger $(id -un)"
