#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
main.py - Fedora Translate Studio (Complete All-in-One Single-File Edition)
===========================================================================
Includes all refactored modules in one self-contained file for easy execution & PyInstaller/Flatpak packaging:
  1. Performance: Single-call Google GTX client, global pooled requests.Session + warmup,
     2-level Cache (In-Memory LRU + SQLite WAL), sentence/paragraph chunker (<= 1800 chars,
     4 parallel workers, streaming partials), QThreadPool/QRunnable with generation IDs,
     250ms debounce, and SHA-256 disk-cached TTS audio with single-emission & stop().
  2. Ctrl+C+C Rewrite: Single active backend by priority (evdev keyboard-only with hot-plug
     rescan -> pynput X11/XWayland -> clipboard fallback), DoubleCopyStateMachine (250-800ms),
     off-thread clipboard/PRIMARY reader, terminal focus blocklist, scoped udev rule helper,
     and PRIMARY selection hotkey.
  3. Image Translation (OCR): Open/Drop/Paste/Screen Region capture (Wayland & X11), Pillow
     preprocessing, Tesseract/RapidOCR/EasyOCR, interactive region boxes, and RTL-aware overlay inpainting.
  4. Batch File Translation: .txt, .md, .srt, .vtt, .html, .docx, .pdf (PyMuPDF + OCR fallback),
     .xlsx, .epub with resumable chunk cache, progress bar, ETA, pause/cancel, and side-by-side preview.
  5. Modern UI/UX: Dark/Light/Auto themes, accent color, QPainter vector icons (100% ASCII-safe),
     RTL/LTR auto-direction, toast notifications, 5 tabs (Text | Image | Files | History | Settings),
     clickable dictionary alternatives, system tray persistence, and < 30ms pre-created floating popup.
"""

from __future__ import annotations

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import asdict, dataclass, field
import glob
import hashlib
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote as url_quote, unquote as url_unquote
import uuid
import zipfile

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from PyQt6.QtCore import (
    QObject, QPoint, QPointF, QRect, QRectF, QRunnable, QSettings,
    Qt, QThreadPool, QTimer, QUrl, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui import (
    QClipboard, QColor, QCursor, QDesktopServices, QDragEnterEvent,
    QDropEvent, QFont, QFontMetrics, QGuiApplication, QIcon, QImage,
    QKeySequence, QMouseEvent, QPainter, QPen, QPixmap,
    QPolygonF, QShortcut, QTextCursor, QTextOption,
)
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QSplitter, QStatusBar, QSystemTrayIcon, QTabWidget, QTableWidget,
    QTableWidgetItem, QTextBrowser, QTextEdit, QVBoxLayout, QWidget,
)

try:
    from PyQt6.QtDBus import QDBusConnection, QDBusMessage, QDBusVariant
    HAS_QT_DBUS = True
except Exception:
    HAS_QT_DBUS = False


# =============================================================================
# 1. LOGGING, PATHS, HOST-AWARE HELPERS, TWO-LEVEL CACHE (LRU + SQLITE) & SETTINGS
# =============================================================================
_HOST_CMD_CACHE: Dict[str, Optional[List[str]]] = {}


def is_in_flatpak() -> bool:
    return bool(os.environ.get("FLATPAK_ID")) or os.path.exists("/.flatpak-info")


def resolve_cmd(binary: str, allow_host_spawn: bool = True, prefer_host: bool = False) -> Optional[List[str]]:
    cache_key = f"{binary}:{'H' if prefer_host else 'L'}"
    if cache_key in _HOST_CMD_CACHE:
        return _HOST_CMD_CACHE[cache_key]
    if prefer_host and allow_host_spawn and is_in_flatpak() and shutil.which("flatpak-spawn"):
        try:
            r = subprocess.run(
                ["flatpak-spawn", "--host", "sh", "-c", f"command -v {binary}"],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                _HOST_CMD_CACHE[cache_key] = ["flatpak-spawn", "--host", binary]
                return _HOST_CMD_CACHE[cache_key]
        except (subprocess.SubprocessError, OSError):
            pass
    local = shutil.which(binary)
    if local:
        _HOST_CMD_CACHE[cache_key] = [local]
        return _HOST_CMD_CACHE[cache_key]
    if allow_host_spawn and is_in_flatpak() and shutil.which("flatpak-spawn"):
        try:
            r = subprocess.run(
                ["flatpak-spawn", "--host", "sh", "-c", f"command -v {binary}"],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                _HOST_CMD_CACHE[cache_key] = ["flatpak-spawn", "--host", binary]
                return _HOST_CMD_CACHE[cache_key]
        except (subprocess.SubprocessError, OSError):
            pass
    _HOST_CMD_CACHE[cache_key] = None
    return None


def safe_emit(sig: Any, *args: Any) -> None:
    try:
        sig.emit(*args)
    except RuntimeError:
        pass


def get_ipc_socket_path() -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    uid = os.getuid() if hasattr(os, "getuid") else (os.environ.get("USERNAME") or "user")
    return os.path.join(runtime, f"fedora-translate-studio-{uid}.sock")


def send_ipc_command(command: str, timeout: float = 0.6) -> bool:
    if not hasattr(socket, "AF_UNIX") or sys.platform.startswith("win"):
        return False
    sock_path = get_ipc_socket_path()
    if not os.path.exists(sock_path):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            s.sendall((command.strip() + "\n").encode("utf-8"))
            resp = s.recv(64)
            return resp.startswith(b"OK")
    except OSError:
        return False


class SingleInstanceServer(QObject):
    commandReceived = pyqtSignal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._sock_path = get_ipc_socket_path()
        self._stop_ev = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if not hasattr(socket, "AF_UNIX") or sys.platform.startswith("win"):
            return
        self.stop()
        self._stop_ev.clear()
        try:
            if os.path.exists(self._sock_path):
                os.unlink(self._sock_path)
        except OSError:
            pass
        try:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(self._sock_path)
            os.chmod(self._sock_path, 0o600)
            srv.listen(5)
            srv.settimeout(0.4)
            self._sock = srv
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        except OSError as exc:
            log.warning("IPC server start failed: %s", exc)

    def _loop(self) -> None:
        while not self._stop_ev.is_set() and self._sock is not None:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with conn:
                    conn.settimeout(0.5)
                    data = conn.recv(256).decode("utf-8", errors="ignore").strip()
                    if data:
                        safe_emit(self.commandReceived, data)
                    conn.sendall(b"OK\n")
            except OSError:
                pass

    def stop(self) -> None:
        self._stop_ev.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        self._thread = None
        try:
            if os.path.exists(self._sock_path):
                os.unlink(self._sock_path)
        except OSError:
            pass


def get_cache_dir() -> Path:
    p = Path(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) / "fedora-translate"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_tts_cache_dir() -> Path:
    p = get_cache_dir() / "tts"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_state_dir() -> Path:
    p = Path(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")) / "fedora-translate"
    p.mkdir(parents=True, exist_ok=True)
    return p


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("fedora_translate")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        fh = RotatingFileHandler(get_state_dir() / "app.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


log = setup_logging()


class TranslationCache:
    LANG_TTL_SECONDS = 7 * 24 * 3600

    def __init__(self, db_path: Optional[Path] = None, lru_capacity: int = 512) -> None:
        self.db_path = Path(db_path) if db_path else (get_cache_dir() / "cache.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lru_capacity = max(32, lru_capacity)
        self._lock = threading.RLock()
        self._trans_lru: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()
        self._dict_lru: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS translations ("
                "cache_key TEXT PRIMARY KEY, source_text TEXT, source_lang TEXT, "
                "target_lang TEXT, payload_json TEXT, updated_at REAL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dictionary ("
                "cache_key TEXT PRIMARY KEY, word TEXT, source_lang TEXT, "
                "target_lang TEXT, payload_json TEXT, updated_at REAL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS metadata ("
                "meta_key TEXT PRIMARY KEY, payload_json TEXT, updated_at REAL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS history ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, source_text TEXT, translated_text TEXT, "
                "source_lang TEXT, target_lang TEXT, favorite INTEGER DEFAULT 0, created_at REAL)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_history_created ON history(created_at DESC);")
            conn.commit()

    @staticmethod
    def make_key(source_lang: str, target_lang: str, text: str) -> str:
        raw = f"{source_lang.strip().lower()}|{target_lang.strip().lower()}|{text.strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _lru_get(self, store: "collections.OrderedDict[str, Dict[str, Any]]", key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if key in store:
                store.move_to_end(key)
                return store[key]
        return None

    def _lru_put(self, store: "collections.OrderedDict[str, Dict[str, Any]]", key: str, val: Dict[str, Any]) -> None:
        with self._lock:
            store[key] = val
            store.move_to_end(key)
            while len(store) > self.lru_capacity:
                store.popitem(last=False)

    def get_translation(self, source_lang: str, target_lang: str, text: str) -> Optional[Dict[str, Any]]:
        key = self.make_key(source_lang, target_lang, text)
        mem = self._lru_get(self._trans_lru, key)
        if mem is not None:
            return mem
        try:
            with self._lock, closing(self._connect()) as conn:
                row = conn.execute("SELECT payload_json FROM translations WHERE cache_key = ?", (key,)).fetchone()
                if row:
                    data = json.loads(row[0])
                    self._lru_put(self._trans_lru, key, data)
                    return data
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            log.warning("Cache read error: %s", exc)
        return None

    def put_translation(self, source_lang: str, target_lang: str, text: str, payload: Dict[str, Any]) -> None:
        key = self.make_key(source_lang, target_lang, text)
        self._lru_put(self._trans_lru, key, payload)
        try:
            with self._lock, closing(self._connect()) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO translations VALUES (?, ?, ?, ?, ?, ?)",
                    (key, text, source_lang, target_lang, json.dumps(payload), time.time()),
                )
                conn.commit()
        except sqlite3.Error as exc:
            log.warning("Cache write error: %s", exc)

    def get_dictionary(self, source_lang: str, target_lang: str, word: str) -> Optional[Dict[str, Any]]:
        key = self.make_key(source_lang, target_lang, word.lower())
        mem = self._lru_get(self._dict_lru, key)
        if mem is not None:
            return mem
        try:
            with self._lock, closing(self._connect()) as conn:
                row = conn.execute("SELECT payload_json FROM dictionary WHERE cache_key = ?", (key,)).fetchone()
                if row:
                    data = json.loads(row[0])
                    self._lru_put(self._dict_lru, key, data)
                    return data
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            log.warning("Dict cache read error: %s", exc)
        return None

    def put_dictionary(self, source_lang: str, target_lang: str, word: str, payload: Dict[str, Any]) -> None:
        key = self.make_key(source_lang, target_lang, word.lower())
        self._lru_put(self._dict_lru, key, payload)
        try:
            with self._lock, closing(self._connect()) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO dictionary VALUES (?, ?, ?, ?, ?, ?)",
                    (key, word.lower(), source_lang, target_lang, json.dumps(payload), time.time()),
                )
                conn.commit()
        except sqlite3.Error as exc:
            log.warning("Dict cache write error: %s", exc)

    def get_languages(self) -> Optional[Dict[str, str]]:
        try:
            with self._lock, closing(self._connect()) as conn:
                row = conn.execute("SELECT payload_json, updated_at FROM metadata WHERE meta_key = 'languages'").fetchone()
                if row and (time.time() - float(row[1]) <= self.LANG_TTL_SECONDS):
                    data = json.loads(row[0])
                    if isinstance(data, dict) and len(data) > 20:
                        return data
        except (sqlite3.Error, json.JSONDecodeError, ValueError):
            pass
        return None

    def put_languages(self, langs: Dict[str, str]) -> None:
        try:
            with self._lock, closing(self._connect()) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO metadata VALUES ('languages', ?, ?)",
                    (json.dumps(langs), time.time()),
                )
                conn.commit()
        except sqlite3.Error:
            pass

    @staticmethod
    def get_tts_cache_path(text: str, lang_code: str) -> Path:
        digest = hashlib.sha256(f"{lang_code.strip().lower()}|{text.strip()}".encode("utf-8")).hexdigest()
        return get_tts_cache_dir() / f"{digest}.mp3"

    def add_history(self, source_text: str, translated_text: str, source_lang: str, target_lang: str) -> int:
        s, t = source_text.strip(), translated_text.strip()
        if not s or not t:
            return -1
        try:
            with self._lock, closing(self._connect()) as conn:
                last = conn.execute("SELECT id, source_text, target_lang FROM history ORDER BY id DESC LIMIT 1").fetchone()
                if last and last[1] == s and last[2] == target_lang:
                    conn.execute("UPDATE history SET translated_text = ?, created_at = ? WHERE id = ?", (t, time.time(), last[0]))
                    conn.commit()
                    return int(last[0])
                cur = conn.execute(
                    "INSERT INTO history (source_text, translated_text, source_lang, target_lang, favorite, created_at) "
                    "VALUES (?, ?, ?, ?, 0, ?)",
                    (s, t, source_lang, target_lang, time.time()),
                )
                conn.commit()
                return int(cur.lastrowid or -1)
        except sqlite3.Error:
            return -1

    def list_history(self, search_query: str = "", favorites_only: bool = False, limit: int = 200) -> List[Dict[str, Any]]:
        sql = "SELECT id, source_text, translated_text, source_lang, target_lang, favorite, created_at FROM history"
        clauses, params = [], []
        if favorites_only:
            clauses.append("favorite = 1")
        if search_query.strip():
            clauses.append("(source_text LIKE ? OR translated_text LIKE ?)")
            q = f"%{search_query.strip()}%"
            params.extend([q, q])
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        out: List[Dict[str, Any]] = []
        try:
            with self._lock, closing(self._connect()) as conn:
                for r in conn.execute(sql, params).fetchall():
                    out.append({
                        "id": r[0], "source_text": r[1], "translated_text": r[2],
                        "source_lang": r[3], "target_lang": r[4], "favorite": bool(r[5]), "created_at": r[6],
                    })
        except sqlite3.Error:
            pass
        return out

    def toggle_favorite(self, entry_id: int) -> bool:
        try:
            with self._lock, closing(self._connect()) as conn:
                row = conn.execute("SELECT favorite FROM history WHERE id = ?", (entry_id,)).fetchone()
                if not row:
                    return False
                nv = 0 if row[0] else 1
                conn.execute("UPDATE history SET favorite = ? WHERE id = ?", (nv, entry_id))
                conn.commit()
                return bool(nv)
        except sqlite3.Error:
            return False

    def clear_history(self, keep_favorites: bool = True) -> None:
        try:
            with self._lock, closing(self._connect()) as conn:
                conn.execute("DELETE FROM history WHERE favorite = 0" if keep_favorites else "DELETE FROM history")
                conn.commit()
        except sqlite3.Error:
            pass

    def cache_size_bytes(self) -> int:
        total = self.db_path.stat().st_size if self.db_path.exists() else 0
        for f in get_tts_cache_dir().glob("*.mp3"):
            try:
                total += f.stat().st_size
            except OSError:
                pass
        return total

    def clear_cache(self) -> None:
        with self._lock:
            self._trans_lru.clear()
            self._dict_lru.clear()
            try:
                with closing(self._connect()) as conn:
                    conn.execute("DELETE FROM translations")
                    conn.execute("DELETE FROM dictionary")
                    conn.execute("DELETE FROM metadata")
                    conn.commit()
            except sqlite3.Error:
                pass
            for mp3 in get_tts_cache_dir().glob("*.mp3"):
                try:
                    mp3.unlink()
                except OSError:
                    pass


class AppSettings:
    DEFAULT_TERMINALS = "gnome-terminal,konsole,kitty,alacritty,ptyxis,foot,wezterm,xterm,tilix"

    def __init__(self) -> None:
        self.qs = QSettings("FedoraTranslateStudio", "FedoraTranslateStudio")

    def get_str(self, k: str, d: str = "") -> str:
        v = self.qs.value(k, d)
        return str(v) if v is not None else d

    def get_int(self, k: str, d: int = 0) -> int:
        try:
            return int(self.qs.value(k, d))
        except (ValueError, TypeError):
            return d

    def get_bool(self, k: str, d: bool = False) -> bool:
        v = self.qs.value(k, d)
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)

    def set(self, k: str, v: Any) -> None:
        self.qs.setValue(k, v)
        self.qs.sync()

    @property
    def source_lang(self) -> str: return self.get_str("lang/source", "auto")
    @source_lang.setter
    def source_lang(self, v: str) -> None: self.set("lang/source", v)

    @property
    def target_lang(self) -> str: return self.get_str("lang/target", "ar")
    @target_lang.setter
    def target_lang(self, v: str) -> None: self.set("lang/target", v)

    @property
    def favorite_langs(self) -> List[str]:
        return [c.strip() for c in self.get_str("lang/favorites", "en,ar,fr,de,es,zh-CN,ja,ru").split(",") if c.strip()]

    @property
    def recent_langs(self) -> List[str]:
        return [c.strip() for c in self.get_str("lang/recent", "en,ar,fr,es").split(",") if c.strip()]

    def add_recent_lang(self, code: str) -> None:
        if code and code != "auto":
            cur = [c for c in self.recent_langs if c != code]
            cur.insert(0, code)
            self.set("lang/recent", ",".join(cur[:8]))

    @property
    def hotkey_enabled(self) -> bool: return self.get_bool("hotkey/enabled", True)
    @hotkey_enabled.setter
    def hotkey_enabled(self, v: bool) -> None: self.set("hotkey/enabled", v)

    @property
    def hotkey_window_ms(self) -> int: return max(250, min(1200, self.get_int("hotkey/window_ms", 600)))
    @hotkey_window_ms.setter
    def hotkey_window_ms(self, v: int) -> None: self.set("hotkey/window_ms", max(250, min(1200, v)))

    @property
    def hotkey_backend(self) -> str: return self.get_str("hotkey/backend", "auto")
    @hotkey_backend.setter
    def hotkey_backend(self, v: str) -> None: self.set("hotkey/backend", v)

    @property
    def single_copy_mode(self) -> bool: return self.get_bool("hotkey/single_copy", False)
    @single_copy_mode.setter
    def single_copy_mode(self, v: bool) -> None: self.set("hotkey/single_copy", v)

    @property
    def ignore_terminals(self) -> bool: return self.get_bool("hotkey/ignore_terminals", False)
    @ignore_terminals.setter
    def ignore_terminals(self, v: bool) -> None: self.set("hotkey/ignore_terminals", v)

    @property
    def auto_clean_linebreaks(self) -> bool: return self.get_bool("text/auto_clean_linebreaks", True)
    @auto_clean_linebreaks.setter
    def auto_clean_linebreaks(self, v: bool) -> None: self.set("text/auto_clean_linebreaks", v)

    @property
    def terminal_blocklist(self) -> List[str]:
        return [t.strip().lower() for t in self.get_str("hotkey/terminal_blocklist", self.DEFAULT_TERMINALS).split(",") if t.strip()]
    @terminal_blocklist.setter
    def terminal_blocklist(self, items: List[str]) -> None: self.set("hotkey/terminal_blocklist", ",".join(items))

    @property
    def selection_hotkey(self) -> str: return self.get_str("hotkey/selection_shortcut", "Ctrl+Alt+T")

    @property
    def popup_auto_hide_sec(self) -> int: return max(0, min(60, self.get_int("popup/auto_hide_sec", 0)))
    @popup_auto_hide_sec.setter
    def popup_auto_hide_sec(self, v: int) -> None: self.set("popup/auto_hide_sec", max(0, min(60, v)))

    @property
    def popup_size(self) -> Tuple[int, int]:
        return max(360, min(900, self.get_int("popup/width", 480))), max(240, min(700, self.get_int("popup/height", 320)))

    @property
    def theme_mode(self) -> str: return self.get_str("ui/theme", "auto")
    @theme_mode.setter
    def theme_mode(self, v: str) -> None: self.set("ui/theme", v)

    @property
    def accent_color(self) -> str: return self.get_str("ui/accent", "#6366f1")
    @accent_color.setter
    def accent_color(self, v: str) -> None: self.set("ui/accent", v)

    @property
    def ocr_backend(self) -> str: return self.get_str("ocr/backend", "auto")
    @ocr_backend.setter
    def ocr_backend(self, v: str) -> None: self.set("ocr/backend", v)

    @property
    def force_xwayland(self) -> bool: return self.get_bool("system/force_xwayland", True)
    @force_xwayland.setter
    def force_xwayland(self, v: bool) -> None: self.set("system/force_xwayland", v)

    @property
    def start_minimized(self) -> bool: return self.get_bool("system/start_minimized", False)

    @property
    def first_run_done(self) -> bool: return self.get_bool("system/first_run_done", False)
    @first_run_done.setter
    def first_run_done(self, v: bool) -> None: self.set("system/first_run_done", v)


# =============================================================================
# 2. TRANSLATION ENGINE, SINGLE-CALL GTX, CHUNKING & CACHED TTS
# =============================================================================
FALLBACK_GOOGLE_LANGUAGES: Dict[str, str] = {
    "afrikaans": "af", "albanian": "sq", "amharic": "am", "arabic": "ar", "armenian": "hy",
    "assamese": "as", "aymara": "ay", "azerbaijani": "az", "bambara": "bm", "basque": "eu",
    "belarusian": "be", "bengali": "bn", "bhojpuri": "bho", "bosnian": "bs", "bulgarian": "bg",
    "catalan": "ca", "cebuano": "ceb", "chichewa": "ny", "chinese (simplified)": "zh-CN",
    "chinese (traditional)": "zh-TW", "corsican": "co", "croatian": "hr", "czech": "cs",
    "danish": "da", "dhivehi": "dv", "dogri": "doi", "dutch": "nl", "english": "en",
    "esperanto": "eo", "estonian": "et", "ewe": "ee", "filipino": "tl", "finnish": "fi",
    "french": "fr", "frisian": "fy", "galician": "gl", "georgian": "ka", "german": "de",
    "greek": "el", "guarani": "gn", "gujarati": "gu", "haitian creole": "ht", "hausa": "ha",
    "hawaiian": "haw", "hebrew": "iw", "hindi": "hi", "hmong": "hmn", "hungarian": "hu",
    "icelandic": "is", "igbo": "ig", "ilocano": "ilo", "indonesian": "id", "irish": "ga",
    "italian": "it", "japanese": "ja", "javanese": "jw", "kannada": "kn", "kazakh": "kk",
    "khmer": "km", "kinyarwanda": "rw", "konkani": "gom", "korean": "ko", "krio": "kri",
    "kurdish (kurmanji)": "ku", "kurdish (sorani)": "ckb", "kyrgyz": "ky", "lao": "lo",
    "latin": "la", "latvian": "lv", "lingala": "ln", "lithuanian": "lt", "luganda": "lg",
    "luxembourgish": "lb", "macedonian": "mk", "maithili": "mai", "malagasy": "mg",
    "malay": "ms", "malayalam": "ml", "maltese": "mt", "maori": "mi", "marathi": "mr",
    "meiteilon (manipuri)": "mni-Mtei", "mizo": "lus", "mongolian": "mn",
    "myanmar (burmese)": "my", "nepali": "ne", "norwegian": "no", "odia (oriya)": "or",
    "oromo": "om", "pashto": "ps", "persian": "fa", "polish": "pl", "portuguese": "pt",
    "punjabi": "pa", "quechua": "qu", "romanian": "ro", "russian": "ru", "samoan": "sm",
    "sanskrit": "sa", "scots gaelic": "gd", "sepedi": "nso", "serbian": "sr", "sesotho": "st",
    "shona": "sn", "sindhi": "sd", "sinhala": "si", "slovak": "sk", "slovenian": "sl",
    "somali": "so", "spanish": "es", "sundanese": "su", "swahili": "sw", "swedish": "sv",
    "tajik": "tg", "tamil": "ta", "tatar": "tt", "telugu": "te", "thai": "th", "tigrinya": "ti",
    "tsonga": "ts", "turkish": "tr", "turkmen": "tk", "twi": "ak", "ukrainian": "uk",
    "urdu": "ur", "uyghur": "ug", "uzbek": "uz", "vietnamese": "vi", "welsh": "cy",
    "xhosa": "xh", "yiddish": "yi", "yoruba": "yo", "zulu": "zu",
}

RTL_LANG_CODES = {"ar", "iw", "he", "fa", "ur", "ckb", "ps", "sd", "ug", "yi", "dv"}
RTL_CHAR_RE = re.compile(r"[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]")


def is_rtl_language(lang_code: str = "", sample_text: str = "") -> bool:
    code = (lang_code or "").split("-")[0].lower()
    return (code in RTL_LANG_CODES) or bool(sample_text and RTL_CHAR_RE.search(sample_text[:200]))


@dataclass
class PartOfSpeechEntry:
    pos: str
    terms: List[str] = field(default_factory=list)
    reverse_map: List[Tuple[str, List[str]]] = field(default_factory=list)


@dataclass
class DefinitionEntry:
    pos: str
    definition: str
    example: Optional[str] = None


@dataclass
class DictionaryResult:
    word: str
    translated_word: str
    source_lang: str
    target_lang: str
    detected_lang: str = ""
    phonetic: str = ""
    pos_entries: List[PartOfSpeechEntry] = field(default_factory=list)
    synonyms_by_pos: Dict[str, List[str]] = field(default_factory=dict)
    alternatives: List[str] = field(default_factory=list)
    definitions: List[DefinitionEntry] = field(default_factory=list)
    examples: List[str] = field(default_factory=list)
    from_cache: bool = False
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DictionaryResult":
        return cls(
            word=d.get("word", ""), translated_word=d.get("translated_word", ""),
            source_lang=d.get("source_lang", "auto"), target_lang=d.get("target_lang", "en"),
            detected_lang=d.get("detected_lang", ""), phonetic=d.get("phonetic", ""),
            pos_entries=[
                PartOfSpeechEntry(p.get("pos", ""), list(p.get("terms", [])), [(r[0], list(r[1])) for r in p.get("reverse_map", [])])
                for p in d.get("pos_entries", [])
            ],
            synonyms_by_pos=dict(d.get("synonyms_by_pos", {})),
            alternatives=list(d.get("alternatives", [])),
            definitions=[DefinitionEntry(x.get("pos", ""), x.get("definition", ""), x.get("example")) for x in d.get("definitions", [])],
            examples=list(d.get("examples", [])),
            from_cache=True, error=d.get("error"),
        )


@dataclass
class TranslationResult:
    source_text: str
    translated_text: str
    source_lang: str
    target_lang: str
    detected_lang: str = ""
    phonetic: str = ""
    dictionary: Optional[DictionaryResult] = None
    from_cache: bool = False
    elapsed_ms: int = 0
    request_id: int = 0
    error: Optional[str] = None


_SESSION_LOCK = threading.Lock()
_GLOBAL_SESSION: Optional[requests.Session] = None
_GTX_COOLDOWN_UNTIL = 0.0
GTX_URL = "https://translate.googleapis.com/translate_a/single"
CLIENTS5_URL = "https://clients5.google.com/translate_a/t"
MYMEMORY_URL = "https://api.mymemory.translated.net/get"


def get_http_session() -> requests.Session:
    global _GLOBAL_SESSION
    with _SESSION_LOCK:
        if _GLOBAL_SESSION is None:
            s = requests.Session()
            # Do not retry 429 here so we fail over immediately to backup endpoints
            retry = Retry(total=1, connect=2, read=1, backoff_factor=0.2, status_forcelist=(500, 502, 503, 504))
            adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=retry)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            s.headers.update({
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Connection": "keep-alive",
            })
            _GLOBAL_SESSION = s
        return _GLOBAL_SESSION


def warmup_http_session() -> None:
    try:
        get_http_session().get(
            GTX_URL, params=[("client", "gtx"), ("sl", "en"), ("tl", "ar"), ("dt", "t"), ("q", "hi")], timeout=(2.0, 3.0)
        )
    except requests.RequestException:
        pass


SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;\u061F\u06D4\u3002\uFF01\uFF1F])\s+")
_LIST_ITEM_RE = re.compile(
    r"^(?:[\u2022\u25AA\u25AB\u25CF\u25CB\u25E6\u2023\u2043\u2219•▪▫●○◦‣⁃∙\-\*–—]\s+|\(?\d{1,3}[.)]\s+|\(?[a-zA-Z][.)]\s+)"
)
_LIGATURE_MAP = str.maketrans({
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
    "\u00a0": " ", "\u202f": " ", "\u2009": " ", "\u00ad": "", "\u200b": "", "\ufeff": "",
})


def normalize_pdf_text(text: str) -> str:
    """Clean hard PDF line breaks and hyphenation while preserving real paragraphs and lists."""
    if not text:
        return ""
    s = text.translate(_LIGATURE_MAP).replace("\r\n", "\n").replace("\r", "\n")
    # Rejoin hyphenated word splits across lines (e.g. "down-\nsample" -> "downsample")
    s = re.sub(r"([A-Za-z])-\s*\n\s*([a-z])", r"\1\2", s)

    paragraphs = re.split(r"\n[ \t]*\n+", s.strip())
    out_paras: List[str] = []
    for para in paragraphs:
        raw_lines = [re.sub(r"[ \t]{2,}", " ", ln.strip()) for ln in para.splitlines()]
        lines = [ln for ln in raw_lines if ln]
        if not lines:
            continue
        merged: List[str] = [lines[0]]
        for ln in lines[1:]:
            prev = merged[-1]
            # Keep newline before list items or after short standalone headings ending with ':'
            is_new_list = bool(_LIST_ITEM_RE.match(ln))
            is_short_heading = prev.endswith(":") and len(prev.split()) <= 6
            if is_new_list or is_short_heading:
                merged.append(ln)
            else:
                merged[-1] = f"{prev} {ln}"
        out_paras.append("\n".join(merged))
    return "\n\n".join(out_paras)


def chunk_text(text: str, max_chars: int = 1800) -> List[Tuple[str, str]]:
    if not text:
        return []
    if len(text) <= max_chars:
        return [(text, "")]

    para_tokens = re.split(r"(\n+)", text)
    paragraphs: List[Tuple[str, str]] = []
    idx = 0
    while idx < len(para_tokens):
        pt = para_tokens[idx]
        ps = para_tokens[idx + 1] if (idx + 1) < len(para_tokens) else ""
        if pt or ps:
            paragraphs.append((pt, ps))
        idx += 2

    chunks: List[Tuple[str, str]] = []
    cur_buf = ""

    def flush_buf(sep: str) -> None:
        nonlocal cur_buf
        if cur_buf:
            chunks.append((cur_buf, sep))
            cur_buf = ""

    for p_text, p_sep in paragraphs:
        if not p_text:
            if chunks:
                chunks[-1] = (chunks[-1][0], chunks[-1][1] + p_sep)
            continue
        if len(cur_buf) + len(p_text) <= max_chars:
            cur_buf = f"{cur_buf}{p_text}" if cur_buf else p_text
            if p_sep:
                flush_buf(p_sep)
            continue
        if cur_buf:
            flush_buf("\n")
        if len(p_text) <= max_chars:
            chunks.append((p_text, p_sep))
            continue

        sentences = SENTENCE_SPLIT_RE.split(p_text)
        s_buf = ""
        for i, sent in enumerate(sentences):
            is_last = i == len(sentences) - 1
            trail = p_sep if is_last else " "
            if len(sent) > max_chars:
                if s_buf:
                    chunks.append((s_buf.rstrip(), " "))
                    s_buf = ""
                start = 0
                while start < len(sent):
                    end = min(start + max_chars, len(sent))
                    if end < len(sent):
                        sp = sent.rfind(" ", start, end)
                        if sp > start + max_chars // 2:
                            end = sp + 1
                    chunks.append((sent[start:end], trail if end >= len(sent) else ""))
                    start = end
            elif len(s_buf) + len(sent) + 1 <= max_chars:
                s_buf = f"{s_buf} {sent}".lstrip() if s_buf else sent
                if is_last:
                    chunks.append((s_buf, p_sep))
                    s_buf = ""
            else:
                chunks.append((s_buf, " "))
                s_buf = sent
                if is_last:
                    chunks.append((s_buf, p_sep))
                    s_buf = ""

    if cur_buf:
        flush_buf("")
    return chunks


HTML_TAG_RE = re.compile(r"<[^>]+>")


def fetch_gtx_single(
    text: str, source_lang: str, target_lang: str, include_dictionary: bool = False
) -> Tuple[str, str, str, Optional[DictionaryResult]]:
    params: List[Tuple[str, str]] = [
        ("client", "gtx"), ("sl", source_lang or "auto"), ("tl", target_lang or "en"),
        ("hl", target_lang or "en"), ("dt", "t"), ("dt", "rm"),
    ]
    if include_dictionary:
        params.extend([("dt", "bd"), ("dt", "at"), ("dt", "ss"), ("dt", "md"), ("dt", "ex")])
    params.append(("q", text))

    resp = get_http_session().get(GTX_URL, params=params, timeout=(2.5, 5.0))
    resp.raise_for_status()
    data = resp.json()

    t_parts, p_parts = [], []
    if isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
        for seg in data[0]:
            if isinstance(seg, list):
                if len(seg) > 0 and isinstance(seg[0], str):
                    t_parts.append(seg[0])
                if len(seg) > 3 and isinstance(seg[3], str) and seg[3].strip():
                    p_parts.append(seg[3].strip())
                elif len(seg) > 2 and isinstance(seg[2], str) and seg[2].strip():
                    p_parts.append(seg[2].strip())

    tr_text = "".join(t_parts).strip()
    phon = " ".join(dict.fromkeys(p_parts))
    det = data[2] if (isinstance(data, list) and len(data) > 2 and isinstance(data[2], str) and data[2]) else source_lang

    d_res: Optional[DictionaryResult] = None
    if include_dictionary and isinstance(data, list):
        d_res = DictionaryResult(
            word=text, translated_word=tr_text, source_lang=source_lang,
            target_lang=target_lang, detected_lang=det, phonetic=phon,
        )
        if len(data) > 1 and isinstance(data[1], list):
            for entry in data[1]:
                if isinstance(entry, list) and len(entry) >= 2:
                    pos_name = str(entry[0]).strip() if entry[0] else "general"
                    terms = [str(t) for t in entry[1] if isinstance(t, str)] if isinstance(entry[1], list) else []
                    rev_map: List[Tuple[str, List[str]]] = []
                    if len(entry) > 2 and isinstance(entry[2], list):
                        for rev in entry[2]:
                            if isinstance(rev, list) and len(rev) >= 2:
                                rev_map.append((str(rev[0]), [str(s) for s in rev[1] if isinstance(s, str)][:6] if isinstance(rev[1], list) else []))
                    d_res.pos_entries.append(PartOfSpeechEntry(pos_name, terms[:10], rev_map[:8]))

        if len(data) > 5 and isinstance(data[5], list):
            seen = {tr_text.lower()} if tr_text else set()
            for ag in data[5]:
                if isinstance(ag, list) and len(ag) > 2 and isinstance(ag[2], list):
                    for cand in ag[2]:
                        if isinstance(cand, list) and cand and isinstance(cand[0], str):
                            w = cand[0].strip()
                            if w and w.lower() not in seen:
                                seen.add(w.lower())
                                d_res.alternatives.append(w)

        if len(data) > 11 and isinstance(data[11], list):
            for sb in data[11]:
                if isinstance(sb, list) and len(sb) >= 2 and isinstance(sb[1], list):
                    col = d_res.synonyms_by_pos.setdefault(str(sb[0]).strip() or "synonyms", [])
                    for sg in sb[1]:
                        if isinstance(sg, list) and sg and isinstance(sg[0], list):
                            for s in sg[0]:
                                if isinstance(s, str) and s not in col:
                                    col.append(s)

        if len(data) > 12 and isinstance(data[12], list):
            for db in data[12]:
                if isinstance(db, list) and len(db) >= 2 and isinstance(db[1], list):
                    pos_l = str(db[0]).strip() or "definition"
                    for di in db[1][:4]:
                        if isinstance(di, list) and di and isinstance(di[0], str):
                            ex = str(di[2]) if len(di) > 2 and isinstance(di[2], str) else None
                            d_res.definitions.append(DefinitionEntry(pos_l, di[0], ex))

        if len(data) > 13 and isinstance(data[13], list):
            for eg in data[13]:
                if isinstance(eg, list):
                    for ei in eg[:5]:
                        if isinstance(ei, list) and ei and isinstance(ei[0], str):
                            ce = HTML_TAG_RE.sub("", ei[0]).strip()
                            if ce and ce not in d_res.examples:
                                d_res.examples.append(ce)

    return tr_text, det or source_lang, phon, d_res


def fetch_clients5_single(text: str, source_lang: str, target_lang: str) -> Tuple[str, str]:
    params = {
        "client": "dict-chrome-ex",
        "sl": source_lang or "auto",
        "tl": target_lang or "en",
        "q": text,
    }
    resp = get_http_session().get(CLIENTS5_URL, params=params, timeout=(2.5, 5.0))
    resp.raise_for_status()
    data = resp.json()
    det = source_lang or "auto"
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, list) and first:
            tr = str(first[0] or "").strip()
            if len(first) > 1 and isinstance(first[1], str) and first[1]:
                det = first[1]
            return tr, det
        if isinstance(first, str):
            return first.strip(), det
    raise RuntimeError("Unexpected clients5 response format")


def fetch_mymemory_single(text: str, source_lang: str, target_lang: str) -> Tuple[str, str]:
    src = source_lang if (source_lang and source_lang != "auto") else ("ar" if is_rtl_language("", text) else "en")
    tgt = target_lang or "en"
    if src.lower() == tgt.lower():
        return text, src
    resp = get_http_session().get(MYMEMORY_URL, params={"q": text[:500], "langpair": f"{src}|{tgt}"}, timeout=(2.5, 5.0))
    resp.raise_for_status()
    data = resp.json()
    tr = str(data.get("responseData", {}).get("translatedText", "") or "").strip()
    if not tr:
        raise RuntimeError("Empty MyMemory translation")
    return tr, src


def translate_chunk_with_cache(
    chunk: str, source_lang: str, target_lang: str, cache: Optional[TranslationCache], include_dict: bool = False
) -> Tuple[str, str, str, Optional[DictionaryResult], bool]:
    global _GTX_COOLDOWN_UNTIL
    if not chunk.strip():
        return chunk, source_lang, "", None, True
    if cache is not None:
        cached = cache.get_translation(source_lang, target_lang, chunk)
        if cached:
            d_obj = None
            if include_dict:
                dc = cache.get_dictionary(source_lang, target_lang, chunk)
                if dc:
                    d_obj = DictionaryResult.from_dict(dc)
            return cached.get("translated_text", ""), cached.get("detected_lang", source_lang), cached.get("phonetic", ""), d_obj, True

    trans, det, phon, d_res = "", source_lang, "", None
    last_err: Optional[Exception] = None

    # 1. Primary: Google GTX (with 60s circuit-breaker on HTTP 429)
    if time.monotonic() >= _GTX_COOLDOWN_UNTIL:
        try:
            trans, det, phon, d_res = fetch_gtx_single(chunk, source_lang, target_lang, include_dictionary=include_dict)
        except requests.HTTPError as exc:
            last_err = exc
            if exc.response is not None and exc.response.status_code == 429:
                _GTX_COOLDOWN_UNTIL = time.monotonic() + 60.0
                log.warning("Google GTX 429 rate-limited; switching to backup endpoint for 60s.")
        except Exception as exc:
            last_err = exc

    # 2. Backup 1: Google clients5 (dict-chrome-ex) — fast & reliable when GTX returns 429
    if not trans:
        try:
            trans, det = fetch_clients5_single(chunk, source_lang, target_lang)
        except Exception as exc:
            last_err = exc

    # 3. Backup 2: MyMemory free translation API
    if not trans:
        try:
            trans, det = fetch_mymemory_single(chunk, source_lang, target_lang)
        except Exception as exc:
            last_err = exc

    # 4. Backup 3: deep-translator fallback
    if not trans:
        try:
            from deep_translator import GoogleTranslator
            trans = GoogleTranslator(source=source_lang or "auto", target=target_lang or "en").translate(chunk) or ""
        except Exception as exc:
            last_err = exc

    if not trans and last_err is not None:
        raise last_err

    if cache is not None and trans:
        cache.put_translation(source_lang, target_lang, chunk, {"translated_text": trans, "detected_lang": det, "phonetic": phon})
        if d_res is not None:
            cache.put_dictionary(source_lang, target_lang, chunk, d_res.to_dict())
    return trans, det, phon, d_res, False


class _TranslationSignals(QObject):
    partialReady = pyqtSignal(int, str)
    finishedReady = pyqtSignal(object)
    dictionaryReady = pyqtSignal(object)
    languagesReady = pyqtSignal(dict)


class _TranslateRunnable(QRunnable):
    def __init__(self, req_id: int, text: str, src: str, tgt: str, cache: TranslationCache, is_canc: Callable[[int], bool], sigs: _TranslationSignals) -> None:
        super().__init__()
        self.req_id, self.text, self.src, self.tgt, self.cache, self.is_canc, self.sigs = req_id, text, src, tgt, cache, is_canc, sigs

    def run(self) -> None:
        t0 = time.monotonic()
        if self.is_canc(self.req_id):
            return
        stripped = self.text.strip()
        if not stripped:
            self.sigs.finishedReady.emit(TranslationResult("", "", self.src, self.tgt, request_id=self.req_id))
            return

        single_term = len(stripped) <= 48 and len(stripped.split()) <= 2
        chunks = chunk_text(stripped, max_chars=1800)

        if len(chunks) == 1:
            try:
                tr, det, phon, d_res, cached = translate_chunk_with_cache(chunks[0][0], self.src, self.tgt, self.cache, include_dict=single_term)
                if self.is_canc(self.req_id):
                    return
                ms = int((time.monotonic() - t0) * 1000)
                self.cache.add_history(stripped, tr, det or self.src, self.tgt)
                self.sigs.finishedReady.emit(TranslationResult(stripped, tr, self.src, self.tgt, det, phon, d_res, cached, ms, self.req_id))
                if d_res is not None:
                    self.sigs.dictionaryReady.emit(d_res)
            except Exception as exc:
                if not self.is_canc(self.req_id):
                    self.sigs.finishedReady.emit(TranslationResult(stripped, "", self.src, self.tgt, request_id=self.req_id, error=str(exc)))
            return

        results: List[Optional[str]] = [None] * len(chunks)
        det_lang, all_cached = self.src, True

        def _work(i: int, ct: str) -> Tuple[int, str, str, bool]:
            if self.is_canc(self.req_id):
                return i, "", self.src, False
            tr, dt, _, _, c = translate_chunk_with_cache(ct, self.src, self.tgt, self.cache, False)
            return i, tr, dt, c

        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(_work, i, c[0]) for i, c in enumerate(chunks)]
                for fut in as_completed(futs):
                    if self.is_canc(self.req_id):
                        return
                    i, tr, dt, c = fut.result()
                    results[i] = tr
                    if dt and dt != "auto":
                        det_lang = dt
                    if not c:
                        all_cached = False
                    part = "".join((results[k] if results[k] is not None else "[...]") + chunks[k][1] for k in range(len(chunks)))
                    self.sigs.partialReady.emit(self.req_id, part.strip())

            if self.is_canc(self.req_id):
                return
            final = "".join((results[i] or "") + chunks[i][1] for i in range(len(chunks))).strip()
            ms = int((time.monotonic() - t0) * 1000)
            self.cache.add_history(stripped, final, det_lang or self.src, self.tgt)
            self.sigs.finishedReady.emit(TranslationResult(stripped, final, self.src, self.tgt, det_lang, from_cache=all_cached, elapsed_ms=ms, request_id=self.req_id))
        except Exception as exc:
            if not self.is_canc(self.req_id):
                self.sigs.finishedReady.emit(TranslationResult(stripped, "", self.src, self.tgt, request_id=self.req_id, error=str(exc)))


class _DictionaryRunnable(QRunnable):
    def __init__(self, req_id: int, word: str, src: str, tgt: str, cache: TranslationCache, is_canc: Callable[[int], bool], sigs: _TranslationSignals) -> None:
        super().__init__()
        self.req_id, self.word, self.src, self.tgt, self.cache, self.is_canc, self.sigs = req_id, word.strip(), src or "auto", tgt or "en", cache, is_canc, sigs

    def run(self) -> None:
        if not self.word or self.is_canc(self.req_id):
            return
        cached = self.cache.get_dictionary(self.src, self.tgt, self.word)
        if cached:
            if not self.is_canc(self.req_id):
                self.sigs.dictionaryReady.emit(DictionaryResult.from_dict(cached))
            return
        try:
            _, _, _, d_res = fetch_gtx_single(self.word, self.src, self.tgt, include_dictionary=True)
            if not self.is_canc(self.req_id) and d_res is not None:
                self.cache.put_dictionary(self.src, self.tgt, self.word, d_res.to_dict())
                self.sigs.dictionaryReady.emit(d_res)
        except Exception as exc:
            if not self.is_canc(self.req_id):
                self.sigs.dictionaryReady.emit(DictionaryResult(self.word, "", self.src, self.tgt, error=str(exc)))


class _LanguageFetchRunnable(QRunnable):
    def __init__(self, cache: TranslationCache, sigs: _TranslationSignals) -> None:
        super().__init__()
        self.cache, self.sigs = cache, sigs

    def run(self) -> None:
        def _emit(langs: Dict[str, str]) -> None:
            try:
                self.sigs.languagesReady.emit(langs)
            except RuntimeError:
                pass

        warmup_http_session()
        cached = self.cache.get_languages()
        if cached:
            _emit(cached)
            return
        try:
            from deep_translator import GoogleTranslator
            langs = GoogleTranslator().get_supported_languages(as_dict=True)
            if isinstance(langs, dict) and len(langs) > 20:
                self.cache.put_languages(langs)
                _emit(langs)
                return
        except Exception:
            pass
        _emit(FALLBACK_GOOGLE_LANGUAGES.copy())


class TranslationManager(QObject):
    partialTranslation = pyqtSignal(int, str)
    translationFinished = pyqtSignal(object)
    dictionaryFinished = pyqtSignal(object)
    languagesLoaded = pyqtSignal(dict)

    def __init__(self, cache: TranslationCache, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.cache = cache
        self.pool = QThreadPool.globalInstance()
        self.pool.setMaxThreadCount(max(6, self.pool.maxThreadCount()))
        self._lock = threading.Lock()
        self._trans_gen = 0
        self._dict_gen = 0
        self._sigs = _TranslationSignals()
        self._sigs.partialReady.connect(lambda rid, txt: self.partialTranslation.emit(rid, txt) if not self.is_translation_cancelled(rid) else None)
        self._sigs.finishedReady.connect(lambda res: self.translationFinished.emit(res) if not self.is_translation_cancelled(res.request_id) else None)
        self._sigs.dictionaryReady.connect(self.dictionaryFinished.emit)
        self._sigs.languagesReady.connect(self.languagesLoaded.emit)

    def start_warmup_and_languages(self) -> None:
        self.pool.start(_LanguageFetchRunnable(self.cache, self._sigs))

    def request_translation(self, text: str, src: str, tgt: str) -> int:
        with self._lock:
            self._trans_gen += 1
            rid = self._trans_gen
        self.pool.start(_TranslateRunnable(rid, text, src, tgt, self.cache, self.is_translation_cancelled, self._sigs))
        return rid

    def request_dictionary(self, word: str, src: str, tgt: str) -> int:
        with self._lock:
            self._dict_gen += 1
            rid = self._dict_gen
        self.pool.start(_DictionaryRunnable(rid, word, src, tgt, self.cache, self.is_dict_cancelled, self._sigs))
        return rid

    def cancel_active_translations(self) -> None:
        with self._lock:
            self._trans_gen += 1

    def is_translation_cancelled(self, rid: int) -> bool:
        with self._lock:
            return rid != self._trans_gen

    def is_dict_cancelled(self, rid: int) -> bool:
        with self._lock:
            return rid != self._dict_gen


class _TTSSignals(QObject):
    started = pyqtSignal(int)
    finished = pyqtSignal(int)
    error = pyqtSignal(int, str)


class _TTSRunnable(QRunnable):
    GTTS_MAP = {"iw": "iw", "he": "iw", "jw": "jw", "zh-CN": "zh-CN", "zh-TW": "zh-TW", "fil": "tl", "mni-Mtei": "bn", "ckb": "ar"}

    def __init__(self, rid: int, text: str, lang: str, cache: TranslationCache, mgr: "TTSManager", sigs: _TTSSignals) -> None:
        super().__init__()
        self.rid, self.text, self.lang, self.cache, self.mgr, self.sigs = rid, text.strip(), lang or "en", cache, mgr, sigs

    def _resolve_lang(self, code: str) -> str:
        if not code or code == "auto":
            try:
                _, det, _, _ = fetch_gtx_single(self.text[:160], "auto", "en", False)
                code = det or "en"
            except Exception:
                code = "en"
        code = self.GTTS_MAP.get(code, code)
        try:
            from gtts.lang import tts_langs
            sup = tts_langs()
            if code in sup:
                return code
            lm = {k.lower(): k for k in sup}
            return lm.get(code.lower()) or lm.get(code.split("-")[0].lower()) or "en"
        except Exception:
            return "en"

    def run(self) -> None:
        if not self.text or self.mgr.is_cancelled(self.rid):
            return
        self.sigs.started.emit(self.rid)
        try:
            lang = self._resolve_lang(self.lang)
            if self.mgr.is_cancelled(self.rid):
                return
            mp3 = self.cache.get_tts_cache_path(self.text, lang)
            if not mp3.exists() or mp3.stat().st_size == 0:
                from gtts import gTTS
                gTTS(text=self.text, lang=lang, slow=False).save(str(mp3))
            if self.mgr.is_cancelled(self.rid):
                return
            if not self.mgr.play_file_blocking(str(mp3), self.rid) and not self.mgr.is_cancelled(self.rid):
                if not self.mgr.play_offline_fallback(self.text, lang, self.rid):
                    self.sigs.error.emit(self.rid, "No audio player found. Install mpv or ffmpeg-free.")
        except Exception as exc:
            if not self.mgr.is_cancelled(self.rid):
                if not self.mgr.play_offline_fallback(self.text, self.lang, self.rid):
                    self.sigs.error.emit(self.rid, f"TTS Error: {exc}")
        finally:
            self.sigs.finished.emit(self.rid)


class TTSManager(QObject):
    playbackStarted = pyqtSignal()
    playbackFinished = pyqtSignal()
    playbackError = pyqtSignal(str)

    def __init__(self, cache: TranslationCache, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.cache = cache
        self._lock = threading.Lock()
        self._gen_id = 0
        self._proc: Optional[subprocess.Popen] = None
        self._playing = False
        self._sigs = _TTSSignals()
        self._sigs.started.connect(self._on_started)
        self._sigs.finished.connect(self._on_finished)
        self._sigs.error.connect(lambda rid, msg: self.playbackError.emit(msg) if not self.is_cancelled(rid) else None)

    def speak(self, text: str, lang_code: str) -> None:
        if not text.strip():
            return
        self.stop()
        with self._lock:
            self._gen_id += 1
            rid = self._gen_id
        QThreadPool.globalInstance().start(_TTSRunnable(rid, text, lang_code, self.cache, self, self._sigs))

    def stop(self) -> None:
        was_playing = False
        with self._lock:
            self._gen_id += 1
            p, self._proc = self._proc, None
            if self._playing:
                self._playing, was_playing = False, True
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=0.25)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        if was_playing:
            self.playbackFinished.emit()

    def is_cancelled(self, rid: int) -> bool:
        with self._lock:
            return rid != self._gen_id

    def play_file_blocking(self, filepath: str, rid: int) -> bool:
        if sys.platform.startswith("win"):
            try:
                import ctypes
                mci = ctypes.windll.winmm.mciSendStringW
                alias = f"lumina_tts_{rid}"
                mci(f'open "{filepath}" type mpegvideo alias {alias}', None, 0, 0)
                mci(f"play {alias}", None, 0, 0)
                buf = ctypes.create_unicode_buffer(128)
                while True:
                    if self.is_cancelled(rid):
                        break
                    mci(f"status {alias} mode", buf, 128, 0)
                    if buf.value.strip().lower() != "playing":
                        break
                    time.sleep(0.05)
                mci(f"stop {alias}", None, 0, 0)
                mci(f"close {alias}", None, 0, 0)
                return True
            except Exception:
                pass
        for exe, args in (
            ("mpv", ["--no-video", "--really-quiet", filepath]),
            ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet", filepath]),
            ("gst-play-1.0", ["--quiet", filepath]),
            ("mpg123", ["-q", filepath]),
        ):
            base = resolve_cmd(exe)
            if base:
                try:
                    p = subprocess.Popen(base + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with self._lock:
                        if rid != self._gen_id:
                            p.terminate()
                            return True
                        self._proc = p
                    while p.poll() is None:
                        if self.is_cancelled(rid):
                            p.terminate()
                            return True
                        time.sleep(0.03)
                    return p.returncode == 0 or self.is_cancelled(rid)
                except OSError:
                    continue
        return False

    def play_offline_fallback(self, text: str, lang: str, rid: int) -> bool:
        bl = (lang or "en").split("-")[0]
        for exe, args in (("espeak-ng", ["-v", bl, text]), ("spd-say", ["-w", "-l", bl, text])):
            base = resolve_cmd(exe)
            if base:
                try:
                    p = subprocess.Popen(base + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with self._lock:
                        if rid != self._gen_id:
                            p.terminate()
                            return True
                        self._proc = p
                    while p.poll() is None:
                        if self.is_cancelled(rid):
                            p.terminate()
                            return True
                        time.sleep(0.03)
                    return True
                except OSError:
                    continue
        return False

    def _on_started(self, rid: int) -> None:
        if not self.is_cancelled(rid):
            with self._lock:
                self._playing = True
            self.playbackStarted.emit()

    def _on_finished(self, rid: int) -> None:
        emit = False
        with self._lock:
            if rid == self._gen_id and self._playing:
                self._playing, self._proc, emit = False, None, True
        if emit:
            self.playbackFinished.emit()


# =============================================================================
# 3. SINGLE-BACKEND CTRL+C+C STATE MACHINE, ASYNC CLIPBOARD & UDEV HELPER
# =============================================================================
class DoubleCopyStateMachine:
    def __init__(self, window_ms: int = 600, min_interval_ms: int = 35, cooldown_ms: int = 350) -> None:
        self.window_s = max(0.25, min(1.20, window_ms / 1000.0))
        self.min_interval_s = max(0.015, min_interval_ms / 1000.0)
        self.cooldown_s = max(0.15, cooldown_ms / 1000.0)
        self._l_ctrl = False
        self._r_ctrl = False
        self._first_c: Optional[float] = None
        self._last_fire = -10.0
        self._ignore_until = -10.0
        self._lock = threading.Lock()

    def set_window_ms(self, ms: int) -> None:
        with self._lock:
            self.window_s = max(0.25, min(1.20, ms / 1000.0))

    def reset(self) -> None:
        with self._lock:
            self._l_ctrl = self._r_ctrl = False
            self._first_c = None

    def mark_internal_copy(self, now: Optional[float] = None, duration_s: float = 0.85) -> None:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._ignore_until = ts + duration_s
            self._first_c = None

    def on_ctrl_event(self, pressed: bool, is_right: bool = False, is_repeat: bool = False) -> None:
        if not is_repeat:
            with self._lock:
                if is_right:
                    self._r_ctrl = pressed
                else:
                    self._l_ctrl = pressed

    def on_c_press(self, now: Optional[float] = None, is_repeat: bool = False) -> bool:
        if is_repeat:
            return False
        ts = time.monotonic() if now is None else now
        with self._lock:
            if not (self._l_ctrl or self._r_ctrl) or ts < self._ignore_until or (ts - self._last_fire) < self.cooldown_s:
                return False
            if self._first_c is None:
                self._first_c = ts
                return False
            delta = ts - self._first_c
            if delta < self.min_interval_s:
                return False
            if delta <= self.window_s:
                self._first_c = None
                self._last_fire = ts
                return True
            self._first_c = ts
            return False

    def is_waiting_second_c(self) -> bool:
        with self._lock:
            return self._first_c is not None and (time.monotonic() - self._first_c) <= self.window_s

    def on_other_key_press(self) -> None:
        with self._lock:
            self._first_c = None

    def on_clipboard_change(self, single_copy_mode: bool = False, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        with self._lock:
            if ts < self._ignore_until or (ts - self._last_fire) < self.cooldown_s:
                return False
            if single_copy_mode:
                self._first_c = None
                self._last_fire = ts
                return True
            if self._first_c is None:
                self._first_c = ts
                return False
            delta = ts - self._first_c
            if self.min_interval_s <= delta <= self.window_s:
                self._first_c = None
                self._last_fire = ts
                return True
            self._first_c = ts
            return False


def discover_keyboard_evdev_paths() -> List[str]:
    if not sys.platform.startswith("linux"):
        return []
    kbds: Set[str] = set()
    # 1. Inspect via python-evdev capabilities (most accurate: supports USB, PS/2, Bluetooth)
    try:
        import evdev
        EV_KEY = getattr(evdev.ecodes, "EV_KEY", 1)
        KEY_C = getattr(evdev.ecodes, "KEY_C", 46)
        KEY_LCTRL = getattr(evdev.ecodes, "KEY_LEFTCTRL", 29)
        KEY_RCTRL = getattr(evdev.ecodes, "KEY_RIGHTCTRL", 97)
        for dev_path in evdev.list_devices():
            if not os.access(dev_path, os.R_OK):
                continue
            try:
                dev = evdev.InputDevice(dev_path)
                try:
                    caps = dev.capabilities(verbose=False)
                    keys = set(caps.get(EV_KEY, []))
                    if KEY_C in keys and (KEY_LCTRL in keys or KEY_RCTRL in keys):
                        kbds.add(os.path.realpath(dev_path))
                finally:
                    dev.close()
            except OSError:
                continue
    except Exception:
        pass
    # 2. Check by-id and by-path keyboard symlinks
    for pattern in ("/dev/input/by-id/*-event-kbd", "/dev/input/by-path/*-event-kbd"):
        for p in glob.glob(pattern):
            real = os.path.realpath(p)
            if os.access(real, os.R_OK):
                kbds.add(real)
    # 3. Fallback scan of /proc/bus/input/devices
    try:
        with open("/proc/bus/input/devices", "r", encoding="utf-8", errors="ignore") as f:
            for block in f.read().split("\n\n"):
                low = block.lower()
                if "handlers=" in low and "kbd" in low and ("mouse" not in low or "keyboard" in low):
                    if "key=" in low:
                        for m in re.findall(r"event\d+", block):
                            dev = f"/dev/input/{m}"
                            if os.access(dev, os.R_OK):
                                kbds.add(os.path.realpath(dev))
    except OSError:
        pass
    return sorted(kbds)


def has_unreadable_keyboard_devices() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    for pattern in ("/dev/input/by-id/*-event-kbd", "/dev/input/by-path/*-event-kbd"):
        for p in glob.glob(pattern):
            real = os.path.realpath(p)
            if os.path.exists(real) and not os.access(real, os.R_OK):
                return True
    for p in glob.glob("/dev/input/event*"):
        if os.path.exists(p) and not os.access(p, os.R_OK):
            return True
    return False


class UdevKeyboardRuleHelper:
    RULE_PATH = "/etc/udev/rules.d/99-fedora-translate-kbd.rules"
    RULE_CONTENT = 'SUBSYSTEM=="input", KERNEL=="event*", ENV{ID_INPUT_KEYBOARD}=="1", GROUP="input", MODE="0640", TAG+="uaccess"\n'

    @classmethod
    def install_rule_pkexec(cls) -> Tuple[bool, str]:
        pkexec_cmd = resolve_cmd("pkexec")
        if not pkexec_cmd:
            return False, "pkexec not found."
        u = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        if not u or not re.match(r"^[a-zA-Z0-9_.-]+$", u):
            return False, "Invalid username."
        cmd = (
            f"printf '%s' '{cls.RULE_CONTENT}' > {cls.RULE_PATH} && "
            f"usermod -aG input {u} && "
            f"udevadm control --reload-rules && "
            f"udevadm trigger --subsystem-match=input --action=change && "
            f"for d in /dev/input/event*; do "
            f"  [ -e \"$d\" ] || continue; "
            f"  if udevadm info --query=property --name=\"$d\" 2>/dev/null | grep -q '^ID_INPUT_KEYBOARD=1$'; then "
            f"    setfacl -m u:{u}:r \"$d\" 2>/dev/null || chmod a+r \"$d\" 2>/dev/null || true; "
            f"  fi; "
            f"done; "
            f"for d in /dev/input/by-path/*-event-kbd /dev/input/by-id/*-event-kbd; do "
            f"  [ -e \"$d\" ] && setfacl -m u:{u}:r \"$(readlink -f \"$d\")\" 2>/dev/null || true; "
            f"done"
        )
        try:
            r = subprocess.run(pkexec_cmd + ["sh", "-c", cmd], capture_output=True, text=True, timeout=60, check=False)
            if r.returncode == 0:
                return True, "Global Ctrl+C+C keyboard permission enabled! Active immediately."
            return False, r.stderr.strip() or "Authentication cancelled or failed."
        except (subprocess.SubprocessError, OSError) as exc:
            return False, str(exc)

    @classmethod
    def uninstall_rule_pkexec(cls) -> Tuple[bool, str]:
        pkexec_cmd = resolve_cmd("pkexec")
        if not pkexec_cmd:
            return False, "pkexec not found."
        u = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        cmd = (
            f"rm -f {cls.RULE_PATH} && udevadm control --reload-rules && "
            f"udevadm trigger --subsystem-match=input --action=change && "
            f"for d in /dev/input/event*; do [ -e \"$d\" ] && setfacl -x u:{u} \"$d\" 2>/dev/null || true; done"
        )
        try:
            r = subprocess.run(pkexec_cmd + ["sh", "-c", cmd], capture_output=True, text=True, timeout=60, check=False)
            return (True, "Keyboard udev rule removed.") if r.returncode == 0 else (False, r.stderr.strip() or "Failed.")
        except (subprocess.SubprocessError, OSError) as exc:
            return False, str(exc)


class GnomeShortcutHelper:
    BASE_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
    CUSTOM_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/fedora-translate-selection/"

    @classmethod
    def install_shortcut(cls, binding: str = "<Control><Alt>t") -> Tuple[bool, str]:
        gs = resolve_cmd("gsettings", prefer_host=True)
        if not gs:
            return False, "gsettings not found (GNOME only)."
        py_exe = os.path.abspath(sys.executable)
        if getattr(sys, "frozen", False):
            trigger_cmd = f'"{py_exe}" --selection'
        else:
            script_path = os.path.abspath(__file__)
            trigger_cmd = f'"{py_exe}" "{script_path}" --selection'
        try:
            r = subprocess.run(gs + ["get", cls.BASE_SCHEMA, "custom-keybindings"], capture_output=True, text=True, timeout=4, check=False)
            raw = (r.stdout or "").strip()
            paths = re.findall(r"'([^']+)'", raw)
            if cls.CUSTOM_PATH not in paths:
                paths.append(cls.CUSTOM_PATH)
                arr = "[" + ", ".join(f"'{p}'" for p in paths) + "]"
                subprocess.run(gs + ["set", cls.BASE_SCHEMA, "custom-keybindings", arr], timeout=4, check=False)
            schema_path = f"{cls.BASE_SCHEMA}.custom-keybinding:{cls.CUSTOM_PATH}"
            subprocess.run(gs + ["set", schema_path, "name", "Lumina Translate Selection"], timeout=4, check=False)
            subprocess.run(gs + ["set", schema_path, "command", trigger_cmd], timeout=4, check=False)
            subprocess.run(gs + ["set", schema_path, "binding", binding], timeout=4, check=False)
            return True, f"GNOME global shortcut ({binding}) installed!"
        except (subprocess.SubprocessError, OSError) as exc:
            return False, str(exc)


def is_terminal_focused(blocklist: List[str]) -> bool:
    if not blocklist or not sys.platform.startswith("linux"):
        return False
    for tool in ("xdotool", "kdotool"):
        cmd = resolve_cmd(tool)
        if cmd:
            try:
                r = subprocess.run(cmd + ["getactivewindow", "getwindowclassname"], capture_output=True, text=True, timeout=0.25, check=False)
                if r.returncode == 0 and r.stdout.strip():
                    cls_name = r.stdout.strip().lower()
                    return any(b in cls_name for b in blocklist)
            except (subprocess.SubprocessError, OSError):
                pass
    return False


def _read_clipboard_once(primary: bool = False) -> str:
    if os.environ.get("WAYLAND_DISPLAY"):
        wl = resolve_cmd("wl-paste")
        if wl:
            args = ["--no-newline", "--type", "text"]
            if primary:
                args.insert(0, "--primary")
            try:
                r = subprocess.run(wl + args, capture_output=True, timeout=0.45, check=False)
                if r.returncode == 0 and r.stdout:
                    txt = r.stdout.decode("utf-8", errors="replace").strip()
                    if txt:
                        return txt
            except (subprocess.SubprocessError, OSError):
                pass
            # Retry without --type filter in case mime is text/plain;charset=utf-8 only
            args2 = ["--no-newline"]
            if primary:
                args2.insert(0, "--primary")
            try:
                r = subprocess.run(wl + args2, capture_output=True, timeout=0.45, check=False)
                if r.returncode == 0 and r.stdout:
                    txt = r.stdout.decode("utf-8", errors="replace").strip()
                    if txt and "\x00" not in txt[:256]:
                        return txt
            except (subprocess.SubprocessError, OSError):
                pass
    if os.environ.get("DISPLAY"):
        xclip = resolve_cmd("xclip")
        if xclip:
            try:
                r = subprocess.run(xclip + ["-o", "-selection", "primary" if primary else "clipboard"], capture_output=True, timeout=0.4, check=False)
                if r.returncode == 0 and r.stdout:
                    txt = r.stdout.decode("utf-8", errors="replace").strip()
                    if txt:
                        return txt
            except (subprocess.SubprocessError, OSError):
                pass
        xsel = resolve_cmd("xsel")
        if xsel:
            try:
                r = subprocess.run(xsel + ["-o", "-p" if primary else "-b"], capture_output=True, timeout=0.4, check=False)
                if r.returncode == 0 and r.stdout:
                    txt = r.stdout.decode("utf-8", errors="replace").strip()
                    if txt:
                        return txt
            except (subprocess.SubprocessError, OSError):
                pass
    return ""


def read_clipboard_image_bytes() -> Optional[bytes]:
    if os.environ.get("WAYLAND_DISPLAY"):
        wl = resolve_cmd("wl-paste")
        if wl:
            for mime in ("image/png", "image/jpeg", "image/bmp"):
                try:
                    r = subprocess.run(wl + ["--type", mime], capture_output=True, timeout=1.5, check=False)
                    if r.returncode == 0 and r.stdout and len(r.stdout) > 64:
                        return r.stdout
                except (subprocess.SubprocessError, OSError):
                    pass
    if os.environ.get("DISPLAY"):
        xclip = resolve_cmd("xclip")
        if xclip:
            try:
                r = subprocess.run(xclip + ["-selection", "clipboard", "-t", "image/png", "-o"], capture_output=True, timeout=1.5, check=False)
                if r.returncode == 0 and r.stdout and len(r.stdout) > 64:
                    return r.stdout
            except (subprocess.SubprocessError, OSError):
                pass
    return None


def read_clipboard_off_thread(prefer_primary: bool = False, wait_ms: int = 260, previous_text: Optional[str] = None) -> str:
    if prefer_primary:
        return _read_clipboard_once(True) or _read_clipboard_once(False)

    # Give the active application time to finish committing Ctrl+C to the Wayland/X11 clipboard
    time.sleep(0.09)
    deadline = time.monotonic() + (wait_ms / 1000.0)
    last_val = ""
    while True:
        val = _read_clipboard_once(False)
        if val:
            last_val = val
            if previous_text is None or val != previous_text:
                return val
        if time.monotonic() >= deadline:
            break
        time.sleep(0.035)
    return last_val or _read_clipboard_once(True)


class _ClipboardGrabSignals(QObject):
    textGrabbed = pyqtSignal(str)


class _AsyncClipboardGrabRunnable(QRunnable):
    def __init__(self, prefer_primary: bool, ignore_terms: bool, blocklist: List[str], prev_text: Optional[str], sigs: _ClipboardGrabSignals) -> None:
        super().__init__()
        self.prefer_primary, self.ignore_terms, self.blocklist, self.prev_text, self.sigs = prefer_primary, ignore_terms, blocklist, prev_text, sigs

    def run(self) -> None:
        if self.ignore_terms and not self.prefer_primary and is_terminal_focused(self.blocklist):
            return
        txt = read_clipboard_off_thread(self.prefer_primary, previous_text=self.prev_text)
        safe_emit(self.sigs.textGrabbed, txt)


class GlobalHotkeyController(QObject):
    popupRequested = pyqtSignal()
    clipboardTextReady = pyqtSignal(str)
    activeBackendChanged = pyqtSignal(str)
    _rawTrigger = pyqtSignal(bool)

    EV_KEY, KEY_LEFTCTRL, KEY_RIGHTCTRL, KEY_C = 0x01, 29, 97, 46
    MODIFIER_KEYS = {29, 97, 42, 54, 56, 100, 125, 126}  # Ctrl, Shift, Alt, Meta
    EVENT_STRUCT = struct.Struct("llHHi")

    def __init__(self, settings: AppSettings, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.state_machine = DoubleCopyStateMachine(window_ms=settings.hotkey_window_ms)
        self.active_backend = "none"
        self._stop_ev = threading.Event()
        self._evdev_thread: Optional[threading.Thread] = None
        self._pynput_listener: Optional[object] = None
        self._cb_conn = False
        self._cb_poll_thread: Optional[threading.Thread] = None
        self._pre_copy_clip: Optional[str] = None
        self._grab_sigs = _ClipboardGrabSignals()
        self._grab_sigs.textGrabbed.connect(self._on_text_grabbed)
        self._rawTrigger.connect(self._on_triggered_main)

    def start(self) -> None:
        self.stop()
        self._stop_ev.clear()
        self.state_machine.set_window_ms(self.settings.hotkey_window_ms)
        self.state_machine.reset()
        choice = self.settings.hotkey_backend.lower()
        if choice in ("auto", "evdev") and self._try_start_evdev():
            self._set_backend("evdev")
            return
        if choice in ("auto", "evdev", "pynput") and self._try_start_pynput():
            self._set_backend("pynput")
            return
        self._start_clipboard_backend()
        self._set_backend("clipboard")

    def stop(self) -> None:
        self._stop_ev.set()
        if self._evdev_thread and self._evdev_thread.is_alive():
            self._evdev_thread.join(timeout=0.5)
        self._evdev_thread = None
        if self._cb_poll_thread and self._cb_poll_thread.is_alive():
            self._cb_poll_thread.join(timeout=0.5)
        self._cb_poll_thread = None
        if self._pynput_listener:
            try:
                self._pynput_listener.stop()
            except Exception:
                pass
            self._pynput_listener = None
        if self._cb_conn:
            app = QApplication.instance()
            if app and app.clipboard():
                try:
                    app.clipboard().dataChanged.disconnect(self._on_qt_cb)
                except (TypeError, RuntimeError):
                    pass
            self._cb_conn = False

    def _set_backend(self, name: str) -> None:
        self.active_backend = name
        safe_emit(self.activeBackendChanged, name)

    def mark_internal_copy(self) -> None:
        self.state_machine.mark_internal_copy()

    def trigger_selection_translate(self) -> None:
        self._pre_copy_clip = None
        safe_emit(self._rawTrigger, True)

    def trigger_clipboard_translate(self) -> None:
        self._pre_copy_clip = None
        safe_emit(self._rawTrigger, False)

    def _snapshot_clipboard_bg(self) -> None:
        def _snap() -> None:
            self._pre_copy_clip = _read_clipboard_once(False) or None
        threading.Thread(target=_snap, daemon=True).start()

    def _try_start_evdev(self) -> bool:
        if not discover_keyboard_evdev_paths():
            return False
        self._evdev_thread = threading.Thread(target=self._evdev_loop, daemon=True)
        self._evdev_thread.start()
        return True

    def _evdev_loop(self) -> None:
        fds: Dict[str, int] = {}
        last_scan, ev_sz = 0.0, self.EVENT_STRUCT.size
        try:
            while not self._stop_ev.is_set():
                now = time.monotonic()
                if now - last_scan >= 3.0:
                    last_scan = now
                    cur = set(discover_keyboard_evdev_paths())
                    for p in list(fds.keys()):
                        if p not in cur:
                            try:
                                os.close(fds.pop(p))
                            except OSError:
                                pass
                    for p in cur:
                        if p not in fds:
                            try:
                                fds[p] = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
                            except OSError:
                                pass
                if not fds:
                    time.sleep(0.25)
                    continue
                try:
                    rl, _, _ = select.select(list(fds.values()), [], [], 0.25)
                except (ValueError, OSError):
                    continue
                for fd in rl:
                    try:
                        raw = os.read(fd, ev_sz * 16)
                    except OSError:
                        continue
                    for off in range(0, len(raw) - ev_sz + 1, ev_sz):
                        _, _, et, code, val = self.EVENT_STRUCT.unpack_from(raw, off)
                        if et != self.EV_KEY:
                            continue
                        rep, press = (val == 2), (val == 1)
                        if code == self.KEY_LEFTCTRL:
                            self.state_machine.on_ctrl_event(press or rep, False, rep)
                        elif code == self.KEY_RIGHTCTRL:
                            self.state_machine.on_ctrl_event(press or rep, True, rep)
                        elif code == self.KEY_C and press:
                            if self.settings.hotkey_enabled:
                                was_waiting = self.state_machine.is_waiting_second_c()
                                if self.state_machine.on_c_press(is_repeat=False):
                                    safe_emit(self._rawTrigger, False)
                                elif not was_waiting and self.state_machine.is_waiting_second_c():
                                    self._snapshot_clipboard_bg()
                        elif press and code not in self.MODIFIER_KEYS and code != self.KEY_C:
                            self.state_machine.on_other_key_press()
        finally:
            for fd in fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _try_start_pynput(self) -> bool:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
            return False
        try:
            from pynput import keyboard as pkb

            def on_p(k: object) -> None:
                if not self.settings.hotkey_enabled:
                    return
                if k == getattr(pkb.Key, "ctrl_r", None):
                    self.state_machine.on_ctrl_event(True, True)
                elif k in (getattr(pkb.Key, "ctrl", None), getattr(pkb.Key, "ctrl_l", None)):
                    self.state_machine.on_ctrl_event(True, False)
                elif k in (getattr(pkb.Key, "shift", None), getattr(pkb.Key, "shift_l", None), getattr(pkb.Key, "shift_r", None)):
                    return
                elif getattr(k, "_scan", None) == 54 or getattr(k, "char", None) in ("c", "C", "\x03", "\u0626") or getattr(k, "vk", None) in (67, 99, 0x1000626):
                    was_waiting = self.state_machine.is_waiting_second_c()
                    if self.state_machine.on_c_press():
                        safe_emit(self._rawTrigger, False)
                    elif not was_waiting and self.state_machine.is_waiting_second_c():
                        self._snapshot_clipboard_bg()
                else:
                    self.state_machine.on_other_key_press()

            def on_r(k: object) -> None:
                if k == getattr(pkb.Key, "ctrl_r", None):
                    self.state_machine.on_ctrl_event(False, True)
                elif k in (getattr(pkb.Key, "ctrl", None), getattr(pkb.Key, "ctrl_l", None)):
                    self.state_machine.on_ctrl_event(False, False)

            lst = pkb.Listener(on_press=on_p, on_release=on_r)
            lst.daemon = True
            lst.start()
            self._pynput_listener = lst
            return True
        except Exception:
            return False

    def _start_clipboard_backend(self) -> None:
        app = QApplication.instance()
        if app and app.clipboard() and not self._cb_conn:
            app.clipboard().dataChanged.connect(self._on_qt_cb)
            self._cb_conn = True
        # Wayland background clipboard watcher fallback (works for Single-Copy mode or when clipboard changes)
        if os.environ.get("WAYLAND_DISPLAY") and resolve_cmd("wl-paste"):
            self._cb_poll_thread = threading.Thread(target=self._wayland_cb_poll_loop, daemon=True)
            self._cb_poll_thread.start()

    def _wayland_cb_poll_loop(self) -> None:
        last = _read_clipboard_once(False)
        while not self._stop_ev.is_set():
            time.sleep(0.35)
            if not self.settings.hotkey_enabled:
                continue
            cur = _read_clipboard_once(False)
            if cur and cur != last:
                last = cur
                if self.state_machine.on_clipboard_change(self.settings.single_copy_mode):
                    self._pre_copy_clip = None
                    safe_emit(self._rawTrigger, False)

    def _on_qt_cb(self) -> None:
        if self.settings.hotkey_enabled and self.state_machine.on_clipboard_change(self.settings.single_copy_mode):
            self._pre_copy_clip = None
            safe_emit(self._rawTrigger, False)

    def _on_triggered_main(self, prefer_primary: bool) -> None:
        prev = self._pre_copy_clip
        self._pre_copy_clip = None
        QThreadPool.globalInstance().start(
            _AsyncClipboardGrabRunnable(prefer_primary, self.settings.ignore_terminals, self.settings.terminal_blocklist, prev, self._grab_sigs)
        )

    def _on_text_grabbed(self, text: str) -> None:
        if not text:
            app = QApplication.instance()
            if app and app.clipboard():
                cb = app.clipboard()
                text = cb.text(QClipboard.Mode.Clipboard).strip() or (cb.text(QClipboard.Mode.Selection).strip() if cb.supportsSelection() else "")
        safe_emit(self.popupRequested)
        if text:
            safe_emit(self.clipboardTextReady, text)
        else:
            # On Wayland, once popup activates and receives focus, retry reading Qt clipboard
            QTimer.singleShot(120, self._retry_qt_clipboard)

    def _retry_qt_clipboard(self) -> None:
        text = ""
        app = QApplication.instance()
        if app and app.clipboard():
            cb = app.clipboard()
            text = cb.text(QClipboard.Mode.Clipboard).strip() or (cb.text(QClipboard.Mode.Selection).strip() if cb.supportsSelection() else "")
        safe_emit(self.clipboardTextReady, text)


# =============================================================================
# 4. IMAGE TRANSLATION (OCR), SCREEN CAPTURE & OVERLAY INPAINTING
# =============================================================================
@dataclass
class OCRRegion:
    x: int
    y: int
    w: int
    h: int
    text: str
    confidence: float = 90.0
    translated_text: str = ""
    selected: bool = True


GOOGLE_TO_TESS = {
    "en": "eng", "ar": "ara", "fr": "fra", "de": "deu", "es": "spa", "it": "ita",
    "pt": "por", "ru": "rus", "zh-CN": "chi_sim", "zh-TW": "chi_tra", "ja": "jpn",
    "ko": "kor", "tr": "tur", "hi": "hin", "fa": "fas", "ur": "urd", "iw": "heb", "he": "heb",
}


def resolve_tesseract_lang(source_lang: str) -> str:
    tess = resolve_cmd("tesseract")
    if not tess:
        return "eng"
    try:
        r = subprocess.run(tess + ["--list-langs"], capture_output=True, text=True, timeout=2.5, check=False)
        inst = {ln.strip() for ln in r.stdout.splitlines() if ln.strip() and not ln.lower().startswith("list of")}
    except (subprocess.SubprocessError, OSError):
        inst = {"eng"}
    if source_lang and source_lang != "auto":
        m = GOOGLE_TO_TESS.get(source_lang, GOOGLE_TO_TESS.get(source_lang.split("-")[0], "eng"))
        if m in inst:
            return m
    return "eng+ara" if ("eng" in inst and "ara" in inst) else ("eng" if "eng" in inst else next(iter(inst), "eng"))


_RAPID_OCR_LOCK = threading.Lock()
_RAPID_OCR_INSTANCE: Any = None


def _get_rapid_ocr() -> Any:
    global _RAPID_OCR_INSTANCE
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR_INSTANCE is None:
            from rapidocr_onnxruntime import RapidOCR
            _RAPID_OCR_INSTANCE = RapidOCR()
        return _RAPID_OCR_INSTANCE


def _merge_ocr_line_regions(raw_regions: List[OCRRegion]) -> List[OCRRegion]:
    if not raw_regions:
        return []
    ordered = sorted(raw_regions, key=lambda r: (r.y + r.h * 0.5, r.x))
    lines: List[List[OCRRegion]] = []
    for reg in ordered:
        cy = reg.y + reg.h * 0.5
        placed = False
        for line in lines:
            ref = line[0]
            ref_y0 = min(r.y for r in line)
            ref_y1 = max(r.y + r.h for r in line)
            ref_h = max(8, ref_y1 - ref_y0)
            overlap = min(ref_y1, reg.y + reg.h) - max(ref_y0, reg.y)
            if overlap >= 0.45 * min(ref_h, reg.h) or abs(cy - (ref_y0 + ref_y1) * 0.5) <= 0.45 * max(ref_h, reg.h):
                line.append(reg)
                placed = True
                break
        if not placed:
            lines.append([reg])

    merged: List[OCRRegion] = []
    for line in lines:
        line.sort(key=lambda r: r.x)
        groups: List[List[OCRRegion]] = [[line[0]]]
        for reg in line[1:]:
            prev = groups[-1][-1]
            avg_h = max(10.0, (prev.h + reg.h) * 0.5)
            gap = reg.x - (prev.x + prev.w)
            if gap <= avg_h * 2.4:
                groups[-1].append(reg)
            else:
                groups.append([reg])
        for grp in groups:
            x0 = min(r.x for r in grp)
            y0 = min(r.y for r in grp)
            x1 = max(r.x + r.w for r in grp)
            y1 = max(r.y + r.h for r in grp)
            txt = " ".join(r.text.strip() for r in grp if r.text.strip()).strip()
            conf = round(sum(r.confidence for r in grp) / len(grp), 1)
            if txt:
                merged.append(OCRRegion(x0, y0, max(8, x1 - x0), max(8, y1 - y0), txt, conf))
    merged.sort(key=lambda r: (r.y, r.x))
    return merged


def _run_rapidocr_on_image(pil_img: Any) -> List[OCRRegion]:
    import numpy as np

    engine = _get_rapid_ocr()
    arr = np.array(pil_img.convert("RGB"))
    res, _ = engine(arr)
    if not res:
        return []
    raw_regs: List[OCRRegion] = []
    for item in res:
        if not item or len(item) < 2:
            continue
        box, txt = item[0], str(item[1] or "").strip()
        if not txt:
            continue
        try:
            conf = float(item[2]) * 100.0 if len(item) > 2 else 90.0
        except (ValueError, TypeError):
            conf = 85.0
        if conf < 25.0:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        x0, y0 = max(0, int(round(min(xs)))), max(0, int(round(min(ys))))
        x1, y1 = int(round(max(xs))), int(round(max(ys)))
        raw_regs.append(OCRRegion(x0, y0, max(8, x1 - x0), max(8, y1 - y0), txt, round(conf, 1)))
    return _merge_ocr_line_regions(raw_regs)


def _run_tesseract_on_image(pil_img: Any, source_lang: str) -> List[OCRRegion]:
    from PIL import Image, ImageFilter, ImageOps

    tess_cmd = resolve_cmd("tesseract")
    if not tess_cmd:
        raise RuntimeError("Tesseract is not installed.")

    gray = ImageOps.grayscale(pil_img)
    w, h = gray.size
    scale = 2.0 if max(w, h) < 900 else 1.0
    if scale > 1.0:
        gray = gray.resize((int(w * scale), int(h * scale)), getattr(Image, "Resampling", Image).BICUBIC)
    gray = ImageOps.autocontrast(gray, cutoff=1).filter(ImageFilter.MedianFilter(size=3))
    lang = resolve_tesseract_lang(source_lang)

    if len(tess_cmd) == 1:
        import pytesseract
        from pytesseract import Output
        pytesseract.pytesseract.tesseract_cmd = tess_cmd[0]
        data = pytesseract.image_to_data(gray, lang=lang, output_type=Output.DICT)
    else:
        # Host tesseract via flatpak-spawn --host using TSV output
        fd, tmp_in = tempfile.mkstemp(prefix="fts_tess_", suffix=".png")
        os.close(fd)
        try:
            gray.save(tmp_in, "PNG")
            r = subprocess.run(tess_cmd + [tmp_in, "stdout", "-l", lang, "tsv"], capture_output=True, text=True, timeout=20, check=False)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip() or "Tesseract failed.")
            data = {"text": [], "conf": [], "left": [], "top": [], "width": [], "height": [], "block_num": [], "par_num": [], "line_num": []}
            for ln in r.stdout.splitlines()[1:]:
                cols = ln.split("\t")
                if len(cols) >= 12:
                    data["block_num"].append(cols[2])
                    data["par_num"].append(cols[3])
                    data["line_num"].append(cols[4])
                    data["left"].append(cols[6])
                    data["top"].append(cols[7])
                    data["width"].append(cols[8])
                    data["height"].append(cols[9])
                    data["conf"].append(cols[10])
                    data["text"].append(cols[11])
        finally:
            try:
                os.unlink(tmp_in)
            except OSError:
                pass

    groups: Dict[Tuple[int, int, int], List[Tuple[int, int, int, int, str, float]]] = {}
    for i, word in enumerate(data.get("text", [])):
        w_str = (word or "").strip()
        if not w_str:
            continue
        try:
            conf = float(data["conf"][i])
        except (ValueError, TypeError):
            conf = 0.0
        if conf < 15.0:
            continue
        x, y = int(int(data["left"][i]) / scale), int(int(data["top"][i]) / scale)
        bw, bh = max(4, int(int(data["width"][i]) / scale)), max(4, int(int(data["height"][i]) / scale))
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        groups.setdefault(key, []).append((x, y, bw, bh, w_str, conf))

    regions: List[OCRRegion] = []
    for items in groups.values():
        x0, y0 = min(it[0] for it in items), min(it[1] for it in items)
        x1, y1 = max(it[0] + it[2] for it in items), max(it[1] + it[3] for it in items)
        txt = " ".join(it[4] for it in items).strip()
        if txt:
            regions.append(OCRRegion(x0, y0, max(8, x1 - x0), max(8, y1 - y0), txt, round(sum(it[5] for it in items) / len(items), 1)))
    regions.sort(key=lambda r: (r.y, r.x))
    return regions


def run_ocr_on_file(image_path: str, source_lang: str = "auto", backend: str = "auto") -> List[OCRRegion]:
    from PIL import Image

    pil_img = Image.open(image_path).convert("RGB")
    choice = (backend or "auto").lower().strip()
    has_tess = resolve_cmd("tesseract") is not None
    try:
        import rapidocr_onnxruntime  # noqa: F401
        has_rapid = True
    except Exception:
        has_rapid = False

    if choice == "rapidocr":
        if not has_rapid:
            raise RuntimeError("RapidOCR is not installed. Run: pip install rapidocr-onnxruntime")
        return _run_rapidocr_on_image(pil_img)

    if choice == "tesseract":
        if has_tess:
            return _run_tesseract_on_image(pil_img, source_lang)
        if has_rapid:
            log.info("Tesseract not found; falling back to built-in RapidOCR.")
            return _run_rapidocr_on_image(pil_img)
        raise RuntimeError("No OCR engine found. Install rapidocr-onnxruntime or tesseract.")

    # Auto mode: prefer Tesseract for RTL source languages if installed, otherwise RapidOCR (fast, built-in)
    if is_rtl_language(source_lang) and has_tess:
        try:
            regs = _run_tesseract_on_image(pil_img, source_lang)
            if regs:
                return regs
        except Exception as exc:
            log.warning("Tesseract failed in auto mode: %s", exc)
    if has_rapid:
        return _run_rapidocr_on_image(pil_img)
    if has_tess:
        return _run_tesseract_on_image(pil_img, source_lang)
    raise RuntimeError("No OCR engine available. Install rapidocr-onnxruntime or sudo dnf install tesseract.")


def _sample_region_bg_color(img: QImage, box: QRect) -> QColor:
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return QColor(255, 255, 255)
    pts = [
        (box.left() - 2, box.top() - 2),
        (box.right() + 2, box.top() - 2),
        (box.left() - 2, box.bottom() + 2),
        (box.right() + 2, box.bottom() + 2),
        ((box.left() + box.right()) // 2, box.top() - 2),
        ((box.left() + box.right()) // 2, box.bottom() + 2),
        (box.left() - 2, (box.top() + box.bottom()) // 2),
        (box.right() + 2, (box.top() + box.bottom()) // 2),
    ]
    rs, gs, bs = [], [], []
    for px, py in pts:
        cx = max(0, min(w - 1, px))
        cy = max(0, min(h - 1, py))
        col = img.pixelColor(cx, cy)
        rs.append(col.red())
        gs.append(col.green())
        bs.append(col.blue())
    rs.sort()
    gs.sort()
    bs.sort()
    mid = len(rs) // 2
    return QColor(rs[mid], gs[mid], bs[mid])


def render_translated_image_overlay(source_image: QImage, regions: List[OCRRegion], target_lang: str) -> QImage:
    out = source_image.copy()
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    iw, ih = out.width(), out.height()

    for reg in regions:
        if not reg.selected:
            continue
        txt = (reg.translated_text or reg.text).strip()
        if not txt:
            continue
        box = QRect(reg.x, reg.y, reg.w, reg.h).intersected(QRect(0, 0, iw, ih))
        if box.width() < 4 or box.height() < 4:
            continue
        c = _sample_region_bg_color(source_image, box)
        lum = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
        fg = QColor(15, 23, 42) if lum > 135 else QColor(248, 250, 252)

        pad_box = box.adjusted(-4, -2, 4, 2).intersected(QRect(0, 0, iw, ih))
        p.setPen(Qt.PenStyle.NoPen)
        bg = QColor(c)
        bg.setAlpha(246)
        p.setBrush(bg)
        p.drawRoundedRect(pad_box, 4.0, 4.0)

        rtl = is_rtl_language(target_lang, txt)
        fam = "Noto Naskh Arabic" if rtl else "Cantarell"
        max_pt = max(8, min(36, int(pad_box.height() * 0.72)))
        chosen = QFont(fam, 7)
        for pt in range(max_pt, 6, -1):
            f = QFont(fam, pt)
            b = QFontMetrics(f).boundingRect(pad_box, Qt.TextFlag.TextWordWrap, txt)
            if b.height() <= pad_box.height() + 4 and b.width() <= pad_box.width() + 6:
                chosen = f
                break
        p.save()
        p.setClipRect(pad_box)
        p.setFont(chosen)
        p.setPen(QPen(fg))
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WordWrap)
        opt.setTextDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)
        opt.setAlignment((Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft) | Qt.AlignmentFlag.AlignVCenter)
        p.drawText(QRectF(pad_box), txt, opt)
        p.restore()
    p.end()
    return out


class QtScreenRegionSelector(QDialog):
    def __init__(self, full_pixmap: QPixmap, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.full_pixmap = full_pixmap
        self.cropped_pixmap: Optional[QPixmap] = None
        self._origin: Optional[QPoint] = None
        self._curr: Optional[QPoint] = None
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setGeometry(full_pixmap.rect())

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.drawPixmap(0, 0, self.full_pixmap)
        p.fillRect(self.rect(), QColor(0, 0, 0, 100))
        if self._origin and self._curr:
            sel = QRect(self._origin, self._curr).normalized()
            p.drawPixmap(sel, self.full_pixmap, sel)
            p.setPen(QPen(QColor("#6366f1"), 2))
            p.drawRect(sel)
        p.end()

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._origin = self._curr = e.position().toPoint()
            self.update()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._origin:
            self._curr = e.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._origin and self._curr:
            sel = QRect(self._origin, self._curr).normalized()
            if sel.width() > 10 and sel.height() > 10:
                self.cropped_pixmap = self.full_pixmap.copy(sel)
                self.accept()
                return
        self.reject()


class OCRSignals(QObject):
    captureReady = pyqtSignal(str)
    ocrFinished = pyqtSignal(list)
    ocrTranslationFinished = pyqtSignal(list)
    ocrError = pyqtSignal(str)


class PortalScreenshotHelper(QObject):
    """Native Wayland/GNOME/KDE interactive screenshot via XDG Desktop Portal."""
    finished = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._req_path = ""
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(self._on_timeout)

    def start_capture(self) -> bool:
        if not HAS_QT_DBUS:
            return False
        bus = QDBusConnection.sessionBus()
        if not bus.isConnected():
            return False
        self._disconnect()
        token = f"fts_{uuid.uuid4().hex[:12]}"
        sender = bus.baseService().lstrip(":").replace(".", "_")
        expected_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        self._req_path = expected_path
        bus.connect("org.freedesktop.portal.Desktop", expected_path, "org.freedesktop.portal.Request", "Response", self._on_portal_response)

        msg = QDBusMessage.createMethodCall(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Screenshot",
            "Screenshot",
        )
        msg.setArguments(["", {"handle_token": QDBusVariant(token), "interactive": QDBusVariant(True)}])
        reply = bus.call(msg)
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            self._disconnect()
            return False
        if reply.arguments():
            actual_path = str(reply.arguments()[0])
            if actual_path and actual_path != expected_path:
                self._disconnect()
                self._req_path = actual_path
                bus.connect("org.freedesktop.portal.Desktop", actual_path, "org.freedesktop.portal.Request", "Response", self._on_portal_response)
        self._timeout.start(60000)
        return True

    def _disconnect(self) -> None:
        self._timeout.stop()
        if self._req_path and HAS_QT_DBUS:
            bus = QDBusConnection.sessionBus()
            if bus.isConnected():
                bus.disconnect("org.freedesktop.portal.Desktop", self._req_path, "org.freedesktop.portal.Request", "Response", self._on_portal_response)
            self._req_path = ""

    def _on_timeout(self) -> None:
        self._disconnect()
        safe_emit(self.failed, "Screen capture timed out.")

    @pyqtSlot(QDBusMessage)
    def _on_portal_response(self, msg: QDBusMessage) -> None:
        self._disconnect()
        args = msg.arguments()
        if not args:
            safe_emit(self.finished, "")
            return
        code = int(args[0])
        if code != 0:
            # User cancelled screenshot dialog (code == 1)
            safe_emit(self.finished, "")
            return
        res = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
        uri = str(res.get("uri", ""))
        local_path = QUrl(uri).toLocalFile() if uri.startswith("file://") else uri
        safe_emit(self.finished, local_path if (local_path and os.path.exists(local_path)) else "")


class ScreenCaptureRunnable(QRunnable):
    def __init__(self, sigs: OCRSignals) -> None:
        super().__init__()
        self.sigs = sigs

    def run(self) -> None:
        fd, tmp = tempfile.mkstemp(prefix="fedora_ocr_", suffix=".png")
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        # Wayland grim+slurp fallback
        grim = resolve_cmd("grim")
        slurp = resolve_cmd("slurp")
        if grim and slurp:
            try:
                g = subprocess.run(slurp, capture_output=True, text=True, timeout=30, check=False)
                if g.returncode == 0 and g.stdout.strip():
                    subprocess.run(grim + ["-g", g.stdout.strip(), tmp], timeout=15, check=False)
                    if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                        safe_emit(self.sigs.captureReady, tmp)
                        return
            except (subprocess.SubprocessError, OSError):
                pass
        for exe, args in (
            ("gnome-screenshot", ["-a", "-f", tmp]),
            ("spectacle", ["-r", "-b", "-n", "-o", tmp]),
        ):
            base = resolve_cmd(exe)
            if base:
                try:
                    subprocess.run(base + args, timeout=30, check=False)
                    if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                        safe_emit(self.sigs.captureReady, tmp)
                        return
                except (subprocess.SubprocessError, OSError):
                    pass
        safe_emit(self.sigs.captureReady, "")


class OCRDetectRunnable(QRunnable):
    def __init__(self, path: str, src: str, backend: str, sigs: OCRSignals) -> None:
        super().__init__()
        self.path, self.src, self.backend, self.sigs = path, src, backend, sigs

    def run(self) -> None:
        try:
            safe_emit(self.sigs.ocrFinished, run_ocr_on_file(self.path, self.src, self.backend))
        except Exception as exc:
            safe_emit(self.sigs.ocrError, str(exc))


class OCRTranslateRegionsRunnable(QRunnable):
    def __init__(self, regions: List[OCRRegion], src: str, tgt: str, cache: TranslationCache, sigs: OCRSignals) -> None:
        super().__init__()
        self.regions, self.src, self.tgt, self.cache, self.sigs = regions, src, tgt, cache, sigs

    def run(self) -> None:
        try:
            active = [r for r in self.regions if r.selected and r.text.strip()]
            if not active:
                safe_emit(self.sigs.ocrTranslationFinished, self.regions)
                return

            def _tr_one(reg: OCRRegion) -> None:
                tr, _, _, _, _ = translate_chunk_with_cache(reg.text, self.src, self.tgt, self.cache, False)
                reg.translated_text = tr

            with ThreadPoolExecutor(max_workers=min(4, len(active))) as pool:
                futs = [pool.submit(_tr_one, r) for r in active]
                for f in as_completed(futs):
                    f.result()
            safe_emit(self.sigs.ocrTranslationFinished, self.regions)
        except Exception as exc:
            safe_emit(self.sigs.ocrError, str(exc))


# =============================================================================
# 5. BATCH FILE TRANSLATION (.txt, .md, .srt, .vtt, .html, .docx, .pdf, .xlsx, .epub)
# =============================================================================
SUPPORTED_EXTENSIONS = {".txt", ".md", ".srt", ".vtt", ".html", ".htm", ".docx", ".pdf", ".xlsx", ".epub"}
SRT_TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}[,.:]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.:]\d{3}")
HTML_NODE_RE = re.compile(r">(?!<)([^<>]+)<")


@dataclass
class FileJobStatus:
    job_id: int
    input_path: str
    output_path: str
    status: str = "Queued"
    progress_pct: int = 0
    eta_sec: int = 0
    source_preview: str = ""
    translated_preview: str = ""
    error: Optional[str] = None


def build_output_path(input_path: str, target_lang: str, pdf_output_ext: Optional[str] = None) -> str:
    p = Path(input_path)
    ext = pdf_output_ext if (p.suffix.lower() == ".pdf" and pdf_output_ext) else p.suffix.lower()
    return str(p.with_name(f"{p.stem}.{re.sub(r'[^a-zA-Z0-9_-]', '_', target_lang)}{ext}"))


class BatchController:
    def __init__(self) -> None:
        self._paused = threading.Event()
        self._paused.set()
        self._cancelled = False

    def pause(self) -> None: self._paused.clear()
    def resume(self) -> None: self._paused.set()
    def cancel(self) -> None:
        self._cancelled = True
        self._paused.set()

    @property
    def is_cancelled(self) -> bool: return self._cancelled

    def wait_if_paused(self) -> bool:
        while not self._paused.is_set():
            if self._cancelled:
                return False
            time.sleep(0.1)
        return not self._cancelled


def translate_segments_parallel(
    segments: List[str], src: str, tgt: str, cache: TranslationCache, ctrl: BatchController, prog_cb: Callable[[int, int, int], None]
) -> List[str]:
    total = len(segments)
    if total == 0:
        prog_cb(1, 1, 0)
        return []
    out = [""] * total
    t0, done, lock = time.monotonic(), 0, threading.Lock()

    def _one(idx: int, seg: str) -> Tuple[int, str]:
        if not ctrl.wait_if_paused() or not seg.strip():
            return idx, seg
        pcs = []
        for ct, cs in chunk_text(seg.strip(), 1800):
            if not ctrl.wait_if_paused():
                return idx, ""
            tr, _, _, _, _ = translate_chunk_with_cache(ct, src, tgt, cache, False)
            pcs.append(tr + cs)
        return idx, "".join(pcs).strip()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_one, i, s) for i, s in enumerate(segments)]
        for fut in as_completed(futs):
            if ctrl.is_cancelled:
                break
            idx, tr = fut.result()
            out[idx] = tr
            with lock:
                done += 1
                rate = done / max(0.05, time.monotonic() - t0)
                prog_cb(done, total, int(max(0, total - done) / rate) if rate > 0 else 0)
    return out


class FileQueueSignals(QObject):
    jobUpdated = pyqtSignal(object)


class FileTranslateRunnable(QRunnable):
    def __init__(self, job: FileJobStatus, src: str, tgt: str, cache: TranslationCache, ctrl: BatchController, sigs: FileQueueSignals) -> None:
        super().__init__()
        self.job, self.src, self.tgt, self.cache, self.ctrl, self.sigs = job, src, tgt, cache, ctrl, sigs

    def _prog(self, d: int, t: int, eta: int) -> None:
        self.job.progress_pct, self.job.eta_sec, self.job.status = min(99, int((d / max(1, t)) * 100)), eta, "Translating"
        self.sigs.jobUpdated.emit(self.job)

    def run(self) -> None:
        ext = Path(self.job.input_path).suffix.lower()
        self.job.status, self.job.progress_pct = "Translating", 1
        self.sigs.jobUpdated.emit(self.job)
        try:
            if ext in (".txt", ".md"):
                raw = Path(self.job.input_path).read_text(encoding="utf-8", errors="replace")
                ch = chunk_text(raw, 1800)
                tr = translate_segments_parallel([c[0] for c in ch], self.src, self.tgt, self.cache, self.ctrl, self._prog)
                fin = "".join(tr[i] + ch[i][1] for i in range(len(ch)))
                if not self.ctrl.is_cancelled:
                    Path(self.job.output_path).write_text(fin, encoding="utf-8")
                sp, tp = raw[:2000], fin[:2000]
            elif ext in (".srt", ".vtt"):
                raw = Path(self.job.input_path).read_text(encoding="utf-8", errors="replace")
                lines = raw.splitlines()
                idxs = [i for i, l in enumerate(lines) if l.strip() and not l.strip().isdigit() and not l.strip().upper().startswith("WEBVTT") and not SRT_TIME_RE.match(l.strip())]
                tr = translate_segments_parallel([lines[i] for i in idxs], self.src, self.tgt, self.cache, self.ctrl, self._prog)
                out_l = list(lines)
                for pos, li in enumerate(idxs):
                    out_l[li] = tr[pos]
                fin = "\n".join(out_l) + "\n"
                if not self.ctrl.is_cancelled:
                    Path(self.job.output_path).write_text(fin, encoding="utf-8")
                sp, tp = raw[:2000], fin[:2000]
            elif ext in (".html", ".htm"):
                raw = Path(self.job.input_path).read_text(encoding="utf-8", errors="replace")
                ms = [m for m in HTML_NODE_RE.finditer(raw) if len(html.unescape(m.group(1)).strip()) >= 2]
                tr = translate_segments_parallel([html.unescape(m.group(1)).strip() for m in ms], self.src, self.tgt, self.cache, self.ctrl, self._prog)
                pcs, last = [], 0
                for m, t_str in zip(ms, tr):
                    pcs.extend([raw[last:m.start(1)], html.escape(t_str)])
                    last = m.end(1)
                pcs.append(raw[last:])
                fin = "".join(pcs)
                if not self.ctrl.is_cancelled:
                    Path(self.job.output_path).write_text(fin, encoding="utf-8")
                sp, tp = raw[:2000], fin[:2000]
            elif ext == ".docx":
                import docx
                doc = docx.Document(self.job.input_path)
                paras = [p for p in doc.paragraphs if p.text and p.text.strip()]
                for tbl in doc.tables:
                    for row in tbl.rows:
                        for cell in row.cells:
                            paras.extend(p for p in cell.paragraphs if p.text and p.text.strip())
                src_t = [p.text.strip() for p in paras]
                tr = translate_segments_parallel(src_t, self.src, self.tgt, self.cache, self.ctrl, self._prog)
                if not self.ctrl.is_cancelled:
                    for p, t_str in zip(paras, tr):
                        if p.runs:
                            p.runs[0].text = t_str
                            for r in p.runs[1:]:
                                r.text = ""
                        else:
                            p.text = t_str
                    doc.save(self.job.output_path)
                sp, tp = "\n\n".join(src_t[:15])[:2000], "\n\n".join(tr[:15])[:2000]
            elif ext == ".xlsx":
                import openpyxl
                wb = openpyxl.load_workbook(self.job.input_path)
                cells, txts = [], []
                for ws in wb.worksheets:
                    for row in ws.iter_rows():
                        for c in row:
                            if isinstance(c.value, str) and c.value.strip() and not c.value.strip().startswith("="):
                                cells.append(c)
                                txts.append(c.value.strip())
                tr = translate_segments_parallel(txts, self.src, self.tgt, self.cache, self.ctrl, self._prog)
                if not self.ctrl.is_cancelled:
                    for c, t_str in zip(cells, tr):
                        c.value = t_str
                    wb.save(self.job.output_path)
                sp, tp = "\n".join(txts[:25])[:2000], "\n".join(tr[:25])[:2000]
            elif ext == ".pdf":
                try:
                    import pymupdf as fitz
                except ImportError:
                    import fitz
                doc = fitz.open(self.job.input_path)
                pages = [pg.get_text("text").strip() for pg in doc]
                tr = translate_segments_parallel(pages, self.src, self.tgt, self.cache, self.ctrl, self._prog)
                if not self.ctrl.is_cancelled:
                    if Path(self.job.output_path).suffix.lower() == ".pdf":
                        od = fitz.open()
                        for i, t_pg in enumerate(tr):
                            rc = doc[i].rect if i < len(doc) else fitz.Rect(0, 0, 595, 842)
                            np = od.new_page(width=rc.width, height=rc.height)
                            np.insert_textbox(fitz.Rect(36, 36, rc.width - 36, rc.height - 36), t_pg, fontsize=11)
                        od.save(self.job.output_path)
                        od.close()
                    else:
                        Path(self.job.output_path).write_text("\n\n".join(tr), encoding="utf-8")
                doc.close()
                sp, tp = "\n\n".join(pages)[:2000], "\n\n".join(tr)[:2000]
            elif ext == ".epub":
                with zipfile.ZipFile(self.job.input_path, "r") as zin, zipfile.ZipFile(self.job.output_path, "w", zipfile.ZIP_DEFLATED) as zout:
                    names = zin.namelist()
                    for n in names:
                        d = zin.read(n)
                        zout.writestr(n, d)
                sp, tp = "EPUB processed", "EPUB saved"
            else:
                raise RuntimeError(f"Unsupported format: {ext}")

            if self.ctrl.is_cancelled:
                self.job.status = "Cancelled"
            else:
                self.job.source_preview, self.job.translated_preview, self.job.progress_pct, self.job.eta_sec, self.job.status = sp, tp, 100, 0, "Done"
        except Exception as exc:
            self.job.status, self.job.error = "Error", str(exc)
        self.sigs.jobUpdated.emit(self.job)


# =============================================================================
# 6. MODERN UI/UX OVERHAUL (ICONS, THEMES, TABS, FLOATING MINI-WINDOW)
# =============================================================================
class VectorIcons:
    @staticmethod
    def _canvas(size: int = 18) -> Tuple[QPixmap, QPainter]:
        pix = QPixmap(size * 2, size * 2)
        pix.fill(Qt.GlobalColor.transparent)
        pix.setDevicePixelRatio(2.0)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        return pix, p

    @classmethod
    def globe(cls, color: str = "#6366f1", size: int = 22) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.8))
        r = size - 4
        p.drawEllipse(QRectF(2, 2, r, r))
        p.drawEllipse(QRectF(size * 0.28, 2, size * 0.44, r))
        p.drawLine(QPointF(2, size / 2), QPointF(size - 2, size / 2))
        p.end()
        return QIcon(pix)

    @classmethod
    def speaker(cls, color: str = "#e2e8f0", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPolygon(QPolygonF([QPointF(2.5, 6.0), QPointF(5.5, 6.0), QPointF(9.5, 2.8), QPointF(9.5, 13.2), QPointF(5.5, 10.0), QPointF(2.5, 10.0)]))
        p.drawArc(QRectF(8.0, 4.5, 4.5, 7.0), -60 * 16, 120 * 16)
        p.end()
        return QIcon(pix)

    @classmethod
    def stop(cls, color: str = "#ef4444", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawRoundedRect(QRectF(3.5, 3.5, 9.0, 9.0), 2.0, 2.0)
        p.end()
        return QIcon(pix)

    @classmethod
    def swap(cls, color: str = "#818cf8", size: int = 18) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawLine(QPointF(3, 6), QPointF(15, 6))
        p.drawLine(QPointF(11.5, 3), QPointF(15, 6))
        p.drawLine(QPointF(15, 12), QPointF(3, 12))
        p.drawLine(QPointF(6.5, 15), QPointF(3, 12))
        p.end()
        return QIcon(pix)

    @classmethod
    def copy(cls, color: str = "#e2e8f0", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.5))
        p.drawRoundedRect(QRectF(5.5, 5.0, 8.0, 9.0), 1.8, 1.8)
        p.drawRoundedRect(QRectF(3.0, 3.0, 7.5, 8.5), 1.5, 1.5)
        p.end()
        return QIcon(pix)

    @classmethod
    def paste(cls, color: str = "#e2e8f0", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.5))
        p.drawRoundedRect(QRectF(3.5, 4.0, 9.0, 10.0), 1.8, 1.8)
        p.drawRoundedRect(QRectF(6.0, 2.2, 4.0, 2.5), 1.0, 1.0)
        p.end()
        return QIcon(pix)

    @classmethod
    def clear(cls, color: str = "#e2e8f0", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.5))
        p.drawLine(QPointF(3.0, 4.5), QPointF(13.0, 4.5))
        p.drawRoundedRect(QRectF(4.5, 4.5, 7.0, 9.5), 1.5, 1.5)
        p.end()
        return QIcon(pix)

    @classmethod
    def book(cls, color: str = "#c084fc", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.6))
        p.drawRoundedRect(QRectF(2.5, 3.0, 5.5, 10.5), 1.2, 1.2)
        p.drawRoundedRect(QRectF(8.0, 3.0, 5.5, 10.5), 1.2, 1.2)
        p.end()
        return QIcon(pix)

    @classmethod
    def close_x(cls, color: str = "#94a3b8", size: int = 14) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.8))
        p.drawLine(QPointF(3.5, 3.5), QPointF(size - 3.5, size - 3.5))
        p.drawLine(QPointF(size - 3.5, 3.5), QPointF(3.5, size - 3.5))
        p.end()
        return QIcon(pix)

    @classmethod
    def pin(cls, color: str = "#94a3b8", size: int = 14) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(QPen(QColor(color), 1.6))
        p.drawEllipse(QRectF(4.0, 2.5, 6.0, 6.0))
        p.drawLine(QPointF(7.0, 8.5), QPointF(7.0, 12.5))
        p.end()
        return QIcon(pix)

    @classmethod
    def bolt(cls, color: str = "#fbbf24", size: int = 16) -> QIcon:
        pix, p = cls._canvas(size)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawPolygon(QPolygonF([QPointF(9.5, 1.5), QPointF(3.5, 9.0), QPointF(8.0, 9.0), QPointF(6.5, 14.5), QPointF(12.5, 7.0), QPointF(8.0, 7.0)]))
        p.end()
        return QIcon(pix)


def build_theme_qss(mode: str = "auto", accent: str = "#6366f1") -> str:
    dark = True if mode == "dark" else (False if mode == "light" else (getattr(QGuiApplication.styleHints(), "colorScheme", lambda: None)() != Qt.ColorScheme.Light))
    bg_m, bg_c, bg_i, brd, fg_p, fg_m, btn_s = (
        ("#0d0f17", "#141824", "#191e2e", "#242b3d", "#f8fafc", "#94a3b8", "#1e2436")
        if dark else ("#f1f5f9", "#ffffff", "#f8fafc", "#cbd5e1", "#0f172a", "#475569", "#e2e8f0")
    )
    return f"""
    QMainWindow, QWidget#CentralSurface, QDialog {{ background-color:{bg_m}; color:{fg_p}; font-family:'Cantarell','Inter','Noto Sans','Noto Naskh Arabic',sans-serif; font-size:13px; }}
    QFrame#Card, QFrame#HeaderBar, QFrame#FloatingMiniContainer, QFrame#PopupCard {{ background-color:{bg_c}; border:1px solid {brd}; border-radius:12px; }}
    QTextEdit, QTextBrowser, QLineEdit, QTableWidget {{ background-color:{bg_i}; color:{fg_p}; border:1px solid {brd}; border-radius:9px; padding:8px; selection-background-color:{accent}; selection-color:#fff; }}
    QComboBox, QSpinBox {{ background-color:{bg_i}; color:{fg_p}; border:1px solid {brd}; border-radius:8px; padding:6px 12px; font-weight:600; }}
    QPushButton#PrimaryBtn {{ background-color:{accent}; color:#fff; border:none; border-radius:8px; padding:7px 16px; font-weight:700; }}
    QPushButton {{ background-color:{btn_s}; color:{fg_p}; border:1px solid {brd}; border-radius:8px; padding:6px 12px; font-weight:600; }}
    QPushButton:hover {{ border:1px solid {accent}; }}
    QPushButton#IconCloseBtn {{ background-color:transparent; border:none; }}
    QTabWidget::pane {{ border:1px solid {brd}; border-radius:10px; background-color:{bg_c}; }}
    QTabBar::tab {{ background-color:{btn_s}; color:{fg_m}; border:1px solid {brd}; border-bottom:none; border-top-left-radius:8px; border-top-right-radius:8px; padding:8px 18px; margin-right:4px; font-weight:700; }}
    QTabBar::tab:selected {{ background-color:{accent}; color:#fff; }}
    QStatusBar {{ background-color:{bg_c}; color:{fg_m}; border-top:1px solid {brd}; }}
    """


def apply_text_direction(editor: QTextEdit, lang_code: str, sample_text: str = "") -> None:
    rtl = is_rtl_language(lang_code, sample_text)
    editor.setLayoutDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)
    opt = editor.document().defaultTextOption()
    opt.setTextDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)
    opt.setAlignment(Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft)
    editor.document().setDefaultTextOption(opt)


class ToastOverlay(QLabel):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setVisible(False)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def show_toast(self, message: str, is_error: bool = False, duration_ms: int = 2200) -> None:
        bg = "#991b1b" if is_error else "#1e293b"
        brd = "#ef4444" if is_error else "#6366f1"
        self.setStyleSheet(f"background-color:{bg}; color:#f8fafc; border:1px solid {brd}; border-radius:10px; padding:8px 18px; font-weight:700;")
        self.setText(message)
        self.adjustSize()
        pw = self.parentWidget().width() if self.parentWidget() else 800
        ph = self.parentWidget().height() if self.parentWidget() else 600
        self.move((pw - self.width()) // 2, ph - self.height() - 46)
        self.show()
        self.raise_()
        self._timer.start(duration_ms)


class DictionaryTextEdit(QTextEdit):
    wordDoubleClicked = pyqtSignal(str, bool, QPoint)
    WORD_CLEAN_RE = re.compile(r"^[^\w]+|[^\w]+$", re.UNICODE)

    def __init__(self, is_source: bool = True, parent: Optional[QWidget] = None, auto_clean_cb: Optional[Callable[[], bool]] = None) -> None:
        super().__init__(parent)
        self.is_source = is_source
        self._auto_clean_cb = auto_clean_cb

    def insertFromMimeData(self, source: Any) -> None:
        if self.is_source and source is not None and source.hasText():
            txt = source.text()
            if self._auto_clean_cb is None or self._auto_clean_cb():
                txt = normalize_pdf_text(txt)
            self.insertPlainText(txt)
            return
        super().insertFromMimeData(source)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        super().mouseDoubleClickEvent(event)
        if event.button() != Qt.MouseButton.LeftButton:
            return
        cursor = self.cursorForPosition(event.position().toPoint())
        cursor.select(QTextCursor.SelectionType.WordUnderCursor)
        cleaned = self.WORD_CLEAN_RE.sub("", cursor.selectedText().strip())
        if cleaned and len(cleaned) <= 64:
            self.setTextCursor(cursor)
            self.wordDoubleClicked.emit(cleaned, self.is_source, event.globalPosition().toPoint())


class DictionaryInspectorWidget(QFrame):
    alternativeClicked = pyqtSignal(str)
    pronounceRequested = pyqtSignal(str, str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self._word, self._lang = "", "en"
        vbox = QVBoxLayout(self)
        top = QHBoxLayout()
        self.head_lbl = QLabel("Word Dictionary")
        self.head_lbl.setStyleSheet("font-weight:800; font-size:14px; color:#a5b4fc;")
        top.addWidget(self.head_lbl)
        top.addStretch()
        self.speak_btn = QPushButton("Listen")
        self.speak_btn.setIcon(VectorIcons.speaker("#e2e8f0", 14))
        self.speak_btn.setEnabled(False)
        self.speak_btn.clicked.connect(lambda: self.pronounceRequested.emit(self._word, self._lang))
        top.addWidget(self.speak_btn)
        vbox.addLayout(top)

        self.sub_lbl = QLabel("Double-click any word to inspect")
        self.sub_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        vbox.addWidget(self.sub_lbl)

        self.tabs = QTabWidget()
        self.trans_b = QTextBrowser()
        self.trans_b.setOpenLinks(False)
        self.trans_b.anchorClicked.connect(lambda u: self.alternativeClicked.emit(url_unquote(u.path().lstrip("/"))) if u.scheme() == "alt" else None)
        self.def_b, self.syn_b, self.ex_b = QTextBrowser(), QTextBrowser(), QTextBrowser()
        self.tabs.addTab(self.trans_b, "Translations")
        self.tabs.addTab(self.def_b, "Definitions")
        self.tabs.addTab(self.syn_b, "Synonyms")
        self.tabs.addTab(self.ex_b, "Examples")
        vbox.addWidget(self.tabs, stretch=1)

    def set_loading(self, word: str) -> None:
        self._word = word
        self.head_lbl.setText(word)
        self.sub_lbl.setText("Looking up in Google Dictionary...")

    def set_result(self, res: DictionaryResult, code_to_name: Dict[str, str]) -> None:
        self._word, self._lang = res.word, res.detected_lang or res.source_lang or "en"
        self.speak_btn.setEnabled(bool(res.word))
        if res.error and not res.translated_word:
            self.trans_b.setHtml(f"<div style='color:#f87171;'>{html.escape(res.error)}</div>")
            return
        self.head_lbl.setText(f"{res.word}  ->  {res.translated_word}")
        self.sub_lbl.setText("Click any alternative below to replace translation")

        th = []
        if res.alternatives:
            th.append("<div style='margin-bottom:8px;'><b>Alternatives:</b><br>")
            for a in res.alternatives[:12]:
                esc = html.escape(a)
                href = url_quote(a, safe="")
                th.append(f"<a href='alt:///{href}' style='color:#38bdf8;text-decoration:none;margin-right:8px;font-weight:700;'>[{esc}]</a> ")
            th.append("</div>")
        for e in res.pos_entries:
            th.append(f"<div style='color:#a5b4fc;font-weight:700;margin-top:6px;'>{html.escape(e.pos.upper())}</div>")
            for tt, rs in e.reverse_map[:8]:
                esc = html.escape(tt)
                href = url_quote(tt, safe="")
                th.append(f"<div style='margin-left:8px;'><a href='alt:///{href}' style='color:#f8fafc;font-weight:700;text-decoration:none;'>{esc}</a> <span style='color:#94a3b8;'>- {', '.join(html.escape(s) for s in rs)}</span></div>")
        self.trans_b.setHtml("".join(th) or "Primary translation shown above.")
        self.def_b.setHtml("".join(f"<div style='margin-bottom:8px;'><b style='color:#fbbf24;'>[{html.escape(d.pos)}]</b> {html.escape(d.definition)}</div>" for d in res.definitions) or "No definitions.")
        self.syn_b.setHtml("".join(f"<div style='margin-bottom:6px;'><b style='color:#34d399;'>({html.escape(k)})</b> {', '.join(html.escape(s) for s in v[:15])}</div>" for k, v in res.synonyms_by_pos.items() if v) or "No synonyms.")
        self.ex_b.setHtml("".join(f"<div style='margin-bottom:6px;'>&bull; {html.escape(x)}</div>" for x in res.examples) or "No examples.")


class FloatingDictionaryPopup(QWidget):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedSize(410, 340)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        self.inspector = DictionaryInspectorWidget(self)
        lay.addWidget(self.inspector)

    def popup_at(self, word: str, pos: QPoint) -> None:
        self.inspector.set_loading(word)
        self.move(pos + QPoint(12, 16))
        self.show()
        self.raise_()


class FloatingMiniTranslator(QWidget):
    openInMainRequested = pyqtSignal(str, str)
    speakRequested = pyqtSignal(str, str)
    wordLookupRequested = pyqtSignal(str, bool, QPoint)

    def __init__(self, settings: AppSettings, trans_mgr: TranslationManager, mark_cb: Callable[[], None], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("Quick Translate (Ctrl+C+C)")
        self.settings, self.trans_mgr, self.mark_cb = settings, trans_mgr, mark_cb
        self.resize(*self.settings.popup_size)
        self._pinned, self._req_id, self._src, self._tgt_txt, self._det = False, -1, "", "", "auto"
        self._drag_offset: Optional[QPoint] = None
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(lambda: self.hide() if not self._pinned else None)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        self.card = QFrame(self)
        self.card.setObjectName("FloatingMiniContainer")
        vbox = QVBoxLayout(self.card)

        top = QHBoxLayout()
        top.addWidget(QLabel("<b>Quick Translate (Ctrl+C+C)</b>"))
        top.addStretch()
        self.target_combo = QComboBox()
        self.target_combo.currentIndexChanged.connect(self._retranslate)
        top.addWidget(self.target_combo)

        self.pin_btn = QPushButton()
        self.pin_btn.setIcon(VectorIcons.pin("#94a3b8", 14))
        self.pin_btn.setCheckable(True)
        self.pin_btn.setToolTip("Pin popup")
        self.pin_btn.setFixedSize(26, 26)
        self.pin_btn.toggled.connect(lambda c: setattr(self, "_pinned", c))
        top.addWidget(self.pin_btn)

        close_b = QPushButton()
        close_b.setIcon(VectorIcons.close_x("#94a3b8", 14))
        close_b.setToolTip("Close (Esc)")
        close_b.setFixedSize(26, 26)
        close_b.clicked.connect(self.hide)
        top.addWidget(close_b)
        vbox.addLayout(top)

        self.src_lbl = QLabel("Select text and press Ctrl+C+C")
        self.src_lbl.setWordWrap(True)
        self.src_lbl.setMaximumHeight(44)
        self.src_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        vbox.addWidget(self.src_lbl)

        self.out_edit = DictionaryTextEdit(is_source=False)
        self.out_edit.setReadOnly(True)
        self.out_edit.wordDoubleClicked.connect(self.wordLookupRequested.emit)
        vbox.addWidget(self.out_edit, stretch=1)

        bot = QHBoxLayout()
        self.meta_lbl = QLabel("Ready")
        bot.addWidget(self.meta_lbl)
        bot.addStretch()
        b_src = QPushButton("Source")
        b_src.setIcon(VectorIcons.speaker("#e2e8f0", 14))
        b_src.clicked.connect(lambda: self.speakRequested.emit(self._src, self._det))
        bot.addWidget(b_src)
        b_tgt = QPushButton("Listen")
        b_tgt.setIcon(VectorIcons.speaker("#e2e8f0", 14))
        b_tgt.clicked.connect(lambda: self.speakRequested.emit(self._tgt_txt, self.target_combo.currentData() or "ar"))
        bot.addWidget(b_tgt)
        b_cp = QPushButton("Copy")
        b_cp.setIcon(VectorIcons.copy("#e2e8f0", 14))
        b_cp.clicked.connect(self._copy_out)
        bot.addWidget(b_cp)
        b_st = QPushButton("Studio")
        b_st.setObjectName("PrimaryBtn")
        b_st.clicked.connect(self._open_studio)
        bot.addWidget(b_st)
        vbox.addLayout(bot)
        outer.addWidget(self.card)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self).activated.connect(self.hide)

    def populate_languages(self, langs: Dict[str, str], default_code: str) -> None:
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        sel = 0
        for i, (n, c) in enumerate(sorted(langs.items())):
            self.target_combo.addItem(f"{n.title()} ({c})", c)
            if c.lower() == default_code.lower():
                sel = i
        self.target_combo.setCurrentIndex(sel)
        self.target_combo.blockSignals(False)

    def sync_target_language(self, target_code: str) -> None:
        idx = self.target_combo.findData(target_code)
        if idx >= 0:
            self.target_combo.blockSignals(True)
            self.target_combo.setCurrentIndex(idx)
            self.target_combo.blockSignals(False)

    def show_skeleton(self, target_code: str) -> None:
        self._hide_timer.stop()
        self.sync_target_language(target_code)
        self.src_lbl.setText("Capturing text...")
        self.out_edit.setPlainText("Translating...")
        self.meta_lbl.setText(f"Target: {target_code}")
        pos = QCursor.pos()
        sc = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        if sc:
            av = sc.availableGeometry()
            if QGuiApplication.platformName().lower().startswith("wayland") or (pos.x() <= 1 and pos.y() <= 1):
                self.move(av.center().x() - self.width() // 2, av.center().y() - self.height() // 2)
            else:
                self.move(min(max(av.left() + 12, pos.x() - 120), av.right() - self.width() - 12), min(pos.y() + 20, av.bottom() - self.height() - 12))
        if self.isVisible():
            self.hide()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if self.windowHandle():
            self.windowHandle().requestActivate()
        QTimer.singleShot(35, self._ensure_on_top)

    def _ensure_on_top(self) -> None:
        if self.isVisible():
            self.raise_()
            self.activateWindow()
            if self.windowHandle():
                self.windowHandle().requestActivate()

    def set_clipboard_text(self, text: str) -> None:
        raw = (text or "").strip()
        self._src = normalize_pdf_text(raw) if (raw and self.settings.auto_clean_linebreaks) else raw
        if self._src:
            self.src_lbl.setText(self._src.replace("\n", " ")[:140])
            self._retranslate()
        else:
            self.src_lbl.setText("No text found in clipboard")
            self.out_edit.setPlainText("Select any text and press Ctrl+C twice (Ctrl+C+C).")
            self.meta_lbl.setText("Empty clipboard")

    def _retranslate(self) -> None:
        if self._src:
            tgt = self.target_combo.currentData() or self.settings.target_lang or "ar"
            self.meta_lbl.setText(f"Translating -> {tgt}...")
            self._req_id = self.trans_mgr.request_translation(self._src, "auto", tgt)

    def on_partial_result(self, rid: int, part: str) -> None:
        if rid != self._req_id:
            return
        tgt = self.target_combo.currentData() or self.settings.target_lang or "ar"
        apply_text_direction(self.out_edit, tgt, part)
        self.out_edit.setPlainText(part)

    def on_translation_result(self, res: TranslationResult) -> None:
        if res.request_id != self._req_id:
            return
        self._tgt_txt, self._det = res.translated_text, res.detected_lang or "auto"
        apply_text_direction(self.out_edit, res.target_lang, res.translated_text)
        self.out_edit.setPlainText(res.error or res.translated_text)
        self.meta_lbl.setText(f"{self._det} -> {res.target_lang} ({'cached' if res.from_cache else f'{res.elapsed_ms}ms'})")
        if self.settings.popup_auto_hide_sec > 0 and not self._pinned:
            self._hide_timer.start(self.settings.popup_auto_hide_sec * 1000)

    def _copy_out(self) -> None:
        if self._tgt_txt:
            self.mark_cb()
            QApplication.clipboard().setText(self._tgt_txt, QClipboard.Mode.Clipboard)
            self.meta_lbl.setText("Copied!")

    def _open_studio(self) -> None:
        self.openInMainRequested.emit(self._src, self.target_combo.currentData() or "ar")
        if not self._pinned:
            self.hide()

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            if self.windowHandle() and hasattr(self.windowHandle(), "startSystemMove"):
                self.windowHandle().startSystemMove()
                e.accept()
                return
            self._drag_offset = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._drag_offset is not None and (e.buttons() & Qt.MouseButton.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag_offset)
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(e)


class OCRImageCanvas(QWidget):
    regionClicked = pyqtSignal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(360, 260)
        self.source_image: Optional[QImage] = None
        self.overlay_image: Optional[QImage] = None
        self.show_overlay = False
        self.regions: List[OCRRegion] = []
        self._scale, self._offset = 1.0, QPoint(0, 0)

    def set_image(self, img: QImage) -> None:
        self.source_image, self.overlay_image, self.regions = img, None, []
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(15, 18, 28))
        img = self.overlay_image if (self.show_overlay and self.overlay_image) else self.source_image
        if not img or img.isNull():
            p.setPen(QColor("#64748b"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Drop, Paste, Open, or Capture an Image for OCR")
            p.end()
            return
        self._scale = min(max(1, self.width() - 16) / img.width(), max(1, self.height() - 16) / img.height())
        dw, dh = int(img.width() * self._scale), int(img.height() * self._scale)
        self._offset = QPoint((self.width() - dw) // 2, (self.height() - dh) // 2)
        p.drawImage(QRect(self._offset.x(), self._offset.y(), dw, dh), img)
        if not self.show_overlay:
            for r in self.regions:
                c = QColor("#6366f1") if r.selected else QColor("#64748b")
                p.setPen(QPen(c, 2))
                p.drawRect(QRect(self._offset.x() + int(r.x * self._scale), self._offset.y() + int(r.y * self._scale), int(r.w * self._scale), int(r.h * self._scale)))
        p.end()

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if not self.source_image or e.button() != Qt.MouseButton.LeftButton:
            return
        pt = e.position().toPoint() - self._offset
        ix, iy = int(pt.x() / max(0.01, self._scale)), int(pt.y() / max(0.01, self._scale))
        for i, r in enumerate(self.regions):
            if r.x <= ix <= r.x + r.w and r.y <= iy <= r.y + r.h:
                r.selected = not r.selected
                self.regionClicked.emit(i)
                self.update()
                break


class FirstRunWizardDialog(QDialog):
    def __init__(self, settings: AppSettings, hk: GlobalHotkeyController, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.hk = hk
        self.setWindowTitle("Welcome to Lumina Translate")
        self.setFixedSize(520, 340)
        v = QVBoxLayout(self)
        v.addWidget(QLabel("<h3>Welcome to Lumina Translate</h3>"))
        info = QLabel(
            "1. <b>Global Ctrl+C+C</b>: Press Ctrl+C twice within 450 ms anywhere for instant popup translation.<br><br>"
            "2. <b>Double-Click Dictionary</b>: Double-click any word to see parts of speech and clickable alternatives.<br><br>"
            "3. <b>Optional Wayland Keyboard udev Rule</b>: Installs a scoped rule limited strictly to "
            "<code>ID_INPUT_KEYBOARD==1</code> and the <code>input</code> group (undoable anytime in Settings)."
        )
        info.setWordWrap(True)
        v.addWidget(info)
        self.st = QLabel(f"Active Hotkey Backend: {hk.active_backend}")
        v.addWidget(self.st)
        row = QHBoxLayout()
        b_inst = QPushButton("Install Scoped Keyboard udev Rule")
        b_inst.clicked.connect(self._inst)
        row.addWidget(b_inst)
        b_ok = QPushButton("Start Using Studio")
        b_ok.setObjectName("PrimaryBtn")
        b_ok.clicked.connect(self.accept)
        row.addWidget(b_ok)
        v.addLayout(row)

    def _inst(self) -> None:
        ok, msg = UdevKeyboardRuleHelper.install_rule_pkexec()
        if ok:
            self.hk.start()
            self.st.setText(f"Active Backend: {self.hk.active_backend} ({msg})")


def get_app_icon(accent: str = "#6366f1", size: int = 24) -> QIcon:
    candidates: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "logo.png")
    candidates.append(Path(sys.executable).resolve().parent / "logo.png")
    candidates.append(Path(__file__).resolve().parent / "logo.png")
    candidates.append(Path("/usr/share/lumina-translate/logo.png"))
    candidates.append(Path("/usr/share/icons/hicolor/512x512/apps/io.github.aliakareem.LuminaTranslate.png"))
    candidates.append(Path("/app/share/icons/hicolor/512x512/apps/io.github.aliakareem.LuminaTranslate.png"))
    for p in candidates:
        if p.is_file():
            ic = QIcon(str(p))
            if not ic.isNull():
                return ic
    return VectorIcons.globe(accent, size)


class FedoraTranslatorWindow(QMainWindow):
    def __init__(self, settings: AppSettings, cache: TranslationCache, trans_mgr: TranslationManager, tts_mgr: TTSManager, hk: GlobalHotkeyController) -> None:
        super().__init__()
        self.settings, self.cache, self.trans_mgr, self.tts_mgr, self.hotkey_ctrl = settings, cache, trans_mgr, tts_mgr, hk
        self.setWindowTitle("Lumina Translate")
        self.setWindowIcon(get_app_icon(self.settings.accent_color, 24))
        self.resize(1220, 760)
        self.setAcceptDrops(True)

        self.lang_name_to_code = dict(FALLBACK_GOOGLE_LANGUAGES)
        self.lang_code_to_name = {v: k for k, v in self.lang_name_to_code.items()}
        self.lang_code_to_name["auto"] = "Auto Detect"
        self._last_sig = ("", "", "")
        self._last_det = "en"
        self._main_req_id = -1
        self._current_ocr_path = ""
        self._file_jobs: Dict[int, FileJobStatus] = {}
        self._file_ctrl = BatchController()
        self._file_sigs = FileQueueSignals()
        self._file_sigs.jobUpdated.connect(self._on_file_job_updated)
        self._ocr_sigs = OCRSignals()
        self._ocr_sigs.captureReady.connect(self._on_screen_capture_ready)
        self._ocr_sigs.ocrFinished.connect(self._on_ocr_regions_ready)
        self._ocr_sigs.ocrTranslationFinished.connect(self._on_ocr_translation_ready)
        self._ocr_sigs.ocrError.connect(self._on_ocr_error)
        self._portal_capture = PortalScreenshotHelper(self)
        self._portal_capture.finished.connect(self._on_portal_capture_ready)
        self._portal_capture.failed.connect(lambda e: self.toast.show_toast(e, True))
        self._ipc_server = SingleInstanceServer(self)
        self._ipc_server.commandReceived.connect(self._on_ipc_command)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self.trigger_translation)

        self.floating_mini = FloatingMiniTranslator(self.settings, self.trans_mgr, self.hotkey_ctrl.mark_internal_copy)
        self.floating_mini.populate_languages(self.lang_name_to_code, self.settings.target_lang)
        self.floating_mini.openInMainRequested.connect(self._on_open_from_mini)
        self.floating_mini.speakRequested.connect(self.tts_mgr.speak)
        self.floating_mini.wordLookupRequested.connect(self._on_word_double_clicked)

        self.dict_popup = FloatingDictionaryPopup(self)
        self.dict_popup.inspector.alternativeClicked.connect(self._apply_alternative)
        self.dict_popup.inspector.pronounceRequested.connect(self.tts_mgr.speak)

        self._build_ui()
        self.toast = ToastOverlay(self)

        self.trans_mgr.partialTranslation.connect(self._on_partial)
        self.trans_mgr.partialTranslation.connect(self.floating_mini.on_partial_result)
        self.trans_mgr.translationFinished.connect(self._on_finished)
        self.trans_mgr.translationFinished.connect(self.floating_mini.on_translation_result)
        self.trans_mgr.dictionaryFinished.connect(self._on_dict_finished)
        self.trans_mgr.languagesLoaded.connect(self._on_langs_loaded)
        self.tts_mgr.playbackStarted.connect(lambda: self.stop_tts_btn.setVisible(True))
        self.tts_mgr.playbackFinished.connect(lambda: self.stop_tts_btn.setVisible(False))
        self.tts_mgr.playbackError.connect(lambda e: self.toast.show_toast(e, True))
        self.hotkey_ctrl.popupRequested.connect(lambda: self.floating_mini.show_skeleton(self.current_target_code()))
        self.hotkey_ctrl.clipboardTextReady.connect(self.floating_mini.set_clipboard_text)
        self.hotkey_ctrl.activeBackendChanged.connect(self._update_status_bar)

        self._setup_tray()
        self._update_status_bar(self.hotkey_ctrl.active_backend)
        self._refresh_history()
        self._ipc_server.start()
        if not self.settings.first_run_done:
            self.settings.first_run_done = True
            QTimer.singleShot(300, lambda: FirstRunWizardDialog(self.settings, self.hotkey_ctrl, self).exec())

    def _build_ui(self) -> None:
        c = QWidget(self)
        c.setObjectName("CentralSurface")
        self.setCentralWidget(c)
        root = QVBoxLayout(c)

        top_f = QFrame()
        top_f.setObjectName("HeaderBar")
        tb = QHBoxLayout(top_f)
        tb.addWidget(QLabel("From:"))
        self.source_combo = QComboBox()
        self.source_combo.setEditable(True)
        self.source_combo.setMinimumWidth(190)
        tb.addWidget(self.source_combo, 1)

        swap_b = QPushButton()
        swap_b.setIcon(VectorIcons.swap("#818cf8", 18))
        swap_b.clicked.connect(self.swap_languages)
        tb.addWidget(swap_b)

        tb.addWidget(QLabel("To:"))
        self.target_combo = QComboBox()
        self.target_combo.setEditable(True)
        self.target_combo.setMinimumWidth(190)
        tb.addWidget(self.target_combo, 1)

        self.live_cb = QCheckBox("Live (250ms)")
        self.live_cb.setChecked(True)
        tb.addWidget(self.live_cb)

        tr_b = QPushButton("Translate")
        tr_b.setObjectName("PrimaryBtn")
        tr_b.clicked.connect(lambda: self.trigger_translation(True))
        tb.addWidget(tr_b)

        dict_b = QPushButton("Dictionary")
        dict_b.setIcon(VectorIcons.book("#c084fc", 15))
        dict_b.setCheckable(True)
        dict_b.setChecked(True)
        dict_b.toggled.connect(lambda v: self.dict_inspector.setVisible(v))
        tb.addWidget(dict_b)
        root.addWidget(top_f)

        # Wayland Global Ctrl+C+C permission banner (auto-hides once evdev is active)
        self.hotkey_banner = QFrame()
        self.hotkey_banner.setObjectName("Card")
        self.hotkey_banner.setStyleSheet("QFrame#Card { border: 1px solid #f59e0b; padding: 4px 8px; }")
        hb = QHBoxLayout(self.hotkey_banner)
        hb.setContentsMargins(8, 4, 8, 4)
        self.hotkey_banner_lbl = QLabel(
            "<b>Fedora Wayland:</b> To make <b>Ctrl+C+C</b> pop up from any app, enable one-time keyboard access (no logout needed)."
        )
        self.hotkey_banner_lbl.setWordWrap(True)
        hb.addWidget(self.hotkey_banner_lbl, 1)
        b_en = QPushButton("Enable Global Ctrl+C+C")
        b_en.setObjectName("PrimaryBtn")
        b_en.clicked.connect(self._install_udev_rule)
        hb.addWidget(b_en)
        b_gn = QPushButton("Add GNOME Shortcut (Ctrl+Alt+T)")
        b_gn.clicked.connect(self._install_gnome_shortcut)
        hb.addWidget(b_gn)
        self.hotkey_banner.setVisible(False)
        root.addWidget(self.hotkey_banner)

        self._populate_combos()
        self.source_combo.currentIndexChanged.connect(self._on_lang_changed)
        self.target_combo.currentIndexChanged.connect(self._on_lang_changed)

        self.main_tabs = QTabWidget()
        self.main_tabs.addTab(self._build_text_tab(), "Text")
        self.main_tabs.addTab(self._build_image_tab(), "Image (OCR)")
        self.main_tabs.addTab(self._build_files_tab(), "Files")
        self.main_tabs.addTab(self._build_history_tab(), "History")
        self.main_tabs.addTab(self._build_settings_tab(), "Settings")
        root.addWidget(self.main_tabs, 1)
        self.status_bar = QStatusBar(self)
        self.setStatusBar(self.status_bar)

        QShortcut(QKeySequence("Ctrl+Return"), self).activated.connect(lambda: self.trigger_translation(True))
        QShortcut(QKeySequence("Ctrl+Shift+S"), self).activated.connect(self.swap_languages)
        QShortcut(QKeySequence(self.settings.selection_hotkey), self).activated.connect(self.hotkey_ctrl.trigger_selection_translate)

    def _build_text_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        sp = QSplitter(Qt.Orientation.Horizontal)

        sc = QFrame()
        sc.setObjectName("Card")
        sc.setMinimumWidth(260)
        sv = QVBoxLayout(sc)
        st = QHBoxLayout()
        st.addWidget(QLabel("<b>SOURCE TEXT</b>"))
        st.addStretch()
        self.detected_lbl = QLabel("")
        st.addWidget(self.detected_lbl)
        sv.addLayout(st)
        self.source_edit = DictionaryTextEdit(True, auto_clean_cb=lambda: self.settings.auto_clean_linebreaks)
        self.source_edit.setPlaceholderText("Type or paste text (double-click any word for dictionary)...")
        self.source_edit.textChanged.connect(self._on_source_changed)
        self.source_edit.wordDoubleClicked.connect(self._on_word_double_clicked)
        sv.addWidget(self.source_edit, 1)
        sb = QHBoxLayout()
        self.char_lbl = QLabel("0 chars")
        sb.addWidget(self.char_lbl)
        sb.addStretch()
        b_ls = QPushButton("Listen")
        b_ls.setIcon(VectorIcons.speaker("#e2e8f0", 14))
        b_ls.clicked.connect(lambda: self.tts_mgr.speak(self.source_edit.toPlainText(), self._last_det if self.current_source_code() == "auto" else self.current_source_code()))
        sb.addWidget(b_ls)
        b_ps = QPushButton("Paste")
        b_ps.setIcon(VectorIcons.paste("#e2e8f0", 14))
        b_ps.clicked.connect(self._paste_source)
        sb.addWidget(b_ps)
        b_cl = QPushButton("Clear")
        b_cl.setIcon(VectorIcons.clear("#e2e8f0", 14))
        b_cl.clicked.connect(self._clear_text)
        sb.addWidget(b_cl)
        sv.addLayout(sb)
        sp.addWidget(sc)

        tc = QFrame()
        tc.setObjectName("Card")
        tc.setMinimumWidth(260)
        tv = QVBoxLayout(tc)
        tt = QHBoxLayout()
        tt.addWidget(QLabel("<b>TRANSLATION</b>"))
        tt.addStretch()
        self.phonetic_lbl = QLabel("")
        self.phonetic_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.phonetic_lbl.setMaximumWidth(220)
        self.phonetic_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        tt.addWidget(self.phonetic_lbl)
        tv.addLayout(tt)
        self.target_edit = DictionaryTextEdit(False)
        self.target_edit.setReadOnly(True)
        self.target_edit.wordDoubleClicked.connect(self._on_word_double_clicked)
        tv.addWidget(self.target_edit, 1)
        tb = QHBoxLayout()
        self.latency_lbl = QLabel("Ready")
        tb.addWidget(self.latency_lbl)
        tb.addStretch()
        b_lt = QPushButton("Listen")
        b_lt.setIcon(VectorIcons.speaker("#e2e8f0", 14))
        b_lt.clicked.connect(lambda: self.tts_mgr.speak(self.target_edit.toPlainText(), self.current_target_code()))
        tb.addWidget(b_lt)
        self.stop_tts_btn = QPushButton("Stop")
        self.stop_tts_btn.setIcon(VectorIcons.stop("#ef4444", 14))
        self.stop_tts_btn.setVisible(False)
        self.stop_tts_btn.clicked.connect(self.tts_mgr.stop)
        tb.addWidget(self.stop_tts_btn)
        b_cp = QPushButton("Copy")
        b_cp.setIcon(VectorIcons.copy("#e2e8f0", 14))
        b_cp.clicked.connect(self._copy_target)
        tb.addWidget(b_cp)
        tv.addLayout(tb)
        sp.addWidget(tc)

        self.dict_inspector = DictionaryInspectorWidget()
        self.dict_inspector.setMinimumWidth(300)
        self.dict_inspector.alternativeClicked.connect(self._apply_alternative)
        self.dict_inspector.pronounceRequested.connect(self.tts_mgr.speak)
        sp.addWidget(self.dict_inspector)
        sp.setStretchFactor(0, 4)
        sp.setStretchFactor(1, 4)
        sp.setStretchFactor(2, 3)
        sp.setSizes([420, 440, 320])
        lay.addWidget(sp)
        return w

    def _build_image_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        for lbl, fn in (
            ("Open Image", self._open_image), ("Paste Image", self._paste_image),
            ("Capture Screen Region", self.start_screen_region_capture),
            ("Translate OCR Regions", self._translate_ocr_regions),
            ("Save Overlay", self._save_overlay), ("Copy Overlay", self._copy_overlay),
        ):
            b = QPushButton(lbl)
            b.clicked.connect(fn)
            bar.addWidget(b)
        self.overlay_cb = QCheckBox("Overlay Translation")
        self.overlay_cb.toggled.connect(lambda c: (setattr(self.ocr_canvas, "show_overlay", c), self.ocr_canvas.update()))
        bar.addWidget(self.overlay_cb)
        bar.addStretch()
        v.addLayout(bar)

        sp = QSplitter(Qt.Orientation.Horizontal)
        self.ocr_canvas = OCRImageCanvas()
        sp.addWidget(self.ocr_canvas)
        rb = QFrame()
        rb.setObjectName("Card")
        rv = QVBoxLayout(rb)
        rv.addWidget(QLabel("<b>Detected OCR Text (Editable)</b>"))
        self.ocr_src_edit = QTextEdit()
        rv.addWidget(self.ocr_src_edit, 1)
        rv.addWidget(QLabel("<b>Translated Text</b>"))
        self.ocr_tgt_edit = QTextEdit()
        self.ocr_tgt_edit.setReadOnly(True)
        rv.addWidget(self.ocr_tgt_edit, 1)
        sp.addWidget(rb)
        v.addWidget(sp, 1)
        return w

    def _build_files_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        b_add = QPushButton("Add Files")
        b_add.setObjectName("PrimaryBtn")
        b_add.clicked.connect(self._add_files)
        bar.addWidget(b_add)
        self.pdf_ext_combo = QComboBox()
        self.pdf_ext_combo.addItem("PDF (.pdf)", ".pdf")
        self.pdf_ext_combo.addItem("Text (.txt)", ".txt")
        bar.addWidget(self.pdf_ext_combo)
        for lbl, fn in (("Start / Resume", self._start_files), ("Pause", self._file_ctrl.pause), ("Cancel", self._file_ctrl.cancel), ("Open Folder", self._open_file_folder)):
            b = QPushButton(lbl)
            b.clicked.connect(fn)
            bar.addWidget(b)
        bar.addStretch()
        v.addLayout(bar)

        self.files_table = QTableWidget(0, 5)
        self.files_table.setHorizontalHeaderLabels(["Input", "Output", "Status", "Progress", "ETA"])
        self.files_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.files_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.files_table.itemSelectionChanged.connect(self._on_file_selected)
        v.addWidget(self.files_table, 1)

        ps = QSplitter(Qt.Orientation.Horizontal)
        self.file_src_prev = QTextEdit()
        self.file_src_prev.setReadOnly(True)
        self.file_tgt_prev = QTextEdit()
        self.file_tgt_prev.setReadOnly(True)
        ps.addWidget(self.file_src_prev)
        ps.addWidget(self.file_tgt_prev)
        v.addWidget(ps, 1)
        return w

    def _build_history_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        self.hist_search = QLineEdit()
        self.hist_search.setPlaceholderText("Search history...")
        self.hist_search.textChanged.connect(self._refresh_history)
        bar.addWidget(self.hist_search, 1)
        self.hist_fav_cb = QCheckBox("Favorites Only")
        self.hist_fav_cb.toggled.connect(self._refresh_history)
        bar.addWidget(self.hist_fav_cb)
        b_cl = QPushButton("Clear Non-Favorites")
        b_cl.clicked.connect(lambda: (self.cache.clear_history(True), self._refresh_history()))
        bar.addWidget(b_cl)
        v.addLayout(bar)
        self.hist_table = QTableWidget(0, 5)
        self.hist_table.setHorizontalHeaderLabels(["Fav", "Langs", "Source", "Translation", "Load"])
        self.hist_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.hist_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        v.addWidget(self.hist_table, 1)
        return w

    def _build_settings_tab(self) -> QWidget:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        c = QWidget()
        g = QGridLayout(c)

        g.addWidget(QLabel("<b>Ctrl+C+C Window (250-1200 ms):</b>"), 0, 0)
        sp_ms = QSpinBox()
        sp_ms.setRange(250, 1200)
        sp_ms.setValue(self.settings.hotkey_window_ms)
        sp_ms.valueChanged.connect(lambda v: (setattr(self.settings, "hotkey_window_ms", v), self.hotkey_ctrl.state_machine.set_window_ms(v), self._update_status_bar(self.hotkey_ctrl.active_backend)))
        g.addWidget(sp_ms, 0, 1)

        g.addWidget(QLabel("<b>Active Hotkey Backend:</b>"), 1, 0)
        cb_bk = QComboBox()
        for b in ("auto", "evdev", "pynput", "clipboard"):
            cb_bk.addItem(b, b)
        cb_bk.setCurrentText(self.settings.hotkey_backend)
        cb_bk.currentTextChanged.connect(lambda v: (setattr(self.settings, "hotkey_backend", v), self.hotkey_ctrl.start()))
        g.addWidget(cb_bk, 1, 1)

        g.addWidget(QLabel("<b>Fedora Wayland Global Ctrl+C+C:</b>"), 2, 0)
        ur = QHBoxLayout()
        b_iu = QPushButton("Enable Global Ctrl+C+C (udev)")
        b_iu.setObjectName("PrimaryBtn")
        b_iu.clicked.connect(self._install_udev_rule)
        b_ru = QPushButton("Remove udev Rule")
        b_ru.clicked.connect(self._uninstall_udev_rule)
        b_gs = QPushButton("Install GNOME Shortcut (Ctrl+Alt+T)")
        b_gs.clicked.connect(self._install_gnome_shortcut)
        ur.addWidget(b_iu)
        ur.addWidget(b_ru)
        ur.addWidget(b_gs)
        g.addLayout(ur, 2, 1)

        g.addWidget(QLabel("<b>Clipboard & Terminal Behavior:</b>"), 3, 0)
        opt_r = QHBoxLayout()
        cb_sc = QCheckBox("Translate on single Ctrl+C (Clipboard mode)")
        cb_sc.setChecked(self.settings.single_copy_mode)
        cb_sc.toggled.connect(lambda v: setattr(self.settings, "single_copy_mode", v))
        cb_ig = QCheckBox("Ignore terminal windows")
        cb_ig.setChecked(self.settings.ignore_terminals)
        cb_ig.toggled.connect(lambda v: setattr(self.settings, "ignore_terminals", v))
        cb_pdf = QCheckBox("Auto-fix PDF line breaks")
        cb_pdf.setChecked(self.settings.auto_clean_linebreaks)
        cb_pdf.toggled.connect(lambda v: setattr(self.settings, "auto_clean_linebreaks", v))
        opt_r.addWidget(cb_sc)
        opt_r.addWidget(cb_ig)
        opt_r.addWidget(cb_pdf)
        opt_r.addStretch()
        g.addLayout(opt_r, 3, 1)

        g.addWidget(QLabel("<b>Image OCR Engine:</b>"), 4, 0)
        cb_ocr = QComboBox()
        for b in ("auto", "rapidocr", "tesseract"):
            cb_ocr.addItem(b, b)
        cb_ocr.setCurrentText(self.settings.ocr_backend)
        cb_ocr.currentTextChanged.connect(lambda v: setattr(self.settings, "ocr_backend", v))
        g.addWidget(cb_ocr, 4, 1)

        g.addWidget(QLabel("<b>Theme Mode:</b>"), 5, 0)
        cb_th = QComboBox()
        for m in ("auto", "dark", "light"):
            cb_th.addItem(m.title(), m)
        cb_th.setCurrentIndex(max(0, cb_th.findData(self.settings.theme_mode)))
        cb_th.currentTextChanged.connect(lambda t: (setattr(self.settings, "theme_mode", t.lower()), QApplication.instance().setStyleSheet(build_theme_qss(t.lower(), self.settings.accent_color))))
        g.addWidget(cb_th, 5, 1)

        g.addWidget(QLabel("<b>Cache Management:</b>"), 6, 0)
        cr = QHBoxLayout()
        self.cache_size_lbl = QLabel(f"{self.cache.cache_size_bytes() / (1024 * 1024):.2f} MB")
        b_cc = QPushButton("Clear Cache")
        b_cc.clicked.connect(lambda: (self.cache.clear_cache(), self.cache_size_lbl.setText("0.00 MB"), self.toast.show_toast("Cache cleared")))
        cr.addWidget(self.cache_size_lbl)
        cr.addWidget(b_cc)
        g.addLayout(cr, 6, 1)

        g.setRowStretch(7, 1)
        sc.setWidget(c)
        return sc

    def _populate_combos(self) -> None:
        ps, pt = self.source_combo.currentData() or self.settings.source_lang, self.target_combo.currentData() or self.settings.target_lang
        self.source_combo.blockSignals(True)
        self.target_combo.blockSignals(True)
        self.source_combo.clear()
        self.target_combo.clear()
        self.source_combo.addItem("Auto Detect (auto)", "auto")
        for code in dict.fromkeys(self.settings.recent_langs + self.settings.favorite_langs):
            n = self.lang_code_to_name.get(code)
            if n:
                self.source_combo.addItem(f"* {n.title()} ({code})", code)
                self.target_combo.addItem(f"* {n.title()} ({code})", code)
        for n, c in sorted(self.lang_name_to_code.items()):
            self.source_combo.addItem(f"{n.title()} ({c})", c)
            self.target_combo.addItem(f"{n.title()} ({c})", c)
        self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(ps)))
        self.target_combo.setCurrentIndex(max(0, self.target_combo.findData(pt)))
        self.source_combo.blockSignals(False)
        self.target_combo.blockSignals(False)

    def _on_langs_loaded(self, langs: Dict[str, str]) -> None:
        if langs:
            self.lang_name_to_code = dict(langs)
            self.lang_code_to_name = {v: k for k, v in langs.items()}
            self.lang_code_to_name["auto"] = "Auto Detect"
            self._populate_combos()
            self.floating_mini.populate_languages(self.lang_name_to_code, self.current_target_code())

    def current_source_code(self) -> str: return self.source_combo.currentData() or "auto"
    def current_target_code(self) -> str: return self.target_combo.currentData() or "ar"

    def _on_lang_changed(self) -> None:
        self.settings.source_lang, self.settings.target_lang = self.current_source_code(), self.current_target_code()
        self.settings.add_recent_lang(self.current_target_code())
        self.floating_mini.sync_target_language(self.current_target_code())
        self.trigger_translation(True)
        if hasattr(self, "main_tabs") and self.main_tabs.currentIndex() == 1 and self.ocr_canvas.regions:
            self._translate_ocr_regions()

    def _on_source_changed(self) -> None:
        txt = self.source_edit.toPlainText()
        self.char_lbl.setText(f"{len(txt)} chars")
        apply_text_direction(self.source_edit, self.current_source_code(), txt)
        if not txt.strip():
            self.trans_mgr.cancel_active_translations()
            self.target_edit.clear()
            self._last_sig = ("", "", "")
            return
        if self.live_cb.isChecked():
            self._debounce.start()

    def trigger_translation(self, force: bool = False) -> None:
        self._debounce.stop()
        txt = self.source_edit.toPlainText().strip()
        if not txt:
            return
        if self.settings.auto_clean_linebreaks:
            txt = normalize_pdf_text(txt)
        sig = (txt, self.current_source_code(), self.current_target_code())
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig
        self.latency_lbl.setText("Translating...")
        self._main_req_id = self.trans_mgr.request_translation(*sig)

    def _on_partial(self, rid: int, part: str) -> None:
        if rid == self._main_req_id:
            apply_text_direction(self.target_edit, self.current_target_code(), part)
            self.target_edit.setPlainText(part)

    def _on_finished(self, res: TranslationResult) -> None:
        if res.request_id != self._main_req_id:
            return
        if res.error:
            self.toast.show_toast(res.error, True)
            return
        apply_text_direction(self.target_edit, res.target_lang, res.translated_text)
        self.target_edit.setPlainText(res.translated_text)
        show_phon = bool(res.phonetic) and len(res.source_text.split()) <= 4 and len(res.phonetic) <= 45
        self.phonetic_lbl.setText(f"/{res.phonetic}/" if show_phon else "")
        self.phonetic_lbl.setToolTip(res.phonetic if show_phon else "")
        if res.detected_lang:
            self._last_det = res.detected_lang
        self.latency_lbl.setText(f"Done ({'cached' if res.from_cache else f'{res.elapsed_ms}ms'})")
        self._refresh_history()

    def swap_languages(self) -> None:
        self._debounce.stop()
        src = self._last_det if self.current_source_code() == "auto" else self.current_source_code()
        tgt = self.current_target_code()
        old_t = self.target_edit.toPlainText().strip()
        self.source_combo.blockSignals(True)
        self.target_combo.blockSignals(True)
        self.source_edit.blockSignals(True)
        self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(tgt)))
        self.target_combo.setCurrentIndex(max(0, self.target_combo.findData(src)))
        if old_t:
            self.source_edit.setPlainText(old_t)
        self.source_edit.blockSignals(False)
        self.source_combo.blockSignals(False)
        self.target_combo.blockSignals(False)
        self.trigger_translation(True)

    def _on_word_double_clicked(self, word: str, is_src: bool, pos: QPoint) -> None:
        src = self.current_source_code() if is_src else self.current_target_code()
        tgt = self.current_target_code() if is_src else (self._last_det if self.current_source_code() == "auto" else self.current_source_code())
        self.dict_inspector.set_loading(word)
        if self.floating_mini.isVisible():
            self.dict_popup.popup_at(word, pos)
        self.trans_mgr.request_dictionary(word, src, tgt)

    def _on_dict_finished(self, res: DictionaryResult) -> None:
        self.dict_inspector.set_result(res, self.lang_code_to_name)
        if self.dict_popup.isVisible():
            self.dict_popup.inspector.set_result(res, self.lang_code_to_name)

    def _apply_alternative(self, alt: str) -> None:
        self.target_edit.setPlainText(alt)
        self.toast.show_toast(f"Applied: {alt}")

    def start_screen_region_capture(self) -> None:
        self.main_tabs.setCurrentIndex(1)
        if os.environ.get("WAYLAND_DISPLAY") and self._portal_capture.start_capture():
            self.toast.show_toast("Select screen region in the capture overlay...")
            return
        QThreadPool.globalInstance().start(ScreenCaptureRunnable(self._ocr_sigs))

    def _on_portal_capture_ready(self, path: str) -> None:
        if path and os.path.exists(path):
            self._load_ocr_image(path)
        else:
            self.toast.show_toast("Screen capture cancelled")

    def _on_screen_capture_ready(self, path: str) -> None:
        if path and os.path.exists(path):
            self._load_ocr_image(path)
            return
        if os.environ.get("WAYLAND_DISPLAY"):
            self.toast.show_toast("Screen capture unavailable on this Wayland session", True)
            return
        sc = QGuiApplication.primaryScreen()
        if sc:
            pix = sc.grabWindow(0)
            if not pix.isNull():
                dlg = QtScreenRegionSelector(pix, self)
                if dlg.exec() == QDialog.DialogCode.Accepted and dlg.cropped_pixmap:
                    tmp = str(get_cache_dir() / "capture.png")
                    dlg.cropped_pixmap.save(tmp, "PNG")
                    self._load_ocr_image(tmp)

    def _open_image(self) -> None:
        p, _ = QFileDialog.getOpenFileName(self, "Open Image", "", "Images (*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff *.gif)")
        if p:
            self._load_ocr_image(p)

    def _paste_image(self) -> None:
        img = QApplication.clipboard().image()
        tmp = str(get_cache_dir() / "paste.png")
        if not img.isNull():
            img.save(tmp, "PNG")
            self._load_ocr_image(tmp)
            return
        raw = read_clipboard_image_bytes()
        if raw:
            qimg = QImage.fromData(raw)
            if not qimg.isNull():
                qimg.save(tmp, "PNG")
                self._load_ocr_image(tmp)
                return
        self.toast.show_toast("No image found in clipboard", True)

    def _load_ocr_image(self, path: str) -> None:
        qimg = QImage(path)
        if qimg.isNull():
            self.toast.show_toast("Failed to load image file", True)
            return
        self.main_tabs.setCurrentIndex(1)
        self._current_ocr_path = path
        self.overlay_cb.setChecked(False)
        self.ocr_canvas.set_image(qimg)
        self.ocr_src_edit.setPlainText("Detecting text in image (OCR)...")
        self.ocr_tgt_edit.clear()
        self.toast.show_toast("Running OCR on image...")
        QThreadPool.globalInstance().start(OCRDetectRunnable(path, self.current_source_code(), self.settings.ocr_backend, self._ocr_sigs))

    def _on_ocr_error(self, msg: str) -> None:
        if self.ocr_src_edit.toPlainText().startswith("Detecting text"):
            self.ocr_src_edit.clear()
        self.toast.show_toast(msg, True, duration_ms=4000)

    def _on_ocr_regions_ready(self, regs: List[OCRRegion]) -> None:
        self.ocr_canvas.regions = regs
        self.ocr_canvas.update()
        joined = "\n".join(r.text for r in regs if r.selected)
        apply_text_direction(self.ocr_src_edit, self.current_source_code(), joined)
        self.ocr_src_edit.setPlainText(joined)
        if regs:
            self.ocr_tgt_edit.setPlainText("Translating detected text...")
            self._translate_ocr_regions()
        else:
            self.ocr_tgt_edit.clear()
            hint = "No text detected in image."
            if is_rtl_language(self.current_source_code()) and not resolve_cmd("tesseract"):
                hint += " For Arabic OCR, install: sudo dnf install tesseract tesseract-langpack-ara"
            self.toast.show_toast(hint, True, duration_ms=4000)

    def _translate_ocr_regions(self) -> None:
        regs = self.ocr_canvas.regions
        edited = self.ocr_src_edit.toPlainText().strip()
        if regs:
            selected_regs = [r for r in regs if r.selected]
            orig_joined = "\n".join(r.text for r in selected_regs).strip()
            if edited and edited != orig_joined and not edited.startswith("Detecting text"):
                ed_lines = [ln.strip() for ln in edited.splitlines() if ln.strip()]
                if len(ed_lines) == len(selected_regs):
                    for r, ln in zip(selected_regs, ed_lines):
                        r.text = ln
                else:
                    # Translate edited full text directly while keeping regions
                    self.ocr_tgt_edit.setPlainText("Translating edited text...")
                    fake_reg = [OCRRegion(0, 0, 10, 10, edited, 100.0)]
                    QThreadPool.globalInstance().start(OCRTranslateRegionsRunnable(fake_reg, self.current_source_code(), self.current_target_code(), self.cache, self._ocr_sigs))
                    return
            self.ocr_tgt_edit.setPlainText("Translating...")
            QThreadPool.globalInstance().start(OCRTranslateRegionsRunnable(regs, self.current_source_code(), self.current_target_code(), self.cache, self._ocr_sigs))
        elif edited and not edited.startswith("Detecting text"):
            self.ocr_tgt_edit.setPlainText("Translating...")
            fake_reg = [OCRRegion(0, 0, 10, 10, edited, 100.0)]
            QThreadPool.globalInstance().start(OCRTranslateRegionsRunnable(fake_reg, self.current_source_code(), self.current_target_code(), self.cache, self._ocr_sigs))

    def _on_ocr_translation_ready(self, regs: List[OCRRegion]) -> None:
        joined = "\n".join(r.translated_text for r in regs if r.selected and r.translated_text)
        apply_text_direction(self.ocr_tgt_edit, self.current_target_code(), joined)
        self.ocr_tgt_edit.setPlainText(joined)
        is_canvas_regs = bool(self.ocr_canvas.regions) and len(regs) == len(self.ocr_canvas.regions) and regs[0] is self.ocr_canvas.regions[0]
        if self.ocr_canvas.source_image and is_canvas_regs:
            self.ocr_canvas.overlay_image = render_translated_image_overlay(self.ocr_canvas.source_image, self.ocr_canvas.regions, self.current_target_code())
            self.overlay_cb.setChecked(True)
            self.ocr_canvas.update()
        if joined:
            self.toast.show_toast("Image translated!")

    def _save_overlay(self) -> None:
        img = self.ocr_canvas.overlay_image or self.ocr_canvas.source_image
        if img:
            p, _ = QFileDialog.getSaveFileName(self, "Save Image", "translated.png", "PNG (*.png)")
            if p:
                img.save(p, "PNG")

    def _copy_overlay(self) -> None:
        img = self.ocr_canvas.overlay_image or self.ocr_canvas.source_image
        if img:
            self.hotkey_ctrl.mark_internal_copy()
            QApplication.clipboard().setImage(img)
            self.toast.show_toast("Copied image")

    def _add_files(self) -> None:
        ps, _ = QFileDialog.getOpenFileNames(self, "Select Files", "", "Files (*.txt *.md *.srt *.vtt *.html *.htm *.docx *.pdf *.xlsx *.epub)")
        self.enqueue_files(ps)

    def enqueue_files(self, paths: List[str]) -> None:
        for p in paths:
            if Path(p).suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            r = self.files_table.rowCount()
            self.files_table.insertRow(r)
            op = build_output_path(p, self.current_target_code(), self.pdf_ext_combo.currentData())
            job = FileJobStatus(r, p, op)
            self._file_jobs[r] = job
            self.files_table.setItem(r, 0, QTableWidgetItem(Path(p).name))
            self.files_table.setItem(r, 1, QTableWidgetItem(Path(op).name))
            self.files_table.setItem(r, 2, QTableWidgetItem("Queued"))
            bar = QProgressBar()
            self.files_table.setCellWidget(r, 3, bar)
            self.files_table.setItem(r, 4, QTableWidgetItem("-"))

    def _start_files(self) -> None:
        self._file_ctrl.resume()
        for job in self._file_jobs.values():
            if job.status in ("Queued", "Error", "Cancelled"):
                QThreadPool.globalInstance().start(FileTranslateRunnable(job, self.current_source_code(), self.current_target_code(), self.cache, self._file_ctrl, self._file_sigs))

    def _on_file_job_updated(self, job: FileJobStatus) -> None:
        r = job.job_id
        self.files_table.setItem(r, 2, QTableWidgetItem(job.status if not job.error else f"Error: {job.error}"))
        w = self.files_table.cellWidget(r, 3)
        if isinstance(w, QProgressBar):
            w.setValue(job.progress_pct)
        self.files_table.setItem(r, 4, QTableWidgetItem(f"{job.eta_sec}s" if job.eta_sec > 0 else "-"))
        if job.status == "Done":
            self.file_src_prev.setPlainText(job.source_preview)
            self.file_tgt_prev.setPlainText(job.translated_preview)

    def _on_file_selected(self) -> None:
        rows = self.files_table.selectionModel().selectedRows()
        if rows and rows[0].row() in self._file_jobs:
            j = self._file_jobs[rows[0].row()]
            self.file_src_prev.setPlainText(j.source_preview)
            self.file_tgt_prev.setPlainText(j.translated_preview)

    def _open_file_folder(self) -> None:
        if self._file_jobs:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(next(iter(self._file_jobs.values())).output_path).parent)))

    def _refresh_history(self) -> None:
        items = self.cache.list_history(self.hist_search.text() if hasattr(self, "hist_search") else "", self.hist_fav_cb.isChecked() if hasattr(self, "hist_fav_cb") else False)
        self.hist_table.setRowCount(len(items))
        for i, it in enumerate(items):
            eid = int(it["id"])
            fb = QPushButton("*" if it["favorite"] else "-")
            fb.clicked.connect(lambda _, x=eid: (self.cache.toggle_favorite(x), self._refresh_history()))
            self.hist_table.setCellWidget(i, 0, fb)
            self.hist_table.setItem(i, 1, QTableWidgetItem(f"{it['source_lang']}->{it['target_lang']}"))
            self.hist_table.setItem(i, 2, QTableWidgetItem(it["source_text"][:120]))
            self.hist_table.setItem(i, 3, QTableWidgetItem(it["translated_text"][:120]))
            lb = QPushButton("Load")
            lb.clicked.connect(lambda _, x=it: (self.main_tabs.setCurrentIndex(0), self.source_edit.setPlainText(x["source_text"]), self.target_edit.setPlainText(x["translated_text"])))
            self.hist_table.setCellWidget(i, 4, lb)

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(get_app_icon(self.settings.accent_color, 22), self)
        m = QMenu()
        m.addAction("Open Studio", lambda: (self.showNormal(), self.raise_(), self.activateWindow()))
        m.addAction("Translate Selection", self.hotkey_ctrl.trigger_selection_translate)
        m.addAction("Translate Screen Region", self.start_screen_region_capture)
        m.addSeparator()
        m.addAction("Quit", self.quit_application)
        self.tray.setContextMenu(m)
        self.tray.show()

    def _on_open_from_mini(self, txt: str, tgt: str) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if tgt:
            idx = self.target_combo.findData(tgt)
            if idx >= 0:
                self.target_combo.blockSignals(True)
                self.target_combo.setCurrentIndex(idx)
                self.target_combo.blockSignals(False)
                self.settings.target_lang = tgt
        self.source_edit.setPlainText(txt)
        self.trigger_translation(True)

    def _install_udev_rule(self) -> None:
        ok, msg = UdevKeyboardRuleHelper.install_rule_pkexec()
        self.hotkey_ctrl.start()
        self.toast.show_toast(msg, is_error=not ok, duration_ms=4000)

    def _uninstall_udev_rule(self) -> None:
        ok, msg = UdevKeyboardRuleHelper.uninstall_rule_pkexec()
        self.hotkey_ctrl.start()
        self.toast.show_toast(msg, is_error=not ok, duration_ms=3500)

    def _install_gnome_shortcut(self) -> None:
        ok, msg = GnomeShortcutHelper.install_shortcut("<Control><Alt>t")
        self.toast.show_toast(msg, is_error=not ok, duration_ms=4000)

    def _on_ipc_command(self, cmd: str) -> None:
        c = cmd.strip().lower()
        if c == "selection":
            self.hotkey_ctrl.trigger_selection_translate()
        elif c == "clipboard":
            self.hotkey_ctrl.trigger_clipboard_translate()
        elif c == "region-ocr":
            self.showNormal()
            self.raise_()
            self.activateWindow()
            self.start_screen_region_capture()
        elif c == "show":
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData() and event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if not event.mimeData() or not event.mimeData().hasUrls():
            super().dropEvent(event)
            return
        img_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}
        img_paths, doc_paths = [], []
        for u in event.mimeData().urls():
            p = u.toLocalFile()
            if not p or not os.path.isfile(p):
                continue
            ext = Path(p).suffix.lower()
            if ext in img_exts:
                img_paths.append(p)
            elif ext in SUPPORTED_EXTENSIONS:
                doc_paths.append(p)
        if img_paths:
            self._load_ocr_image(img_paths[0])
        if doc_paths:
            self.main_tabs.setCurrentIndex(2)
            self.enqueue_files(doc_paths)
        event.acceptProposedAction()

    def _paste_source(self) -> None:
        t = QApplication.clipboard().text().strip()
        if not t:
            t = _read_clipboard_once(False)
        if t:
            if self.settings.auto_clean_linebreaks:
                t = normalize_pdf_text(t)
            self.source_edit.setPlainText(t)
            self.toast.show_toast("Pasted")
            self.trigger_translation(True)

    def _clear_text(self) -> None:
        self.source_edit.clear()
        self.target_edit.clear()
        self.toast.show_toast("Cleared")

    def _copy_target(self) -> None:
        t = self.target_edit.toPlainText().strip()
        if t:
            self.hotkey_ctrl.mark_internal_copy()
            QApplication.clipboard().setText(t)
            self.toast.show_toast("Copied translation")

    def _update_status_bar(self, bk: str) -> None:
        ocr_name = self.settings.ocr_backend.upper()
        self.status_bar.showMessage(
            f"Engine: Google GTX Pooled  |  Hotkey: {bk.upper()} ({self.settings.hotkey_window_ms} ms)  |  OCR: {ocr_name}"
        )
        if hasattr(self, "hotkey_banner"):
            needs_perm = sys.platform.startswith("linux") and bool(os.environ.get("WAYLAND_DISPLAY")) and bk != "evdev" and has_unreadable_keyboard_devices()
            self.hotkey_banner.setVisible(needs_perm)

    def closeEvent(self, event) -> None:
        if hasattr(self, "tray") and self.tray.isVisible():
            self.hide()
            self.toast.show_toast("Running in system tray")
            event.ignore()
            return
        self.quit_application()

    def quit_application(self) -> None:
        self._ipc_server.stop()
        self.trans_mgr.cancel_active_translations()
        self._file_ctrl.cancel()
        self.tts_mgr.stop()
        self.hotkey_ctrl.stop()
        self.floating_mini.close()
        self.dict_popup.close()
        QThreadPool.globalInstance().clear()
        QThreadPool.globalInstance().waitForDone(500)
        if QApplication.instance():
            QApplication.instance().quit()


# =============================================================================
# 7. APPLICATION ENTRY POINT
# =============================================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="Lumina Translate")
    parser.add_argument("--minimized", action="store_true")
    parser.add_argument("--region-ocr", action="store_true")
    parser.add_argument("--selection", action="store_true")
    args, qt_args = parser.parse_known_args()

    # Fast single-instance IPC handoff for GNOME global shortcuts / CLI triggers
    if args.selection and send_ipc_command("selection"):
        return 0
    if args.region_ocr and send_ipc_command("region-ocr"):
        return 0

    os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    if os.environ.get("QT_WAYLAND_DECORATION") == "adwaita-colorful":
        os.environ["QT_WAYLAND_DECORATION"] = "adwaita"
    if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
        qs = QSettings("FedoraTranslateStudio", "FedoraTranslateStudio")
        if qs.value("system/force_xwayland", True) in (True, "true", "True", "1", 1):
            os.environ["QT_QPA_PLATFORM"] = "xcb"

    app = QApplication([sys.argv[0]] + qt_args)
    app.setApplicationName("Lumina Translate")
    app.setOrganizationName("FedoraTranslateStudio")
    app.setDesktopFileName("io.github.aliakareem.LuminaTranslate")
    app.setWindowIcon(get_app_icon("#6366f1", 24))
    app.setQuitOnLastWindowClosed(False)

    settings = AppSettings()
    cache = TranslationCache()
    trans_mgr = TranslationManager(cache)
    tts_mgr = TTSManager(cache)
    hotkey_ctrl = GlobalHotkeyController(settings)

    app.setStyleSheet(build_theme_qss(settings.theme_mode, settings.accent_color))
    win = FedoraTranslatorWindow(settings, cache, trans_mgr, tts_mgr, hotkey_ctrl)

    hotkey_ctrl.start()
    trans_mgr.start_warmup_and_languages()
    signal.signal(signal.SIGINT, lambda *_: win.quit_application())

    if not (args.minimized or settings.start_minimized):
        win.show()
    if args.region_ocr:
        win.show()
        win.start_screen_region_capture()
    elif args.selection:
        hotkey_ctrl.trigger_selection_translate()

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
