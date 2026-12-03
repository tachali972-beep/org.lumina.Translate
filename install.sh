#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$HOME/.local/share/LuminaTranslate"
BIN_DIR="$HOME/.local/bin"
ICON_DIR="$HOME/.local/share/icons/hicolor/512x512/apps"
DESK_DIR="$HOME/.local/share/applications"

echo "Installing Lumina Translate..."
mkdir -p "$APP_DIR" "$BIN_DIR" "$ICON_DIR" "$DESK_DIR"

rm -rf "$APP_DIR"
cp -a "$SCRIPT_DIR/LuminaTranslate" "$APP_DIR"
cp -f "$SCRIPT_DIR/logo.png" "$ICON_DIR/io.github.aliakareem.LuminaTranslate.png"
ln -sf "$APP_DIR/LuminaTranslate" "$BIN_DIR/luminatranslate"

cat > "$DESK_DIR/io.github.aliakareem.LuminaTranslate.desktop" <<EOF
[Desktop Entry]
Name=Lumina Translate
Comment=Modern Linux Desktop Translator, OCR & Dictionary (Ctrl+C+C)
Exec=$APP_DIR/LuminaTranslate
Icon=io.github.aliakareem.LuminaTranslate
Terminal=false
Type=Application
Categories=Utility;Education;
StartupWMClass=Lumina Translate
EOF

update-desktop-database "$DESK_DIR" 2>/dev/null || true
gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

echo "Done! Launch 'Lumina Translate' from your application menu or run: luminatranslate"
