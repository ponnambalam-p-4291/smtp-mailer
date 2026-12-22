#!/usr/bin/env bash
# Stop and remove the SMTP Mailer service (LaunchAgent).
set -euo pipefail
LABEL="com.zoho.smtpmailer"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
GUI="gui/$(id -u)"

launchctl bootout "$GUI/$LABEL" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null || true
if [ -f "$PLIST" ]; then
  rm -f "$PLIST"
  echo "Removed $PLIST and stopped the service."
else
  echo "No service plist found at $PLIST (already removed?)."
fi
