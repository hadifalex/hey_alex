#!/usr/bin/env bash
# Installs (or removes) Alex as a background service that starts when the computer boots.
# Works on Linux with systemd, such as Raspberry Pi OS.
#
#   ./install_service.sh                  install, using the "default" profile
#   ./install_service.sh bob              install, using profiles/bob
#   ./install_service.sh bob --debug      also keep Alex's console output in the system log
#   ./install_service.sh --uninstall      stop and remove the service
#
# Run it as your normal user from the repo folder (not as root); it asks for your
# password when it needs it.
#
# Privacy: by default Alex's console output (which includes what he heard and what he
# said) is NOT sent to the system log. Only errors are. Use --debug while troubleshooting.

set -euo pipefail

SERVICE_NAME="hey-alex"
SERVICE_DIR="${SERVICE_DIR:-/etc/systemd/system}"
SERVICE_FILE="$SERVICE_DIR/$SERVICE_NAME.service"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$REPO_DIR/venv/bin/python"

PROFILE="default"
DEBUG=0
UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --debug)     DEBUG=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -*)          echo "Unknown option: $arg"; exit 1 ;;
        *)           PROFILE="$arg" ;;
    esac
done

# Which user should Alex run as? The person who is installing it.
SUDO="sudo"
RUN_USER="$(id -un)"
if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
    RUN_USER="${SUDO_USER:-}"
    if [ -z "$RUN_USER" ]; then
        echo "Please run this as your normal user, not directly as root."
        exit 1
    fi
fi

if [ "$UNINSTALL" -eq 1 ]; then
    $SUDO systemctl disable --now "$SERVICE_NAME" 2>/dev/null || true
    $SUDO rm -f "$SERVICE_FILE"
    $SUDO systemctl daemon-reload
    echo "Removed the $SERVICE_NAME service."
    exit 0
fi

# --- checks ------------------------------------------------------------------
command -v systemctl >/dev/null || { echo "systemd was not found; this script needs it."; exit 1; }
command -v curl >/dev/null      || { echo "curl is needed: sudo apt install curl"; exit 1; }
[ -x "$PYTHON" ] || { echo "Python environment not found at $PYTHON. Create it first (see the README)."; exit 1; }
[ -f "$REPO_DIR/profiles/$PROFILE/personality.yaml" ] || { echo "Profile '$PROFILE' not found in profiles/."; exit 1; }
if ! id -nG "$RUN_USER" | tr ' ' '\n' | grep -qx audio; then
    echo "Warning: user '$RUN_USER' is not in the 'audio' group, so Alex may not reach the"
    echo "microphone. Fix:  sudo usermod -aG audio $RUN_USER   (then reboot)"
fi

if [ "$DEBUG" -eq 1 ]; then STDOUT="journal"; else STDOUT="null"; fi

# --- write the service file --------------------------------------------------
$SUDO tee "$SERVICE_FILE" >/dev/null <<UNIT
[Unit]
Description=Hey Alex voice assistant (profile: $PROFILE)
After=sound.target ollama.service
Wants=ollama.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$REPO_DIR
Environment=PYTHONUNBUFFERED=1
# Wait (up to 60 s) for the Ollama server to answer before starting; carry on regardless.
ExecStartPre=-/usr/bin/timeout 60 /bin/sh -c 'until curl -sf http://localhost:11434 >/dev/null; do sleep 1; done'
ExecStart=$PYTHON run.py --profile $PROFILE
Restart=on-failure
RestartSec=5
StandardOutput=$STDOUT
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT

$SUDO systemctl daemon-reload
$SUDO systemctl enable --now "$SERVICE_NAME"

echo
echo "Done. Alex (profile: $PROFILE, user: $RUN_USER) now starts automatically at boot,"
echo "and has been started just now."
echo
echo "  Status:        systemctl status $SERVICE_NAME"
echo "  Stop for now:  sudo systemctl stop $SERVICE_NAME      (do this before running run.py by hand)"
echo "  Start again:   sudo systemctl start $SERVICE_NAME"
echo "  Problems:      journalctl -u $SERVICE_NAME -b --no-pager | tail -50"
echo "  Remove:        ./install_service.sh --uninstall"