# Lumina Translate (v2.0.0)

<p align="center">
  <img src="logo.png" alt="Lumina Translate Logo" width="128" />
</p>

Modern standalone Linux desktop translator, OCR image translator, batch document translator, and dictionary built with PyQt6 — optimized for **Fedora Wayland (GNOME)**.

## What's New in v2.0.0
- **Global `Ctrl+C+C` on Fedora Wayland**: Rewritten `evdev` keyboard listener with 1-click `udev` (`TAG+="uaccess"`) permission setup (active immediately without logout) + GNOME custom shortcut (`Ctrl+Alt+T`) single-instance IPC fallback.
- **Floating Quick-Translate Popup**: Automatically syncs with your selected target language in the main app and pops up cleanly on top on GNOME Wayland.
- **Built-in Image Translation (OCR)**: Powered by `RapidOCR` (works out of the box with smart horizontal line merging and automatic RTL-aware translated image overlay) plus native **XDG Desktop Portal** interactive screen region capture on Wayland.
- **Resilient Translation Engine**: Automatic multi-endpoint failover (`translate.googleapis.com` → `clients5.google.com` → `MyMemory`) to bypass HTTP 429 rate limits, plus 2-level LRU + SQLite caching.
- **New Professional App Icon**: Crisp 512×512 transparent squircle icon.

## Quick Install (Linux Release Archive)
Download `LuminaTranslate_Linux_v2.0.0.tar.gz` from **Releases**, extract it, and run:
```bash
tar -xzf LuminaTranslate_Linux_v2.0.0.tar.gz
cd LuminaTranslate_v2.0.0
./install.sh
```

## Run from Source
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

*(Optional: for Arabic text inside images via Tesseract, install `sudo dnf install tesseract tesseract-langpack-ara`.)*
