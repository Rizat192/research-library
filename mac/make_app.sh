#!/bin/bash
# Builds "Мои документы.app", which starts the program without a Terminal window and opens it in the browser.
# It is made on this Mac, so macOS does not ask about an unknown developer.
set -e
root=$(cd "$(dirname "$0")/.." && pwd)
name="Мои документы"
place="$HOME/Applications"
app="$place/$name.app"
mkdir -p "$place"
rm -rf "$app"
osacompile -o "$app" - <<SCRIPT
try
	do shell script "/bin/bash " & quoted form of "$root/mac/open.sh" & " 2>&1"
on error message
	display dialog "Программа не открылась. Откройте Claude и напишите: «Мои документы не открываются, почини»." & return & return & message buttons {"Понятно"} default button 1 with icon caution with title "$name"
end try
SCRIPT
"$root/.venv/bin/python" "$root/mac/icon.py" "$app/Contents/Resources/applet.icns"
rm -f "$app/Contents/Resources/Assets.car"
/usr/libexec/PlistBuddy -c "Delete :CFBundleIconName" "$app/Contents/Info.plist" 2>/dev/null || true
codesign --force --deep --sign - "$app" 2>/dev/null || true
touch "$app"
ln -sfn "$app" "$HOME/Desktop/$name" 2>/dev/null || echo "Значок на рабочий стол положить не удалось, программа лежит в $place"
echo "Значок: $app"
