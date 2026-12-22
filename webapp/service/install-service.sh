#!/usr/bin/env bash
# Install the SMTP Mailer web UI as a per-user macOS service that starts at every
# login/boot and restarts if it crashes. No sudo needed (LaunchAgent, not Daemon).
#
#   webapp/service/install-service.sh            # default port 6570
#   PORT=7000 webapp/service/install-service.sh  # custom port
#
# Re-run it any time to update the service after changing paths or port.
set -euo pipefail

LABEL="com.zoho.smtpmailer"
PORT="${PORT:-6570}"

# Resolve the project root (two levels up from this script).
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
SERVER="$ROOT/webapp/server.py"
LOG_DIR="$ROOT/webapp/logs"
mkdir -p "$LOG_DIR"

PYTHON="$(command -v python3 || true)"
[ -n "$PYTHON" ] || { echo "ERROR: python3 not found on PATH." >&2; exit 1; }

# Find a java bin dir to add to the service PATH (launchd starts with a bare PATH).
JAVA_BIN="$(command -v java || true)"
if [ -z "$JAVA_BIN" ] && [ -n "${JAVA_HOME:-}" ] && [ -x "$JAVA_HOME/bin/java" ]; then
  JAVA_BIN="$JAVA_HOME/bin/java"
fi
if [ -z "$JAVA_BIN" ]; then
  JAVA_BIN="$(/usr/bin/find /Library/Java/JavaVirtualMachines -maxdepth 4 -name java -type f 2>/dev/null | head -1 || true)"
fi
[ -n "$JAVA_BIN" ] || { echo "ERROR: java not found. Install a JDK 11+ or set JAVA_HOME." >&2; exit 1; }
JAVA_DIR="$(dirname "$JAVA_BIN")"

PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents"

# Build the service PATH: java dir + python dir + homebrew + system.
SVC_PATH="$JAVA_DIR:$(dirname "$PYTHON"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>              <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>$SERVER</string>
    <string>--port</string>
    <string>$PORT</string>
  </array>
  <key>WorkingDirectory</key>   <string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>             <string>$SVC_PATH</string>
    <key>PYTHONUNBUFFERED</key> <string>1</string>
  </dict>
  <key>RunAtLoad</key>          <true/>
  <key>KeepAlive</key>          <true/>
  <key>ThrottleInterval</key>   <integer>5</integer>
  <key>StandardOutPath</key>    <string>$LOG_DIR/service.log</string>
  <key>StandardErrorPath</key>  <string>$LOG_DIR/service.error.log</string>
</dict>
</plist>
PLISTEOF

echo "Wrote $PLIST"

GUI="gui/$(id -u)"
# Reload cleanly: boot out any existing instance, then bootstrap the new plist.
launchctl bootout "$GUI/$LABEL" 2>/dev/null || true
if launchctl bootstrap "$GUI" "$PLIST" 2>/dev/null; then
  launchctl enable "$GUI/$LABEL" 2>/dev/null || true
  launchctl kickstart -k "$GUI/$LABEL" 2>/dev/null || true
else
  # Older macOS fallback.
  launchctl unload "$PLIST" 2>/dev/null || true
  launchctl load -w "$PLIST"
fi

sleep 1
echo "----------------------------------------"
echo "Service '$LABEL' installed and started."
echo "  URL:   http://127.0.0.1:$PORT/"
echo "  Logs:  $LOG_DIR/service.log"
echo "  State: $(launchctl print "$GUI/$LABEL" 2>/dev/null | awk -F'= ' '/state =/{print $2; exit}' || echo unknown)"
echo "It will start automatically at every login/boot and restart if it exits."
echo "To remove it:  webapp/service/uninstall-service.sh"
