#!/usr/bin/env python3
"""FileBase — Universal high-performance zero-dependency local web file server."""

import argparse
import base64
import collections
import email.utils
import errno
import gzip
import hashlib
import http.server
import io
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile

def _default_root():
    env_root = os.environ.get("FILEBASE_ROOT") or os.environ.get("ROOT")
    if env_root:
        return env_root
    if os.path.isdir("/sdcard"):
        return "/sdcard"
    return os.getcwd()

HOST = os.environ.get("BIND_IP") or os.environ.get("HOST") or "0.0.0.0"
PORT = int(os.environ.get("PORT", "6532"))
ROOT = _default_root()
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").lower()  # off / error / info / debug
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "4096")) * 1024 * 1024  # 4 GB default

ADMIN_USER = os.environ.get("FILEBASE_ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("FILEBASE_ADMIN_PASS", "hotsteel")
ADMIN_TOKENS = {}  # token -> expiry epoch (in-memory session store)
ADMIN_TOKEN_TTL = 12 * 3600  # 12 hours

_JSON_BODY_LIMIT = 16 * 1024 * 1024   # 16 MB for text/editor JSON writes
_META_BODY_LIMIT = 1024 * 1024        # 1 MB for metadata/batch JSON
_STREAM_CHUNK = 256 * 1024            # 256 KB streaming I/O buffer
_EDIT_MAX_BYTES = 5 * 1024 * 1024     # 5 MB text editor cap
_HASH_MAX_BYTES = 64 * 1024 * 1024    # 64 MB on-demand SHA-256 cap

_STATUS_RE = re.compile(r'"\s*(\d{3})(?:\s|$)')
_ERRCODE_RE = re.compile(r'\bcode\s+(\d{3})\b')

# Register modern MIME types missing from older Python/Android mimetypes tables
for _ext, _mime in (
    (".webp", "image/webp"), (".avif", "image/avif"), (".heic", "image/heic"),
    (".heif", "image/heif"), (".mkv", "video/x-matroska"), (".webm", "video/webm"),
    (".m4v", "video/mp4"), (".flac", "audio/flac"), (".opus", "audio/opus"),
    (".m4a", "audio/mp4"), (".ogg", "audio/ogg"), (".wasm", "application/wasm"),
    (".mjs", "text/javascript; charset=utf-8"), (".ts", "text/plain; charset=utf-8"),
    (".tsx", "text/plain; charset=utf-8"), (".jsx", "text/plain; charset=utf-8"),
    (".md", "text/markdown; charset=utf-8"), (".yaml", "text/yaml; charset=utf-8"),
    (".yml", "text/yaml; charset=utf-8"), (".toml", "text/plain; charset=utf-8"),
    (".apk", "application/vnd.android.package-archive"),
):
    mimetypes.add_type(_mime, _ext)


def _content_length(handler):
    """Parse request Content-Length, returning int >= 0 or None."""
    raw = handler.headers.get("Content-Length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _under_root(root_real, candidate):
    """True when *candidate* is the root itself or strictly inside it."""
    if root_real == "/":
        return candidate.startswith("/")
    if candidate == root_real:
        return True
    return candidate.startswith(root_real + os.sep)


def _parse_content_disposition_params(header_line):
    """RFC 6266 / RFC 5987 safe parameter parser (handles semicolons, quotes, filename*=UTF-8'')."""
    params = {}
    if isinstance(header_line, bytes):
        header_line = header_line.decode("latin-1", errors="replace")
    # Strip header name if present
    if ":" in header_line:
        header_line = header_line.split(":", 1)[1]
    # Parse ; key=val or key="val" respecting quoted strings
    i, n = 0, len(header_line)
    while i < n:
        while i < n and header_line[i] in " \t;":
            i += 1
        if i >= n:
            break
        k_start = i
        while i < n and header_line[i] not in "=;":
            i += 1
        key = header_line[k_start:i].strip().lower()
        if i >= n or header_line[i] != "=":
            continue
        i += 1
        while i < n and header_line[i] in " \t":
            i += 1
        if i < n and header_line[i] == '"':
            i += 1
            buf = []
            while i < n:
                ch = header_line[i]
                if ch == "\\" and i + 1 < n:
                    buf.append(header_line[i + 1])
                    i += 2
                elif ch == '"':
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
            val = "".join(buf)
        else:
            v_start = i
            while i < n and header_line[i] != ";":
                i += 1
            val = header_line[v_start:i].strip()
        if key:
            params[key] = val
    # Prefer RFC 5987 filename* when present
    if "filename*" in params:
        raw_fn = params["filename*"]
        if "''" in raw_fn:
            charset, _, encoded = raw_fn.partition("''")
            try:
                params["filename"] = urllib.parse.unquote(encoded, encoding=charset or "utf-8", errors="replace")
            except Exception:
                params["filename"] = urllib.parse.unquote(encoded)
    elif "filename" in params:
        try:
            params["filename"] = params["filename"].encode("latin-1").decode("utf-8")
        except Exception:
            pass
    return params


def _extract_boundary(content_type):
    """Extract multipart boundary bytes safely even with quoted values or trailing parameters."""
    params = _parse_content_disposition_params("Content-Type: " + content_type)
    b = params.get("boundary", "").strip()
    return b.encode("latin-1") if b else b""

# ── HTML frontend (embedded so no extra files needed) ────────────────────

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0,viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>FileBase</title>
<meta name="theme-color" content="#0D0D0C" id="themeColor">
<style>
/* ══════════════════════════════════════════════════════════════════════════
   FileBase — Tactile Precision Utility Workspace
   Offline-first, zero external dependencies, virtualized 60fps file manager
   ══════════════════════════════════════════════════════════════════════════ */

:root,
[data-theme="dark"] {
  --bg: #0D0D0C;
  --sidebar-bg: #121210;
  --surface: #161614;
  --surface-2: #1D1D1A;
  --surface-3: #262622;
  --row-hover: rgba(255, 255, 255, 0.045);
  --row-picked: rgba(240, 90, 34, 0.12);
  --stroke: rgba(255, 255, 255, 0.085);
  --stroke-2: rgba(255, 255, 255, 0.16);
  --txt: #F4F3EF;
  --txt-2: #A3A098;
  --txt-3: #6E6B64;
  --accent: #F05A22;
  --accent-hover: #FF6B35;
  --accent-soft: rgba(240, 90, 34, 0.14);
  --accent-ink: #FFFFFF;
  --ok: #22C58B;
  --ok-soft: rgba(34, 197, 139, 0.14);
  --danger: #F04438;
  --danger-soft: rgba(240, 68, 56, 0.14);
  --warn: #F79009;
  --warn-soft: rgba(247, 144, 9, 0.14);
  --scrim: rgba(6, 6, 5, 0.72);
  --sh-pop: 0 12px 32px rgba(0, 0, 0, 0.52);
  --sh-sheet: 0 24px 64px rgba(0, 0, 0, 0.68);
  --c-folder: #F05A22;
  --c-img: #E06C75;
  --c-vid: #C678DD;
  --c-aud: #22C58B;
  --c-code: #61AFEF;
  --c-arc: #E5A93B;
  --c-pdf: #F04438;
  --c-txt: #A3A098;
}

[data-theme="light"] {
  --bg: #F4F2EE;
  --sidebar-bg: #ECE9E2;
  --surface: #FFFFFF;
  --surface-2: #F7F5F1;
  --surface-3: #EAE7DF;
  --row-hover: rgba(20, 20, 19, 0.038);
  --row-picked: rgba(224, 79, 22, 0.09);
  --stroke: rgba(20, 20, 19, 0.09);
  --stroke-2: rgba(20, 20, 19, 0.17);
  --txt: #141413;
  --txt-2: #575550;
  --txt-3: #8A867E;
  --accent: #E04F16;
  --accent-hover: #C84310;
  --accent-soft: rgba(224, 79, 22, 0.1);
  --accent-ink: #FFFFFF;
  --ok: #12805C;
  --ok-soft: rgba(18, 128, 92, 0.11);
  --danger: #D92D20;
  --danger-soft: rgba(217, 45, 32, 0.1);
  --warn: #B54708;
  --warn-soft: rgba(181, 71, 8, 0.1);
  --scrim: rgba(20, 20, 19, 0.45);
  --sh-pop: 0 10px 28px rgba(20, 20, 19, 0.12);
  --sh-sheet: 0 24px 60px rgba(20, 20, 19, 0.18);
  --c-folder: #E04F16;
  --c-img: #C83E4D;
  --c-vid: #7C3AED;
  --c-aud: #12805C;
  --c-code: #2563EB;
  --c-arc: #B54708;
  --c-pdf: #D92D20;
  --c-txt: #575550;
}

:root {
  --font: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", "Noto Sans SC", system-ui, sans-serif;
  --mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
  --row-h: 44px;
  --r-sm: 6px;
  --r-md: 8px;
  --r-lg: 12px;
  --ease: cubic-bezier(0.2, 0, 0, 1);
  --safe-b: env(safe-area-inset-bottom, 0px);
}

*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
html, body { height: 100%; overflow: hidden; }

body {
  font-family: var(--font);
  font-size: 13.5px;
  line-height: 1.45;
  color: var(--txt);
  background: var(--bg);
  -webkit-font-smoothing: antialiased;
  -webkit-tap-highlight-color: transparent;
}

button, input, textarea { font: inherit; color: inherit; }
button { background: none; border: 0; cursor: pointer; }
button:disabled { opacity: 0.38; cursor: not-allowed; }
svg {
  width: 16px;
  height: 16px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.75;
  stroke-linecap: round;
  stroke-linejoin: round;
  flex-shrink: 0;
}

/* ─── Top Progress Line ────────────────────────────────────────────────── */
.progress {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  height: 2px;
  z-index: 90;
  pointer-events: none;
  opacity: 0;
  background: var(--accent);
  transform-origin: left center;
  transform: scaleX(0);
  transition: opacity 180ms var(--ease);
}
.progress.on {
  opacity: 1;
  animation: prog-indet 1.2s var(--ease) infinite;
}
@keyframes prog-indet {
  0% { transform: translateX(-20%) scaleX(0.2); }
  50% { transform: translateX(30%) scaleX(0.55); }
  100% { transform: translateX(100%) scaleX(0.25); }
}

/* ─── App Shell (Sidebar + Main Workspace) ─────────────────────────────── */
.shell {
  display: flex;
  height: 100dvh;
  width: 100%;
  overflow: hidden;
}

/* ─── Left Sidebar ─────────────────────────────────────────────────────── */
.sidebar {
  width: 232px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  background: var(--sidebar-bg);
  border-right: 1px solid var(--stroke);
  user-select: none;
  z-index: 40;
}

.sidebar-top {
  height: 52px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 14px;
  border-bottom: 1px solid var(--stroke);
  flex-shrink: 0;
}

.brand {
  display: flex;
  align-items: center;
  gap: 9px;
  text-align: left;
  min-width: 0;
}
.brand-logo {
  width: 28px;
  height: 28px;
  display: grid;
  place-items: center;
  color: var(--txt);
  flex-shrink: 0;
}
.brand-logo svg { width: 26px; height: 26px; stroke: none; }
.brand-text {
  display: flex;
  flex-direction: column;
  font-size: 14px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.15;
}
.brand-text small {
  font-size: 10.5px;
  font-weight: 500;
  color: var(--txt-3);
  letter-spacing: 0.01em;
}

.sidebar-close {
  display: none;
  width: 28px;
  height: 28px;
  border-radius: var(--r-sm);
  align-items: center;
  justify-content: center;
  color: var(--txt-2);
}
.sidebar-close:hover { background: var(--row-hover); color: var(--txt); }

.sidebar-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 10px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.nav-section-label {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--txt-3);
  padding: 0 8px 6px;
}

.chips {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.chip {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  height: 32px;
  padding: 0 9px;
  border-radius: var(--r-sm);
  font-size: 13px;
  font-weight: 500;
  color: var(--txt-2);
  text-align: left;
  transition: background 120ms var(--ease), color 120ms var(--ease);
}
.chip svg { width: 15px; height: 15px; opacity: 0.72; }
.chip:hover { background: var(--row-hover); color: var(--txt); }
.chip.active {
  background: var(--surface);
  color: var(--txt);
  font-weight: 600;
  box-shadow: inset 0 0 0 1px var(--stroke);
}
.chip.active svg { color: var(--accent); opacity: 1; }

/* Storage Telemetry pinned to sidebar footer */
.sidebar-foot {
  padding: 12px 14px;
  border-top: 1px solid var(--stroke);
  background: var(--sidebar-bg);
  flex-shrink: 0;
}
.storage-meter {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.storage-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11px;
  font-family: var(--mono);
  color: var(--txt-2);
  font-variant-numeric: tabular-nums;
}
.storage-bar {
  display: block;
  height: 4px;
  border-radius: 2px;
  background: var(--stroke-2);
  overflow: hidden;
}
.storage-fill {
  display: block;
  height: 100%;
  width: 0;
  background: var(--accent);
  border-radius: 2px;
  transition: width 320ms var(--ease);
}
.storage-root {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
  font-family: var(--mono);
  font-size: 11px;
  color: var(--txt-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.storage-root .dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ok);
  flex-shrink: 0;
}
body.admin-on .storage-root .dot { background: var(--danger); }

.sidebar-backdrop {
  display: none;
  position: fixed;
  inset: 0;
  background: var(--scrim);
  z-index: 35;
}
.sidebar-backdrop.open { display: block; }

/* ─── Main Workspace Column ────────────────────────────────────────────── */
.workspace {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: var(--bg);
  overflow: hidden;
}

/* Unified Topbar */
.appbar {
  height: 52px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 14px;
  background: var(--surface);
  border-bottom: 1px solid var(--stroke);
}

.mobile-menu-btn {
  display: none;
  width: 32px;
  height: 32px;
  border-radius: var(--r-sm);
  align-items: center;
  justify-content: center;
  border: 1px solid var(--stroke);
  color: var(--txt-2);
}

.crumbs {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 2px;
  overflow-x: auto;
  scrollbar-width: none;
  padding: 2px 0;
}
.crumbs::-webkit-scrollbar { display: none; }
.crumb {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 8px;
  border-radius: var(--r-sm);
  font-size: 13px;
  font-weight: 500;
  color: var(--txt-2);
  white-space: nowrap;
  flex-shrink: 0;
  transition: background 120ms var(--ease), color 120ms var(--ease);
}
.crumb:hover { background: var(--row-hover); color: var(--txt); }
.crumb.cur { color: var(--txt); font-weight: 600; }
.crumb-sep {
  color: var(--txt-3);
  font-size: 12px;
  user-select: none;
  flex-shrink: 0;
}

/* Search Input in Topbar */
.search {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
  width: 220px;
  height: 32px;
  padding: 0 9px;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  border: 1px solid var(--stroke);
  color: var(--txt-3);
  transition: border-color 140ms var(--ease), width 180ms var(--ease);
}
.search:focus-within {
  border-color: var(--accent);
  color: var(--txt);
  width: 260px;
}
.search svg { width: 14px; height: 14px; }
.search input {
  flex: 1;
  min-width: 0;
  border: 0;
  background: transparent;
  outline: none;
  font-size: 13px;
  color: var(--txt);
}
.search input::placeholder { color: var(--txt-3); }
.search-clear {
  display: none;
  width: 18px;
  height: 18px;
  border-radius: 4px;
  align-items: center;
  justify-content: center;
  font-size: 15px;
  color: var(--txt-2);
}
.search.has-q .search-clear { display: inline-flex; }
.search.has-q .kbd { display: none; }
.kbd {
  font-family: var(--mono);
  font-size: 10.5px;
  padding: 1px 5px;
  border-radius: 4px;
  border: 1px solid var(--stroke-2);
  color: var(--txt-3);
  line-height: 1.3;
}

.actions {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
}

.icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 32px;
  min-width: 32px;
  padding: 0 8px;
  border-radius: var(--r-sm);
  border: 1px solid var(--stroke);
  background: var(--surface);
  color: var(--txt-2);
  font-size: 12px;
  font-weight: 600;
  transition: border-color 120ms var(--ease), color 120ms var(--ease), background 120ms var(--ease);
}
.icon-btn:hover { border-color: var(--stroke-2); color: var(--txt); background: var(--surface-2); }
.icon-btn.admin.on {
  background: var(--danger-soft);
  border-color: rgba(240, 68, 56, 0.4);
  color: var(--danger);
}

/* ─── Compact Action Toolbar ───────────────────────────────────────────── */
.toolbar {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 14px;
  background: var(--bg);
  border-bottom: 1px solid var(--stroke);
  flex-shrink: 0;
  flex-wrap: wrap;
}

.tool {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 10px;
  border-radius: var(--r-sm);
  border: 1px solid var(--stroke);
  background: var(--surface);
  color: var(--txt);
  font-size: 12.5px;
  font-weight: 500;
  transition: border-color 120ms var(--ease), background 120ms var(--ease);
}
.tool svg { width: 14px; height: 14px; color: var(--txt-2); }
.tool:hover:not(:disabled) { border-color: var(--stroke-2); background: var(--surface-2); }
.tool.active {
  background: var(--accent-soft);
  border-color: rgba(240, 90, 34, 0.4);
  color: var(--accent);
}
.tool.active svg { color: var(--accent); }

.tool-accent {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-ink);
  font-weight: 600;
}
.tool-accent svg { color: var(--accent-ink); }
.tool-accent:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}

.upload-split {
  position: relative;
  display: inline-flex;
}
.upload-split .btn-upload {
  border-top-right-radius: 0;
  border-bottom-right-radius: 0;
}
.upload-split .caret {
  border-top-left-radius: 0;
  border-bottom-left-radius: 0;
  border-left: 1px solid rgba(255, 255, 255, 0.22);
  padding: 0 7px;
}

.sep {
  width: 1px;
  height: 18px;
  background: var(--stroke);
  margin: 0 2px;
}
.toolbar-spacer { flex: 1; }

.sort-wrap { position: relative; }

.view-seg {
  display: inline-flex;
  padding: 2px;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  border: 1px solid var(--stroke);
}
.view-seg button {
  width: 26px;
  height: 24px;
  border-radius: 4px;
  display: grid;
  place-items: center;
  color: var(--txt-3);
}
.view-seg button svg { width: 14px; height: 14px; }
.view-seg button.active {
  background: var(--surface);
  color: var(--txt);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.14);
}

/* Popover Menus */
.menu {
  position: absolute;
  top: calc(100% + 5px);
  left: 0;
  min-width: 170px;
  padding: 4px;
  border-radius: var(--r-md);
  background: var(--surface);
  border: 1px solid var(--stroke-2);
  box-shadow: var(--sh-pop);
  z-index: 60;
  display: none;
  flex-direction: column;
  gap: 2px;
}
.sort-wrap .menu { left: auto; right: 0; }
.menu.open { display: flex; }
.menu button {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  height: 32px;
  padding: 0 9px;
  border-radius: 5px;
  font-size: 12.5px;
  color: var(--txt-2);
  text-align: left;
}
.menu button:hover { background: var(--row-hover); color: var(--txt); }
.menu button.active { color: var(--accent); font-weight: 600; }
.sort-arrow-ind { opacity: 0; font-family: var(--mono); font-size: 11px; }
.menu button.active .sort-arrow-ind { opacity: 1; }

/* ─── Multi-Select Bar ─────────────────────────────────────────────────── */
.selbar {
  display: none;
  align-items: center;
  gap: 8px;
  padding: 7px 14px;
  background: var(--accent-soft);
  border-bottom: 1px solid rgba(240, 90, 34, 0.25);
  flex-shrink: 0;
  flex-wrap: wrap;
}
.selbar.show { display: flex; }
.selbar .n {
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 700;
  color: var(--accent);
  margin-right: 4px;
}
.selbar button {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--r-sm);
  background: var(--surface);
  border: 1px solid var(--stroke);
  font-size: 12px;
  font-weight: 600;
  color: var(--txt);
}
.selbar button svg { width: 14px; height: 14px; }
.selbar button.danger {
  background: var(--danger);
  border-color: var(--danger);
  color: #FFFFFF;
}

/* ─── File List Surface ────────────────────────────────────────────────── */
.list-card {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  position: relative;
  overflow: hidden;
}

.list-head {
  display: grid;
  grid-template-columns: minmax(220px, 1fr) 104px 128px 136px;
  align-items: center;
  height: 34px;
  padding: 0 14px;
  border-bottom: 1px solid var(--stroke);
  background: var(--surface-2);
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--txt-3);
  flex-shrink: 0;
  user-select: none;
}
.head-name-wrap { display: flex; align-items: center; gap: 10px; }
.head-pick {
  width: 16px;
  height: 16px;
  border-radius: 4px;
  border: 1.5px solid var(--stroke-2);
  display: grid;
  place-items: center;
  color: transparent;
  transition: background 120ms, border-color 120ms;
}
.head-pick svg { width: 11px; height: 11px; stroke-width: 2.5; }
.head-pick.on {
  background: var(--accent);
  border-color: var(--accent);
  color: #FFFFFF;
}

.sort-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: inherit;
  font-weight: inherit;
  text-transform: inherit;
  letter-spacing: inherit;
  color: inherit;
}
.sort-btn:hover { color: var(--txt); }
.sort-btn .arrow { font-size: 9px; opacity: 0.3; }
.sort-btn.active { color: var(--txt); }
.sort-btn.active .arrow { opacity: 1; color: var(--accent); }
.col-size { justify-self: end; }
.col-date { justify-self: end; }
.col-actions { justify-self: end; }

.list-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  position: relative;
}
.vtop, .vbot { width: 100%; pointer-events: none; }

/* Virtualized List Row */
.row {
  display: grid;
  grid-template-columns: minmax(220px, 1fr) 104px 128px 136px;
  align-items: center;
  height: var(--row-h);
  padding: 0 14px;
  border-bottom: 1px solid var(--stroke);
  transition: background 90ms var(--ease);
}
.row:hover { background: var(--row-hover); }
.row.picked { background: var(--row-picked); }

.c-name {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.pick {
  width: 16px;
  height: 16px;
  border-radius: 4px;
  border: 1.5px solid var(--stroke-2);
  display: grid;
  place-items: center;
  color: transparent;
  flex-shrink: 0;
  opacity: 0;
  transition: opacity 100ms, background 120ms, border-color 120ms;
}
.pick svg { width: 11px; height: 11px; stroke-width: 2.5; }
.row:hover .pick,
.row.picked .pick,
body.select-mode .pick { opacity: 1; }
.row.picked .pick {
  background: var(--accent);
  border-color: var(--accent);
  color: #FFFFFF;
}

.ftype {
  width: 26px;
  height: 26px;
  border-radius: var(--r-sm);
  display: grid;
  place-items: center;
  flex-shrink: 0;
  background: var(--surface-2);
  border: 1px solid var(--stroke);
  color: var(--txt-2);
}
.ftype svg { width: 15px; height: 15px; }
.ftype.folder { color: var(--c-folder); background: var(--accent-soft); border-color: transparent; }
.ftype.image { color: var(--c-img); }
.ftype.video { color: var(--c-vid); }
.ftype.audio { color: var(--c-aud); }
.ftype.code { color: var(--c-code); }
.ftype.archive, .ftype.apk { color: var(--c-arc); }
.ftype.pdf { color: var(--c-pdf); }
.ftype.text { color: var(--c-txt); }

.txt {
  display: flex;
  flex-direction: column;
  min-width: 0;
  flex: 1;
}
.name.link {
  text-align: left;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--txt);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.name.link:hover { color: var(--accent); }
.txt .sub {
  display: none;
  font-family: var(--mono);
  font-size: 11px;
  color: var(--txt-3);
}

.meta {
  justify-self: end;
  font-family: var(--mono);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--txt-2);
  white-space: nowrap;
}

.c-acts {
  justify-self: end;
  display: flex;
  align-items: center;
  gap: 3px;
  opacity: 0;
  transition: opacity 100ms var(--ease);
}
.row:hover .c-acts,
.row:focus-within .c-acts { opacity: 1; }

.act {
  width: 28px;
  height: 28px;
  border-radius: var(--r-sm);
  display: grid;
  place-items: center;
  color: var(--txt-2);
  transition: background 110ms, color 110ms;
}
.act svg { width: 14.5px; height: 14.5px; }
.act:hover { background: var(--surface-3); color: var(--txt); }
.act.del:hover { background: var(--danger-soft); color: var(--danger); }
.act.more { display: none; }

/* Grid Mode */
.rows.grid-mode {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: 10px;
  padding: 14px;
}
.rows.grid-mode .row {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  height: auto;
  padding: 10px;
  border: 1px solid var(--stroke);
  border-radius: var(--r-md);
  background: var(--surface-2);
  position: relative;
}
.rows.grid-mode .row:hover { border-color: var(--stroke-2); background: var(--surface-3); }
.rows.grid-mode .c-name { flex-direction: column; align-items: stretch; gap: 8px; }
.rows.grid-mode .pick { position: absolute; top: 8px; left: 8px; z-index: 2; background: var(--surface); }
.rows.grid-mode .ftype {
  width: 100%;
  height: 96px;
  border-radius: var(--r-sm);
  overflow: hidden;
}
.rows.grid-mode .ftype svg { width: 28px; height: 28px; }
.rows.grid-mode .ftype img.thumb { width: 100%; height: 100%; object-fit: cover; }
.rows.grid-mode .txt .sub { display: block; margin-top: 2px; }
.rows.grid-mode .meta { display: none; }
.rows.grid-mode .c-acts {
  position: absolute;
  top: 6px;
  right: 6px;
  background: var(--surface);
  border: 1px solid var(--stroke);
  border-radius: var(--r-sm);
  padding: 2px;
}

/* Statusbar Footer */
.statusbar {
  height: 30px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 0 14px;
  background: var(--surface-2);
  border-top: 1px solid var(--stroke);
  font-family: var(--mono);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--txt-3);
}
.statusbar .stat { display: inline-flex; align-items: center; gap: 6px; }
.statusbar .spacer { flex: 1; }

/* Skeleton & Empty States */
.skeleton { display: none; padding: 12px 14px; flex-direction: column; gap: 10px; }
.skeleton.show { display: flex; }
.sk { display: flex; align-items: center; gap: 12px; height: 34px; }
.sk i {
  display: block;
  height: 12px;
  border-radius: 4px;
  background: var(--surface-2);
}
.sk i.sq { width: 24px; height: 24px; }
.sk i.w1 { width: 32%; }
.sk i.w2 { width: 46%; }
.sk i.w3 { width: 24%; }

.empty {
  display: none;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 40px 20px;
  gap: 10px;
}
.empty.show { display: flex; }
.empty-ico {
  width: 48px;
  height: 48px;
  border-radius: var(--r-md);
  background: var(--surface-2);
  border: 1px solid var(--stroke);
  display: grid;
  place-items: center;
  color: var(--txt-3);
}
.empty-ico svg { width: 22px; height: 22px; }
.empty h3 { font-size: 15px; font-weight: 600; }
.empty p { font-size: 13px; color: var(--txt-2); max-width: 320px; }

/* ─── Drag-and-Drop Overlay ────────────────────────────────────────────── */
.drop {
  position: fixed;
  inset: 0;
  z-index: 80;
  background: var(--scrim);
  display: none;
  place-items: center;
  padding: 24px;
}
.drop.show { display: grid; }
.drop-in {
  padding: 36px 48px;
  border-radius: var(--r-lg);
  background: var(--surface);
  border: 2px dashed var(--accent);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  text-align: center;
}
.drop-in svg { width: 32px; height: 32px; color: var(--accent); }
.drop-in b { font-size: 16px; }
.drop-in small { color: var(--txt-2); font-size: 13px; }

/* ─── Toasts & Upload Pill ─────────────────────────────────────────────── */
.toasts {
  position: fixed;
  right: 16px;
  bottom: 42px;
  z-index: 95;
  display: flex;
  flex-direction: column;
  gap: 8px;
  pointer-events: none;
}
.toast {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 14px;
  border-radius: var(--r-sm);
  background: var(--surface);
  border: 1px solid var(--stroke-2);
  color: var(--txt);
  font-size: 12.5px;
  font-weight: 500;
  box-shadow: var(--sh-pop);
  pointer-events: auto;
}
.toast.ok { border-left: 3px solid var(--ok); }
.toast.err { border-left: 3px solid var(--danger); }

.upload-pill {
  position: fixed;
  left: 50%;
  bottom: 42px;
  transform: translateX(-50%);
  z-index: 92;
  display: none;
  align-items: center;
  gap: 10px;
  padding: 8px 14px;
  border-radius: var(--r-sm);
  background: var(--surface);
  border: 1px solid var(--accent);
  box-shadow: var(--sh-pop);
  font-size: 12.5px;
  font-weight: 600;
}
.upload-pill.show { display: flex; }
.up-pct { font-family: var(--mono); color: var(--accent); }
.spin {
  width: 14px;
  height: 14px;
  border: 2px solid var(--stroke-2);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: fb-spin 0.7s linear infinite;
}
@keyframes fb-spin { to { transform: rotate(360deg); } }

/* ─── Modals / Sheets / Editor / Previewer ─────────────────────────────── */
.backdrop {
  position: fixed;
  inset: 0;
  z-index: 70;
  background: var(--scrim);
  display: none;
  place-items: center;
  padding: 16px;
}
.backdrop.open { display: grid; }

.sheet {
  width: 100%;
  max-width: 520px;
  max-height: 88dvh;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border: 1px solid var(--stroke-2);
  border-radius: var(--r-lg);
  box-shadow: var(--sh-sheet);
  overflow: hidden;
}
.sheet.sm { max-width: 420px; }
.sheet.lg { max-width: 860px; height: 82dvh; }
.sheet.xl { max-width: 960px; max-height: 90dvh; }
.sheet-grab { display: none; }

.sheet-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--stroke);
  background: var(--surface-2);
}
.sheet-title { display: flex; align-items: center; gap: 10px; min-width: 0; }
.sheet-title .glyph {
  width: 30px;
  height: 30px;
  border-radius: var(--r-sm);
  background: var(--surface);
  border: 1px solid var(--stroke);
  display: grid;
  place-items: center;
  color: var(--accent);
  flex-shrink: 0;
}
.sheet-title .nm {
  display: flex;
  flex-direction: column;
  min-width: 0;
  font-size: 14px;
  font-weight: 600;
}
.sheet-title .nm > span:first-child {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sheet-title .nm small {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--txt-3);
}

.close-x {
  width: 28px;
  height: 28px;
  border-radius: var(--r-sm);
  display: grid;
  place-items: center;
  font-size: 18px;
  color: var(--txt-2);
}
.close-x:hover { background: var(--row-hover); color: var(--txt); }

.sheet-body {
  padding: 16px;
  overflow-y: auto;
  flex: 1;
  min-height: 0;
}
.sheet-foot {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 11px 16px;
  border-top: 1px solid var(--stroke);
  background: var(--surface-2);
}

.field { display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px; }
.field label {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--txt-2);
}
.field input {
  height: 36px;
  padding: 0 10px;
  border-radius: var(--r-sm);
  border: 1px solid var(--stroke-2);
  background: var(--bg);
  color: var(--txt);
  outline: none;
}
.field input:focus { border-color: var(--accent); }
.err-msg {
  font-size: 12px;
  color: var(--danger);
  min-height: 16px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 34px;
  padding: 0 14px;
  border-radius: var(--r-sm);
  border: 1px solid var(--stroke-2);
  background: var(--surface);
  color: var(--txt);
  font-size: 13px;
  font-weight: 600;
}
.btn:hover { background: var(--surface-3); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #FFFFFF; }
.btn.primary:hover { background: var(--accent-hover); }
.btn.danger { background: var(--danger); border-color: var(--danger); color: #FFFFFF; }

/* Code Editor */
.edit-area {
  width: 100%;
  height: 100%;
  min-height: 320px;
  border: 0;
  outline: none;
  resize: none;
  padding: 14px 16px;
  background: var(--bg);
  color: var(--txt);
  font-family: var(--mono);
  font-size: 13px;
  line-height: 1.6;
  white-space: pre;
  overflow: auto;
}
.edit-area.wrap { white-space: pre-wrap; word-break: break-word; }
.edit-meta {
  display: flex;
  align-items: center;
  gap: 12px;
  font-family: var(--mono);
  font-size: 11.5px;
  color: var(--txt-3);
  margin-right: auto;
}
.dirty-dot {
  display: none;
  padding: 2px 6px;
  border-radius: 4px;
  background: var(--warn-soft);
  color: var(--warn);
  font-size: 11px;
  font-weight: 600;
}
.dirty-dot.show { display: inline-block; }

/* Previewer */
.prev-body {
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg);
  padding: 16px;
  min-height: 300px;
}
.prev-body img, .prev-body video {
  max-width: 100%;
  max-height: 68dvh;
  border-radius: var(--r-sm);
}
.prev-body audio { width: 100%; max-width: 460px; }
.prev-body iframe { width: 100%; height: 68dvh; border: 0; border-radius: var(--r-sm); background: #FFFFFF; }
.prev-body pre {
  width: 100%;
  max-height: 68dvh;
  overflow: auto;
  padding: 14px;
  border-radius: var(--r-sm);
  background: var(--surface);
  border: 1px solid var(--stroke);
  font-family: var(--mono);
  font-size: 12.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
}

/* Mobile Action Sheet & Shortcuts Grid */
.act-list { display: flex; flex-direction: column; gap: 4px; }
.act-list button {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  height: 40px;
  padding: 0 12px;
  border-radius: var(--r-sm);
  font-size: 13.5px;
  font-weight: 500;
  color: var(--txt);
}
.act-list button:hover { background: var(--row-hover); }
.act-list button.danger { color: var(--danger); }

.kbd-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
}
.kbd-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 10px;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  border: 1px solid var(--stroke);
  font-size: 12.5px;
}
.kbd-item kbd {
  font-family: var(--mono);
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 4px;
  background: var(--surface);
  border: 1px solid var(--stroke-2);
  color: var(--txt-2);
}

/* Mobile FAB */
.fab {
  display: none;
  position: fixed;
  right: 16px;
  bottom: calc(44px + var(--safe-b));
  z-index: 30;
  align-items: center;
  gap: 7px;
  height: 44px;
  padding: 0 16px;
  border-radius: var(--r-md);
  background: var(--accent);
  color: #FFFFFF;
  font-size: 13px;
  font-weight: 600;
  box-shadow: 0 8px 24px rgba(240, 90, 34, 0.35);
}

/* ─── Responsive (Mobile <= 860px) ─────────────────────────────────────── */
@media (max-width: 860px) {
  .sidebar {
    position: fixed;
    top: 0;
    left: 0;
    bottom: 0;
    transform: translateX(-100%);
    transition: transform 200ms var(--ease);
    box-shadow: var(--sh-sheet);
  }
  .sidebar.open { transform: translateX(0); }
  .sidebar-close { display: inline-flex; }
  .mobile-menu-btn { display: inline-flex; }

  .search { width: 112px; }
  .search:focus-within { width: 150px; }
  .search .kbd { display: none; }
  #helpBtn { display: none; }
  .icon-btn .lbl { display: none; }
  .tool .lbl { display: none; }
  .toolbar .upload-split { display: none; }
  .fab { display: inline-flex; }
  body:not(.select-mode) .pick { display: none; }

  .list-head { display: none; }
  .row {
    grid-template-columns: 1fr auto;
    --row-h: 54px;
    height: 54px;
    padding: 0 12px;
  }
  .meta { display: none; }
  .txt .sub { display: block; margin-top: 1px; }
  .c-acts { opacity: 1; }
  .c-acts .act:not(.more) { display: none; }
  .c-acts .act.more { display: grid; }
  .hide-xs { display: none !important; }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation: none !important; transition: none !important; }
}

</style>
<script>
/* Theme before first paint — no flash. */
try {
  var _t = localStorage.getItem('fb_theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  document.documentElement.setAttribute('data-theme', _t);
} catch (e) {}
</script>
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#eef0fb">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#070912">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='14' fill='%23141413'/><path d='M14 22a4 4 0 0 1 4-4h10l4 4h14a4 4 0 0 1 4 4v18a4 4 0 0 1-4 4H18a4 4 0 0 1-4-4z' fill='%23F4F3EF'/><circle cx='49' cy='15' r='4.5' fill='%23F05A22'/></svg>">
</head>
<body>

<noscript>
  <div style="position:fixed;inset:0;z-index:999;display:grid;place-items:center;padding:24px;text-align:center;background:var(--bg);color:var(--txt);font:600 14px/1.6 system-ui,sans-serif">
    FileBase needs JavaScript to list and manage files. / FileBase 需要启用 JavaScript 才能管理文件。
  </div>
</noscript>

<div class="progress" id="progress" role="progressbar" aria-hidden="true"></div>

<div class="drop" id="dropOverlay" aria-hidden="true">
  <div class="drop-in">
    <svg viewBox="0 0 24 24"><path d="M12 16V4m0 0L7 9m5-5 5 5"/><path d="M4 17v2a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-2"/></svg>
    <b data-i18n="dropFiles">Drop files to upload</b>
    <small data-i18n="dropHint">They land in the folder you are viewing</small>
  </div>
</div>

<div class="toasts" id="toastContainer" role="status" aria-live="polite"></div>

<div class="upload-pill" id="uploadPill" role="status" aria-live="polite">
  <span class="spin"></span>
  <span id="uploadPillText" data-i18n="uploading">Uploading…</span>
  <span class="up-pct" id="uploadPillPct">0%</span>
</div>

<div class="sidebar-backdrop" id="sidebarBackdrop"></div>

<div class="shell">
  <!-- ═══ Left Sidebar ══════════════════════════════════════════════════ -->
  <aside class="sidebar" id="sidebar" aria-label="Workspace navigation">
    <div class="sidebar-top">
      <button class="brand" id="brandHome" type="button" title="Home">
        <span class="brand-logo" aria-hidden="true">
          <svg viewBox="0 0 24 24">
            <rect x="2" y="2" width="20" height="20" rx="5" fill="currentColor" fill-opacity="0.1" stroke="currentColor" stroke-width="1.5"/>
            <path d="M6.5 9.2a1.2 1.2 0 0 1 1.2-1.2h3.1l1.4 1.4h4.1a1.2 1.2 0 0 1 1.2 1.2v5.2a1.2 1.2 0 0 1-1.2 1.2H7.7a1.2 1.2 0 0 1-1.2-1.2z" fill="currentColor"/>
            <circle cx="17.6" cy="6.4" r="1.8" fill="var(--accent)"/>
          </svg>
        </span>
        <span class="brand-text">FileBase<small data-i18n="brandSub">file server</small></span>
      </button>
      <button class="sidebar-close" id="sidebarClose" type="button" aria-label="Close sidebar">&times;</button>
    </div>

    <div class="sidebar-scroll">
      <div>
        <div class="nav-section-label" data-i18n="quick">Jump to</div>
        <div class="chips" id="chips" aria-label="Quick access"></div>
      </div>

      <div>
        <div class="nav-section-label">Filter</div>
        <div class="chips" id="catChips" aria-label="Category filter">
          <button type="button" class="chip cat active" data-cat="all">
            <svg viewBox="0 0 24 24"><rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/></svg>
            <span data-i18n="catAll">All</span>
          </button>
          <button type="button" class="chip cat" data-cat="folder">
            <svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
            <span data-i18n="catFolders">Folders</span>
          </button>
          <button type="button" class="chip cat" data-cat="media">
            <svg viewBox="0 0 24 24"><rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><circle cx="9" cy="10" r="1.5"/><path d="M4.5 17l4.4-4.4 3 3 3.2-3.2 4.4 4.4"/></svg>
            <span data-i18n="catMedia">Media</span>
          </button>
          <button type="button" class="chip cat" data-cat="doc">
            <svg viewBox="0 0 24 24"><path d="M6 3.5h7.5L18 8v12.5H6z"/><path d="M13.5 3.5V8H18"/><path d="M9 12.5h6M9 16h4"/></svg>
            <span data-i18n="catDocs">Docs &amp; Code</span>
          </button>
          <button type="button" class="chip cat" data-cat="arc">
            <svg viewBox="0 0 24 24"><rect x="4" y="4.5" width="16" height="4.5" rx="1.5"/><path d="M6 9v9.5a1.5 1.5 0 0 0 1.5 1.5h9A1.5 1.5 0 0 0 18 18.5V9"/></svg>
            <span data-i18n="catArc">Archives</span>
          </button>
        </div>
      </div>
    </div>

    <div class="sidebar-foot">
      <div class="storage-meter" id="storageMeter">
        <div class="storage-top">
          <span data-i18n="serving">Storage</span>
          <span id="statusFree">—</span>
        </div>
        <span class="storage-bar"><span class="storage-fill" id="storageFill"></span></span>
      </div>
      <div class="storage-root">
        <span class="dot"></span>
        <span class="path" id="statusPath">/sdcard</span>
      </div>
    </div>
  </aside>

  <!-- ═══ Main Workspace ════════════════════════════════════════════════ -->
  <div class="workspace">
    <header class="appbar">
      <button class="mobile-menu-btn" id="sidebarToggle" type="button" aria-label="Open navigation">
        <svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
      </button>
      <button class="icon-btn" id="btnUp" type="button" title="Up one level">
        <svg viewBox="0 0 24 24"><path d="M12 19V5m0 0-6 6m6-6 6 6"/></svg>
      </button>

      <nav class="crumbs" id="breadcrumb" aria-label="Breadcrumb"></nav>

      <div class="search" id="searchWrap">
        <svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5"/></svg>
        <input type="text" id="searchBox" data-i18n-placeholder="search" placeholder="Filter…" autocomplete="off" spellcheck="false" aria-label="Filter">
        <button class="search-clear" id="searchClear" type="button" aria-label="Clear filter">&times;</button>
        <span class="kbd">/</span>
      </div>

      <div class="actions">
        <button class="icon-btn admin" id="adminBtn" type="button" title="Admin" aria-label="Admin">
          <svg viewBox="0 0 24 24"><path d="M12 3l7.5 3.2v5.3c0 4.4-3 8.2-7.5 9.5-4.5-1.3-7.5-5.1-7.5-9.5V6.2z"/><path d="M9.2 12.2l2 2 3.6-3.8"/></svg>
          <span class="lbl" data-i18n="adminBtn">Admin</span>
        </button>
        <button class="icon-btn" id="helpBtn" type="button" title="Shortcuts (?)" aria-label="Shortcuts">
          <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9.5 9.2a2.5 2.5 0 1 1 3.3 2.4c-.9.4-1.3.9-1.3 1.9M12 16.8v.1"/></svg>
        </button>
        <button class="icon-btn" id="themeToggle" type="button" title="Theme" aria-label="Toggle theme">
          <span id="themeIcon"></span>
        </button>
        <button class="icon-btn lang" id="langToggle" type="button" aria-label="Switch language">中文</button>
      </div>
    </header>

    <section class="toolbar" aria-label="File actions">
      <div class="upload-split">
        <button class="tool tool-accent btn-upload" id="btnUpload" type="button" title="Upload (U)">
          <svg viewBox="0 0 24 24"><path d="M12 16V4m0 0-4.5 4.5M12 4l4.5 4.5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/></svg>
          <span class="lbl" data-i18n="upload">Upload</span>
        </button>
        <button class="tool tool-accent caret" id="btnUploadMenu" type="button" aria-label="Upload options" aria-haspopup="true">
          <svg viewBox="0 0 24 24"><path d="M7 10l5 5 5-5"/></svg>
        </button>
        <div class="menu" id="uploadMenu" role="menu">
          <button type="button" role="menuitem" data-pick="files">
            <span data-i18n="uploadFiles">Upload files</span>
          </button>
          <button type="button" role="menuitem" data-pick="folder">
            <span data-i18n="uploadFolder">Upload folder</span>
          </button>
        </div>
      </div>
      <input type="file" id="fileInput" multiple style="position:absolute;left:-9999px;top:0;width:1px;height:1px;opacity:0;overflow:hidden">
      <input type="file" id="folderInput" webkitdirectory directory multiple style="position:absolute;left:-9999px;top:0;width:1px;height:1px;opacity:0;overflow:hidden">

      <button class="tool" id="btnNewFolder" type="button" title="New folder (N)">
        <svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M12 11v5M9.5 13.5h5"/></svg>
        <span class="lbl" data-i18n="newFolder">Folder</span>
      </button>
      <button class="tool" id="btnNewFile" type="button" title="New file">
        <svg viewBox="0 0 24 24"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M12 12.5v5M9.5 15h5"/></svg>
        <span class="lbl" data-i18n="newFile">File</span>
      </button>
      <div class="sep" aria-hidden="true"></div>
      <button class="tool" id="btnSelect" type="button" title="Select (S)">
        <svg viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8.5 12.5l2.5 2.5 4.5-5"/></svg>
        <span class="lbl" data-i18n="select">Select</span>
      </button>
      <button class="tool" id="btnRefresh" type="button" title="Refresh (R)">
        <svg viewBox="0 0 24 24"><path d="M20.5 12a8.5 8.5 0 1 1-2.5-6"/><path d="M20.5 4v6h-6"/></svg>
        <span class="lbl" data-i18n="refresh">Refresh</span>
      </button>

      <div class="toolbar-spacer"></div>

      <div class="sort-wrap">
        <button class="tool" id="btnSort" type="button" title="Sort" aria-haspopup="true">
          <svg viewBox="0 0 24 24"><path d="M7 4v16m0 0-3.5-3.5M7 20l3.5-3.5"/><path d="M13 6h7M13 12h5M13 18h3"/></svg>
          <span class="lbl" data-i18n="sort">Sort</span>
        </button>
        <div class="menu" id="sortMenu" role="menu">
          <button type="button" role="menuitem" data-sort="0"><span data-i18n="sortName">Name</span><span class="sort-arrow-ind">↑</span></button>
          <button type="button" role="menuitem" data-sort="1"><span data-i18n="sortSize">Size</span><span class="sort-arrow-ind">↑</span></button>
          <button type="button" role="menuitem" data-sort="2"><span data-i18n="sortDate">Modified</span><span class="sort-arrow-ind">↑</span></button>
        </div>
      </div>

      <div class="view-seg" role="group" aria-label="View mode">
        <button type="button" class="active" id="viewListBtn" title="List view (G)" aria-label="List view">
          <svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
        </button>
        <button type="button" id="viewGridBtn" title="Grid view (G)" aria-label="Grid view">
          <svg viewBox="0 0 24 24"><rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/></svg>
        </button>
      </div>
    </section>

    <div class="selbar" id="selBar">
      <span class="n" id="selCount">0 selected</span>
      <button type="button" id="selAllBtn"><svg viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8.5 12.5l2.5 2.5 4.5-5"/></svg><span data-i18n="selectAll">Select all</span></button>
      <button type="button" id="selZip"><svg viewBox="0 0 24 24"><path d="M12 4v11m0 0-4-4m4 4 4-4"/><path d="M4 17v2a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-2"/></svg><span data-i18n="download">ZIP</span></button>
      <button type="button" id="selMove"><svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 13h6m0 0-2.5-2.5M15 13l-2.5 2.5"/></svg><span data-i18n="move">Move</span></button>
      <button type="button" class="danger" id="selDelete"><svg viewBox="0 0 24 24"><path d="M4 7h16M9 7V4.5h6V7M6 7l1 13h10l1-13"/></svg><span data-i18n="delete">Delete</span></button>
      <button type="button" id="selClear"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg><span data-i18n="cancel">Cancel</span></button>
    </div>

    <main class="list-card">
      <div class="list-head" id="listHead">
        <div class="head-name-wrap">
          <button class="head-pick" id="pickAllBtn" type="button" aria-label="Select all">
            <svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>
          </button>
          <button id="sortName" class="sort-btn" type="button"><span data-i18n="name">Name</span><span class="arrow">&#9650;</span></button>
        </div>
        <button id="sortSize" class="sort-btn col-size" type="button"><span data-i18n="size">Size</span><span class="arrow">&#9650;</span></button>
        <button id="sortDate" class="sort-btn col-date" type="button"><span data-i18n="modified">Modified</span><span class="arrow">&#9650;</span></button>
        <span class="col-actions" data-i18n="actions">Actions</span>
      </div>
      <div class="list-body" id="listBody" role="list">
        <div class="vtop" id="vTop"></div>
        <div class="rows" id="vRows"></div>
        <div class="vbot" id="vBot"></div>
      </div>
      <div class="skeleton" id="skeleton" aria-hidden="true">
        <div class="sk"><i class="sq"></i><i class="w2"></i></div>
        <div class="sk"><i class="sq"></i><i class="w1"></i></div>
        <div class="sk"><i class="sq"></i><i class="w3"></i></div>
        <div class="sk"><i class="sq"></i><i class="w2"></i></div>
        <div class="sk"><i class="sq"></i><i class="w1"></i></div>
      </div>
      <div class="empty" id="emptyState">
        <div class="empty-ico" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
        </div>
        <h3 id="emptyTitle" data-i18n="emptyDir">Empty folder</h3>
        <p id="emptyText" data-i18n="emptyHint">Drop files here, or upload something to get started.</p>
        <button class="tool tool-accent" id="emptyUpload" type="button">
          <svg viewBox="0 0 24 24"><path d="M12 16V4m0 0-4.5 4.5M12 4l4.5 4.5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/></svg>
          <span data-i18n="upload">Upload</span>
        </button>
      </div>
    </main>

    <div class="statusbar" role="status" aria-live="polite">
      <div class="stat"><span id="statusCount">0</span></div>
      <div class="stat hide-xs" id="statusFolders"></div>
      <div class="stat hide-xs" id="statusFiles"></div>
      <div class="stat hide-xs" id="statusSize"></div>
      <div class="spacer"></div>
      <div class="stat">PORT 6532</div>
    </div>
  </div>
</div>

<button class="fab" id="fabUpload" type="button">
  <svg viewBox="0 0 24 24"><path d="M12 16V4m0 0-4.5 4.5M12 4l4.5 4.5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/></svg>
  <span data-i18n="upload">Upload</span>
</button>


<div class="backdrop" id="editBackdrop" data-close="closeEdit">
  <div class="sheet" role="dialog" aria-modal="true" aria-labelledby="editTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph"><svg viewBox="0 0 24 24"><path d="M4 20h4l10-10a2.8 2.8 0 0 0-4-4L4 16z"/><path d="M13.5 6.5 17.5 10.5"/></svg></span>
        <span class="nm"><span id="editTitle">Edit file</span><small data-i18n="editSub">Changes stay on the device</small></span>
      </div>
      <button class="icon-btn" id="editWrapBtn" type="button" title="Toggle word wrap" aria-label="Toggle word wrap">
        <svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h13a3 3 0 1 1 0 6h-4m0 0 2-2m-2 2 2 2M4 18h5"/></svg>
      </button>
      <button class="close-x" type="button" data-close="closeEdit" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body">
      <textarea id="editContent" class="edit-area" spellcheck="false" wrap="off"></textarea>
      <div class="edit-bar">
        <span id="editStats">0 B</span>
        <span id="editCursor">Ln 1, Col 1</span>
        <span id="editDirty" class="dirty hide" data-i18n="unsavedBadge">Unsaved</span>
        <span style="margin-left:auto" data-i18n="saveHint">Ctrl / Cmd + S to save</span>
      </div>
    </div>
    <div class="sheet-foot">
      <button class="btn" type="button" data-close="closeEdit" data-i18n="cancel">Cancel</button>
      <button class="btn btn-primary" id="editSave" type="button" data-i18n="save">Save</button>
    </div>
  </div>
</div>

<!-- ═══ Name dialog ══════════════════════════════════════════════════════ -->
<div class="backdrop" id="nameBackdrop" data-close="closeNameModal">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="nameTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph" id="nameGlyph"><svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg></span>
        <span class="nm"><span id="nameTitle">New folder</span><small data-i18n="nameSub">Inside the current folder</small></span>
      </div>
      <button class="close-x" type="button" data-close="closeNameModal" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body">
      <div class="field">
        <span data-i18n="nameLabel">Name</span>
        <input type="text" id="nameInput" class="input" placeholder="Enter name…" data-i18n-placeholder="enterName" autocomplete="off">
      </div>
      <div class="field-error" id="nameError"></div>
    </div>
    <div class="sheet-foot">
      <button class="btn" type="button" data-close="closeNameModal" data-i18n="cancel">Cancel</button>
      <button class="btn btn-primary" id="nameConfirmBtn" type="button">Create</button>
    </div>
  </div>
</div>

<!-- ═══ Delete dialog ════════════════════════════════════════════════════ -->
<div class="backdrop" id="delBackdrop" data-close="closeDelModal">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="delTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph" style="background:linear-gradient(150deg,#ff8080,#d43b3b)"><svg viewBox="0 0 24 24"><path d="M12 4l8.5 15h-17z"/><path d="M12 10v4M12 16.6v.1"/></svg></span>
        <span class="nm"><span id="delTitle" data-i18n="deleteConfirm">Delete?</span><small data-i18n="deleteSub">This cannot be undone</small></span>
      </div>
      <button class="close-x" type="button" data-close="closeDelModal" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body"><p id="delMsg" style="font-size:13.5px;line-height:1.65;color:var(--txt-2)"></p></div>
    <div class="sheet-foot">
      <button class="btn" type="button" data-close="closeDelModal" data-i18n="cancel">Cancel</button>
      <button class="btn btn-danger" id="delConfirm" type="button" data-i18n="delete">Delete</button>
    </div>
  </div>
</div>

<!-- ═══ Login dialog ═════════════════════════════════════════════════════ -->
<div class="backdrop" id="loginBackdrop" data-close="closeLogin">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="loginTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph"><svg viewBox="0 0 24 24"><rect x="4.5" y="10.5" width="15" height="10" rx="3"/><path d="M8 10.5V8a4 4 0 0 1 8 0v2.5"/></svg></span>
        <span class="nm"><span id="loginTitle" data-i18n="adminLogin">Admin login</span><small data-i18n="loginSub">Unlocks the whole filesystem</small></span>
      </div>
      <button class="close-x" type="button" data-close="closeLogin" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body">
      <div class="field">
        <span data-i18n="username">Username</span>
        <input type="text" id="loginUser" class="input" placeholder="admin" autocomplete="username">
      </div>
      <div class="field">
        <span data-i18n="password">Password</span>
        <input type="password" id="loginPass" class="input" placeholder="••••••••" autocomplete="current-password">
      </div>
      <div class="field-error" id="loginError"></div>
    </div>
    <div class="sheet-foot">
      <button class="btn" type="button" data-close="closeLogin" data-i18n="cancel">Cancel</button>
      <button class="btn btn-primary" id="loginBtn" type="button" data-i18n="login">Log in</button>
    </div>
  </div>
</div>

<!-- ═══ Preview (with Gallery Navigation & Quick Edit) ═══════════════════ -->
<div class="backdrop" id="prevBackdrop" data-close="closePreview">
  <div class="sheet preview-sheet" role="dialog" aria-modal="true" aria-labelledby="prevTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph" id="prevGlyph"><svg viewBox="0 0 24 24"><path d="M6 3.5h7.5L18 8v12.5H6z"/><path d="M13.5 3.5V8H18"/></svg></span>
        <span class="nm"><span id="prevTitle">Preview</span><small id="prevSub"></small></span>
      </div>
      <button class="icon-btn" id="prevPrevBtn" type="button" title="Previous (←)" aria-label="Previous">
        <svg viewBox="0 0 24 24"><path d="M15 18l-6-6 6-6"/></svg>
      </button>
      <button class="icon-btn" id="prevNextBtn" type="button" title="Next (→)" aria-label="Next">
        <svg viewBox="0 0 24 24"><path d="M9 18l6-6-6-6"/></svg>
      </button>
      <button class="icon-btn" id="prevEditBtn" type="button" title="Edit" aria-label="Edit" style="display:none">
        <svg viewBox="0 0 24 24"><path d="M4 20h4l10-10a2.8 2.8 0 0 0-4-4L4 16z"/><path d="M13.5 6.5 17.5 10.5"/></svg>
      </button>
      <button class="icon-btn" id="prevDownload" type="button" title="Download" aria-label="Download">
        <svg viewBox="0 0 24 24"><path d="M12 4v11m0 0-4-4m4 4 4-4"/><path d="M4 17v2a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-2"/></svg>
      </button>
      <button class="close-x" type="button" data-close="closePreview" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body prev-body" id="prevBody"></div>
  </div>
</div>

<!-- ═══ Confirm (replaces the native confirm dialog) ═════════════════════ -->
<div class="backdrop" id="confirmBackdrop" data-close="closeConfirm">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="confirmTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph" id="confirmGlyph"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5"/><path d="M12 8v5M12 16.4v.1"/></svg></span>
        <span class="nm"><span id="confirmTitle">Confirm</span><small id="confirmSub"></small></span>
      </div>
      <button class="close-x" type="button" data-close="closeConfirm" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body"><p id="confirmMsg" style="font-size:13.5px;line-height:1.65;color:var(--txt-2)"></p></div>
    <div class="sheet-foot">
      <button class="btn" type="button" data-close="closeConfirm" data-i18n="cancel">Cancel</button>
      <button class="btn btn-primary" id="confirmOk" type="button">OK</button>
    </div>
  </div>
</div>

<!-- ═══ Move to… ═════════════════════════════════════════════════════════ -->
<div class="backdrop" id="moveBackdrop" data-close="closeMove">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="moveTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph"><svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 13h6m0 0-2.5-2.5M15 13l-2.5 2.5"/></svg></span>
        <span class="nm"><span id="moveTitle" data-i18n="moveTitle">Move to…</span><small data-i18n="moveSub">Destination folder path</small></span>
      </div>
      <button class="close-x" type="button" data-close="closeMove" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body">
      <div class="field">
        <span data-i18n="destPath">Destination</span>
        <input type="text" id="moveInput" class="input" placeholder="/Download" autocomplete="off" spellcheck="false">
      </div>
      <div class="field-error" id="moveError"></div>
    </div>
    <div class="sheet-foot">
      <button class="btn" type="button" data-close="closeMove" data-i18n="cancel">Cancel</button>
      <button class="btn btn-primary" id="moveConfirm" type="button" data-i18n="move">Move</button>
    </div>
  </div>
</div>

<!-- ═══ Action sheet ══════════════════════════════════════════════════════ -->
<div class="backdrop" id="actBackdrop" data-close="closeActions">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="actTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph" id="actGlyph"><svg viewBox="0 0 24 24"><path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/></svg></span>
        <span class="nm"><span id="actTitle">File</span><small id="actSub"></small></span>
      </div>
      <button class="close-x" type="button" data-close="closeActions" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body">
      <div class="act-list" id="actList"></div>
    </div>
  </div>
</div>

<!-- ═══ Keyboard Shortcuts Sheet ══════════════════════════════════════════ -->
<div class="backdrop" id="helpBackdrop" data-close="closeHelp">
  <div class="sheet sm" role="dialog" aria-modal="true" aria-labelledby="helpTitle">
    <div class="sheet-grab"></div>
    <div class="sheet-head">
      <div class="sheet-title">
        <span class="glyph"><svg viewBox="0 0 24 24"><rect x="3" y="6" width="18" height="12" rx="2.5"/><path d="M7 10h1M11 10h2M16 10h1M8 14h8"/></svg></span>
        <span class="nm"><span id="helpTitle" data-i18n="shortcutsTitle">Keyboard shortcuts</span><small data-i18n="shortcutsSub">Navigate faster with keys</small></span>
      </div>
      <button class="close-x" type="button" data-close="closeHelp" aria-label="Close">&times;</button>
    </div>
    <div class="sheet-body">
      <div class="kbd-grid">
        <div class="kbd-item"><span data-i18n="search">Filter…</span><kbd>/</kbd></div>
        <div class="kbd-item"><span data-i18n="upload">Upload</span><kbd>U</kbd></div>
        <div class="kbd-item"><span data-i18n="newFolder">Folder</span><kbd>N</kbd></div>
        <div class="kbd-item"><span data-i18n="refresh">Refresh</span><kbd>R</kbd></div>
        <div class="kbd-item"><span data-i18n="toggleView">List / Grid</span><kbd>G</kbd></div>
        <div class="kbd-item"><span data-i18n="select">Select</span><kbd>S</kbd></div>
        <div class="kbd-item"><span data-i18n="selectAll">Select all</span><kbd>Ctrl+A</kbd></div>
        <div class="kbd-item"><span data-i18n="up">Up</span><kbd>⌫</kbd></div>
      </div>
    </div>
  </div>
</div>

<script>
/* ══════════════════════════════════════════════════════════════════════════
   FileBase front-end
   · virtualised list (only visible rows exist in the DOM)
   · stale-while-revalidate directory cache, debounced filtering
   · batched uploads, keyboard shortcuts, URL + history sync
   ══════════════════════════════════════════════════════════════════════════ */
var App = (function () {
'use strict';

/* ─── i18n ───────────────────────────────────────────────────────────── */
var L = {
  en: {
    brandSub:"file server", title:"File manager",
    up:"Up", refresh:"Refresh", upload:"Upload", newFolder:"Folder", newFile:"File",
    search:"Filter…", name:"Name", size:"Size", modified:"Modified", actions:"Actions",
    edit:"Edit", delete:"Delete", rename:"Rename", download:"Download", open:"Open",
    cancel:"Cancel", save:"Save", create:"Create", more:"More",
    editSub:"Changes stay on the device", saveHint:"Ctrl / Cmd + S to save",
    newFolderTitle:"New folder", newFileTitle:"New file", renameTitle:"Rename",
    nameSub:"Inside the current folder", nameLabel:"Name", enterName:"Enter name…",
    deleteConfirm:"Delete?", deleteSub:"This cannot be undone",
    deleteFileMsg:"Delete file ", deleteFolderMsg:"Delete folder ", deleteEnd:"?",
    dropFiles:"Drop files to upload", dropHint:"They land in the folder you are viewing",
    uploaded:"Uploaded", failed:"Failed", deleted:"Deleted", renamed:"Renamed", saved:"Saved", created:"Created",
    cannotRead:"Cannot read file", tooLarge:"File is too large for the editor", binary:"Binary file — edit blocked",
    items:"items", folders:"folders", files:"files", totalSize:"total",
    emptyDir:"Empty folder", emptyHint:"Drop files here, or upload something to get started.",
    filterNoMatch:"Nothing matches", filterHint:"Try a different filter or clear it to see everything.",
    serving:"Serving", connected:"Connected", rootDir:"Root",
    adminLogin:"Admin login", adminBtn:"Admin", logout:"Log out", loginSub:"Unlocks the whole filesystem",
    username:"Username", password:"Password", login:"Log in", loginFailed:"Invalid credentials",
    adminOn:"Admin mode enabled", adminOff:"Signed out",
    unsavedBadge:"Unsaved", unsaved:"Unsaved changes", unsavedMsg:"Discard unsaved changes?",
    loadFailed:"Failed to load folder", actionFailed:"Action failed", invalidName:"Invalid name",
    alreadyExists:"A file or folder with that name already exists",
    quick:"Jump to", uploading:"Uploading…", uploadDone:"Upload finished", uploadFail:"Some files failed",
    editStats:"{n} characters", cleared:"Filter cleared", copied:"Command copied",
    uploadHint:"Upload", newFolderChip:"New folder",
    select:"Select", selected:"{n} selected", selectAll:"Select all", clearSel:"Clear",
    move:"Move", moveTitle:"Move to…", moveSub:"Destination folder path", destPath:"Destination",
    moveDone:"Moved", moveFail:"Move failed", deleteMany:"Delete {n} items?",
    preview:"Preview", previewFail:"Cannot preview this file", downloadToView:"Download this file to view it",
    confirmTitle:"Are you sure?", confirmDelete:"Delete", unsavedTitle:"Discard changes?",
    keepEditing:"Keep editing", discard:"Discard", freeSpace:"free",
    uploadFiles:"Upload files", uploadFolder:"Upload folder", loading:"Loading…",
    sort:"Sort", sortName:"Name", sortSize:"Size", sortDate:"Modified date",
    copyPath:"Copy path", pathCopied:"Path copied", logoutConfirm:"Leave admin mode?",
    logoutSub:"You will be back in the /sdcard sandbox", logoutOk:"Log out",
    catAll:"All", catFolders:"Folders", catMedia:"Media", catDocs:"Docs & Code", catArc:"Archives",
    shortcutsTitle:"Keyboard shortcuts", shortcutsSub:"Navigate faster with keys", toggleView:"List / Grid",
  },
  zh: {
    brandSub:"文件服务器", title:"文件管理器",
    up:"返回", refresh:"刷新", upload:"上传", newFolder:"文件夹", newFile:"文件",
    search:"搜索…", name:"名称", size:"大小", modified:"修改时间", actions:"操作",
    edit:"编辑", delete:"删除", rename:"重命名", download:"下载", open:"打开",
    cancel:"取消", save:"保存", create:"创建", more:"更多",
    editSub:"修改只保存在本机", saveHint:"Ctrl / Cmd + S 保存",
    newFolderTitle:"新建文件夹", newFileTitle:"新建文件", renameTitle:"重命名",
    nameSub:"创建在当前文件夹内", nameLabel:"名称", enterName:"输入名称…",
    deleteConfirm:"确认删除？", deleteSub:"此操作不可撤销",
    deleteFileMsg:"删除文件 ", deleteFolderMsg:"删除文件夹 ", deleteEnd:"？",
    dropFiles:"拖放文件以上传", dropHint:"文件会保存到当前所在文件夹",
    uploaded:"已上传", failed:"失败", deleted:"已删除", renamed:"已重命名", saved:"已保存", created:"已创建",
    cannotRead:"无法读取文件", tooLarge:"文件过大，无法在编辑器中打开", binary:"二进制文件，禁止编辑",
    items:"项", folders:"个文件夹", files:"个文件", totalSize:"总计",
    emptyDir:"空文件夹", emptyHint:"把文件拖到这里，或点击上传开始使用。",
    filterNoMatch:"没有匹配项", filterHint:"换个关键词，或清空筛选查看全部。",
    serving:"服务中", connected:"已连接", rootDir:"根目录",
    adminLogin:"管理员登录", adminBtn:"管理", logout:"退出登录", loginSub:"解锁整个文件系统",
    username:"用户名", password:"密码", login:"登录", loginFailed:"用户名或密码错误",
    adminOn:"已进入管理员模式", adminOff:"已退出管理员模式",
    unsavedBadge:"未保存", unsaved:"有未保存的修改", unsavedMsg:"放弃未保存的修改？",
    loadFailed:"目录加载失败", actionFailed:"操作失败", invalidName:"名称无效",
    alreadyExists:"已存在同名文件或文件夹",
    quick:"快速跳转", uploading:"正在上传…", uploadDone:"上传完成", uploadFail:"部分文件上传失败",
    editStats:"{n} 个字符", cleared:"已清空筛选", copied:"命令已复制",
    uploadHint:"上传", newFolderChip:"新建文件夹",
    select:"多选", selected:"已选 {n} 项", selectAll:"全选", clearSel:"清空",
    move:"移动", moveTitle:"移动到…", moveSub:"输入目标文件夹路径", destPath:"目标路径",
    moveDone:"已移动", moveFail:"移动失败", deleteMany:"删除 {n} 个项目？",
    preview:"预览", previewFail:"无法预览此文件", downloadToView:"下载后查看此文件",
    confirmTitle:"确认操作？", confirmDelete:"删除", unsavedTitle:"放弃修改？",
    keepEditing:"继续编辑", discard:"放弃", freeSpace:"可用",
    uploadFiles:"上传文件", uploadFolder:"上传文件夹", loading:"加载中…",
    sort:"排序", sortName:"名称", sortSize:"大小", sortDate:"修改时间",
    copyPath:"复制路径", pathCopied:"路径已复制", logoutConfirm:"退出管理员模式？",
    logoutSub:"将回到 /sdcard 沙箱", logoutOk:"退出登录",
    catAll:"全部", catFolders:"文件夹", catMedia:"媒体", catDocs:"文档与代码", catArc:"压缩包与安装包",
    shortcutsTitle:"键盘快捷键", shortcutsSub:"使用快捷键高效浏览与操作", toggleView:"列表 / 网格视图",
  }
};

var lang = localStorage.getItem('fb_lang') || ((navigator.language || '').toLowerCase().indexOf('zh') === 0 ? 'zh' : 'en');
function t(k) { var d = L[lang] || L.en; return d[k] != null ? d[k] : (L.en[k] != null ? L.en[k] : k); }

/* ─── State ──────────────────────────────────────────────────────────── */
var currentPath = '/';
var currentData = [];
var view = [];                 // filtered + sorted entries
var sortCol = +(localStorage.getItem('fb_sort_col') || 0);
var sortAsc = localStorage.getItem('fb_sort_asc') !== '0';
var viewMode = localStorage.getItem('fb_view_mode') || 'list';
var catFilter = 'all';
var loadSeq = 0;
var isAdmin = false;
var adminToken = localStorage.getItem('fb_admin_token') || '';
var nameMode = null, renameTarget = '';
var editingPath = '', editDirty = false, editWrap = false;
var delTarget = null, delIsDir = false;
var actTarget = null;
var dragDepth = 0;
var ROW_H = 56, rangeStart = -1, rangeEnd = -1, scrollRaf = 0;
var selection = new Set();       // entry names currently picked
var selectMode = false;
var previewEntry = null;
var confirmResolve = null;
var moveTargets = [];
var freeSpace = null, totalSpace = null, usedSpace = null;
var pressTimer = 0, pressStart = null, pressRow = null, longPressed = false;

var CACHE = new Map();         // path -> {t, entries, etag}
var dirAbort = null;
var statsAt = 0;
var CACHE_TTL = 20000, CACHE_MAX = 14;

/* ─── Tiny helpers ───────────────────────────────────────────────────── */
function $(id) { return document.getElementById(id); }
function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function fmtSize(b) {
  if (b == null || isNaN(b)) return '—';
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(b < 10240 ? 1 : 0) + ' KB';
  if (b < 1073741824) return (b / 1048576).toFixed(b < 10485760 ? 1 : 0) + ' MB';
  return (b / 1073741824).toFixed(2) + ' GB';
}
function fmtDate(ts) {
  if (!ts) return '—';
  var d = new Date(ts * 1000), now = new Date();
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  var sameYear = d.getFullYear() === now.getFullYear();
  return d.toLocaleDateString([], sameYear ? { month: 'short', day: 'numeric' } : { year: 'numeric', month: 'short', day: 'numeric' });
}
function normPath(p) {
  if (!p) return '/';
  var clean = ('/' + p).replace(/\/+/g, '/').replace(/\/\.\//g, '/');
  if (clean.length > 1 && clean.charAt(clean.length - 1) === '/') clean = clean.slice(0, -1);
  return clean;
}
function dirOf(p) { var i = p.lastIndexOf('/'); return i <= 0 ? '/' : p.slice(0, i + 1); }
function baseOf(p) { return p.split('/').filter(Boolean).pop() || '/'; }
function joinPath(dir, name) { return (dir === '/' ? '' : dir) + '/' + name; }

function copyText(text) {
  var done = function () { toast(t('pathCopied'), 'ok'); };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else fallback();
  function fallback() {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); done(); } catch (e) {}
    ta.remove();
  }
}

/* ─── Icons ──────────────────────────────────────────────────────────── */
var ICONS = {
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  image: '<rect x="3.5" y="4.5" width="17" height="15" rx="3"/><circle cx="9" cy="10" r="1.6"/><path d="M4.5 17l4.4-4.4 3 3 3.2-3.2 4.4 4.4"/>',
  video: '<rect x="3.5" y="6" width="11.5" height="12" rx="2.5"/><path d="M15 10.6l5-2.6v8l-5-2.6z"/>',
  audio: '<path d="M9 17.5V6l9.5-2v11.5"/><circle cx="6.6" cy="18" r="2.4"/><circle cx="16.1" cy="15.8" r="2.4"/>',
  code: '<path d="M9.2 8.2L5 12l4.2 3.8M14.8 8.2L19 12l-4.2 3.8"/>',
  archive: '<rect x="4" y="4.5" width="16" height="4.5" rx="1.6"/><path d="M6 9v9.5a1.5 1.5 0 0 0 1.5 1.5h9A1.5 1.5 0 0 0 18 18.5V9"/><path d="M10.2 13.2h3.6"/>',
  apk: '<path d="M12 3.5l7.5 4.2v8.6L12 20.5l-7.5-4.2V7.7z"/><path d="M8.6 12.4h6.8M12 8.6v7.6"/>',
  pdf: '<path d="M6 3.5h7.5L18 8v12.5H6z"/><path d="M13.5 3.5V8H18"/><path d="M9 16.5c2.4.6 4-1.2 3-3.2-1.1-2.1-2.6.6-1.5 2.7.9 1.7 2.8 2.4 4.2 1.9"/>',
  text: '<path d="M6 3.5h7.5L18 8v12.5H6z"/><path d="M13.5 3.5V8H18"/><path d="M9 12.5h6M9 16h4"/>',
  file: '<path d="M6 3.5h7.5L18 8v12.5H6z"/><path d="M13.5 3.5V8H18"/>'
};
var TYPE_MAP = {
  image: 'jpg jpeg png gif webp bmp ico heic heif avif svg raw dng tif tiff',
  video: 'mp4 mkv avi mov webm 3gp flv m4v mpg mpeg ts',
  audio: 'mp3 wav flac ogg m4a aac opus wma mid midi amr',
  code: 'js mjs ts tsx jsx json html htm css scss less py rb go rs c h cpp cc hpp java kt kts swift php sh bash zsh yml yaml toml ini xml sql lua vue svelte gradle',
  archive: 'zip gz tar rar 7z bz2 xz zst tgz iso img apks xapk obb',
  apk: 'apk aab jar dex',
  pdf: 'pdf',
  text: 'txt md markdown log csv tsv readme conf cfg env properties'
};
var EXT_TYPE = {};
Object.keys(TYPE_MAP).forEach(function (type) {
  TYPE_MAP[type].split(' ').forEach(function (ext) { EXT_TYPE[ext] = type; });
});
function classify(entry) {
  if (entry.isdir) return 'folder';
  var i = entry.name.lastIndexOf('.');
  var ext = i > 0 ? entry.name.slice(i + 1).toLowerCase() : '';
  return EXT_TYPE[ext] || 'file';
}
function matchCategory(kind, cat) {
  if (!cat || cat === 'all') return true;
  if (cat === 'folder') return kind === 'folder';
  if (cat === 'media') return kind === 'image' || kind === 'video' || kind === 'audio';
  if (cat === 'doc') return kind === 'text' || kind === 'code' || kind === 'pdf' || kind === 'file';
  if (cat === 'arc') return kind === 'archive' || kind === 'apk';
  return true;
}
function iconSvg(kind) { return '<svg viewBox="0 0 24 24">' + (ICONS[kind] || ICONS.file) + '</svg>'; }

/* ─── Theme & language ───────────────────────────────────────────────── */
function systemTheme() { return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'; }
function getTheme() { return localStorage.getItem('fb_theme') || systemTheme(); }
function applyTheme() {
  var th = getTheme();
  document.documentElement.setAttribute('data-theme', th);
  var tc = document.getElementById('themeColor');
  if (tc) tc.setAttribute('content', th === 'dark' ? '#0D0D0C' : '#F4F2EE');
  var icon = $('themeIcon');
  if (icon) {
    icon.innerHTML = th === 'dark'
      ? '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4.6"/><path d="M12 2.5v2M12 19.5v2M4.2 4.2l1.4 1.4M18.4 18.4l1.4 1.4M2.5 12h2M19.5 12h2M4.2 19.8l1.4-1.4M18.4 5.6l1.4-1.4"/></svg>'
      : '<svg viewBox="0 0 24 24"><path d="M20.5 14A8.5 8.5 0 1 1 10 3.5a7 7 0 0 0 10.5 10.5z"/></svg>';
  }
}
function applyViewMode(mode) {
  viewMode = mode === 'grid' ? 'grid' : 'list';
  localStorage.setItem('fb_view_mode', viewMode);
  if ($('viewListBtn')) $('viewListBtn').classList.toggle('active', viewMode === 'list');
  if ($('viewGridBtn')) $('viewGridBtn').classList.toggle('active', viewMode === 'grid');
  var rows = $('vRows');
  if (rows) rows.classList.toggle('grid-mode', viewMode === 'grid');
  rangeStart = -1; rangeEnd = -1;
  renderList(true);
}
function applyLang() {
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  document.querySelectorAll('[data-i18n]').forEach(function (el) {
    var k = el.getAttribute('data-i18n');
    var d = L[lang] || L.en;
    if (d[k] != null) el.textContent = d[k];
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach(function (el) {
    var k = el.getAttribute('data-i18n-placeholder');
    var d = L[lang] || L.en;
    if (d[k] != null) el.placeholder = d[k];
  });
  $('langToggle').textContent = lang === 'zh' ? 'EN' : '中文';
  document.title = 'FileBase — ' + t('title');
  updateSortHeaders();
  updateSelBar();
  if (currentData.length || view.length) { buildView(); renderWindow(true); }
  renderChips();
}

/* ─── API ────────────────────────────────────────────────────────────── */
function authHeaders(extra) {
  var h = extra || {};
  if (isAdmin && adminToken) h['Authorization'] = 'Bearer ' + adminToken;
  return h;
}
async function api(endpoint, opts) {
  var o = Object.assign({}, opts || {});
  o.headers = authHeaders(o.headers || {});
  var res = await fetch('/api' + endpoint, o);
  var data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok) {
    var err = new Error((data && data.error) || ('HTTP ' + res.status));
    err.status = res.status;
    throw err;
  }
  return data || {};
}

/* ─── Progress ───────────────────────────────────────────────────────── */
var progTimer = 0;
function progress(pct) {
  var el = $('progress');
  if (!el) return;
  clearTimeout(progTimer);
  if (pct <= 0) {
    el.classList.remove('on');
    el.style.width = '0%';
    return;
  }
  el.classList.add('on');
  el.style.width = Math.max(4, Math.min(100, pct)) + '%';
  if (pct >= 100) progTimer = setTimeout(function () { progress(0); }, 340);
}

/* ─── Snackbar ───────────────────────────────────────────────────────── */
function toast(msg, type) {
  var box = $('toastContainer');
  var el = document.createElement('div');
  el.className = 'toast ' + (type || '');
  var glyph = type === 'err'
    ? '<path d="M12 7v6M12 16.6v.1"/>'
    : type === 'ok'
      ? '<path d="M5 12.5l4.5 4.5L19 7.5"/>'
      : '<circle cx="12" cy="12" r="8"/><path d="M12 8v4M12 15.6v.1"/>';
  el.innerHTML = '<span class="ti"><svg viewBox="0 0 24 24">' + glyph + '</svg></span><span>' + esc(msg) + '</span>';
  box.appendChild(el);
  while (box.children.length > 4) box.removeChild(box.firstChild);
  setTimeout(function () {
    el.classList.add('out');
    setTimeout(function () { el.remove(); }, 260);
  }, 3200);
}

/* ─── Breadcrumbs ────────────────────────────────────────────────────── */
function renderBreadcrumb() {
  var bc = $('breadcrumb');
  var parts = currentPath.split('/').filter(Boolean);
  var home = '<svg viewBox="0 0 24 24"><path d="M3.5 10.5L12 3.5l8.5 7"/><path d="M6 9.5V20h12V9.5"/></svg>';
  var rootLabel = parts.length ? '' : (isAdmin ? '/' : t('rootDir'));
  var html = '<button class="crumb' + (parts.length ? '' : ' current') + '" data-nav="/">' +
    home + (rootLabel ? '<span class="home-txt">' + esc(rootLabel) + '</span>' : '') + '</button>';
  var accum = '';
  var start = 0;
  if (parts.length > 4) start = parts.length - 4;
  for (var i = start; i < parts.length; i++) {
    accum += '/' + parts[i];
    if (i === start && start > 0) html += '<span class="crumb-sep">…</span>';
    var last = i === parts.length - 1;
    html += '<span class="crumb-sep">›</span>';
    html += last
      ? '<span class="crumb current">' + esc(parts[i]) + '</span>'
      : '<button class="crumb" data-nav="' + esc(accum) + '">' + esc(parts[i]) + '</button>';
  }
  bc.innerHTML = html;
  bc.scrollLeft = bc.scrollWidth;
}

/* ─── Quick access chips ─────────────────────────────────────────────── */
var QUICK_COMMON = [
  { p: '/Download', k: 'download' },
  { p: '/DCIM', k: null },
  { p: '/Pictures', k: null },
  { p: '/Movies', k: null },
  { p: '/Music', k: null },
  { p: '/Documents', k: null }
];
var QUICK_ADMIN = [
  { p: '/', k: 'rootDir' },
  { p: '/sdcard', k: null, n: 'sdcard' },
  { p: '/data', k: null, n: 'data' },
  { p: '/system', k: null, n: 'system' },
  { p: '/sdcard/Download', k: 'download' }
];
function renderChips() {
  var box = $('chips');
  if (!box) return;
  var list = isAdmin ? QUICK_ADMIN : QUICK_COMMON;
  var html = '<button class="chip' + (currentPath === '/' ? ' active' : '') + '" data-nav="/">' +
    '<svg viewBox="0 0 24 24"><path d="M3 10.5L12 3l9 7.5V20a1 1 0 0 1-1 1h-5.5v-6.5h-5V21H4a1 1 0 0 1-1-1z"/></svg>' +
    '<span>' + esc(isAdmin ? '/' : t('rootDir')) + '</span></button>';
  list.forEach(function (item) {
    if (item.p === '/') return;
    var label = item.k ? t(item.k) : (item.n || item.p.replace(/^\//, ''));
    if (item.p === '/sdcard/Download') label = 'Download';
    var active = currentPath === item.p || (item.p !== '/' && currentPath.indexOf(item.p + '/') === 0);
    html += '<button class="chip' + (active ? ' active' : '') + '" data-nav="' + esc(item.p) + '">' +
      '<svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>' +
      '<span>' + esc(label) + '</span></button>';
  });
  box.innerHTML = html;
}

/* ─── Filter / sort / virtual list ───────────────────────────────────── */
function buildView() {
  var q = ($('searchBox').value || '').trim().toLowerCase();
  var out = [];
  var i, e;
  for (i = 0; i < currentData.length; i++) {
    e = currentData[i];
    if (catFilter !== 'all' && !matchCategory(e._kind, catFilter)) continue;
    if (q && e._n.indexOf(q) === -1) continue;
    out.push(e);
  }
  var col = sortCol, asc = sortAsc ? 1 : -1;
  out.sort(function (a, b) {
    if (a.isdir !== b.isdir) return a.isdir ? -1 : 1;   // folders always lead
    var r = 0;
    if (col === 1) r = (a.size || 0) - (b.size || 0);
    else if (col === 2) r = (a.mtime || 0) - (b.mtime || 0);
    else r = a._n < b._n ? -1 : a._n > b._n ? 1 : 0;
    return r * asc;
  });
  view = out;
}

function measureRow() {
  ROW_H = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--row-h')) || 56;
}

function renderWindow(force) {
  measureRow();
  var body = $('listBody');
  var rows = $('vRows');
  var total = view.length;
  if (rows) rows.classList.toggle('grid-mode', viewMode === 'grid');

  if (viewMode === 'grid') {
    var gridEnd = Math.min(total, 240);
    if (!force && rangeStart === 0 && rangeEnd === gridEnd) return;
    rangeStart = 0; rangeEnd = gridEnd;
    var gHtml = '';
    for (var gi = 0; gi < gridEnd; gi++) gHtml += rowHtml(view[gi], gi, gi);
    rows.innerHTML = gHtml;
    $('vTop').style.height = '0px';
    $('vBot').style.height = (window.innerWidth <= 820 ? '78px' : '0px');
    return;
  }

  var vh = body.clientHeight || 420;
  var top = body.scrollTop || 0;
  var overscan = 6;
  var start = Math.max(0, Math.floor(top / ROW_H) - overscan);
  var end = Math.min(total, Math.ceil((top + vh) / ROW_H) + overscan);
  if (start === end && total) end = Math.min(total, start + 1);
  if (!force && start === rangeStart && end === rangeEnd) return;
  if (!force && rows) rows.classList.remove('enter');

  var oldStart = rangeStart, oldEnd = rangeEnd;
  rangeStart = start; rangeEnd = end;

  var i, html = '';
  if (!force && oldStart >= 0 && oldEnd > oldStart && start < oldEnd && end > oldStart && rows.children.length === (oldEnd - oldStart)) {
    while (rows.firstElementChild && +rows.firstElementChild.getAttribute('data-idx') < start) {
      rows.removeChild(rows.firstElementChild);
    }
    while (rows.lastElementChild && +rows.lastElementChild.getAttribute('data-idx') >= end) {
      rows.removeChild(rows.lastElementChild);
    }
    if (start < oldStart) {
      var pre = '';
      for (i = start; i < Math.min(oldStart, end); i++) pre += rowHtml(view[i], i, 0);
      if (pre) rows.insertAdjacentHTML('afterbegin', pre);
    }
    if (end > oldEnd) {
      var post = '';
      for (i = Math.max(oldEnd, start); i < end; i++) post += rowHtml(view[i], i, 0);
      if (post) rows.insertAdjacentHTML('beforeend', post);
    }
  } else {
    for (i = start; i < end; i++) html += rowHtml(view[i], i, i - start);
    rows.innerHTML = html;
  }
  $('vTop').style.height = (start * ROW_H) + 'px';
  $('vBot').style.height = Math.max(0, (total - end) * ROW_H + (window.innerWidth <= 820 ? 78 : 0)) + 'px';
}

function enterRows() {
  var rows = $('vRows');
  if (!rows) return;
  rows.classList.remove('enter');
  void rows.offsetWidth;
  rows.classList.add('enter');
  setTimeout(function () { rows.classList.remove('enter'); }, 620);
}

function rowHtml(e, idx, relIdx) {
  var kind = e._kind;
  var isDir = e.isdir;
  var size = isDir ? '' : fmtSize(e.size);
  var date = isDir ? '' : fmtDate(e.mtime);
  var acts = '';
  if (!isDir) acts += actBtn('download', 'download', t('download'));
  if (e.editable) acts += actBtn('edit', 'edit', t('edit'));
  acts += actBtn('rename', 'rename', t('rename'));
  acts += actBtn('delete', 'delete del', t('delete'));
  var picked = selection.has(e.name);
  var delay = (relIdx != null ? Math.max(0, Math.min(relIdx, 14)) : Math.min(idx, 14)) * 16;
  var nameCell = '<button class="name link" type="button" data-act="' +
    (isDir ? 'nav' : 'preview') + '" data-idx="' + idx + '">' + esc(e.name) + '</button>';
  var ftypeInner = (viewMode === 'grid' && kind === 'image' && e.size <= 16 * 1024 * 1024)
    ? '<img class="thumb" loading="lazy" src="' + esc(previewUrl(e.name)) + '" alt="">'
    : iconSvg(kind);
  return '<div class="row' + (picked ? ' picked' : '') + '" role="listitem" data-idx="' + idx +
    '" style="--d:' + delay + 'ms">' +
    '<div class="c-name">' +
      '<button class="pick" type="button" data-act="pick" data-idx="' + idx + '" aria-label="' + esc(t('select')) + '">' +
        '<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg></button>' +
      '<span class="ftype ' + kind + '">' + ftypeInner + '</span>' +
      '<span class="txt">' + nameCell + (isDir ? '' : '<span class="sub">' + esc(size) + ' · ' + esc(date) + '</span>') + '</span></div>' +
    '<div class="meta">' + esc(size) + '</div>' +
    '<div class="meta">' + esc(date) + '</div>' +
    '<div class="c-acts">' + acts +
      '<button class="act more" type="button" data-act="sheet" data-idx="' + idx + '" aria-label="' + esc(t('more')) + '">' +
      '<svg viewBox="0 0 24 24"><circle cx="6" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="18" cy="12" r="1.4"/></svg></button>' +
    '</div></div>';
}

var ACTION_ICONS = {
  download: '<path d="M12 4v11m0 0-4-4m4 4 4-4"/><path d="M4 17v2a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-2"/>',
  edit: '<path d="M4 20h4l10-10a2.8 2.8 0 0 0-4-4L4 16z"/><path d="M13.5 6.5 17.5 10.5"/>',
  rename: '<path d="M4 7h10M9 4v6M4 17h9"/><path d="M15 12l5 5m0-5-5 5"/>',
  delete: '<path d="M4 7h16M9 7V4.5h6V7M6 7l1 13h10l1-13"/>',
  preview: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
  move: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 13h6m0 0-2.5-2.5M15 13l-2.5 2.5"/>',
  open: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9.5 13.5l3-3 3 3"/>',
  select: '<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M8.5 12.5l2.5 2.5 4.5-5"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2.5"/><path d="M6 15H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/>'
};
function actBtn(act, cls, label) {
  return '<button class="act ' + cls + '" type="button" data-act="' + act + '" aria-label="' + esc(label) + '" title="' + esc(label) + '">' +
    '<svg viewBox="0 0 24 24">' + ACTION_ICONS[act] + '</svg></button>';
}

function renderList(force) {
  var body = $('listBody');
  var empty = $('emptyState');
  var sk = $('skeleton');
  sk.classList.remove('show');
  if (!view.length) {
    body.style.display = 'none';
    empty.classList.add('show');
    if (currentData.length === 0) {
      $('emptyTitle').textContent = t('emptyDir');
      $('emptyText').textContent = t('emptyHint');
      $('emptyUpload').style.display = '';
    } else {
      $('emptyTitle').textContent = t('filterNoMatch');
      $('emptyText').textContent = t('filterHint');
      $('emptyUpload').style.display = 'none';
    }
    $('vRows').innerHTML = '';
    $('vTop').style.height = '0px';
    $('vBot').style.height = '0px';
    return;
  }
  empty.classList.remove('show');
  body.style.display = '';
  renderWindow(true);
  if (force && viewMode === 'list') {
    var maxScroll = Math.max(0, view.length * ROW_H - body.clientHeight);
    if (body.scrollTop > maxScroll) {
      body.scrollTop = maxScroll;
      renderWindow(true);
    }
  }
}

function showSkeleton() {
  $('emptyState').classList.remove('show');
  $('listBody').style.display = 'none';
  $('skeleton').classList.add('show');
  $('vRows').innerHTML = '';
}

function updateStatus() {
  var dirs = 0, files = 0, bytes = 0;
  for (var i = 0; i < view.length; i++) {
    if (view[i].isdir) dirs++; else { files++; bytes += view[i].size || 0; }
  }
  $('statusCount').textContent = view.length + ' ' + t('items');
  $('statusFolders').textContent = dirs + ' ' + t('folders');
  $('statusFiles').textContent = files + ' ' + t('files');
  $('statusSize').textContent = fmtSize(bytes) + ' ' + t('totalSize');
  updateStorageMeter();
  $('statusPath').textContent = currentPath;
}

function updateStorageMeter() {
  var meter = $('storageMeter');
  var fill = $('storageFill');
  var txt = $('statusFree');
  if (!txt) return;
  if (freeSpace == null) {
    if (meter) meter.classList.remove('show');
    txt.textContent = '';
    return;
  }
  txt.textContent = fmtSize(freeSpace) + ' ' + t('freeSpace');
  if (meter) meter.classList.add('show');
  if (fill && totalSpace > 0) {
    var pct = Math.max(3, Math.min(100, Math.round(((totalSpace - freeSpace) / totalSpace) * 100)));
    fill.style.width = pct + '%';
  }
}

async function loadStats(force) {
  if (!force && Date.now() - statsAt < 15000) return;
  statsAt = Date.now();
  try {
    var s = await api('/stats');
    freeSpace = s.free;
    totalSpace = s.total;
    usedSpace = s.used;
    updateStorageMeter();
  } catch (e) { /* stats are decorative */ }
}

function updateSortHeaders() {
  var map = [['sortName', 0], ['sortSize', 1], ['sortDate', 2]];
  map.forEach(function (pair) {
    var el = $(pair[0]);
    if (!el) return;
    var active = sortCol === pair[1];
    el.classList.toggle('sorted', active);
    var arrow = el.querySelector('.arrow');
    if (arrow) {
      arrow.textContent = sortAsc ? '▲' : '▼';
      arrow.style.transform = active ? 'none' : 'rotate(90deg)';
    }
  });
  var menu = $('sortMenu');
  if (menu) {
    menu.querySelectorAll('[data-sort]').forEach(function (btn) {
      var active = +btn.getAttribute('data-sort') === sortCol;
      btn.classList.toggle('active', active);
      var ind = btn.querySelector('.sort-arrow-ind');
      if (ind) ind.textContent = active ? (sortAsc ? '↑' : '↓') : '↑';
    });
  }
}

function renderAll(force) {
  buildView();
  renderBreadcrumb();
  renderChips();
  updateStatus();
  updateSortHeaders();
  updateSelBar();
  renderList(force !== false);
}

/* ─── Cache + loading ────────────────────────────────────────────────── */
function cachePut(path, entries) {
  CACHE.set(path, { t: Date.now(), entries: entries });
  if (CACHE.size > CACHE_MAX) {
    var oldestKey = null, oldest = Infinity;
    CACHE.forEach(function (v, k) { if (v.t < oldest) { oldest = v.t; oldestKey = k; } });
    if (oldestKey) CACHE.delete(oldestKey);
  }
}
function cacheGet(path) {
  var hit = CACHE.get(path);
  if (!hit) return null;
  if (Date.now() - hit.t > CACHE_TTL) { CACHE.delete(path); return null; }
  return hit.entries;
}
function prepareEntry(e) {
  if (Array.isArray(e)) {
    e = { name: e[0], isdir: e[1] === 1, size: e[2] || 0, mtime: e[3] || 0, editable: e[4] === 1 };
  }
  e._n = String(e.name).toLowerCase();
  e._kind = classify(e);
  return e;
}

function renderWithTransition(fn) {
  if (document.startViewTransition && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    try { document.startViewTransition(fn); return; } catch (e) { /* fall through */ }
  }
  fn();
}

async function loadDir(path, opts) {
  opts = opts || {};
  var seq = ++loadSeq;
  if (dirAbort) { try { dirAbort.abort(); } catch (e) {} }
  dirAbort = (typeof AbortController !== 'undefined') ? new AbortController() : null;
  var usedTransition = false;
  var paint = function () {
    if (usedTransition || !opts.transition) { renderAll(true); enterRows(); return; }
    usedTransition = true;
    renderWithTransition(function () { renderAll(true); enterRows(); });
  };
  var cached = cacheGet(path);
  if (cached) {
    currentData = cached;
    paint();
  } else if (!opts.soft) {
    showSkeleton();
  }
  progress(28);
  try {
    var hit = CACHE.get(path);
    var hdrs = authHeaders(hit && hit.etag ? { 'If-None-Match': hit.etag } : {});
    var resp = await fetch('/api/list?path=' + encodeURIComponent(path) + '&compact=1', {
      headers: hdrs,
      signal: dirAbort ? dirAbort.signal : undefined
    });
    if (resp.status === 304 && hit) {
      if (seq !== loadSeq) return;
      hit.t = Date.now();
      if (!cached) { currentData = hit.entries; paint(); }
      progress(100);
      loadStats();
      return;
    }
    var data = await resp.json();
    if (!resp.ok) throw new Error((data && data.error) || ('HTTP ' + resp.status));
    var newEtag = resp.headers.get('ETag') || '';
    if (seq !== loadSeq) return;
    var entries = (data.entries || []).map(prepareEntry);
    currentData = entries;
    cachePut(path, entries); if (CACHE.has(path) && newEtag) CACHE.get(path).etag = newEtag;
    paint();
    progress(100);
    loadStats();
  } catch (e) {
    if (seq !== loadSeq) return;
    progress(0);
    currentData = [];
    renderAll(true);
    toast(t('loadFailed') + ': ' + ((e && e.message) || ''), 'err');
  }
}

/* ─── Navigation + history ───────────────────────────────────────────── */
function setPathUi(path) {
  currentPath = path;
  var url = path === '/' ? location.pathname : location.pathname + '?path=' + encodeURIComponent(path);
  try { history.pushState({ p: path }, '', url); } catch (e) {}
}
function go(path, opts) {
  opts = opts || {};
  path = normPath(path || '/');
  if (path === currentPath && !opts.force) return;
  currentPath = path;
  $('listBody').scrollTop = 0;
  rangeStart = -1; rangeEnd = -1;
  clearSelection();
  if (opts.push !== false) setPathUi(path);
  loadDir(path, Object.assign({ transition: true }, opts));
}
function goUp() {
  if (currentPath === '/') return;
  go(dirOf(currentPath));
}
function refresh() { loadDir(currentPath, { soft: true, force: true }); }

/* ─── Actions ────────────────────────────────────────────────────────── */
function findEntry(idx) { return view[idx] || null; }
function downloadUrl(name) {
  return '/api/download?path=' + encodeURIComponent(joinPath(currentPath, name)) +
    (isAdmin && adminToken ? '&token=' + encodeURIComponent(adminToken) : '');
}
function triggerDownload(url) {
  if (!url) return;
  var a = document.createElement('a');
  a.href = url; a.download = '';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function editFile(path) {
  editingPath = path;
  var name = baseOf(path);
  $('editTitle').textContent = name;
  try {
    var data = await api('/text?path=' + encodeURIComponent(path));
    var area = $('editContent');
    area.value = data.content || '';
    editDirty = false;
    updateEditStats();
    updateEditCursor();
    openModal('editBackdrop');
    setTimeout(function () { area.focus(); area.setSelectionRange(0, 0); updateEditCursor(); }, 140);
  } catch (e) {
    var msg = e && e.status === 413 ? t('tooLarge') : e && e.status === 415 ? t('binary') : ((e && e.message) || t('cannotRead'));
    toast(msg, 'err');
  }
}
async function saveEdit() {
  var content = $('editContent').value;
  var btn = $('editSave');
  btn.disabled = true;
  try {
    await fetch('/api/write', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ path: editingPath, content: content, overwrite: true })
    }).then(async function (res) {
      if (!res.ok) {
        var d = null; try { d = await res.json(); } catch (e) {}
        throw new Error((d && d.error) || ('HTTP ' + res.status));
      }
    });
    editDirty = false;
    toast(t('saved'), 'ok');
    closeEdit(true);
    refresh();
  } catch (e) {
    toast((e && e.message) || t('actionFailed'), 'err');
  } finally {
    btn.disabled = false;
  }
}
function updateEditStats() {
  var v = $('editContent').value;
  $('editStats').textContent = t('editStats').replace('{n}', v.length.toLocaleString());
  $('editDirty').classList.toggle('hide', !editDirty);
}
function updateEditCursor() {
  var area = $('editContent');
  var cur = $('editCursor');
  if (!area || !cur) return;
  var pos = area.selectionStart || 0;
  var before = area.value.slice(0, pos);
  var lines = before.split('\n');
  var ln = lines.length;
  var col = lines[lines.length - 1].length + 1;
  cur.textContent = 'Ln ' + ln + ', Col ' + col;
}
function toggleEditWrap() {
  editWrap = !editWrap;
  var area = $('editContent');
  var btn = $('editWrapBtn');
  if (area) area.setAttribute('wrap', editWrap ? 'soft' : 'off');
  if (btn) btn.classList.toggle('on', editWrap);
}
function closeEdit(force) {
  if (!force && editDirty) {
    askConfirm({
      title: t('unsavedTitle'),
      msg: t('unsavedMsg'),
      okLabel: t('discard'),
      danger: true
    }).then(function (ok) {
      if (!ok) return;
      editDirty = false;
      closeModal('editBackdrop');
    });
    return;
  }
  editDirty = false;
  closeModal('editBackdrop');
}
function markDirty() { editDirty = true; updateEditStats(); updateEditCursor(); }

function deleteItem(path, isdir) {
  delTarget = path;
  delIsDir = isdir;
  var name = baseOf(path);
  $('delMsg').textContent = (isdir ? t('deleteFolderMsg') : t('deleteFileMsg')) + name + t('deleteEnd');
  openModal('delBackdrop');
}
function closeDelModal() { closeModal('delBackdrop'); }
async function confirmDel() {
  if (!delTarget) return;
  var btn = $('delConfirm');
  btn.disabled = true;
  try {
    await api('/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: delTarget })
    });
    toast(t('deleted'), 'ok');
    closeDelModal();
    CACHE.delete(currentPath);
    refresh();
  } catch (e) {
    toast(t('actionFailed') + ': ' + ((e && e.message) || ''), 'err');
  } finally { btn.disabled = false; }
}

function renameItem(path) {
  renameTarget = path;
  nameMode = 'rename';
  openNameModal(t('renameTitle'), 'rename');
  var inp = $('nameInput');
  inp.value = baseOf(path);
  setTimeout(function () { inp.focus(); inp.select(); }, 120);
}
function newFolderModal() { nameMode = 'folder'; openNameModal(t('newFolderTitle'), 'folder'); }
function newFileModal() { nameMode = 'file'; openNameModal(t('newFileTitle'), 'file'); }
function openNameModal(title, kind) {
  $('nameTitle').textContent = title;
  $('nameGlyph').innerHTML = '<svg viewBox="0 0 24 24">' + (ICONS[kind] || ICONS.folder) + '</svg>';
  var inp = $('nameInput');
  inp.value = '';
  inp.placeholder = t('enterName');
  $('nameError').textContent = '';
  $('nameConfirmBtn').textContent = nameMode === 'rename' ? t('rename') : t('create');
  openModal('nameBackdrop');
  setTimeout(function () { inp.focus(); }, 130);
}
function closeNameModal() { closeModal('nameBackdrop'); }
async function confirmName() {
  var name = $('nameInput').value.trim();
  var errEl = $('nameError');
  if (!name) return;
  if (name.indexOf('/') !== -1 || name === '.' || name === '..') {
    errEl.textContent = t('invalidName');
    return;
  }
  errEl.textContent = '';
  var fullPath = joinPath(currentPath, name);
  var btn = $('nameConfirmBtn');
  btn.disabled = true;
  try {
    if (nameMode === 'folder') {
      await api('/mkdir', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: fullPath })
      });
    } else if (nameMode === 'rename') {
      var dir = dirOf(renameTarget);
      if (dir + name === renameTarget) { closeNameModal(); return; }
      await api('/rename', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ oldPath: renameTarget, newPath: dir + name })
      });
    } else {
      await api('/write', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: fullPath, content: '', overwrite: false })
      });
    }
    toast(t(nameMode === 'rename' ? 'renamed' : 'created') + ': ' + name, 'ok');
    closeNameModal();
    CACHE.delete(currentPath);
    refresh();
  } catch (e) {
    if (e && e.status === 409) errEl.textContent = t('alreadyExists');
    else errEl.textContent = (e && e.message) || t('actionFailed');
  } finally { btn.disabled = false; }
}

/* ─── Selection ──────────────────────────────────────────────────────── */
function clearSelection() {
  selection.clear();
  selectMode = false;
  document.body.classList.remove('selecting');
  $('selBar').classList.remove('show');
  updateSelBar();
  renderWindow(true);
}
function enterSelect(entry) {
  selectMode = true;
  document.body.classList.add('selecting');
  $('selBar').classList.add('show');
  if (entry) selection.add(entry.name);
  updateSelBar();
  renderWindow(true);
}
function togglePick(entry) {
  if (selection.has(entry.name)) selection.delete(entry.name);
  else selection.add(entry.name);
  if (!selection.size) { clearSelection(); return; }
  updateSelBar();
  renderWindow(true);
}
function toggleSelectAll() {
  if (!view.length) return;
  var allPicked = view.every(function (e) { return selection.has(e.name); });
  if (allPicked) {
    clearSelection();
    return;
  }
  selectMode = true;
  document.body.classList.add('selecting');
  view.forEach(function (e) { selection.add(e.name); });
  updateSelBar();
  renderWindow(true);
}
function updateSelBar() {
  var n = selection.size;
  $('selCount').textContent = t('selected').replace('{n}', n);
  $('selBar').classList.toggle('show', n > 0 || selectMode);
  var pa = $('pickAllBtn');
  if (pa) {
    var allPicked = view.length > 0 && view.every(function (e) { return selection.has(e.name); });
    pa.classList.toggle('picked', allPicked);
  }
}
function selectedEntries() {
  return view.filter(function (e) { return selection.has(e.name); });
}
async function deleteSelected() {
  var items = selectedEntries();
  if (!items.length) return;
  var ok = await askConfirm({
    title: t('confirmDelete'),
    msg: t('deleteMany').replace('{n}', items.length),
    okLabel: t('delete'),
    danger: true
  });
  if (!ok) return;
  var paths = items.map(function (e) { return joinPath(currentPath, e.name); });
  try {
    await api('/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paths: paths })
    });
    toast(t('deleted') + ' (' + items.length + ')', 'ok');
    clearSelection();
    CACHE.delete(currentPath);
    refresh();
  } catch (e) {
    toast((e && e.message) || t('actionFailed'), 'err');
  }
}

/* ─── Move ───────────────────────────────────────────────────────────── */
function openMove(entries) {
  moveTargets = entries.map(function (e) { return joinPath(currentPath, e.name); });
  $('moveInput').value = currentPath;
  $('moveError').textContent = '';
  openModal('moveBackdrop');
  setTimeout(function () { var i = $('moveInput'); i.focus(); i.select(); }, 130);
}
function closeMove() { closeModal('moveBackdrop'); }
async function confirmMove() {
  var dest = normPath(($('moveInput').value || '').trim() || '/');
  if (!moveTargets.length) return;
  var btn = $('moveConfirm');
  btn.disabled = true;
  var moved = 0, failed = 0;
  for (var i = 0; i < moveTargets.length; i++) {
    var src = moveTargets[i];
    var target = (dest === '/' ? '' : dest) + '/' + baseOf(src);
    if (target === src) { moved++; continue; }
    try {
      await api('/rename', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ oldPath: src, newPath: target })
      });
      moved++;
    } catch (e) { failed++; }
  }
  btn.disabled = false;
  if (failed) $('moveError').textContent = t('moveFail') + ' (' + failed + ')';
  else {
    toast(t('moveDone') + ': ' + moved, 'ok');
    closeMove();
    clearSelection();
    CACHE.clear();
    refresh();
  }
}

/* ─── Preview ────────────────────────────────────────────────────────── */
function previewUrl(name) {
  return '/api/download?path=' + encodeURIComponent(joinPath(currentPath, name)) + '&inline=1' +
    (isAdmin && adminToken ? '&token=' + encodeURIComponent(adminToken) : '');
}
function previewableFiles() {
  return view.filter(function (e) { return !e.isdir; });
}
function stepPreview(dir) {
  if (!previewEntry) return;
  var list = previewableFiles();
  if (list.length <= 1) return;
  var idx = -1;
  for (var i = 0; i < list.length; i++) {
    if (list[i].name === previewEntry.name) { idx = i; break; }
  }
  if (idx === -1) return;
  var next = (idx + dir + list.length) % list.length;
  previewFile(list[next]);
}
function previewFile(entry) {
  previewEntry = entry;
  var list = previewableFiles();
  var idx = -1;
  for (var i = 0; i < list.length; i++) {
    if (list[i].name === entry.name) { idx = i; break; }
  }
  var posStr = list.length > 1 && idx >= 0 ? ' · ' + (idx + 1) + '/' + list.length : '';
  $('prevTitle').textContent = entry.name;
  $('prevSub').textContent = fmtSize(entry.size) + ' · ' + fmtDate(entry.mtime) + posStr;
  $('prevGlyph').innerHTML = iconSvg(entry._kind);
  $('prevBody').innerHTML = '<div class="spin"></div>';
  $('prevDownload').onclick = function () { triggerDownload(downloadUrl(entry.name)); };
  var editBtn = $('prevEditBtn');
  if (editBtn) {
    editBtn.style.display = entry.editable ? '' : 'none';
    editBtn.onclick = function () {
      var p = joinPath(currentPath, entry.name);
      closePreview();
      editFile(p);
    };
  }
  if ($('prevPrevBtn')) $('prevPrevBtn').style.display = list.length > 1 ? '' : 'none';
  if ($('prevNextBtn')) $('prevNextBtn').style.display = list.length > 1 ? '' : 'none';
  openModal('prevBackdrop');
  var kind = entry._kind;
  var url = previewUrl(entry.name);
  if (kind === 'image') {
    $('prevBody').innerHTML = '<img src="' + esc(url) + '" alt="">';
    var img = $('prevBody').querySelector('img');
    if (img) img.onerror = prevFail;
  } else if (kind === 'video') {
    $('prevBody').innerHTML = '<video src="' + esc(url) + '" controls playsinline preload="metadata"></video>';
    var vid = $('prevBody').querySelector('video');
    if (vid) vid.onerror = prevFail;
  } else if (kind === 'audio') {
    $('prevBody').innerHTML = '<audio src="' + esc(url) + '" controls preload="metadata"></audio>';
  } else if (kind === 'pdf') {
    $('prevBody').innerHTML = '<iframe src="' + esc(url) + '" title="PDF"></iframe>';
  } else if (entry.editable && entry.size <= 2 * 1024 * 1024) {
    api('/text?path=' + encodeURIComponent(joinPath(currentPath, entry.name))).then(function (data) {
      if (previewEntry !== entry) return;
      $('prevBody').innerHTML = '<pre class="prev-text">' + esc(data.content || '') + '</pre>';
    }).catch(function () {
      $('prevBody').innerHTML = '<div class="prev-note">' + esc(t('previewFail')) + '</div>';
    });
  } else {
    $('prevBody').innerHTML = '<div class="prev-note">' + esc(t('downloadToView')) + '</div>';
  }
}
function prevFail() {
  $('prevBody').innerHTML = '<div class="prev-note">' + esc(t('previewFail')) + '<br>' + esc(t('downloadToView')) + '</div>';
}
function closePreview() {
  $('prevBody').innerHTML = '';
  previewEntry = null;
  closeModal('prevBackdrop');
}

/* ─── Shortcuts Help Sheet ───────────────────────────────────────────── */
function showHelp() { openModal('helpBackdrop'); }
function closeHelp() { closeModal('helpBackdrop'); }

/* ─── Confirm sheet ──────────────────────────────────────────────────── */
function askConfirm(opts) {
  opts = opts || {};
  return new Promise(function (resolve) {
    confirmResolve = resolve;
    $('confirmTitle').textContent = opts.title || t('confirmTitle');
    $('confirmSub').textContent = opts.sub || '';
    $('confirmMsg').textContent = opts.msg || '';
    var ok = $('confirmOk');
    ok.textContent = opts.okLabel || 'OK';
    ok.className = 'btn ' + (opts.danger ? 'btn-danger' : 'btn-primary');
    $('confirmGlyph').style.background = opts.danger
      ? 'linear-gradient(150deg,#ff8080,#d43b3b)'
      : 'linear-gradient(150deg,var(--primary-2),var(--primary))';
    openModal('confirmBackdrop');
    setTimeout(function () { ok.focus(); }, 120);
  });
}
function closeConfirm(ok) {
  closeModal('confirmBackdrop');
  var r = confirmResolve;
  confirmResolve = null;
  if (r) r(!!ok);
}

/* ─── Action sheet ───────────────────────────────────────────────────── */
function closeActions() { closeModal('actBackdrop'); }
function openActions(entry) {
  actTarget = entry;
  $('actTitle').textContent = entry.name;
  $('actSub').textContent = (entry.isdir ? t('folders') : fmtSize(entry.size));
  $('actGlyph').innerHTML = iconSvg(entry._kind);
  var items = [];
  if (entry.isdir) {
    items.push(item('open', 'open', t('open')));
  } else {
    items.push(item('preview', 'preview', t('preview')));
    items.push(item('download', 'download', t('download')));
    if (entry.editable) items.push(item('edit', 'edit', t('edit')));
  }
  items.push(item('move', 'move', t('move')));
  items.push(item('rename', 'rename', t('rename')));
  items.push(item('copy', 'copy', t('copyPath')));
  items.push(item('select', 'select', t('select')));
  items.push(item('delete', 'delete', t('delete'), true));
  $('actList').innerHTML = items.join('');
  openModal('actBackdrop');
}
function item(act, icon, label, danger) {
  return '<button class="act-item' + (danger ? ' danger' : '') + '" type="button" data-do="' + act + '">' +
    '<span class="ai"><svg viewBox="0 0 24 24">' + (ACTION_ICONS[icon] || ACTION_ICONS.preview) + '</svg></span>' +
    '<span class="desc">' + esc(label) + '</span></button>';
}

/* ─── Upload ─────────────────────────────────────────────────────────── */
function pickFiles(folder) {
  (folder === true ? $('folderInput') : $('fileInput')).click();
}
function showUploadPill(pct, text) {
  var pill = $('uploadPill');
  if (!pill) return;
  if (pct == null) { pill.classList.remove('show'); return; }
  pill.classList.add('show');
  if ($('uploadPillText')) $('uploadPillText').textContent = text || t('uploading');
  if ($('uploadPillPct')) $('uploadPillPct').textContent = Math.max(0, Math.min(100, Math.round(pct))) + '%';
}

async function uploadFiles(files) {
  var list = Array.prototype.slice.call(files || []);
  if (!list.length) return;
  var batches = [], cur = [], curSize = 0;
  list.forEach(function (f) {
    if (cur.length && (cur.length >= 16 || curSize + f.size > 64 * 1024 * 1024)) {
      batches.push(cur); cur = []; curSize = 0;
    }
    cur.push(f); curSize += f.size;
  });
  if (cur.length) batches.push(cur);
  var totalBytes = list.reduce(function (s, f) { return s + f.size; }, 0) || 1;
  var doneBytes = 0, okCount = 0, failCount = 0;
  progress(4);
  showUploadPill(0, t('uploading') + ' (' + list.length + ')');
  for (var i = 0; i < batches.length; i++) {
    var batch = batches[i];
    var batchBytes = batch.reduce(function (s, f) { return s + f.size; }, 0);
    try {
      var result = await uploadBatch(batch, function (loaded) {
        var pct = ((doneBytes + loaded) / totalBytes) * 100;
        progress(pct);
        showUploadPill(pct, t('uploading') + ' (' + list.length + ')');
      });
      (result.files || []).forEach(function (f) { if (f.ok) okCount++; else failCount++; });
      if (!result.files) okCount += batch.length;
    } catch (e) {
      failCount += batch.length;
    }
    doneBytes += batchBytes;
    var batchPct = (doneBytes / totalBytes) * 100;
    progress(batchPct);
    showUploadPill(batchPct, t('uploading') + ' (' + list.length + ')');
  }
  showUploadPill(null);
  if (failCount) toast(t('uploadFail') + ' (' + failCount + ')', 'err');
  else toast(t('uploadDone') + ' · ' + okCount, 'ok');
  CACHE.delete(currentPath);
  refresh();
  $('fileInput').value = '';
  $('folderInput').value = '';
}

function uploadBatch(batch, onProgress) {
  return new Promise(function (resolve, reject) {
    var fd = new FormData();
    fd.append('path', currentPath);
    batch.forEach(function (f) { fd.append('file', f, f.webkitRelativePath || f.name); });
    var xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/upload?path=' + encodeURIComponent(currentPath));
    if (isAdmin && adminToken) xhr.setRequestHeader('Authorization', 'Bearer ' + adminToken);
    xhr.upload.onprogress = function (e) { if (e.lengthComputable) onProgress(e.loaded); };
    xhr.onload = function () {
      if (xhr.status !== 200) { reject(new Error('HTTP ' + xhr.status)); return; }
      try { resolve(JSON.parse(xhr.responseText)); } catch (e) { resolve({}); }
    };
    xhr.onerror = function () { reject(new Error('network')); };
    xhr.send(fd);
  });
}

/* ─── Modals ─────────────────────────────────────────────────────────── */
function openModal(id) {
  var el = $(id);
  if (!el) return;
  el.classList.add('open');
  var focusable = el.querySelector('textarea, input, .btn-primary, .close-x');
  if (focusable && !/input|textarea/i.test(focusable.tagName)) focusable.focus();
}
function closeModal(id) {
  var el = $(id);
  if (el) el.classList.remove('open');
}
function anyModalOpen() {
  return !!document.querySelector('.backdrop.open');
}
function closeTopModal() {
  var el = document.querySelector('.backdrop.open');
  if (!el) return false;
  var closeName = el.getAttribute('data-close');
  if (closeName === 'closeEdit') closeEdit();
  else if (closeName === 'closeDelModal') closeDelModal();
  else if (closeName === 'closeLogin') closeLogin();
  else if (closeName === 'closeActions') closeActions();
  else if (closeName === 'closeConfirm') closeConfirm(false);
  else if (closeName === 'closePreview') closePreview();
  else if (closeName === 'closeMove') closeMove();
  else if (closeName === 'closeHelp') closeHelp();
  else closeModal(el.id);
  return true;
}

/* ─── Admin ──────────────────────────────────────────────────────────── */
function showLogin() {
  $('loginUser').value = '';
  $('loginPass').value = '';
  $('loginError').textContent = '';
  openModal('loginBackdrop');
  setTimeout(function () { $('loginUser').focus(); }, 130);
}
function closeLogin() { closeModal('loginBackdrop'); }
async function doLogin() {
  var user = $('loginUser').value.trim();
  var pwd = $('loginPass').value;
  var btn = $('loginBtn');
  btn.disabled = true;
  try {
    var res = await fetch('/api/login', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: user, pass: pwd })
    });
    var data = await res.json();
    if (data.ok && data.token) {
      isAdmin = true;
      adminToken = data.token;
      localStorage.setItem('fb_admin_token', adminToken);
      closeLogin();
      applyAdminState();
      toast(t('adminOn'), 'ok');
      CACHE.clear();
      go('/', { force: true });
    } else {
      $('loginError').textContent = t('loginFailed');
    }
  } catch (e) {
    $('loginError').textContent = t('loginFailed');
  } finally { btn.disabled = false; }
}
async function doLogout() {
  try {
    await fetch('/api/logout', { method: 'POST', headers: authHeaders() });
  } catch (e) {}
  isAdmin = false;
  adminToken = '';
  localStorage.removeItem('fb_admin_token');
  applyAdminState();
  toast(t('adminOff'));
  CACHE.clear();
  go('/', { force: true });
}
function confirmLogout() {
  askConfirm({
    title: t('logoutConfirm'),
    sub: t('logoutSub'),
    okLabel: t('logoutOk'),
    danger: true
  }).then(function (ok) { if (ok) doLogout(); });
}
function applyAdminState() {
  var btn = $('adminBtn');
  btn.classList.toggle('on', isAdmin);
  btn.title = isAdmin ? t('logout') : t('adminBtn');
  btn.querySelector('.lbl').textContent = isAdmin ? t('logout') : t('adminBtn');
  btn.onclick = isAdmin ? confirmLogout : showLogin;
  $('statusPath').textContent = currentPath;
}
async function checkAuth() {
  if (!adminToken) { isAdmin = false; applyAdminState(); return; }
  try {
    var res = await fetch('/api/auth', { headers: authHeaders() });
    var data = await res.json();
    isAdmin = !!data.admin;
  } catch (e) { isAdmin = false; }
  if (!isAdmin) {
    adminToken = '';
    localStorage.removeItem('fb_admin_token');
  }
  applyAdminState();
}

/* ─── Events ─────────────────────────────────────────────────────────── */
function bind() {
  if ($('selZip')) $('selZip').addEventListener('click', function () {
    var items = selectedEntries();
    if (!items.length) return;
    var qs = items.map(function (e) { return 'path=' + encodeURIComponent(joinPath(currentPath, e.name)); }).join('&');
    if (isAdmin && adminToken) qs += '&token=' + encodeURIComponent(adminToken);
    triggerDownload('/api/zip?' + qs);
  });

  var sb = $('sidebar'), sbb = $('sidebarBackdrop');
  function closeSidebar() { if (sb) sb.classList.remove('open'); if (sbb) sbb.classList.remove('open'); }
  if ($('sidebarToggle')) $('sidebarToggle').addEventListener('click', function () {
    if (sb) sb.classList.toggle('open');
    if (sbb) sbb.classList.toggle('open');
  });
  if ($('sidebarClose')) $('sidebarClose').addEventListener('click', closeSidebar);
  if (sbb) sbb.addEventListener('click', closeSidebar);
  if (sb) sb.addEventListener('click', function (e) {
    if (e.target.closest('[data-nav],[data-cat]')) closeSidebar();
  });

  $('brandHome').onclick = function () { go(isAdmin ? '/' : '/'); };
  $('btnUp').onclick = goUp;
  $('btnRefresh').onclick = refresh;
  $('btnUpload').onclick = function () { pickFiles(false); };
  $('btnUploadMenu').onclick = function (e) {
    e.stopPropagation();
    $('uploadMenu').classList.toggle('open');
  };
  $('uploadMenu').addEventListener('click', function (e) {
    var b = e.target.closest('[data-pick]');
    if (!b) return;
    $('uploadMenu').classList.remove('open');
    pickFiles(b.getAttribute('data-pick') === 'folder');
  });
  document.addEventListener('click', function (e) {
    if (!e.target.closest('.upload-split')) $('uploadMenu').classList.remove('open');
  });
  $('fabUpload').onclick = pickFiles;
  $('emptyUpload').onclick = pickFiles;
  $('fileInput').addEventListener('change', function () { if (this.files.length) uploadFiles(this.files); });
  $('folderInput').addEventListener('change', function () { if (this.files.length) uploadFiles(this.files); });
  $('btnSelect').onclick = function () {
    if (selectMode) clearSelection();
    else enterSelect(null);
  };
  if ($('pickAllBtn')) $('pickAllBtn').onclick = toggleSelectAll;
  if ($('selAllBtn')) $('selAllBtn').onclick = toggleSelectAll;
  if ($('viewListBtn')) $('viewListBtn').onclick = function () { applyViewMode('list'); };
  if ($('viewGridBtn')) $('viewGridBtn').onclick = function () { applyViewMode('grid'); };
  if ($('helpBtn')) $('helpBtn').onclick = showHelp;
  if ($('prevPrevBtn')) $('prevPrevBtn').onclick = function () { stepPreview(-1); };
  if ($('prevNextBtn')) $('prevNextBtn').onclick = function () { stepPreview(1); };
  if ($('editWrapBtn')) $('editWrapBtn').onclick = toggleEditWrap;

  $('btnSort').onclick = function (e) {
    e.stopPropagation();
    $('sortMenu').classList.toggle('open');
  };
  $('sortMenu').addEventListener('click', function (e) {
    var b = e.target.closest('[data-sort]');
    if (!b) return;
    setSort(+b.getAttribute('data-sort'));
    $('sortMenu').classList.remove('open');
  });
  document.addEventListener('click', function (e) {
    if (!e.target.closest('.sort-wrap')) $('sortMenu').classList.remove('open');
  });
  $('selClear').onclick = clearSelection;
  $('selDelete').onclick = deleteSelected;
  $('selMove').onclick = function () { openMove(selectedEntries()); };
  $('moveConfirm').onclick = confirmMove;
  $('confirmOk').onclick = function () { closeConfirm(true); };

  $('btnNewFolder').onclick = newFolderModal;
  $('btnNewFile').onclick = newFileModal;

  $('themeToggle').onclick = function () {
    localStorage.setItem('fb_theme', getTheme() === 'dark' ? 'light' : 'dark');
    applyTheme();
  };
  $('langToggle').onclick = function () {
    lang = lang === 'zh' ? 'en' : 'zh';
    localStorage.setItem('fb_lang', lang);
    applyLang();
  };
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () {
    if (!localStorage.getItem('fb_theme')) applyTheme();
  });

  $('sortName').onclick = function () { setSort(0); };
  $('sortSize').onclick = function () { setSort(1); };
  $('sortDate').onclick = function () { setSort(2); };

  var searchTimer = 0;
  var box = $('searchBox');
  box.addEventListener('input', function () {
    $('searchWrap').classList.toggle('has-value', !!box.value);
    clearTimeout(searchTimer);
    searchTimer = setTimeout(function () {
      buildView();
      updateStatus();
      $('listBody').scrollTop = 0;
      renderList(true);
    }, 90);
  });
  box.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') { box.value = ''; box.dispatchEvent(new Event('input')); box.blur(); }
  });
  $('searchClear').onclick = function () { box.value = ''; box.dispatchEvent(new Event('input')); box.focus(); };

  $('listBody').addEventListener('scroll', function () {
    if (scrollRaf) return;
    scrollRaf = requestAnimationFrame(function () { scrollRaf = 0; renderWindow(false); });
  }, { passive: true });

  $('breadcrumb').addEventListener('click', function (e) {
    var el = e.target.closest('[data-nav]');
    if (el) go(el.getAttribute('data-nav'));
  });
  $('chips').addEventListener('click', function (e) {
    var el = e.target.closest('[data-nav]');
    if (el) go(el.getAttribute('data-nav'));
  });
  if ($('catChips')) {
    $('catChips').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-cat]');
      if (!btn) return;
      catFilter = btn.getAttribute('data-cat') || 'all';
      $('catChips').querySelectorAll('[data-cat]').forEach(function (b) {
        b.classList.toggle('active', b === btn);
      });
      buildView();
      updateStatus();
      $('listBody').scrollTop = 0;
      rangeStart = -1; rangeEnd = -1;
      renderList(true);
    });
  }

  $('vRows').addEventListener('click', function (e) {
    var rowEl = e.target.closest('.row');
    if (!rowEl) return;
    var entry = findEntry(+rowEl.getAttribute('data-idx'));
    if (!entry) return;
    if (longPressed) { longPressed = false; return; }
    var el = e.target.closest('[data-act]');
    var act = el ? el.getAttribute('data-act') : '';
    var path = joinPath(currentPath, entry.name);
    if (act === 'pick') { togglePick(entry); return; }
    if (selectMode) { togglePick(entry); return; }
    if (act === 'sheet') { openActions(entry); return; }
    if (act === 'download') { triggerDownload(downloadUrl(entry.name)); return; }
    if (act === 'edit') { editFile(path); return; }
    if (act === 'rename') { renameItem(path); return; }
    if (act === 'delete') { deleteItem(path, entry.isdir); return; }
    if (act === 'nav' || (entry.isdir && !act)) { go(path + '/'); return; }
    if (act === 'preview' || !act) { previewFile(entry); }
  });

  var rowsEl = $('vRows');
  rowsEl.addEventListener('pointerdown', function (e) {
    if (e.pointerType === 'mouse') return;
    if (e.target.closest('.c-acts')) return;
    var row = e.target.closest('.row');
    if (!row) return;
    pressRow = findEntry(+row.getAttribute('data-idx'));
    pressStart = { x: e.clientX, y: e.clientY };
    longPressed = false;
    clearTimeout(pressTimer);
    pressTimer = setTimeout(function () {
      if (!pressRow) return;
      longPressed = true;
      enterSelect(pressRow);
      if (navigator.vibrate) { try { navigator.vibrate(12); } catch (err) {} }
    }, 430);
  }, { passive: true });
  ['pointerup', 'pointercancel', 'pointerleave'].forEach(function (evt) {
    rowsEl.addEventListener(evt, function () {
      clearTimeout(pressTimer);
      pressRow = null;
      pressStart = null;
      setTimeout(function () { longPressed = false; }, 60);
    }, { passive: true });
  });
  rowsEl.addEventListener('pointermove', function (e) {
    if (!pressStart) return;
    if (Math.abs(e.clientX - pressStart.x) > 12 || Math.abs(e.clientY - pressStart.y) > 12) {
      clearTimeout(pressTimer);
      pressStart = null;
    }
  }, { passive: true });

  $('actList').addEventListener('click', function (e) {
    var btn = e.target.closest('[data-do]');
    if (!btn || !actTarget) return;
    var entry = actTarget;
    var path = joinPath(currentPath, entry.name);
    var doIt = btn.getAttribute('data-do');
    closeActions();
    if (doIt === 'open') go(path + '/');
    else if (doIt === 'preview') previewFile(entry);
    else if (doIt === 'download') triggerDownload(downloadUrl(entry.name));
    else if (doIt === 'edit') editFile(path);
    else if (doIt === 'move') openMove([entry]);
    else if (doIt === 'rename') renameItem(path);
    else if (doIt === 'copy') copyText(path);
    else if (doIt === 'select') enterSelect(entry);
    else if (doIt === 'delete') deleteItem(path, entry.isdir);
  });

  $('editSave').onclick = saveEdit;
  $('editContent').addEventListener('input', markDirty);
  ['click', 'keyup', 'select'].forEach(function (ev) {
    $('editContent').addEventListener(ev, updateEditCursor);
  });
  $('editContent').addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); saveEdit(); }
    if (e.key === 'Tab') {
      e.preventDefault();
      var s = this.selectionStart, en = this.selectionEnd;
      this.value = this.value.slice(0, s) + '  ' + this.value.slice(en);
      this.selectionStart = this.selectionEnd = s + 2;
      markDirty();
    }
  });

  $('nameConfirmBtn').onclick = confirmName;
  $('nameInput').addEventListener('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); confirmName(); }
  });
  $('delConfirm').onclick = confirmDel;
  $('loginBtn').onclick = doLogin;
  $('loginPass').addEventListener('keydown', function (e) { if (e.key === 'Enter') doLogin(); });
  $('loginUser').addEventListener('keydown', function (e) {
    if (e.key === 'Enter') $('loginPass').focus();
  });

  document.querySelectorAll('[data-close]').forEach(function (el) {
    el.addEventListener('click', function (e) {
      if (e.target !== el && el.classList.contains('backdrop')) return;
      var fn = el.getAttribute('data-close');
      if (fn === 'closeEdit') closeEdit();
      else if (fn === 'closeNameModal') closeNameModal();
      else if (fn === 'closeDelModal') closeDelModal();
      else if (fn === 'closeLogin') closeLogin();
      else if (fn === 'closeActions') closeActions();
      else if (fn === 'closeConfirm') closeConfirm(false);
      else if (fn === 'closePreview') closePreview();
      else if (fn === 'closeMove') closeMove();
      else if (fn === 'closeHelp') closeHelp();
    });
  });

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      if (closeTopModal()) return;
      if (selectMode) { clearSelection(); return; }
      if (document.activeElement === $('searchBox')) return;
      if ($('searchBox').value) { $('searchBox').value = ''; $('searchWrap').classList.remove('has-value'); buildView(); renderList(true); }
      return;
    }
    if ($('prevBackdrop') && $('prevBackdrop').classList.contains('open')) {
      if (e.key === 'ArrowLeft') { e.preventDefault(); stepPreview(-1); return; }
      if (e.key === 'ArrowRight') { e.preventDefault(); stepPreview(1); return; }
    }
    if (anyModalOpen()) return;
    var tag = (document.activeElement && document.activeElement.tagName) || '';
    var inField = /input|textarea|select/i.test(tag);
    var k = e.key.toLowerCase();
    if ((e.metaKey || e.ctrlKey) && k === 'a' && !inField) {
      e.preventDefault();
      enterSelect(null);
      view.forEach(function (x) { selection.add(x.name); });
      updateSelBar();
      renderWindow(true);
      return;
    }
    if (inField) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (k === '/') { e.preventDefault(); $('searchBox').focus(); }
    else if (e.key === '?') { e.preventDefault(); showHelp(); }
    else if (k === 'g') { e.preventDefault(); applyViewMode(viewMode === 'grid' ? 'list' : 'grid'); }
    else if (k === 'u') { e.preventDefault(); pickFiles(); }
    else if (k === 'n') { e.preventDefault(); newFolderModal(); }
    else if (k === 'r') { e.preventDefault(); refresh(); }
    else if (k === 's') { e.preventDefault(); if (selectMode) clearSelection(); else enterSelect(null); }
    else if (k === 'backspace') { e.preventDefault(); goUp(); }
  });

  // Drag & drop
  window.addEventListener('dragenter', function (e) {
    if (!e.dataTransfer || Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') === -1) return;
    e.preventDefault();
    dragDepth++;
    $('dropOverlay').classList.add('on');
  });
  window.addEventListener('dragover', function (e) { if (e.dataTransfer) e.preventDefault(); });
  window.addEventListener('dragleave', function (e) {
    e.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) $('dropOverlay').classList.remove('on');
  });
  window.addEventListener('drop', function (e) {
    e.preventDefault();
    dragDepth = 0;
    $('dropOverlay').classList.remove('on');
    if (e.dataTransfer && e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
  });

  document.addEventListener('contextmenu', function (e) {
    if (e.target.closest('.row')) e.preventDefault();
  });

  window.addEventListener('popstate', function () {
    var p = new URLSearchParams(location.search).get('path') || '/';
    currentPath = normPath(p);
    $('listBody').scrollTop = 0;
    rangeStart = -1; rangeEnd = -1;
    loadDir(currentPath, { soft: true });
  });

  var resizeTimer = 0;
  window.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () { renderWindow(true); }, 120);
  });

}

function setSort(col) {
  if (sortCol === col) sortAsc = !sortAsc;
  else { sortCol = col; sortAsc = true; }
  localStorage.setItem('fb_sort_col', String(sortCol));
  localStorage.setItem('fb_sort_asc', sortAsc ? '1' : '0');
  buildView();
  updateSortHeaders();
  $('listBody').scrollTop = 0;
  renderList(true);
}

/* ─── Init ───────────────────────────────────────────────────────────── */
function init() {
  applyTheme();
  applyLang();
  if ($('viewListBtn')) $('viewListBtn').classList.toggle('active', viewMode === 'list');
  if ($('viewGridBtn')) $('viewGridBtn').classList.toggle('active', viewMode === 'grid');
  if ($('vRows')) $('vRows').classList.toggle('grid-mode', viewMode === 'grid');
  bind();
  measureRow();
  loadStats();
  var startPath = normPath(new URLSearchParams(location.search).get('path') || '/');
  currentPath = startPath;
  checkAuth().then(function () {
    loadDir(startPath, { soft: false, transition: true });
  });
}

return {
  init: init,
  go: go, goUp: goUp, refresh: refresh, sort: setSort,
  editFile: editFile, saveEdit: saveEdit, closeEdit: closeEdit,
  deleteItem: deleteItem, closeDelModal: closeDelModal, confirmDel: confirmDel,
  renameItem: renameItem, newFolderModal: newFolderModal, newFileModal: newFileModal,
  closeNameModal: closeNameModal, confirmName: confirmName,
  uploadFiles: uploadFiles, showLogin: showLogin, closeLogin: closeLogin,
  doLogin: doLogin, doLogout: doLogout, closeActions: closeActions,
  toggleTheme: function () { localStorage.setItem('fb_theme', getTheme() === 'dark' ? 'light' : 'dark'); applyTheme(); }
};
})();

App.init();
</script>
</body>
</html>
"""

# Pre-encode the UI once instead of re-encoding ~90 KB on every page load.
# A gzip copy is produced on first request and reused; the ETag lets a repeat
# visit cost a single empty 304 response.
_INDEX_BYTES = INDEX_HTML.encode("utf-8")
_INDEX_ETAG = '"fb-%s"' % hashlib.sha1(_INDEX_BYTES).hexdigest()[:16]
_INDEX_GZIP = None
_INDEX_GZIP_LOCK = threading.Lock()


def _index_gzip():
    global _INDEX_GZIP
    if _INDEX_GZIP is None:
        with _INDEX_GZIP_LOCK:
            if _INDEX_GZIP is None:
                _INDEX_GZIP = gzip.compress(_INDEX_BYTES, 6)
    return _INDEX_GZIP


# ── High-Performance Universal FileSystem Engine ─────────────────────────

_BINARY_EXTS = {
    '.apk','.aab','.apks','.xapk','.zip','.gz','.tar','.tgz','.rar','.7z','.bz2','.xz','.zst',
    '.jpg','.jpeg','.png','.gif','.webp','.bmp','.ico','.heic','.heif','.avif','.tif','.tiff',
    '.dng','.raw','.psd','.ai','.sketch','.fig',
    '.mp3','.mp4','.ogg','.oga','.opus','.wav','.flac','.aac','.m4a','.m4v','.mkv','.avi',
    '.mov','.webm','.3gp','.flv','.wmv','.mpg','.mpeg','.ts','.amr','.mid','.midi',
    '.pdf','.doc','.docx','.xls','.xlsx','.ppt','.pptx','.odt','.ods','.odp',
    '.exe','.dll','.so','.o','.a','.pyc','.pyo','.class','.dex','.jar','.war','.wasm',
    '.db','.sqlite','.sqlite3','.realm','.iso','.img','.bin','.dat','.obb','.ttf','.otf',
    '.woff','.woff2','.eot','.ttc','.pak','.unity3d','.blend','.stl','.obj',
}

_PRECOMPRESSED_EXTS = {
    '.zip','.gz','.tgz','.rar','.7z','.bz2','.xz','.zst','.apk','.aab','.jar',
    '.jpg','.jpeg','.png','.gif','.webp','.avif','.heic','.mp4','.mkv','.webm',
    '.mov','.mp3','.aac','.m4a','.ogg','.opus','.flac','.pdf','.woff2',
}


def _is_editable(name, size, isdir):
    """Zero-I/O heuristic: can the built-in text editor open this entry?"""
    if isdir or size > _EDIT_MAX_BYTES:
        return False
    _, ext = os.path.splitext(name)
    return ext.lower() not in _BINARY_EXTS


def _is_binary(filepath):
    """Check if a file is binary by extension or NUL-byte content sniff."""
    _, ext = os.path.splitext(filepath)
    if ext.lower() in _BINARY_EXTS:
        return True
    try:
        with open(filepath, "rb") as f:
            chunk = f.read(8192)
        return b"\x00" in chunk
    except Exception:
        return True


def _make_stat_etag(st, extra=""):
    """Weak ETag derived from inode, size, and nanosecond mtime."""
    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
    raw = "%x-%x-%x%s" % (st.st_ino, st.st_size, mtime_ns, extra)
    return 'W/"%s"' % raw


class FileSystemEngine:
    """Universal, atomic, cross-device-safe filesystem operations with optional su fallback."""

    @staticmethod
    def su_exec(cmd, input_data=None, timeout=30):
        try:
            p = subprocess.run(
                ["su", "-c", cmd],
                input=input_data,
                capture_output=True,
                timeout=timeout,
            )
            return p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            return 124, b"", b"timeout"
        except Exception as e:
            return 1, b"", str(e).encode()

    @staticmethod
    def listdir(full):
        """Single-pass os.scandir listing resilient to broken symlinks."""
        entries = []
        with os.scandir(full) as it:
            for de in it:
                try:
                    st = de.stat(follow_symlinks=True)
                except OSError:
                    try:
                        st = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                is_dir = stat.S_ISDIR(st.st_mode)
                size = 0 if is_dir else int(st.st_size)
                entries.append({
                    "name": de.name,
                    "isdir": is_dir,
                    "size": size,
                    "mtime": int(st.st_mtime),
                    "editable": _is_editable(de.name, size, is_dir),
                })
        return entries

    @classmethod
    def admin_listdir(cls, path):
        try:
            return cls.listdir(path)
        except FileNotFoundError:
            return []
        except OSError:
            pass

        qpath = shlex.quote(path)
        script = (
            'cd ' + qpath + ' 2>/dev/null || { printf "\\n"; exit 0; }; '
            'for f in .* *; do '
            '  [ "$f" = "." ] && continue; '
            '  [ "$f" = ".." ] && continue; '
            '  [ ! -e "$f" ] && [ ! -L "$f" ] 2>/dev/null && continue; '
            '  n=$(printf "%s" "$f" | base64 -w0 2>/dev/null || printf "%s" "$f" | tr -d "\\n" | base64 2>/dev/null); '
            '  [ -z "$n" ] && continue; '
            '  if [ -d "$f" ] 2>/dev/null; then t=d; else t=f; fi; '
            '  s=$(stat -c %s "$f" 2>/dev/null || wc -c < "$f" 2>/dev/null); s=${s:-0}; '
            '  m=$(stat -c %Y "$f" 2>/dev/null || echo 0); m=${m:-0}; '
            '  printf "%s|%s|%s|%s\\n" "$n" "$t" "${s//[^0-9]/}" "$m"; '
            'done'
        )
        code, stdout, stderr = cls.su_exec(script)
        if code != 0 and code != 124:
            raise PermissionError(stderr.decode(errors="replace").strip() or "Cannot access directory")
        entries = []
        for line in stdout.decode(errors="replace").splitlines():
            line = line.strip("\r")
            if not line:
                continue
            parts = line.split("|", 3)
            if len(parts) != 4:
                continue
            name_b64, ftype, size_str, mtime_str = parts
            try:
                name = base64.b64decode(name_b64).decode("utf-8", errors="replace")
            except Exception:
                continue
            try:
                size = int(size_str.strip())
            except ValueError:
                size = 0
            try:
                mtime = int(float(mtime_str.strip()))
            except ValueError:
                mtime = 0
            is_dir = (ftype == "d")
            entries.append({
                "name": name,
                "isdir": is_dir,
                "size": size,
                "mtime": mtime,
                "editable": _is_editable(name, size, is_dir),
            })
        return entries

    @classmethod
    def atomic_write_bytes(cls, full, payload, is_admin=False):
        """Atomic write via sibling temp file + os.replace() to prevent partial corruption."""
        parent = os.path.dirname(full) or "."
        tmp_path = None
        try:
            os.makedirs(parent, exist_ok=True)
            tmp_path = os.path.join(parent, ".fb.tmp.%s" % secrets.token_hex(6))
            with open(tmp_path, "wb") as f:
                f.write(payload)
                f.flush()
            os.replace(tmp_path, full)
            tmp_path = None
            return
        except OSError:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            if not is_admin:
                raise
        qfull = shlex.quote(full)
        qdir = shlex.quote(parent)
        code, _, stderr = cls.su_exec("mkdir -p " + qdir + " && cat > " + qfull, input_data=payload, timeout=120)
        if code != 0:
            raise OSError(stderr.decode(errors="replace").strip() or "write failed")

    @classmethod
    def mkdir(cls, full, is_admin=False):
        try:
            os.makedirs(full, exist_ok=True)
            return
        except OSError:
            if not is_admin:
                raise
        code, _, stderr = cls.su_exec("mkdir -p " + shlex.quote(full), timeout=15)
        if code != 0:
            raise OSError(stderr.decode(errors="replace").strip() or "mkdir failed")

    @classmethod
    def delete(cls, full, is_admin=False):
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
            return
        except OSError:
            if not is_admin:
                raise
        code, _, stderr = cls.su_exec("rm -rf " + shlex.quote(full), timeout=60)
        if code != 0:
            raise OSError(stderr.decode(errors="replace").strip() or "delete failed")

    @classmethod
    def move(cls, old, new, is_admin=False):
        """Cross-device safe move: tries os.replace(), falls back to shutil.move() on EXDEV."""
        parent = os.path.dirname(new)
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            try:
                os.replace(old, new)
            except OSError as e:
                if e.errno == errno.EXDEV:
                    shutil.move(old, new)
                else:
                    raise
            return
        except OSError:
            if not is_admin:
                raise
        qdir = shlex.quote(parent or "/")
        code, _, stderr = cls.su_exec(
            "mkdir -p " + qdir + " && mv -f " + shlex.quote(old) + " " + shlex.quote(new),
            timeout=60,
        )
        if code != 0:
            raise OSError(stderr.decode(errors="replace").strip() or "move failed")

    @classmethod
    def copy(cls, src, dst, is_admin=False):
        """Copy file or directory tree safely."""
        parent = os.path.dirname(dst)
        try:
            if parent:
                os.makedirs(parent, exist_ok=True)
            if os.path.isdir(src) and not os.path.islink(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            return
        except OSError:
            if not is_admin:
                raise
        qdir = shlex.quote(parent or "/")
        code, _, stderr = cls.su_exec(
            "mkdir -p " + qdir + " && cp -a " + shlex.quote(src) + " " + shlex.quote(dst),
            timeout=120,
        )
        if code != 0:
            raise OSError(stderr.decode(errors="replace").strip() or "copy failed")

    @classmethod
    def exists(cls, full, is_admin=False):
        try:
            if os.path.lexists(full):
                return True
        except OSError:
            pass
        if is_admin:
            code, _, _ = cls.su_exec("[ -e %s ] || [ -L %s ]" % (shlex.quote(full), shlex.quote(full)), timeout=10)
            return code == 0
        return False

    @staticmethod
    def search(base_dir, query, limit=200, max_depth=8):
        """Fast BFS recursive search with symlink-loop protection and result cap."""
        q = query.lower()
        results = []
        visited_dirs = set()
        queue = collections.deque([(base_dir, "", 0)])
        while queue and len(results) < limit:
            cur_abs, cur_rel, depth = queue.popleft()
            if depth > max_depth:
                continue
            try:
                dir_st = os.stat(cur_abs)
                key = (dir_st.st_dev, dir_st.st_ino)
                if key in visited_dirs:
                    continue
                visited_dirs.add(key)
                with os.scandir(cur_abs) as it:
                    for de in it:
                        rel_path = (cur_rel + "/" + de.name) if cur_rel else ("/" + de.name)
                        try:
                            st = de.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        is_dir = stat.S_ISDIR(st.st_mode)
                        if q in de.name.lower():
                            size = 0 if is_dir else int(st.st_size)
                            results.append({
                                "name": de.name,
                                "path": rel_path,
                                "isdir": is_dir,
                                "size": size,
                                "mtime": int(st.st_mtime),
                                "editable": _is_editable(de.name, size, is_dir),
                            })
                            if len(results) >= limit:
                                break
                        if is_dir and not de.is_symlink() and depth < max_depth:
                            queue.append((de.path, rel_path, depth + 1))
            except OSError:
                continue
        return results

    @staticmethod
    def stat_detail(full, with_hash=False):
        """Return rich file/directory metadata and optional SHA-256 digest."""
        lst = os.lstat(full)
        is_link = stat.S_ISLNK(lst.st_mode)
        st = os.stat(full) if not is_link else lst
        is_dir = stat.S_ISDIR(st.st_mode)
        ctype, _ = mimetypes.guess_type(full)
        info = {
            "name": os.path.basename(full) or "/",
            "isdir": is_dir,
            "islink": is_link,
            "linkTarget": os.readlink(full) if is_link else None,
            "size": 0 if is_dir else int(st.st_size),
            "mtime": int(st.st_mtime),
            "ctime": int(st.st_ctime),
            "mode": oct(stat.S_IMODE(st.st_mode)),
            "mime": "inode/directory" if is_dir else (ctype or "application/octet-stream"),
            "editable": _is_editable(os.path.basename(full), 0 if is_dir else int(st.st_size), is_dir),
        }
        if with_hash and not is_dir and not is_link and st.st_size <= _HASH_MAX_BYTES:
            h = hashlib.sha256()
            with open(full, "rb") as f:
                buf = bytearray(_STREAM_CHUNK)
                mv = memoryview(buf)
                while True:
                    n = f.readinto(buf)
                    if not n:
                        break
                    h.update(mv[:n])
            info["sha256"] = h.hexdigest()
        return info


class _BoundedReader:
    """Reads at most *limit* bytes from an underlying binary stream."""

    def __init__(self, stream, limit):
        self.stream = stream
        self.remaining = limit

    def read(self, n=_STREAM_CHUNK):
        if self.remaining <= 0:
            return b""
        to_read = min(n, self.remaining)
        chunk = self.stream.read(to_read)
        if chunk:
            self.remaining -= len(chunk)
        return chunk


class StreamingMultipartParser:
    """True zero-RAM-spike streaming RFC 2046 multipart/form-data parser.

    Streams file parts directly from the HTTP socket into atomic temp files
    with O(buffer_size) memory usage regardless of upload size (even multi-GB).
    """

    def __init__(self, reader, boundary):
        self.reader = reader
        self.boundary = boundary
        self.delim = b"\r\n--" + boundary
        self.buf = b""
        self.eof = False

    def _fill(self, min_bytes=_STREAM_CHUNK):
        while len(self.buf) < min_bytes and not self.eof:
            chunk = self.reader.read(_STREAM_CHUNK)
            if not chunk:
                self.eof = True
                break
            self.buf += chunk

    def parse(self, on_field, on_file_open):
        """Iterate all parts.
        on_field(name, value_bytes)
        on_file_open(filename) -> writable file-like object (with .close(), .commit(), .abort())
        """
        first_marker = b"--" + self.boundary
        self._fill(len(first_marker) + 4)
        idx = self.buf.find(first_marker)
        if idx == -1:
            raise ValueError("Invalid multipart stream: opening boundary not found")
        self.buf = self.buf[idx + len(first_marker):]

        while True:
            self._fill(4)
            if self.buf.startswith(b"--"):
                break
            if self.buf.startswith(b"\r\n"):
                self.buf = self.buf[2:]
            elif not self.buf and self.eof:
                break

            # Read part headers
            while b"\r\n\r\n" not in self.buf and not self.eof:
                self._fill(len(self.buf) + 4096)
                if len(self.buf) > 65536:
                    raise ValueError("Multipart part headers too large")
            hend = self.buf.find(b"\r\n\r\n")
            if hend == -1:
                break
            headers_raw = self.buf[:hend]
            self.buf = self.buf[hend + 4:]

            cd_params = {}
            for hline in headers_raw.split(b"\r\n"):
                if hline.lower().startswith(b"content-disposition:"):
                    cd_params = _parse_content_disposition_params(hline)
                    break

            field_name = cd_params.get("name", "")
            filename = cd_params.get("filename")

            if filename is not None and filename != "":
                sink = on_file_open(filename)
                try:
                    self._stream_part_to(sink)
                    sink.commit()
                except Exception:
                    sink.abort()
                    raise
            else:
                mem = io.BytesIO()
                self._stream_part_to(mem, max_bytes=256 * 1024)
                on_field(field_name, mem.getvalue())

    def _stream_part_to(self, sink, max_bytes=None):
        """Stream bytes up to the next boundary delimiter into *sink*."""
        dlen = len(self.delim)
        written = 0
        while True:
            idx = self.buf.find(self.delim)
            if idx != -1:
                if idx > 0:
                    if max_bytes is not None and written + idx > max_bytes:
                        raise ValueError("Form field too large")
                    sink.write(self.buf[:idx])
                    written += idx
                self.buf = self.buf[idx + dlen:]
                return
            # Flush safe prefix (keep tail of dlen bytes in case boundary straddles chunks)
            safe = len(self.buf) - dlen
            if safe > 0:
                if max_bytes is not None and written + safe > max_bytes:
                    raise ValueError("Form field too large")
                sink.write(self.buf[:safe])
                written += safe
                self.buf = self.buf[safe:]
            if self.eof:
                if self.buf:
                    sink.write(self.buf)
                    self.buf = b""
                return
            self._fill(_STREAM_CHUNK)


class _AtomicFileSink:
    """Streams uploaded bytes into a temp file and atomically replaces the target."""

    def __init__(self, dest, is_admin=False):
        self.dest = dest
        self.is_admin = is_admin
        self.parent = os.path.dirname(dest) or "."
        self.tmp_path = None
        self.fp = None
        self.use_su = False
        self.bytes_written = 0
        try:
            os.makedirs(self.parent, exist_ok=True)
            self.tmp_path = os.path.join(self.parent, ".fb.up.%s" % secrets.token_hex(6))
            self.fp = open(self.tmp_path, "wb", buffering=_STREAM_CHUNK)
        except OSError:
            if not is_admin:
                raise
            self.use_su = True
            self.fp = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)

    def write(self, data):
        self.bytes_written += len(data)
        return self.fp.write(data)

    def commit(self):
        if self.use_su:
            self.fp.seek(0)
            payload = self.fp.read()
            self.fp.close()
            FileSystemEngine.atomic_write_bytes(self.dest, payload, is_admin=True)
        else:
            self.fp.flush()
            self.fp.close()
            os.replace(self.tmp_path, self.dest)
            self.tmp_path = None

    def abort(self):
        try:
            if self.fp and not self.fp.closed:
                self.fp.close()
        except Exception:
            pass
        if self.tmp_path:
            try:
                os.unlink(self.tmp_path)
            except OSError:
                pass


class _DiscardSink:
    def write(self, data):
        return len(data)
    def commit(self):
        pass
    def abort(self):
        pass


class _ChunkedStreamWriter:
    """HTTP/1.1 Transfer-Encoding: chunked adapter for streaming on-the-fly ZIP archives."""

    def __init__(self, wfile):
        self.wfile = wfile
        self.pos = 0

    def writable(self):
        return True

    def tell(self):
        return self.pos

    def write(self, b):
        if not b:
            return 0
        mv = memoryview(b)
        n = len(mv)
        self.wfile.write(("%x\r\n" % n).encode("ascii"))
        self.wfile.write(mv)
        self.wfile.write(b"\r\n")
        self.pos += n
        return n

    def flush(self):
        self.wfile.flush()

    def finish(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def _is_admin(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and self._token_valid(auth[7:]):
            return True
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            token = qs.get("token", [""])[0]
        except Exception:
            token = ""
        return bool(token) and self._token_valid(token)

    @staticmethod
    def _token_valid(token):
        exp = ADMIN_TOKENS.get(token)
        if not exp:
            return False
        if exp < time.time():
            ADMIN_TOKENS.pop(token, None)
            return False
        return True

    def _get_root(self):
        return "/" if self._is_admin() else ROOT

    @staticmethod
    def _status_code(msg):
        m = _STATUS_RE.search(msg)
        if m:
            return int(m.group(1))
        m = _ERRCODE_RE.search(msg)
        if m:
            return int(m.group(1))
        m = re.match(r'^\s*(\d{3})\s', msg)
        return int(m.group(1)) if m else None

    def log_message(self, format, *args):
        if LOG_LEVEL == "off":
            return
        msg = re.sub(r"token=[^&\s\"]+", "token=***", format % args)
        if "/api/ping" in msg:
            return
        stripped = msg.strip()
        if LOG_LEVEL == "error":
            code = self._status_code(stripped)
            if code is None or code < 400:
                return
            sys.stderr.write("[%s] %s - [%s] %s\n" % (HOST, self.client_address[0], self.log_date_time_string(), stripped))
        elif LOG_LEVEL == "debug":
            ts = time.strftime("%H:%M:%S")
            sys.stderr.write("[%s] %s:%d %s| %s\n" % (ts, self.client_address[0], self.client_address[1], self.command, stripped))
        else:
            sys.stderr.write("[%s] %s - [%s] %s\n" % (HOST, self.client_address[0], self.log_date_time_string(), stripped))

    def _check_origin(self):
        origin = self.headers.get("Origin", "")
        if not origin:
            return True
        host = self.headers.get("Host", "")
        try:
            o = urllib.parse.urlparse(origin)
            origin_host = o.hostname or ""
            if o.port and o.port not in (80, 443):
                origin_host += ":" + str(o.port)
            if not host or (origin_host != host and origin_host not in ("localhost", "localhost:" + str(PORT), "127.0.0.1", "127.0.0.1:" + str(PORT))):
                self._json_error(403, "Cross-origin request denied")
                return False
            return True
        except Exception:
            self._json_error(403, "Invalid origin")
            return False

    # ── HEAD ─────────────────────────────────────────────────────────────
    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path in ("/", "/index.html"):
            return self._serve_index(head_only=True)
        if parsed.path == "/api/download":
            full = self._resolve(qs.get("path", [""])[0])
            if not full:
                return self._json_error(403, "Path not allowed", head_only=True)
            inline = qs.get("inline", ["0"])[0] in ("1", "true", "yes")
            return self._serve_download(full, inline=inline, head_only=True)
        if parsed.path == "/api/ping":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ── PUT (Raw zero-overhead streaming upload) ─────────────────────────
    def do_PUT(self):
        if not self._check_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/upload":
            return self._json_error(404, "Unknown endpoint")
        qs = urllib.parse.parse_qs(parsed.query)
        dest = self._resolve(qs.get("path", [""])[0])
        if not dest:
            return self._json_error(403, "Path not allowed")
        length = _content_length(self)
        if length is None:
            return self._json_error(411, "Content-Length required")
        if length > MAX_UPLOAD_BYTES:
            return self._json_error(413, "File exceeds upload limit")
        sink = None
        try:
            sink = _AtomicFileSink(dest, is_admin=self._is_admin())
            reader = _BoundedReader(self.rfile, length)
            while True:
                chunk = reader.read(_STREAM_CHUNK)
                if not chunk:
                    break
                sink.write(chunk)
            if reader.remaining > 0:
                sink.abort()
                return self._json_error(400, "Incomplete request body")
            sink.commit()
            self._json_response(200, {"ok": True, "name": os.path.basename(dest), "size": sink.bytes_written})
        except Exception as e:
            if sink:
                sink.abort()
            self.log_message("ERROR: PUT upload failed: %s", e)
            self._json_error(500, str(e) or "Upload failed")

    # ── GET ──────────────────────────────────────────────────────────────
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html"):
            return self._serve_index()

        if parsed.path == "/api/auth":
            return self._json_response(200, {"admin": self._is_admin()})

        if parsed.path == "/api/ping":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return

        if parsed.path == "/api/list":
            path = qs.get("path", ["/"])[0]
            full = self._resolve(path)
            if not full:
                return self._json_error(403, "Path not allowed")
            compact = qs.get("compact", ["0"])[0] in ("1", "true", "yes")
            is_admin = self._is_admin()
            etag = None
            try:
                st = os.stat(full)
                if not stat.S_ISDIR(st.st_mode):
                    return self._json_error(404, "Directory not found")
                etag = _make_stat_etag(st, "-%d-%d" % (1 if compact else 0, 1 if is_admin else 0))
                if self.headers.get("If-None-Match", "") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    return
            except OSError:
                if not is_admin:
                    return self._json_error(404, "Directory not found")
            try:
                entries = FileSystemEngine.admin_listdir(full) if is_admin else FileSystemEngine.listdir(full)
            except PermissionError:
                return self._json_error(403, "Permission denied")
            except OSError as e:
                self.log_message("ERROR: %s", e)
                return self._json_error(500, "Internal error")
            if compact:
                entries = [[e["name"], 1 if e["isdir"] else 0, e["size"], e["mtime"], 1 if e["editable"] else 0] for e in entries]
            extra_headers = {"ETag": etag, "Cache-Control": "no-cache"} if etag else None
            return self._json_response(200, {"entries": entries}, extra_headers=extra_headers)

        if parsed.path == "/api/search":
            base = self._resolve(qs.get("path", ["/"])[0])
            q = (qs.get("q", [""])[0] or "").strip()
            if not base:
                return self._json_error(403, "Path not allowed")
            if not q:
                return self._json_response(200, {"entries": []})
            try:
                limit = max(1, min(500, int(qs.get("limit", ["200"])[0])))
            except ValueError:
                limit = 200
            entries = FileSystemEngine.search(base, q, limit=limit)
            return self._json_response(200, {"entries": entries, "truncated": len(entries) >= limit})

        if parsed.path == "/api/stat":
            full = self._resolve(qs.get("path", [""])[0])
            if not full:
                return self._json_error(403, "Path not allowed")
            with_hash = qs.get("hash", ["0"])[0] in ("1", "true", "yes")
            try:
                return self._json_response(200, FileSystemEngine.stat_detail(full, with_hash=with_hash))
            except FileNotFoundError:
                return self._json_error(404, "Not found")
            except PermissionError:
                return self._json_error(403, "Permission denied")
            except OSError as e:
                return self._json_error(500, str(e))

        if parsed.path == "/api/text":
            full = self._resolve(qs.get("path", [""])[0])
            if not full:
                return self._json_error(403, "Path not allowed")
            if os.path.isdir(full):
                return self._json_error(400, "Is a directory")
            try:
                size = os.path.getsize(full)
            except OSError:
                return self._json_error(404, "File not found")
            if size > _EDIT_MAX_BYTES:
                return self._json_error(413, "File too large for the editor")
            if _is_binary(full):
                return self._json_error(415, "Binary file cannot be edited")
            try:
                if self._is_admin() and not os.access(full, os.R_OK):
                    code, raw, _ = FileSystemEngine.su_exec("cat " + shlex.quote(full), timeout=30)
                    if code != 0:
                        return self._json_error(403, "Permission denied")
                else:
                    with open(full, "rb") as f:
                        raw = f.read(_EDIT_MAX_BYTES + 1)
            except PermissionError:
                return self._json_error(403, "Permission denied")
            except OSError:
                return self._json_error(404, "File not found")
            if len(raw) > _EDIT_MAX_BYTES:
                return self._json_error(413, "File too large for the editor")
            if b"\x00" in raw:
                return self._json_error(415, "Binary file cannot be edited")
            return self._json_response(200, {"content": raw.decode("utf-8", errors="replace"), "size": size})

        if parsed.path == "/api/download":
            full = self._resolve(qs.get("path", [""])[0])
            if not full:
                return self._json_error(403, "Path not allowed")
            inline = qs.get("inline", ["0"])[0] in ("1", "true", "yes")
            return self._serve_download(full, inline=inline)

        if parsed.path == "/api/zip":
            raw_paths = qs.get("path", [])
            if not raw_paths:
                return self._json_error(400, "No paths specified")
            return self._serve_zip(raw_paths)

        if parsed.path == "/api/stats":
            root = self._get_root()
            try:
                usage = shutil.disk_usage(root)
                return self._json_response(200, {"total": usage.total, "used": usage.used, "free": usage.free, "root": root})
            except OSError as e:
                return self._json_error(500, str(e))

        not_found = b"Not found"
        self.send_response(404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(not_found)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(not_found)

    # ── POST ─────────────────────────────────────────────────────────────
    def _json_body(self, limit):
        length = _content_length(self)
        if length is None:
            self._json_error(411, "Content-Length required")
            return None
        if length > limit:
            self._json_error(413, "Request too large")
            return None
        body = self.rfile.read(length)
        try:
            return json.loads(body)
        except Exception:
            self._json_error(400, "Invalid JSON")
            return None

    def do_POST(self):
        if not self._check_origin():
            return
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/login":
            data = self._json_body(4096)
            if data is None:
                return
            if data.get("user", "") == ADMIN_USER and data.get("pass", "") == ADMIN_PASS:
                token = secrets.token_hex(32)
                now = time.time()
                for old, exp in list(ADMIN_TOKENS.items()):
                    if exp < now:
                        ADMIN_TOKENS.pop(old, None)
                ADMIN_TOKENS[token] = now + ADMIN_TOKEN_TTL
                return self._json_response(200, {"ok": True, "token": token})
            return self._json_error(403, "Invalid credentials")

        if parsed.path == "/api/logout":
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                ADMIN_TOKENS.pop(auth[7:], None)
            return self._json_response(200, {"ok": True})

        if parsed.path == "/api/upload":
            return self._handle_upload()

        if parsed.path == "/api/zip":
            data = self._json_body(_META_BODY_LIMIT)
            if data is None:
                return
            paths = data.get("paths") or ([data.get("path")] if data.get("path") else [])
            if not paths or not isinstance(paths, list):
                return self._json_error(400, "No paths specified")
            return self._serve_zip(paths[:500])

        if parsed.path == "/api/write":
            data = self._json_body(_JSON_BODY_LIMIT)
            if data is None:
                return
            full = self._resolve(data.get("path", ""))
            if not full:
                return self._json_error(403, "Path not allowed")
            is_admin = self._is_admin()
            if not data.get("overwrite", True) and FileSystemEngine.exists(full, is_admin=is_admin):
                return self._json_error(409, "File already exists")
            try:
                FileSystemEngine.atomic_write_bytes(full, data.get("content", "").encode("utf-8"), is_admin=is_admin)
                return self._json_response(200, {"ok": True})
            except Exception as e:
                self.log_message("ERROR: %s", e)
                return self._json_error(500, "Internal error")

        if parsed.path == "/api/delete":
            data = self._json_body(_META_BODY_LIMIT)
            if data is None:
                return
            raw_paths = data.get("paths")
            if not isinstance(raw_paths, list):
                raw_paths = [data.get("path", "")]
            root_real = os.path.realpath(self._get_root())
            is_admin = self._is_admin()
            results = []
            for raw in raw_paths[:500]:
                full = self._resolve(raw or "")
                if not full:
                    results.append({"path": raw, "ok": False, "error": "Path not allowed"})
                    continue
                if full == root_real:
                    results.append({"path": raw, "ok": False, "error": "Refusing to delete the root directory"})
                    continue
                try:
                    FileSystemEngine.delete(full, is_admin=is_admin)
                    results.append({"path": raw, "ok": True})
                except Exception as e:
                    results.append({"path": raw, "ok": False, "error": str(e)})
            if "paths" in data:
                return self._json_response(200, {"ok": True, "results": results})
            if results and results[0]["ok"]:
                return self._json_response(200, {"ok": True})
            return self._json_error(500, results[0]["error"] if results else "Delete failed")

        if parsed.path == "/api/mkdir":
            data = self._json_body(_META_BODY_LIMIT)
            if data is None:
                return
            full = self._resolve(data.get("path", ""))
            if not full:
                return self._json_error(403, "Path not allowed")
            try:
                FileSystemEngine.mkdir(full, is_admin=self._is_admin())
                return self._json_response(200, {"ok": True})
            except Exception as e:
                self.log_message("ERROR: %s", e)
                return self._json_error(500, "Internal error")

        if parsed.path == "/api/rename":
            data = self._json_body(_META_BODY_LIMIT)
            if data is None:
                return
            old = self._resolve(data.get("oldPath") or data.get("src") or "")
            new = self._resolve(data.get("newPath") or data.get("dst") or "")
            if not old or not new:
                return self._json_error(403, "Path not allowed")
            if old == os.path.realpath(self._get_root()):
                return self._json_error(400, "Refusing to move the root directory")
            try:
                FileSystemEngine.move(old, new, is_admin=self._is_admin())
                return self._json_response(200, {"ok": True})
            except Exception as e:
                self.log_message("ERROR: %s", e)
                return self._json_error(500, "Internal error")

        if parsed.path == "/api/copy":
            data = self._json_body(_META_BODY_LIMIT)
            if data is None:
                return
            src = self._resolve(data.get("src") or data.get("oldPath") or "")
            dst = self._resolve(data.get("dst") or data.get("newPath") or "")
            if not src or not dst:
                return self._json_error(403, "Path not allowed")
            try:
                FileSystemEngine.copy(src, dst, is_admin=self._is_admin())
                return self._json_response(200, {"ok": True})
            except Exception as e:
                self.log_message("ERROR: %s", e)
                return self._json_error(500, "Internal error")

        return self._json_error(404, "Unknown endpoint")

    # ── Download / Range / Zero-Copy Streaming / On-The-Fly ZIP ──────────
    @staticmethod
    def _content_disposition(fname, inline=False):
        try:
            ascii_fname = fname.encode("ascii", "replace").decode("ascii")
        except Exception:
            ascii_fname = "download"
        ascii_fname = ascii_fname.replace('"', "").replace("\\", "") or "download"
        return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (
            "inline" if inline else "attachment",
            ascii_fname,
            urllib.parse.quote(fname, safe=""),
        )

    def _parse_range(self, size):
        header = self.headers.get("Range", "").strip()
        if not header or not header.startswith("bytes="):
            return None
        spec = header[len("bytes="):].split(",")[0].strip()
        if "-" not in spec:
            return None
        start_s, _, end_s = spec.partition("-")
        try:
            if start_s == "":
                length = int(end_s)
                if length <= 0:
                    return "invalid"
                start = max(0, size - length)
                end = size - 1
            else:
                start = int(start_s)
                end = int(end_s) if end_s else size - 1
        except ValueError:
            return None
        if size == 0 or start < 0 or start >= size or end < start:
            return "invalid"
        return (start, min(end, size - 1))

    def _serve_download(self, full, inline=False, head_only=False):
        if os.path.isdir(full):
            return self._json_error(400, "Is a directory", head_only=head_only)
        fname = os.path.basename(full) or "download"
        ctype, _ = mimetypes.guess_type(full)
        ctype = ctype or "application/octet-stream"

        try:
            f = open(full, "rb")
        except (FileNotFoundError, NotADirectoryError):
            return self._json_error(404, "File not found", head_only=head_only)
        except PermissionError:
            if self._is_admin() and not head_only:
                return self._serve_download_via_su(full, fname, ctype, inline)
            return self._json_error(403, "Permission denied", head_only=head_only)
        except OSError:
            return self._json_error(404, "File not found", head_only=head_only)

        try:
            st = os.fstat(f.fileno())
            size = st.st_size
            etag = _make_stat_etag(st)
            last_mod = email.utils.formatdate(st.st_mtime, usegmt=True)

            # Conditional GET / ETag cache validation (huge win for thumbnails & previews)
            inm = self.headers.get("If-None-Match", "").strip()
            if inm and inm == etag and not self.headers.get("Range"):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Last-Modified", last_mod)
                self.send_header("Cache-Control", "private, max-age=30, must-revalidate" if inline else "no-cache")
                self.end_headers()
                return

            # If-Range guard: ignore Range if file changed since client cached ETag/Last-Modified
            if_range = self.headers.get("If-Range", "").strip()
            rng = None
            if not if_range or if_range in (etag, last_mod):
                rng = self._parse_range(size)

            if rng == "invalid":
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if rng:
                start, end = rng
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            else:
                start, length = 0, size
                self.send_response(200)

            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", self._content_disposition(fname, inline))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", last_mod)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, max-age=30, must-revalidate" if inline else "no-cache")
            self.end_headers()
            if not head_only and length > 0:
                self._send_file_range(f, start, length)
        finally:
            try:
                f.close()
            except Exception:
                pass

    def _send_file_range(self, f, offset, length):
        """Zero-copy os.sendfile() with high-throughput 256 KB memoryview fallback."""
        try:
            self.wfile.flush()
            out_fd = self.connection.fileno()
            in_fd = f.fileno()
            if hasattr(os, "sendfile") and out_fd >= 0 and in_fd >= 0:
                pos = offset
                rem = length
                while rem > 0:
                    sent = os.sendfile(out_fd, in_fd, pos, min(rem, 4 * 1024 * 1024))
                    if sent == 0:
                        break
                    pos += sent
                    rem -= sent
                return
        except (BrokenPipeError, ConnectionResetError):
            return
        except OSError:
            pass

        # Fallback: 256 KB reusable buffer with readinto + memoryview
        f.seek(offset)
        rem = length
        buf = bytearray(_STREAM_CHUNK)
        mv = memoryview(buf)
        while rem > 0:
            n = f.readinto(mv[:min(_STREAM_CHUNK, rem)])
            if not n:
                break
            try:
                self.wfile.write(mv[:n])
            except (BrokenPipeError, ConnectionResetError):
                break
            rem -= n

    def _serve_download_via_su(self, full, fname, ctype, inline=False):
        qfull = shlex.quote(full)
        try:
            probe = subprocess.run(
                ["su", "-c", "[ -f %s ] && [ -r %s ]" % (qfull, qfull)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
            if probe.returncode != 0:
                return self._json_error(404, "File not found or permission denied")
            proc = subprocess.Popen(["su", "-c", "cat " + qfull], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception:
            return self._json_error(404, "File not found or permission denied")

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", self._content_disposition(fname, inline))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                chunk = proc.stdout.read(_STREAM_CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def _serve_zip(self, raw_paths):
        """Stream one or more files/folders as an on-the-fly ZIP archive with zero temp files."""
        resolved = []
        for raw in raw_paths:
            full = self._resolve(raw or "")
            if full and os.path.exists(full):
                resolved.append(full)
        if not resolved:
            return self._json_error(404, "No readable files found")

        zip_name = (os.path.basename(resolved[0]) if len(resolved) == 1 else "filebase-archive") + ".zip"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", self._content_disposition(zip_name, inline=False))
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        writer = _ChunkedStreamWriter(self.wfile)
        try:
            with zipfile.ZipFile(writer, mode="w", allowZip64=True) as zf:
                for target in resolved:
                    base_name = os.path.basename(target) or "root"
                    if os.path.isdir(target):
                        for dp, _, fns in os.walk(target):
                            rel_dir = os.path.relpath(dp, target)
                            for fn in fns:
                                fpath = os.path.join(dp, fn)
                                arcname = os.path.join(base_name, fn) if rel_dir == "." else os.path.join(base_name, rel_dir, fn)
                                self._zip_add_file(zf, fpath, arcname)
                    else:
                        self._zip_add_file(zf, target, base_name)
            writer.finish()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.log_message("ERROR: zip stream failed: %s", e)

    @staticmethod
    def _zip_add_file(zf, fpath, arcname):
        _, ext = os.path.splitext(fpath)
        comp = zipfile.ZIP_STORED if ext.lower() in _PRECOMPRESSED_EXTS else zipfile.ZIP_DEFLATED
        try:
            st = os.stat(fpath)
            zinfo = zipfile.ZipInfo(arcname, date_time=time.localtime(st.st_mtime)[:6])
            zinfo.compress_type = comp
            zinfo.file_size = st.st_size
            with open(fpath, "rb") as src, zf.open(zinfo, "w") as dst:
                shutil.copyfileobj(src, dst, _STREAM_CHUNK)
        except OSError:
            pass

    def _resolve(self, path):
        root = self._get_root()
        root_real = os.path.realpath(root)
        clean = os.path.normpath("/" + (path or "").lstrip("/"))
        if root_real == "/":
            return os.path.realpath(clean)
        if clean == root_real or clean.startswith(root_real + os.sep):
            candidate = clean
        else:
            candidate = os.path.join(root_real, clean.lstrip("/"))
        real = os.path.realpath(candidate)
        return real if _under_root(root_real, real) else None

    def _handle_upload(self):
        """Stream multipart/form-data uploads directly to disk with O(1) RAM overhead."""
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype.lower():
            return self._json_error(400, "Expected multipart/form-data")
        length = _content_length(self)
        if length is None:
            return self._json_error(411, "Content-Length required")
        if length > MAX_UPLOAD_BYTES:
            return self._json_error(413, "File exceeds upload limit")
        boundary = _extract_boundary(ctype)
        if not boundary:
            return self._json_error(400, "Missing multipart boundary")

        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        target_path_box = [qs.get("path", ["/"])[0]]
        root_real = os.path.realpath(self._get_root())
        is_admin = self._is_admin()
        uploaded = []

        def on_field(name, val):
            if name == "path":
                target_path_box[0] = val.decode("utf-8", errors="replace").strip() or "/"

        def on_file_open(filename):
            dest_dir = self._resolve(target_path_box[0] or "/")
            if not dest_dir:
                uploaded.append({"name": filename, "ok": False, "error": "Path not allowed"})
                return _DiscardSink()
            segs = [p.replace("\x00", "") for p in filename.replace("\\", "/").split("/") if p and p not in (".", "..")]
            if not segs or not segs[-1]:
                return _DiscardSink()
            dest = os.path.join(dest_dir, *segs)
            if not _under_root(root_real, os.path.realpath(dest)):
                uploaded.append({"name": segs[-1], "ok": False, "error": "Path not allowed"})
                return _DiscardSink()
            try:
                sink = _AtomicFileSink(dest, is_admin=is_admin)
                uploaded.append({"name": segs[-1], "ok": True})
                return sink
            except Exception as e:
                uploaded.append({"name": segs[-1], "ok": False, "error": str(e) or "write failed"})
                return _DiscardSink()

        reader = _BoundedReader(self.rfile, length)
        parser = StreamingMultipartParser(reader, boundary)
        try:
            parser.parse(on_field, on_file_open)
            # Drain any trailing boundary padding
            while reader.remaining > 0:
                if not reader.read(_STREAM_CHUNK):
                    break
        except ValueError as e:
            return self._json_error(400, str(e))
        except Exception as e:
            self.log_message("ERROR: streaming upload failed: %s", e)
            return self._json_error(500, str(e) or "Upload failed")

        return self._json_response(200, {"ok": True, "files": uploaded})

    def _serve_index(self, head_only=False):
        if self.headers.get("If-None-Match", "") == _INDEX_ETAG:
            self.send_response(304)
            self.send_header("ETag", _INDEX_ETAG)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return
        use_gzip = "gzip" in self.headers.get("Accept-Encoding", "").lower()
        body = _index_gzip() if use_gzip else _INDEX_BYTES
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", _INDEX_ETAG)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json_response(self, code, data, extra_headers=None, head_only=False):
        body = json.dumps(data, separators=(",", ":")).encode()
        use_gzip = len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower()
        if use_gzip:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        else:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json_error(self, code, msg, head_only=False):
        self._json_response(code, {"error": msg}, head_only=head_only)


def get_hotspot_ip():
    """Detect local/hotspot IPv4 address universally across Android, Linux, and macOS."""
    try:
        out = subprocess.check_output(["ip", "-f", "inet", "addr", "show"], stderr=subprocess.DEVNULL).decode(errors="replace")
        iface = None
        for block in out.splitlines():
            stripped = block.lstrip()
            if stripped and stripped[0].isdigit() and ":" in block:
                iface = block.strip().split(":")[1].strip()
            elif stripped.startswith("inet ") and iface:
                ip = stripped.split()[1].split("/")[0]
                if ip != "127.0.0.1" and ip.startswith(("192.168.", "10.", "172.")):
                    return iface, ip
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and ip != "127.0.0.1":
            return "default", ip
    except Exception:
        pass
    return None, None


class _ThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def _parse_cli():
    p = argparse.ArgumentParser(description="FileBase — Universal local web file server")
    p.add_argument("--host", default=HOST, help="Bind address (default: %s)" % HOST)
    p.add_argument("--port", type=int, default=PORT, help="Listen port (default: %d)" % PORT)
    p.add_argument("--root", default=ROOT, help="Root directory to serve (default: %s)" % ROOT)
    p.add_argument("--log-level", default=LOG_LEVEL, choices=("off", "error", "info", "debug"))
    p.add_argument("--max-upload-mb", type=int, default=MAX_UPLOAD_BYTES // (1024 * 1024))
    return p.parse_args()


def main():
    global HOST, PORT, ROOT, LOG_LEVEL, MAX_UPLOAD_BYTES
    args = _parse_cli()
    HOST = args.host
    PORT = args.port
    ROOT = os.path.abspath(args.root)
    LOG_LEVEL = args.log_level
    MAX_UPLOAD_BYTES = max(1, args.max_upload_mb) * 1024 * 1024

    iface, ip = get_hotspot_ip()
    if HOST not in ("0.0.0.0", ""):
        print("[*] Bound to: %s:%d" % (HOST, PORT))
    elif ip:
        print("[*] Network detected: %s @ %s" % (iface, ip))
        print("[*] Server listening on all interfaces port %d" % PORT)
    else:
        print("[*] Server listening on all interfaces port %d" % PORT)

    hbt_file = None
    try:
        os.makedirs("/data/local/webserver", exist_ok=True)
        hbt_file = "/data/local/webserver/.heartbeat"
    except OSError:
        pass

    if hbt_file:
        def _heartbeat():
            while True:
                try:
                    with open(hbt_file, "w") as f:
                        f.write(str(int(time.time())))
                except Exception:
                    pass
                time.sleep(10)
        threading.Thread(target=_heartbeat, daemon=True).start()

    try:
        server = _ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        print("[x] Cannot listen on %s:%d — %s" % (HOST, PORT, e))
        sys.exit(1)

    try:
        os.makedirs("/data/local/webserver", exist_ok=True)
        with open("/data/local/webserver/.server_pid", "w") as f:
            f.write(str(os.getpid()))
        with open("/data/local/webserver/status", "w") as f:
            f.write("PID=%d\nHOST=%s\nPORT=%d\nIFACE=%s\nIP=%s\nROOT=%s\nLOG_LEVEL=%s\nSTARTED=%d\n" % (
                os.getpid(), HOST, PORT, iface or "", ip or "", ROOT, LOG_LEVEL, int(time.time())
            ))
    except OSError:
        pass

    def _terminate(signum, frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _terminate)
        except (ValueError, OSError):
            pass

    print("[*] Serving %s on http://%s:%d" % (ROOT, ip or HOST, PORT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Shutting down")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
