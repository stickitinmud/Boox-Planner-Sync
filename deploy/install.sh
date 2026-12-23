#!/bin/sh
# Install the systemd user units in this directory:
#   - rewrite the /home/YOURUSER/boox-planner-sync placeholder in the
#     service to this checkout's actual path,
#   - copy both units to ~/.config/systemd/user/,
#   - daemon-reload, enable and start the timer,
#   - run one poll immediately so misconfiguration shows up now.
#
# Prerequisites (see deploy/README.md): the .venv exists
# (python3 -m venv .venv && .venv/bin/pip install -e .) and .env exists
# in the repo root, copied from .env.example and filled in.
#
# Re-running this script is safe; it overwrites the installed units, so
# local edits to the installed copies are lost. Edit the units in
# deploy/ instead, or use a drop-in: systemctl --user edit <unit>.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_DIR=$(dirname -- "$SCRIPT_DIR")
PLACEHOLDER=/home/YOURUSER/boox-planner-sync
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

if [ ! -x "$REPO_DIR/.venv/bin/boox-planner-sync" ]; then
    echo "error: $REPO_DIR/.venv/bin/boox-planner-sync not found." >&2
    echo "Create the venv first:" >&2
    echo "  cd $REPO_DIR" >&2
    echo "  python3 -m venv .venv && .venv/bin/pip install -e ." >&2
    exit 1
fi

if [ ! -f "$REPO_DIR/.env" ]; then
    echo "error: $REPO_DIR/.env not found." >&2
    echo "Create it from the example and fill in your WebDAV settings:" >&2
    echo "  cd $REPO_DIR" >&2
    echo "  cp .env.example .env && chmod 600 .env" >&2
    echo "Then edit .env (app password, paths) and re-run this script." >&2
    exit 1
fi

# OCR default: if .env has no BPS_OCR/BPS_OCR_CMD setting, append
# BPS_OCR=off -- polls stay fast (no model load) until OCR is wanted.
if ! grep -q '^BPS_OCR' "$REPO_DIR/.env"; then
    echo 'BPS_OCR=off' >> "$REPO_DIR/.env"
    echo "Appended BPS_OCR=off to .env (remove it to enable OCR)."
fi

# State/work files live under the checkout (see the service unit).
mkdir -p "$UNIT_DIR" "$REPO_DIR/state"

# Substitute the placeholder path. Escape sed replacement metacharacters
# (&, |, \) so a repo path containing them still works.
ESCAPED_REPO_DIR=$(printf '%s' "$REPO_DIR" | sed 's/[&|\\]/\\&/g')
sed "s|$PLACEHOLDER|$ESCAPED_REPO_DIR|g" \
    "$SCRIPT_DIR/boox-planner-sync.service" \
    > "$UNIT_DIR/boox-planner-sync.service"
sed "s|$PLACEHOLDER|$ESCAPED_REPO_DIR|g" \
    "$SCRIPT_DIR/boox-planner-sync-gui.service" \
    > "$UNIT_DIR/boox-planner-sync-gui.service"
cp "$SCRIPT_DIR/boox-planner-sync.timer" \
    "$UNIT_DIR/boox-planner-sync.timer"

echo "Installed units to $UNIT_DIR (repo: $REPO_DIR)"

systemctl --user daemon-reload
systemctl --user enable --now boox-planner-sync.timer
systemctl --user enable --now boox-planner-sync-gui.service

# One poll right now, so a bad .env or unreachable server fails here
# instead of silently every 2 minutes. This can take a minute if the
# planner changed (stability wait + download). A failure here does not
# uninstall anything; the timer keeps retrying.
echo "Running one poll now to verify the setup..."
if systemctl --user start boox-planner-sync.service; then
    echo "First poll succeeded."
else
    echo "warning: first poll failed -- check the journal (below)." >&2
    echo "The timer is enabled and will keep retrying every 2 minutes." >&2
fi

cat <<'EOF'

Useful commands:
  systemctl --user status boox-planner-sync.timer boox-planner-sync.service
  systemctl --user list-timers boox-planner-sync.timer
  journalctl --user -u boox-planner-sync.service -f        # follow logs
  journalctl --user -u boox-planner-sync.service --since today
  systemctl --user start boox-planner-sync.service        # poll right now
  systemctl --user disable --now boox-planner-sync.timer  # stop polling
  systemctl --user status boox-planner-sync-gui.service   # web GUI
  # GUI: http://<this-host>:8766/  (BPS_GUI_PORT / BPS_GUI_TOKEN in .env)

To keep polling while logged out / from boot, enable linger:
  loginctl enable-linger "$USER"
See deploy/README.md for suspend options and log rotation.
EOF
