#!/bin/bash
# Installs (or updates) Scheduled Print for CC2 for the current user. No administrator password is needed.
# Usage, in Terminal:  bash install.sh
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="${CC2PRINT_DIR:-$HOME/Scheduled Print for CC2}"
PORT="${CC2PRINT_PORT:-8767}"
LABEL="com.scheduledprintcc2.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
say() { printf '\n\033[1m%s\033[0m\n' "$1"; }

[ "$(uname)" = "Darwin" ] || { echo "This app only works on a Mac."; exit 1; }
[ "$HERE" != "$DEST" ] || { echo "Run install.sh from the downloaded folder, not from the installed one."; exit 1; }

# --- Python 3.9 or newer (from Apple's Command Line Tools, python.org or Homebrew) ---
PY=""
CANDIDATES="/opt/homebrew/bin/python3 /usr/local/bin/python3"
xcode-select -p >/dev/null 2>&1 && CANDIDATES="$CANDIDATES /usr/bin/python3"
for p in ${CC2PRINT_PYTHON:-$CANDIDATES}; do
  if [ -x "$p" ] && "$p" -c 'import sys, venv; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3 is missing. Run this command, accept the window that opens, wait until it finishes,"
  echo "and then run install.sh again:"
  echo "    xcode-select --install"
  exit 1
fi

say "1/4  Copying the app to: $DEST"
if [ -f "$DEST/server.pid" ]; then     # update: stop the running copy first
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  OLD="$(cat "$DEST/server.pid")"
  if ps -p "$OLD" -o command= 2>/dev/null | grep -q "server.py"; then kill "$OLD"; sleep 2; fi
fi
mkdir -p "$DEST/static"
cp "$HERE/app/server.py" "$HERE/app/index.html" "$DEST/"
cp "$HERE/app/static/"* "$DEST/static/"

say "2/4  Installing the one library it needs (paho-mqtt)"
"$PY" -m venv "$DEST/.venv"
"$DEST/.venv/bin/python" -m pip install --quiet --disable-pip-version-check "paho-mqtt>=2.1,<3"

say "3/4  Your printer"
KEEP=n
if [ -f "$DEST/config.json" ] && [ -f "$DEST/access_code.txt" ]; then
  read -r -p "Keep the printer details you entered before? [Y/n] " A
  case "$A" in [nN]*) ;; *) KEEP=y ;; esac
fi
while true; do
  if [ "$KEEP" = n ]; then
    read -r -p "IP address of the printer (e.g. 192.168.1.50): " IP
    read -r -p "Serial number of the printer: " SERIAL
    read -r -s -p "Access code (nothing shows while you type): " CODE; echo
    ( umask 077; printf '%s' "$CODE" | tr -d '[:space:]' > "$DEST/access_code.txt" )
    chmod 600 "$DEST/access_code.txt"
    "$PY" -c 'import json, sys; json.dump({"printer_ip": sys.argv[2].strip(), "serial": sys.argv[3].strip().upper(), "port": int(sys.argv[4])}, open(sys.argv[1], "w"), indent=1)' \
      "$DEST/config.json" "$IP" "$SERIAL" "$PORT"
  fi
  echo "Testing the connection…"
  if "$DEST/.venv/bin/python" "$DEST/server.py" --check; then break; fi
  read -r -p "Type the details again? [Y/n]  (n = install anyway) " A
  case "$A" in [nN]*) break ;; *) KEEP=n ;; esac
done

say "4/4  Starting it, now and every time you log in"
# A small invisible app that runs the server: macOS then remembers the Local Network permission for it.
# It is built here, on your Mac, so there is no unsigned program in the download.
SERVICE="$DEST/Scheduled Print Service.app"
rm -rf "$SERVICE"
osacompile -o "$SERVICE" \
  -e 'try' \
  -e 'do shell script "/bin/bash " & quoted form of (POSIX path of (path to me) & "Contents/Resources/run.sh")' \
  -e 'end try'
cat > "$SERVICE/Contents/Resources/run.sh" <<'RUN'
#!/bin/bash
# Runs the server in the foreground, so this invisible app stays open while it works.
D="$(cd "$(dirname "$0")/../../.." && pwd)"
cd "$D" || exit 1
"$D/.venv/bin/python" -u server.py >> "$HOME/Library/Logs/Scheduled Print for CC2.log" 2>&1 < /dev/null
exit 0
RUN
INFO="$SERVICE/Contents/Info.plist"
plutil -replace CFBundleIdentifier -string com.scheduledprintcc2.service "$INFO"
plutil -replace LSBackgroundOnly -bool true "$INFO"
plutil -replace NSLocalNetworkUsageDescription -string "Scheduled Print for CC2 talks to your 3D printer on this network." "$INFO"
codesign --force --sign - "$SERVICE" 2>/dev/null

if [ -n "$CC2PRINT_NO_START" ]; then echo "Installed (not started)."; exit 0; fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
rm -f "$PLIST"
plutil -create xml1 "$PLIST"
plutil -insert Label -string "$LABEL" "$PLIST"
plutil -insert ProgramArguments -json '["/usr/bin/open","-g","-j"]' "$PLIST"
plutil -insert ProgramArguments.3 -string "$SERVICE" "$PLIST"
plutil -insert RunAtLoad -bool true "$PLIST"
plutil -insert StartInterval -integer 120 "$PLIST"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
RUNPORT="$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("port", 8767))' "$DEST/config.json")"
for _ in $(seq 20); do curl -s -m 2 -o /dev/null "http://127.0.0.1:$RUNPORT/" && break; sleep 1; done
open "http://127.0.0.1:$RUNPORT/"
echo "Done. The page is http://127.0.0.1:$RUNPORT/ (bookmark it)."
echo "If macOS asks to find devices on your local network, press Allow."
