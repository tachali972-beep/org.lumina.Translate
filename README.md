<p align="center">
  <img src="logo.png" alt="Lumina Translate Logo" width="136" />
</p>

<h1 align="center">Lumina Translate</h1>

<p align="center">
  <strong>Fast, Modern Cross-Platform Desktop Translator, OCR Image Studio &amp; Dictionary for Linux and Windows</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-2.0.2-6366f1?style=flat-square" alt="Version 2.0.2" />
  <img src="https://img.shields.io/badge/platform-Linux%20%7C%20Windows-22d3ee?style=flat-square" alt="Platforms" />
  <img src="https://img.shields.io/badge/UI-PyQt6-41cd52?style=flat-square" alt="PyQt6" />
  <img src="https://img.shields.io/badge/Wayland%20%26%20X11-Ready-a855f7?style=flat-square" alt="Wayland and X11" />
</p>

---

## Overview

**Lumina Translate** is a high-performance, standalone desktop translation suite engineered for researchers, students, developers, and everyday multilingual workflows. Built with **PyQt6**, it delivers instant system-wide **`Ctrl+C+C`** popup translation, automatic **PDF line-break repair**, built-in **Image OCR translation** with native Wayland screen capture, **batch document translation**, an interactive **word dictionary**, and cached **text-to-speech** — all inside a sleek, RTL-aware dark/light interface.

---

## Key Features

### Instant Global `Ctrl+C+C` Popup
- Select text in any application (browser, PDF viewer, IDE, document editor) and press **`Ctrl+C` twice** to summon a floating translation card right above your active window.
- Automatically translates into the target language selected in the main app, with full **Arabic & RTL** layout support.
- Engineered natively for **Fedora / GNOME Wayland** (`evdev` keyboard listener with one-click `udev` `uaccess` permission, plus optional GNOME `Ctrl+Alt+T` global shortcut via single-instance IPC) and **Windows** (`pynput`).

### Smart PDF Text Normalization
- Eliminates broken line wraps, split hyphenated words (`pro-\ncessing` → `processing`), and PDF ligatures (`ﬁ`, `ﬂ`) automatically when copying from PDFs or slides — while preserving real paragraphs, bullet points, and numbered lists.
- Works seamlessly in the floating `Ctrl+C+C` popup, `Ctrl+V` paste, and live translator (configurable in **Settings**).

### Image Translation (OCR) & Native Screen Capture
- Built-in **RapidOCR** (`onnxruntime`) works out of the box with intelligent horizontal line merging so full sentences are translated accurately instead of isolated word fragments.
- Optional **Tesseract OCR** integration for Arabic/RTL text inside images (`auto` backend switches automatically when installed).
- **Native Wayland Screen Region Capture** via `org.freedesktop.portal.Screenshot` (XDG Desktop Portal), plus drag-and-drop, clipboard image paste, and automatic **RTL-aware translated image overlay** rendering.

### Batch Document Translation
- Translate full documents in parallel with live progress, ETA, pause/resume, and side-by-side previews.
- Supported formats: `.txt`, `.md`, `.srt`, `.vtt`, `.html`, `.docx`, `.pdf`, `.xlsx`, and `.epub`.

### Fast Engine, Dictionary & Text-to-Speech
- **Resilient Multi-Endpoint Engine**: Pooled HTTP session with automatic failover (`Google GTX` → `clients5` → `MyMemory`) to prevent HTTP 429 interruptions.
- **2-Level Cache**: In-memory LRU + persistent SQLite WAL cache for instant repeat translations and searchable favorites/history.
- **Interactive Word Dictionary**: Double-click any word to inspect parts of speech, definitions, synonyms, examples, and clickable translation alternatives.
- **Cached Text-to-Speech**: SHA-256 disk-cached audio playback (`ffplay`/`mpv` on Linux, native `winmm` on Windows).

---

## Installation

### Windows (`.zip`)
1. Download **`LuminaTranslate_Windows_v2.0.2.zip`** from the [Releases](https://github.com/tachali972-beep/org.lumina.Translate/releases) page.
2. Extract the archive and run **`LuminaTranslate.exe`**.

### Linux (`.tar.gz`)
1. Download **`LuminaTranslate_Linux_v2.0.2.tar.gz`** from the [Releases](https://github.com/tachali972-beep/org.lumina.Translate/releases) page.
2. Extract and run the included installer:
   ```bash
   tar -xzf LuminaTranslate_Linux_v2.0.2.tar.gz
   cd LuminaTranslate_v2.0.2
   ./install.sh
   ```
3. Launch **Lumina Translate** from your application menu or run `luminatranslate`.

### Run from Source
```bash
git clone https://github.com/tachali972-beep/org.lumina.Translate.git
cd org.lumina.Translate
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

*(Optional on Linux for Arabic text inside images: `sudo dnf install tesseract tesseract-langpack-ara`)*

---

## Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| **`Ctrl + C + C`** | Instant floating popup translation for any selected text |
| **`Ctrl + Return`** | Force immediate translation in the main window |
| **`Ctrl + Shift + S`** | Swap source and target languages |
| **`Ctrl + Alt + T`** | Translate current selection (optional GNOME global shortcut) |
| **`Esc`** | Close the floating popup window |

---

## Release Highlights (`v2.0.2`)
- Automatic PDF line-break and hyphenation normalization in popup, paste, and translator.
- Fixed UI layout distortion on long English-to-Arabic translations.
- Improved XWayland (`xcb`) floating popup behavior so `Ctrl+C+C` rises directly above active applications on Fedora GNOME.
- Built-in RapidOCR image translation with smart line merging and native Wayland Portal screen capture.
- Full Windows support (`.exe` + `logo.ico` + native `winmm` TTS) with automated GitHub Actions releases for Windows & Linux.
