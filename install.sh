#!/bin/bash
# Installs "Roto Bridge" in your own Applications folder. Safe to run again to update.
set -e
cd "$(dirname "$0")"
DEST="$HOME/Library/Application Support/Roto Bridge"
APP="$HOME/Applications/Roto Bridge.app"
pkill -INT -f roto_protools.py || true
pkill -f "Roto Bridge/.venv/bin/python" || true
sleep 1
mkdir -p "$DEST" "$APP/Contents/MacOS"
cp roto_protools.py menubar.py run.sh README.md "$DEST/"
if [ -f config.json ] && [ ! -f "$DEST/config.json" ]; then cp config.json "$DEST/"; fi
bash "$DEST/run.sh" setup
cat > "$APP/Contents/Info.plist" <<'P'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>Roto Bridge</string>
<key>CFBundleIdentifier</key><string>com.flato.rotobridge</string>
<key>CFBundleExecutable</key><string>roto-bridge</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>2.4</string>
<key>NSHighResolutionCapable</key><true/>
<key>LSArchitecturePriority</key><array><string>arm64</string><string>x86_64</string></array>
</dict></plist>
P
cat > "$APP/Contents/MacOS/roto-bridge" <<'P'
#!/bin/bash
cd "$HOME/Library/Application Support/Roto Bridge" || exit 1
exec "$PWD/.venv/bin/python" menubar.py "$@"
P
chmod +x "$APP/Contents/MacOS/roto-bridge"
touch "$APP"
open "$APP"
echo "Installed. A Roto Bridge window should open, with an icon in the Dock."
echo "The app is in the Applications folder inside your home folder."
