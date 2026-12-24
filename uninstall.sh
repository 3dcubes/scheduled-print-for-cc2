#!/bin/bash
# Stops Scheduled Print for CC2 and moves it to the Trash. Your timelapse videos (Movies › CC2 Timelapse) stay.
DEST="${CC2PRINT_DIR:-$HOME/Scheduled Print for CC2}"
LABEL="com.scheduledprintcc2.server"
read -r -p "Remove Scheduled Print for CC2 from this Mac? [y/N] " A
case "$A" in [yY]*) ;; *) exit 0 ;; esac
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
if [ -f "$DEST/server.pid" ]; then
  P="$(cat "$DEST/server.pid")"
  ps -p "$P" -o command= 2>/dev/null | grep -q "server.py" && kill "$P"
fi
[ -d "$DEST" ] && mv "$DEST" "$HOME/.Trash/Scheduled Print for CC2 $(date +%Y-%m-%d\ %H.%M.%S)"
echo "Removed. If you used it from a phone, also run: tailscale serve reset"
echo "(that command removes everything you share with tailscale serve)."
