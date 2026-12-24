#!/usr/bin/env python3
"""
Computer-use MCP server for Linux (X11 / XWayland).

This process is only ever started by OpenCode when
`scripts/launcher_linux.py` (or `Computer-Use.sh`) injected it into a single,
private session. It refuses to run without a session token, so it cannot be
used as a permanent, global capability.

Transport: MCP over stdio (never print to stdout; logs go to stderr).

Linux backend notes:
- Mouse/keyboard input uses the X11 XTEST extension through python-xlib.
- Screenshots use `mss` when installed, else the X11 root window (XGetImage).
- Windows are enumerated with EWMH (_NET_CLIENT_LIST / _NET_WM_*) and Xlib.
- OCR is optional: find_text/click_text/screenshot(ocr=True) use the Tesseract
  CLI when it is on PATH (or TESSERACT_CMD is set).
- Clipboard uses wl-clipboard, xclip or xsel when available.
- A desktop accessibility tree (AT-SPI) is intentionally not required; the
  element-level tools explain that clearly instead of guessing.
"""

from __future__ import annotations

import atexit
import errno
import functools
import io
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any

SESSION_ENV = "COMPUTER_USE_SESSION_TOKEN"
PARENT_ENV = "COMPUTER_USE_PARENT_PID"
READ_ONLY_ENV = "COMPUTER_USE_READ_ONLY"
KNOWLEDGE_ENV = "COMPUTER_USE_KNOWLEDGE_DIR"

if not os.environ.get(SESSION_ENV):
    sys.stderr.write(
        "[computer-use] Refusing to start: no active launcher session.\n"
        "[computer-use] Start 'Computer-Use.sh' in the launcher folder instead.\n"
    )
    raise SystemExit(2)


class _DesktopUnavailable(RuntimeError):
    """The X11 desktop, XTEST, or input source this action needs is unavailable."""


class _FailSafeError(RuntimeError):
    """The pointer is parked in a screen corner (user interrupt failsafe)."""


def _process_alive(pid: int) -> bool:
    """Whether a process is still running, without needing psutil."""
    if pid <= 0:
        return False
    if os.name != "posix":
        # Keep offline self-tests safe on Windows: os.kill(pid, 0) is not a
        # harmless probe there, so use the Win32 query used by the Windows server.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
            data = handle.read()
        state = data.rsplit(")", 1)[1].split()[0]
        if state == "Z":
            return False
    except FileNotFoundError:
        if os.path.isdir("/proc"):
            return False
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def _parent_alive() -> bool:
    """A launcher-owned session dies with the launcher, even if a service outlives it."""
    raw = os.environ.get(PARENT_ENV)
    if not raw:
        return True
    try:
        return _process_alive(int(raw))
    except ValueError:
        return True


if not _parent_alive():
    sys.stderr.write(
        "[computer-use] Refusing to start: the launcher process is no longer running.\n"
        "[computer-use] Start 'Computer-Use.sh' again for a new session.\n"
    )
    raise SystemExit(2)

from PIL import Image as PILImage  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp import Image as MCPImage  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# Last screenshot mapping, used to translate model coordinates -> screen pixels.
_shot: dict | None = None

_AUDIT_PATH = os.path.join(ROOT, ".runtime", "logs", "actions.log")
_AUDIT_LOCK = threading.Lock()
_PAUSED = False


def _read_only() -> bool:
    """Whether this process was launched as inspection-only."""
    return os.environ.get(READ_ONLY_ENV, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


# These tools cannot change the desktop (clipboard and knowledge still check
# their own action argument).
_READ_ONLY_TOOLS = frozenset(
    {
        "screenshot", "screen_info", "ui_tree", "snapshot", "explore",
        "find_elements", "read_element", "list_windows", "wait_for_window",
        "wait_for_element", "wait", "clipboard", "runtime_status",
        "get_element_state", "read_table", "find_text", "wait_for_idle",
        "wait_for_change", "highlight_element", "release_all", "pause",
        "knowledge",
    }
)


def _read_only_block() -> str:
    return (
        "BLOCKED: this Computer-Use session is read-only. Inspection tools "
        "(explore, snapshot, ui_tree, screenshot, find_elements, read_element, "
        "get_element_state, read_table, find_text, list_windows, waits, "
        "runtime_status, clipboard get) are available, but every mouse, "
        "keyboard, window and launch action is disabled."
    )


_PAUSED_ALLOWED = _READ_ONLY_TOOLS | {"pause", "release_all"}


def _paused_block() -> str:
    return (
        "PAUSED: automation is paused. Press Ctrl+Alt+F12 or call "
        "pause(action=\"off\") to resume."
    )


def _audit_args(kwargs: dict) -> dict:
    """Keep audit records useful without writing typed secrets to disk."""
    clean: dict = {}
    for key, value in kwargs.items():
        if key in {"text", "password", "value"}:
            clean[key] = f"<{len(str(value))} chars>"
        elif value is None or isinstance(value, (str, int, float, bool)):
            text = str(value)
            clean[key] = text[:160] + ("..." if len(text) > 160 else "")
        else:
            clean[key] = repr(value)[:160]
    return clean


def _audit(tool: str, args: dict, outcome: str, elapsed_ms: int) -> None:
    """Append one JSON line to .runtime/logs/actions.log (best effort)."""
    try:
        os.makedirs(os.path.dirname(_AUDIT_PATH), exist_ok=True)
        with _AUDIT_LOCK:
            try:
                if os.path.getsize(_AUDIT_PATH) > 5 * 1024 * 1024:
                    backup = _AUDIT_PATH + ".1"
                    if os.path.exists(backup):
                        os.remove(backup)
                    os.replace(_AUDIT_PATH, backup)
            except OSError:
                pass
            record = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "tool": tool,
                "args": args,
                "outcome": outcome,
                "ms": elapsed_ms,
                "read_only": _read_only(),
            }
            with open(_AUDIT_PATH, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        tool = fn.__name__
        started = time.monotonic()
        if not _parent_alive():
            _release_held()
            result = (
                "DETACHED: the Computer-Use launcher that created this session is no longer running. "
                "Start Computer-Use.sh again for a new session."
            )
            _audit(tool, _audit_args(kwargs), "detached", int((time.monotonic() - started) * 1000))
            return result
        if _PAUSED and tool not in _PAUSED_ALLOWED:
            result = _paused_block()
            _audit(tool, _audit_args(kwargs), "paused", int((time.monotonic() - started) * 1000))
            return result
        if _read_only() and tool not in _READ_ONLY_TOOLS:
            result = _read_only_block()
            _audit(tool, _audit_args(kwargs), "blocked", int((time.monotonic() - started) * 1000))
            return result
        try:
            result = fn(*args, **kwargs)
            outcome = "ok"
            if isinstance(result, str):
                head = result.split(":", 1)[0].strip().lower()
                if head in {
                    "failed", "error", "blocked", "detached", "paused", "aborted",
                    "timed out", "no", "already", "nothing", "unknown",
                }:
                    outcome = head
        except _FailSafeError:
            result = (
                "ABORTED: pointer is in a screen corner (failsafe). "
                "The user may have interrupted automation. Nothing else was done."
            )
            outcome = "aborted"
        except _DesktopUnavailable as exc:
            result = f"failed: {exc}"
            outcome = "failed"
        except Exception as exc:  # noqa: BLE001 - surfaced to the model as text
            result = f"ERROR in {tool}: {type(exc).__name__}: {exc}"
            outcome = "error"
        _audit(tool, _audit_args(kwargs), outcome, int((time.monotonic() - started) * 1000))
        return result

    return wrapper


def _to_screen(x: float, y: float) -> tuple[int, int]:
    """Map coordinates from the last screenshot's pixel space to screen pixels."""
    if _shot:
        img_w, img_h = int(_shot["img_w"]), int(_shot["img_h"])
        if not (0 <= x < img_w and 0 <= y < img_h):
            raise ValueError(
                f"image coordinate ({x},{y}) is outside the last screenshot "
                f"{img_w}x{img_h}; take a fresh screenshot/snapshot and use its "
                "coordinates"
            )
        return (
            int(round(float(_shot["origin_x"]) + float(x) * float(_shot["screen_w"]) / max(1, img_w))),
            int(round(float(_shot["origin_y"]) + float(y) * float(_shot["screen_h"]) / max(1, img_h))),
        )
    vx, vy, vw, vh = _monitor_info()["virtual"]
    sx, sy = int(round(x)), int(round(y))
    if vx <= sx < vx + vw and vy <= sy < vy + vh:
        return sx, sy
    return sx, sy


def _log_event(message: str) -> None:
    """Append a diagnostic line to .runtime/logs/sessions.log."""
    try:
        log_dir = os.path.join(ROOT, ".runtime", "logs")
        os.makedirs(log_dir, exist_ok=True)
        token = os.environ.get(SESSION_ENV, "")[:8]
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(log_dir, "sessions.log"), "a", encoding="utf-8") as handle:
            handle.write(f"{stamp}  {message}  session={token}  pid={os.getpid()}\n")
    except Exception:
        pass


def _start_parent_watchdog() -> None:
    """Exit if the launcher disappears, even when the service outlives it."""
    lease = os.environ.get(PARENT_ENV)
    if not lease:
        return
    _log_event(f"lease armed  launcher={lease}")

    def watch() -> None:
        while True:
            time.sleep(2.0)
            if _parent_alive():
                continue
            try:
                _log_event(f"lease expired  launcher={lease}")
                _release_held()
            finally:
                os._exit(0)

    threading.Thread(target=watch, name="computer-use-parent-watch", daemon=True).start()


_start_parent_watchdog()


# --------------------------------------------------------------------------
# Knowledge store (persistent per-app notes in .runtime/knowledge)
# --------------------------------------------------------------------------

_KNOWLEDGE_MAX_NOTES = 200
_KNOWLEDGE_MAX_TEXT = 500


def _knowledge_dir() -> str:
    override = os.environ.get(KNOWLEDGE_ENV, "").strip()
    return override or os.path.join(ROOT, ".runtime", "knowledge")


def _knowledge_slug(value: str) -> str:
    """Safe file stem for an app name ('' when nothing usable remains)."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", (value or "").strip().lower())
    return slug.strip("-._")[:40]


def _knowledge_path(slug: str) -> str | None:
    if not slug:
        return None
    base = os.path.abspath(_knowledge_dir())
    path = os.path.abspath(os.path.join(base, slug + ".json"))
    try:
        if os.path.commonpath([base, path]) != base:
            return None
    except ValueError:
        return None
    return path


def _knowledge_load(slug: str) -> dict | None:
    path = _knowledge_path(slug)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    notes = []
    for item in data.get("notes") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", "")).strip()
        if text:
            notes.append({"at": str(item.get("at", "")), "text": text[:500]})
    return {
        "app": slug,
        "notes": notes[-_KNOWLEDGE_MAX_NOTES:],
        "updated": str(data.get("updated", "")),
    }


def _knowledge_save(slug: str, notes: list[dict]) -> str:
    path = _knowledge_path(slug)
    if not path:
        raise ValueError("app name must contain letters/digits")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "app": slug,
        "notes": notes[-_KNOWLEDGE_MAX_NOTES:],
        "updated": datetime.now().isoformat(timespec="seconds"),
    }
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)
    return path


def _knowledge_keys() -> list[str]:
    base = _knowledge_dir()
    try:
        names = os.listdir(base)
    except OSError:
        return []
    keys = []
    for name in names:
        if not name.endswith(".json"):
            continue
        slug = name[:-5]
        if _knowledge_slug(slug) == slug:
            keys.append(slug)
    return sorted(keys)


# --------------------------------------------------------------------------
# Optional local OCR (Tesseract CLI; no model or API key)
# --------------------------------------------------------------------------


def _tesseract_exe() -> str | None:
    env = os.environ.get("TESSERACT_CMD", "").strip()
    if env and os.path.exists(env) and os.access(env, os.X_OK):
        return env
    return shutil.which("tesseract")


def _ocr(data: bytes) -> str:
    exe = _tesseract_exe()
    if not exe:
        return ""
    try:
        done = subprocess.run(
            [exe, "stdin", "stdout", "--psm", "6"],
            input=data,
            capture_output=True,
            timeout=30,
        )
    except Exception:
        return ""
    if done.returncode != 0:
        return ""
    return done.stdout.decode("utf-8", errors="replace").strip()


def _parse_ocr_tsv(text: str) -> list[dict]:
    """Group Tesseract TSV word rows into lines with image-space boxes."""
    lines: dict[tuple, dict] = {}
    for row in text.splitlines()[1:]:
        parts = row.split("\t")
        if len(parts) < 12:
            continue
        word = parts[11].strip()
        if not word:
            continue
        try:
            confidence = float(parts[10])
        except ValueError:
            continue
        # Low-confidence words are still useful text: Tesseract often reports
        # modest confidence for clean bitmap UI text, and raw OCR output keeps
        # the same words. Keep every recognized word; only skip structural
        # rows that carry a negative confidence (no word box).
        if confidence < 0:
            continue
        try:
            left, top, width, height = (int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9]))
        except ValueError:
            continue
        key = (parts[1], parts[2], parts[3], parts[4])
        line = lines.setdefault(
            key,
            {"text": [], "left": left, "top": top, "right": left + width,
             "bottom": top + height, "confidence": confidence},
        )
        line["text"].append(word)
        line["left"] = min(line["left"], left)
        line["top"] = min(line["top"], top)
        line["right"] = max(line["right"], left + width)
        line["bottom"] = max(line["bottom"], top + height)
        line["confidence"] = min(line["confidence"], confidence)
    result = []
    for line in lines.values():
        result.append(
            {
                "text": " ".join(line["text"]),
                "left": line["left"],
                "top": line["top"],
                "width": line["right"] - line["left"],
                "height": line["bottom"] - line["top"],
                "confidence": round(line["confidence"], 1),
            }
        )
    result.sort(key=lambda row: (row["top"], row["left"]))
    return result


def _ocr_lines(image) -> list[dict]:
    """OCR word boxes grouped into lines. Requires the optional Tesseract CLI."""
    exe = _tesseract_exe()
    if not exe:
        return []
    try:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        done = subprocess.run(
            [exe, "stdin", "stdout", "-l", "eng", "--psm", "6", "tsv"],
            input=buffer.getvalue(),
            capture_output=True,
            timeout=30,
        )
    except Exception:
        return []
    if done.returncode != 0:
        return []
    return _parse_ocr_tsv(done.stdout.decode("utf-8", errors="replace"))


def _ocr_matches(text: str, image, rect: tuple[int, int, int, int], exact: bool) -> list[dict]:
    needle = text.strip().casefold()
    matches = []
    for line in _ocr_lines(image):
        candidate = line["text"].strip()
        haystack = candidate.casefold()
        if (exact and haystack == needle) or (not exact and needle in haystack):
            scale_x = rect[2] / max(1, image.size[0])
            scale_y = rect[3] / max(1, image.size[1])
            matches.append(
                {
                    "text": candidate,
                    "left": rect[0] + int(round(line["left"] * scale_x)),
                    "top": rect[1] + int(round(line["top"] * scale_y)),
                    "width": int(round(line["width"] * scale_x)),
                    "height": int(round(line["height"] * scale_y)),
                    "confidence": line["confidence"],
                }
            )
    return matches
# --------------------------------------------------------------------------
# X11 backend (python-xlib is imported lazily so --self-check needs no DISPLAY)
# --------------------------------------------------------------------------

_X = None
_X_LOCK = threading.RLock()
_ATOMS: dict[str, int] = {}

_BUTTON_NUM = {"left": 1, "middle": 2, "right": 3}
_BUTTON_NAME = {1: "left", 2: "middle", 3: "right"}


def _x():
    """Connect to $DISPLAY once and return the python-xlib Display."""
    global _X
    with _X_LOCK:
        if _X is not None:
            return _X
        if not (os.environ.get("DISPLAY") or "").strip():
            raise _DesktopUnavailable(
                "no X11 display is available (DISPLAY is not set). This Linux "
                "backend drives X11 or XWayland desktops: run Computer-Use.sh "
                "inside a graphical X11/XWayland session"
            )
        try:
            from Xlib import display as xdisplay
        except Exception as exc:
            raise _DesktopUnavailable(
                f"python-xlib is not installed in this runtime ({exc}); "
                "re-run the launcher so it can set up the Linux runtime packages"
            )
        try:
            d = xdisplay.Display()
        except Exception as exc:
            raise _DesktopUnavailable(
                f"cannot connect to X11 display {os.environ.get('DISPLAY')!r}: {exc}"
            )
        try:
            d.set_error_handler(lambda error, request=None: None)
        except Exception:
            pass
        _X = d
        return d


def _atom(name: str) -> int:
    with _X_LOCK:
        if name not in _ATOMS:
            _ATOMS[name] = _x().intern_atom(name)
        return _ATOMS[name]


def _prop_values(prop) -> list[int]:
    """Decode a 32-bit X property value into a plain list of ints."""
    if prop is None or prop.value is None:
        return []
    try:
        return [int(v) for v in list(prop.value)]
    except Exception:
        return []


def _prop_text(prop) -> str:
    if prop is None or prop.value is None:
        return ""
    value = prop.value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


# --------------------------------------------------------------------------
# Monitors, capture and pointer
# --------------------------------------------------------------------------


def _monitors() -> list[dict]:
    """Monitor layout via RandR 1.5 when available, else one X screen."""
    with _X_LOCK:
        d = _x()
        screen = d.screen()
        width = int(screen.width_in_pixels)
        height = int(screen.height_in_pixels)
        monitors: list[dict] = []
        if "RANDR" in d.extensions:
            try:
                primary_id = None
                try:
                    primary_id = int(screen.root.xrandr_get_output_primary().output)
                except Exception:
                    primary_id = None
                info = screen.root.xrandr_get_monitors(True)
                for item in getattr(info, "monitors", None) or []:
                    mw = int(getattr(item, "width", 0) or 0)
                    mh = int(getattr(item, "height", 0) or 0)
                    if mw <= 0 or mh <= 0:
                        continue
                    name = getattr(item, "name", "") or ""
                    if isinstance(name, (bytes, bytearray)):
                        name = bytes(name).decode("utf-8", "replace")
                    primary = bool(getattr(item, "primary", False))
                    if primary_id is not None:
                        try:
                            primary = primary or int(getattr(item, "output", -1)) == primary_id
                        except Exception:
                            pass
                    monitors.append(
                        {
                            "name": str(name) or f"monitor-{len(monitors) + 1}",
                            "primary": primary,
                            "bounds": [int(item.x), int(item.y), mw, mh],
                        }
                    )
            except Exception:
                monitors = []
        if not monitors:
            monitors = [{"name": "screen", "primary": True, "bounds": [0, 0, width, height]}]
        if not any(m["primary"] for m in monitors):
            monitors[0]["primary"] = True
        monitors.sort(key=lambda m: (m["bounds"][1], m["bounds"][0]))
        for index, monitor in enumerate(monitors, 1):
            monitor["index"] = index
            monitor["size"] = [monitor["bounds"][2], monitor["bounds"][3]]
        return monitors


def _monitor_info() -> dict:
    monitors = _monitors()
    left = min(m["bounds"][0] for m in monitors)
    top = min(m["bounds"][1] for m in monitors)
    right = max(m["bounds"][0] + m["bounds"][2] for m in monitors)
    bottom = max(m["bounds"][1] + m["bounds"][3] for m in monitors)
    return {"virtual": (left, top, right - left, bottom - top), "monitors": monitors}


def _primary_size() -> tuple[int, int]:
    info = _monitor_info()
    primary = next((m for m in info["monitors"] if m["primary"]), info["monitors"][0])
    return int(primary["bounds"][2]), int(primary["bounds"][3])


def _grab_mss(left: int, top: int, width: int, height: int):
    try:
        import mss
    except Exception:
        return None
    try:
        with mss.mss() as sct:
            raw = sct.grab({"left": left, "top": top, "width": width, "height": height})
            return PILImage.frombytes("RGB", raw.size, raw.rgb)
    except Exception:
        return None


def _grab_xlib(left: int, top: int, width: int, height: int):
    with _X_LOCK:
        d = _x()
        from Xlib import X

        screen = d.screen()
        sw, sh = int(screen.width_in_pixels), int(screen.height_in_pixels)
        x0, y0 = max(0, left), max(0, top)
        x1, y1 = min(sw, left + width), min(sh, top + height)
        if x1 <= x0 or y1 <= y0:
            raise RuntimeError(
                f"capture region ({left},{top},{width},{height}) is outside the X screen {sw}x{sh}"
            )
        w, h = x1 - x0, y1 - y0
        reply = screen.root.get_image(x0, y0, w, h, X.ZPixmap, 0xFFFFFFFF)
        if reply is None or not getattr(reply, "data", None):
            raise RuntimeError("XGetImage returned no pixel data")
        raw = reply.data
        expected = w * h * 4
        if len(raw) < expected:
            raise RuntimeError("XGetImage returned an unexpected amount of pixel data")
        image = PILImage.frombytes("RGB", (w, h), bytes(raw[:expected]), "raw", "BGRX")
        if (x0, y0, w, h) != (left, top, width, height):
            canvas = PILImage.new("RGB", (width, height), (0, 0, 0))
            canvas.paste(image, (x0 - left, y0 - top))
            image = canvas
        return image


def _grab(region: tuple[int, int, int, int]):
    """Capture (left, top, width, height) screen pixels as an RGB PIL image."""
    left, top, width, height = (int(v) for v in region)
    if width <= 0 or height <= 0:
        raise RuntimeError("capture region has no area (the window is minimized or off-screen)")
    image = _grab_mss(left, top, width, height)
    if image is None:
        image = _grab_xlib(left, top, width, height)
    return image


def _cursor_pos() -> tuple[int, int]:
    with _X_LOCK:
        pointer = _x().screen().root.query_pointer()
        return int(pointer.root_x), int(pointer.root_y)


# --------------------------------------------------------------------------
# Window helpers (EWMH)
# --------------------------------------------------------------------------


def _window_title(win) -> str:
    try:
        prop = win.get_full_property(_atom("_NET_WM_NAME"), 0)
        text = _prop_text(prop)
        if text:
            return text
    except Exception:
        pass
    try:
        name = win.get_wm_name()
        if name:
            if isinstance(name, (bytes, bytearray)):
                return bytes(name).decode("utf-8", "replace")
            return str(name)
    except Exception:
        pass
    return ""


def _window_class(win) -> str:
    try:
        cls = win.get_wm_class()
        if cls:
            if isinstance(cls, (tuple, list)) and len(cls) >= 2:
                return str(cls[1])
            return str(cls)
    except Exception:
        pass
    return ""


def _window_pid(win) -> int:
    try:
        values = _prop_values(win.get_full_property(_atom("_NET_WM_PID"), 0))
        if values:
            return int(values[0])
    except Exception:
        pass
    return 0


def _process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _process_exe(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read()
        if raw:
            return raw.split(b"\0")[0].decode("utf-8", "replace")
    except OSError:
        pass
    return _process_name(pid)


def _window_rect(win) -> tuple[int, int, int, int]:
    """Absolute on-screen rectangle (x, y, w, h), including WM frame extents."""
    geom = win.get_geometry()
    width, height = int(geom.width), int(geom.height)
    x, y = 0, 0
    with _X_LOCK:
        try:
            root = _x().screen().root
            translated = root.translate_coords(win, 0, 0)
            x, y = int(translated.x), int(translated.y)
        except Exception:
            x, y = int(geom.x), int(geom.y)
    try:
        extents = _prop_values(win.get_full_property(_atom("_NET_FRAME_EXTENTS"), 0))
        if len(extents) >= 4:
            left, right, top, bottom = extents[:4]
            x -= left
            y -= top
            width += left + right
            height += top + bottom
    except Exception:
        pass
    return x, y, width, height


def _ewmh_supported() -> set[int]:
    with _X_LOCK:
        try:
            d = _x()
            root = d.screen().root
            return set(_prop_values(root.get_full_property(_atom("_NET_SUPPORTED"), 0)))
        except Exception:
            return set()


def _focused_window_id() -> int:
    with _X_LOCK:
        try:
            d = _x()
            root = d.screen().root
            focus = d.get_input_focus().focus
            if not hasattr(focus, "id"):
                return 0
            current = focus
            for _ in range(16):
                try:
                    parent = current.query_tree().parent
                except Exception:
                    break
                if parent is None or int(parent.id) in (0, int(root.id)):
                    break
                current = parent
            return int(getattr(current, "id", 0) or 0)
        except Exception:
            return 0


def _list_windows() -> list[dict]:
    """Visible (and minimized) top-level windows, top-most first."""
    with _X_LOCK:
        d = _x()
        from Xlib import X

        screen = d.screen()
        root = screen.root
        ids: list[int] = []
        seen: set[int] = set()
        for prop_name in ("_NET_CLIENT_LIST_STACKING", "_NET_CLIENT_LIST"):
            try:
                prop = root.get_full_property(_atom(prop_name), 0)
                values = _prop_values(prop)
            except Exception:
                values = []
            for wid in values:
                if wid and wid not in seen:
                    seen.add(wid)
                    ids.append(wid)
        if not ids:
            try:
                for win in root.query_tree().children:
                    wid = int(win.id)
                    if wid not in seen:
                        seen.add(wid)
                        ids.append(wid)
            except Exception:
                pass
        active_id = 0
        try:
            active_values = _prop_values(root.get_full_property(_atom("_NET_ACTIVE_WINDOW"), 0))
            if active_values:
                active_id = active_values[0]
        except Exception:
            active_id = 0
        if not active_id:
            active_id = _focused_window_id()

        hidden_atom = _atom("_NET_WM_STATE_HIDDEN")
        desktop_atom = _atom("_NET_WM_WINDOW_TYPE_DESKTOP")
        dock_atom = _atom("_NET_WM_WINDOW_TYPE_DOCK")

        vx, vy, vw, vh = _monitor_info()["virtual"]
        result: list[dict] = []
        # stacking list is bottom-to-top: reverse so top-most windows come first
        for wid in reversed(ids):
            try:
                win = d.create_resource_object("window", wid)
                attrs = win.get_attributes()
                states = set(_prop_values(win.get_full_property(_atom("_NET_WM_STATE"), 0)))
                types = set(_prop_values(win.get_full_property(_atom("_NET_WM_WINDOW_TYPE"), 0)))
                if desktop_atom in types or dock_atom in types:
                    continue
                minimized = hidden_atom in states
                viewable = int(attrs.map_state) == int(X.IsViewable)
                if not viewable and not minimized:
                    continue
                title = _window_title(win)
                wm_class = _window_class(win)
                if not title and not wm_class:
                    continue
                x, y, w, h = _window_rect(win)
                if w <= 1 and h <= 1:
                    continue
                offscreen = (x + w <= vx or x >= vx + vw or y + h <= vy or y >= vy + vh)
                pid = _window_pid(win)
                result.append(
                    {
                        "hwnd": int(wid),
                        "title": title or f"window {int(wid)}",
                        "rect": (x, y, w, h),
                        "active": int(wid) == active_id,
                        "minimized": minimized,
                        "offscreen": offscreen,
                        "pid": pid,
                        "process": _process_name(pid),
                        "exe": _process_exe(pid),
                        "wm_class": wm_class,
                    }
                )
            except Exception:
                continue
        return result


def _active_window() -> dict | None:
    windows = _list_windows()
    for window in windows:
        if window["active"]:
            return window
    return windows[0] if windows else None


def _active_window_title() -> str:
    window = _active_window()
    return window["title"] if window else ""


def _parse_window_query(substring: str) -> tuple[str, int | None]:
    text = (substring or "").strip()
    match = re.fullmatch(r"(?:hwnd|window|id)\s*[:=]\s*(\d+)", text, re.I)
    if match:
        return "", int(match.group(1))
    match = re.fullmatch(r"0x[0-9a-f]+", text, re.I)
    if match:
        return "", int(text, 16)
    return text.casefold(), None


def _rank_title_matches(matches: list[dict], needle: str) -> list[dict]:
    needle = (needle or "").casefold()

    def score(window: dict) -> tuple:
        title = window["title"].casefold()
        cls = (window.get("wm_class") or "").casefold()
        exact = 0 if title == needle else 1
        prefix = 0 if title.startswith(needle) else 1
        in_title = 0 if needle in title else 1
        in_class = 0 if needle in cls else 1
        return (exact, prefix, in_title, in_class, len(title), title, window["hwnd"])

    return sorted(matches, key=score)


def _matching_windows(substring: str) -> list[dict]:
    windows = _list_windows()
    needle, hwnd = _parse_window_query(substring)
    if hwnd is not None:
        return [w for w in windows if w["hwnd"] == hwnd]
    if not needle:
        return []
    return [
        w
        for w in windows
        if needle in w["title"].casefold() or needle in (w.get("wm_class") or "").casefold()
    ]


def _pick_window(substring: str = "") -> dict | None:
    windows = _list_windows()
    query = (substring or "").strip()
    if query:
        needle, hwnd = _parse_window_query(query)
        if hwnd is not None:
            for window in windows:
                if window["hwnd"] == hwnd:
                    return window
            return None
        if not needle:
            return None
        matches = [
            w
            for w in windows
            if needle in w["title"].casefold()
            or needle in (w.get("wm_class") or "").casefold()
        ]
        if not matches:
            return None
        return _rank_title_matches(matches, needle)[0]
    active = _active_window()
    return active if active else (windows[0] if windows else None)


def _send_root_message(win_id: int, message_type: str, data: list[int]) -> None:
    """Send an EWMH ClientMessage to the root window (substructure redirect)."""
    from Xlib import X
    from Xlib.protocol import event as xevent

    with _X_LOCK:
        d = _x()
        root = d.screen().root
        payload = (list(int(v) & 0xFFFFFFFF for v in data) + [0, 0, 0, 0, 0])[:5]
        ev = xevent.ClientMessage(
            window=win_id,
            client_type=_atom(message_type),
            data=(32, payload),
        )
        root.send_event(ev, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        d.flush()


def _send_window_message(win, message_type: str, data: list[int]) -> None:
    from Xlib import X
    from Xlib.protocol import event as xevent

    with _X_LOCK:
        d = _x()
        payload = (list(int(v) & 0xFFFFFFFF for v in data) + [0, 0, 0, 0, 0])[:5]
        ev = xevent.ClientMessage(
            window=win,
            client_type=_atom(message_type),
            data=(32, payload),
        )
        win.send_event(ev, event_mask=X.NoEventMask)
        d.flush()


def _focus_window(substring: str) -> tuple[bool, str]:
    needle, hwnd = _parse_window_query(substring)
    if not needle and hwnd is None:
        return False, "title must not be empty"
    matches = _matching_windows(substring)
    if not matches:
        return False, f"no visible window matching {substring!r}"
    target = matches[0] if hwnd is not None else _rank_title_matches(matches, needle)[0]
    with _X_LOCK:
        d = _x()
        from Xlib import X

        root = d.screen().root
        win = d.create_resource_object("window", target["hwnd"])
        try:
            if target["minimized"]:
                win.map()
                d.sync()
            _send_root_message(
                target["hwnd"], "_NET_ACTIVE_WINDOW", [2, X.CurrentTime, 0, 0, 0]
            )
            try:
                win.configure(stack_mode=X.Above)
            except Exception:
                pass
            try:
                win.set_input_focus(X.RevertToParent, X.CurrentTime)
            except Exception:
                pass
            try:
                win.map()
            except Exception:
                pass
            d.sync()
        except Exception as exc:
            return False, f"could not ask {target['title']!r} to come to the foreground: {exc}"
    deadline = time.monotonic() + 1.2
    active = _active_window()
    while time.monotonic() < deadline:
        active = _active_window()
        if active and active["hwnd"] == target["hwnd"]:
            return True, f"focused {target['title']!r} (hwnd={target['hwnd']})"
        time.sleep(0.05)
    active = _active_window()
    if active and active["hwnd"] == target["hwnd"]:
        return True, f"focused {target['title']!r} (hwnd={target['hwnd']})"
    return False, (
        f"tried to focus {target['title']!r} but the window manager kept another "
        f"window in front (active: {active['title'] if active else '(none)'!r}); "
        "click it once by hand, then retry"
    )


def _close_window(substring: str, wait: float = 1.5) -> tuple[bool, str]:
    needle, hwnd = _parse_window_query(substring)
    if not needle and hwnd is None:
        return False, "title must not be empty"
    matches = _matching_windows(substring)
    if not matches:
        return False, f"no visible window matching {substring!r}"
    target = matches[0] if hwnd is not None else _rank_title_matches(matches, needle)[0]
    with _X_LOCK:
        d = _x()
        from Xlib import X

        win = d.create_resource_object("window", target["hwnd"])
        supported = _ewmh_supported()
        try:
            if _atom("_NET_CLOSE_WINDOW") in supported:
                _send_root_message(
                    target["hwnd"], "_NET_CLOSE_WINDOW", [X.CurrentTime, 2, 0, 0, 0]
                )
            else:
                wm_protocols = _atom("WM_PROTOCOLS")
                wm_delete = _atom("WM_DELETE_WINDOW")
                protocols = set(_prop_values(win.get_full_property(wm_protocols, 0)))
                if wm_delete not in protocols:
                    return False, (
                        f"{target['title']!r} does not support WM_DELETE_WINDOW and the "
                        "window manager has no EWMH _NET_CLOSE_WINDOW"
                    )
                _send_window_message(
                    win, "WM_PROTOCOLS", [wm_delete, X.CurrentTime, 0, 0, 0]
                )
            d.sync()
        except Exception as exc:
            return False, f"could not ask {target['title']!r} to close: {exc}"
    deadline = time.time() + max(0.2, min(float(wait), 30.0))
    while time.time() < deadline:
        time.sleep(0.1)
        if not any(w["hwnd"] == target["hwnd"] for w in _list_windows()):
            active = _active_window_title()
            return True, f"closed: {target['title']}" + (
                f". Active now: {active!r}" if active else ""
            )
    return False, (
        f"{target['title']!r} is still open - it is probably showing a save/discard "
        "dialog; deal with that dialog (or press the matching key) and try again"
    )


def _window_action(
    title: str,
    action: str = "activate",
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> str:
    target = _pick_window(title)
    if not target:
        return f"failed: no visible window title contains {title!r}"
    action = (action or "activate").strip().lower()
    if action in {"activate", "focus"}:
        ok, message = _focus_window(f"hwnd:{target['hwnd']}")
        return ("ok: " if ok else "failed: ") + message

    win_id = target["hwnd"]
    with _X_LOCK:
        d = _x()
        from Xlib import X

        root = d.screen().root
        win = d.create_resource_object("window", win_id)
        supported = _ewmh_supported()
        try:
            if action == "minimize":
                if _atom("_NET_WM_STATE") in supported:
                    _send_root_message(
                        win_id, "_NET_WM_STATE", [1, _atom("_NET_WM_STATE_HIDDEN"), 0, 2, 0]
                    )
                try:
                    win.iconify()
                except Exception:
                    pass
                d.sync()
                time.sleep(0.35)
                still = next((w for w in _list_windows() if w["hwnd"] == win_id), None)
                if still and not still["minimized"]:
                    return f"failed: asked to minimize {target['title']!r} but it is still visible"
                return f"minimize: {target['title']!r} -> minimized"
            if action in {"maximize", "restore"}:
                if _atom("_NET_WM_STATE") not in supported:
                    return (
                        f"failed: the window manager does not advertise EWMH _NET_WM_STATE, "
                        f"so {action} is unavailable"
                    )
                vert = _atom("_NET_WM_STATE_MAXIMIZED_VERT")
                horz = _atom("_NET_WM_STATE_MAXIMIZED_HORZ")
                if action == "maximize":
                    _send_root_message(win_id, "_NET_WM_STATE", [1, vert, horz, 2, 0])
                else:
                    _send_root_message(win_id, "_NET_WM_STATE", [0, vert, horz, 2, 0])
                    # restoring also un-minimizes if the window was iconic
                    try:
                        win.map()
                    except Exception:
                        pass
                d.sync()
                time.sleep(0.35)
            elif action in {"move", "resize", "move_resize"}:
                left, top, cur_w, cur_h = _window_rect(win)
                new_x = left if x is None else int(x)
                new_y = top if y is None else int(y)
                new_w = cur_w if width is None or int(width) <= 0 else int(width)
                new_h = cur_h if height is None or int(height) <= 0 else int(height)
                if action == "move":
                    new_w, new_h = cur_w, cur_h
                elif action == "resize":
                    new_x, new_y = left, top
                if _atom("_NET_MOVERESIZE_WINDOW") in supported:
                    flags = 2 << 12  # source indication: pager
                    flags |= 1 << 8  # x
                    flags |= 1 << 9  # y
                    flags |= 1 << 10  # width
                    flags |= 1 << 11  # height
                    flags |= 10  # StaticGravity
                    _send_root_message(
                        win_id,
                        "_NET_MOVERESIZE_WINDOW",
                        [flags, new_x, new_y, new_w, new_h],
                    )
                else:
                    win.configure(x=new_x, y=new_y, width=new_w, height=new_h)
                d.sync()
                time.sleep(0.3)
            else:
                return (
                    "action must be activate, minimize, maximize, restore, move, "
                    "resize or move_resize"
                )
        except Exception as exc:
            return f"failed: {action} on {target['title']!r} raised {type(exc).__name__}: {exc}"
    time.sleep(0.15)
    current = next((w for w in _list_windows() if w["hwnd"] == win_id), None)
    if current is None:
        return f"failed: {target['title']!r} disappeared while applying {action}"
    left, top, cur_w, cur_h = current["rect"]
    return f"{action}: {target['title']!r} -> ({left},{top},{cur_w},{cur_h})"


def _split_launch_args(arguments: str) -> list[str]:
    if not arguments.strip():
        return []
    return shlex.split(arguments)

# --------------------------------------------------------------------------
# Keyboard and mouse input through XTEST
# --------------------------------------------------------------------------

_KEY_NAMES = {
    "page down": "pagedown", "page up": "pageup", "caps lock": "capslock",
    "num lock": "numlock", "scroll lock": "scrolllock", "print screen": "printscreen",
    "back space": "backspace",
}

_KEY_ALIASES = {
    "win": "winleft", "windows": "winleft", "cmd": "winleft", "super": "winleft",
    "meta": "winleft", "control": "ctrl", "option": "alt", "esc": "escape",
    "return": "enter", "del": "delete", "pgup": "pageup", "pgdn": "pagedown",
    "pgdown": "pagedown", "space": "space", "spacebar": "space", "ins": "insert",
    "add": "kp_add", "subtract": "kp_subtract",
}

_MODIFIER_KEYS = {"ctrl", "shift", "alt", "winleft", "winright"}

# logical key name -> X11 keysym name
_KEYSYM_NAMES = {
    "enter": "Return", "tab": "Tab", "escape": "Escape", "backspace": "BackSpace",
    "delete": "Delete", "insert": "Insert", "home": "Home", "end": "End",
    "pageup": "Prior", "pagedown": "Next", "up": "Up", "down": "Down",
    "left": "Left", "right": "Right", "space": "space", "capslock": "Caps_Lock",
    "numlock": "Num_Lock", "scrolllock": "Scroll_Lock", "printscreen": "Print",
    "print": "Print", "pause": "Pause", "menu": "Menu", "apps": "Menu",
    "ctrl": "Control_L", "ctrlleft": "Control_L", "ctrlright": "Control_R",
    "shift": "Shift_L", "shiftleft": "Shift_L", "shiftright": "Shift_R",
    "alt": "Alt_L", "altleft": "Alt_L", "altright": "Alt_R",
    "winleft": "Super_L", "winright": "Super_R", "altgr": "ISO_Level3_Shift",
    "minus": "minus", "equal": "equal", "plus": "plus", "comma": "comma",
    "period": "period", "slash": "slash", "backslash": "backslash",
    "semicolon": "semicolon", "apostrophe": "apostrophe", "grave": "grave",
    "bracketleft": "bracketleft", "bracketright": "bracketright",
    "kp_add": "KP_Add", "kp_subtract": "KP_Subtract", "kp_multiply": "KP_Multiply",
    "kp_divide": "KP_Divide", "kp_decimal": "KP_Decimal", "decimal": "KP_Decimal",
    "multiply": "KP_Multiply", "divide": "KP_Divide",
    "volumeup": "XF86AudioRaiseVolume", "volumedown": "XF86AudioLowerVolume",
    "volumemute": "XF86AudioMute", "playpause": "XF86AudioPlay",
    "stop": "XF86AudioStop", "nexttrack": "XF86AudioNext", "prevtrack": "XF86AudioPrev",
    "brightnessup": "XF86MonBrightnessUp", "brightnessdown": "XF86MonBrightnessDown",
}
for _n in range(1, 25):
    _KEYSYM_NAMES[f"f{_n}"] = f"F{_n}"

_HELD_KEYS: list[str] = []
_HELD_MOUSE: set[str] = set()
_SPARE_KEYCODE: int | None = None
_SPARE_READY = False


def _parse_keys(keys: str) -> list[str]:
    cleaned = (keys or "").strip().lower()
    for phrase, single in _KEY_NAMES.items():
        cleaned = cleaned.replace(phrase, single)
    parts = [p.strip() for p in re.split(r"[+\s]+", cleaned) if p.strip()]
    return [_KEY_ALIASES.get(part, part) for part in parts]


def _parse_modifiers(modifiers: str) -> tuple[list[str], str]:
    """Parse click modifiers, rejecting ordinary keys that could get stuck down."""
    parts = _parse_keys(modifiers)
    parsed: list[str] = []
    for part in parts:
        if part not in _MODIFIER_KEYS:
            return [], (
                f"unsupported click modifier {part!r}; use ctrl, shift, alt "
                "or win (for example \"ctrl+shift\")"
            )
        if part not in parsed:
            parsed.append(part)
    return parsed, ""


def _keysym_for_name(name: str) -> int | None:
    name = (name or "").strip()
    if not name:
        return None
    if name in _KEYSYM_NAMES:
        xname = _KEYSYM_NAMES[name]
    elif len(name) == 1:
        code = ord(name)
        return code if code <= 0xFF else 0x01000000 | code
    else:
        xname = name
    try:
        from Xlib import XK
    except Exception:
        return None
    sym = XK.string_to_keysym(xname)
    if not sym:
        for group in ("xf86", "special", "latin2", "latin3", "latin4", "katakana", "cyrillic", "greek"):
            try:
                XK.load_keysym_group(group)
            except Exception:
                pass
        sym = XK.string_to_keysym(xname)
    if not sym and re.fullmatch(r"0x[0-9a-f]+", xname, re.I):
        sym = int(xname, 16)
    return int(sym) or None


def _keycode_for_sym(keysym: int) -> tuple[int, int]:
    """Return (keycode, shift_level) for keysym using the X keyboard map."""
    with _X_LOCK:
        d = _x()
        try:
            for keycode, index in d.keysym_to_keycodes(keysym):
                return int(keycode), int(index)
        except Exception:
            pass
    return 0, 0


def _keycode_for_name(name: str) -> int:
    sym = _keysym_for_name(name)
    if not sym:
        raise _DesktopUnavailable(f"unknown key name {name!r}")
    keycode, _index = _keycode_for_sym(sym)
    if not keycode:
        raise _DesktopUnavailable(f"key {name!r} is not in the current X keymap")
    return keycode


def _xtest_fake(event_type: int, detail: int = 0, x: int | None = None, y: int | None = None) -> None:
    with _X_LOCK:
        d = _x()
        from Xlib import X

        if "XTEST" not in getattr(d, "extensions", []):
            raise _DesktopUnavailable(
                "the X server does not have the XTEST extension, so synthetic input is unavailable"
            )
        root = int(d.screen().root.id)
        if event_type == X.MotionNotify and x is not None and y is not None:
            d.xtest_fake_input(X.MotionNotify, 0, X.CurrentTime, root, int(x), int(y))
        else:
            d.xtest_fake_input(event_type, int(detail), X.CurrentTime, root, 0, 0)
        d.sync()


def _failsafe_check() -> None:
    """Abort when the pointer is parked in a screen corner (user interrupt)."""
    try:
        info = _monitor_info()
        primary = next((m for m in info["monitors"] if m["primary"]), info["monitors"][0])
        left, top, width, height = primary["bounds"]
        px, py = _cursor_pos()
        corners = {
            (left, top), (left + width - 1, top),
            (left, top + height - 1), (left + width - 1, top + height - 1),
        }
        for cx, cy in corners:
            if abs(px - cx) <= 1 and abs(py - cy) <= 1:
                raise _FailSafeError("pointer is parked in a screen corner")
    except _FailSafeError:
        raise
    except _DesktopUnavailable:
        raise
    except Exception:
        pass


def _warp_pointer(sx: int, sy: int, duration: float = 0.0) -> None:
    _failsafe_check()
    sx, sy = int(sx), int(sy)
    duration = max(0.0, min(float(duration or 0.0), 2.0))
    if duration <= 0.01:
        from Xlib import X

        _xtest_fake(X.MotionNotify, 0, sx, sy)
        return
    from Xlib import X

    start_x, start_y = _cursor_pos()
    steps = max(1, min(40, int(duration / 0.01)))
    for index in range(1, steps + 1):
        ratio = index / steps
        x = int(round(start_x + (sx - start_x) * ratio))
        y = int(round(start_y + (sy - start_y) * ratio))
        _xtest_fake(X.MotionNotify, 0, x, y)
        time.sleep(duration / steps)


def _button_press(button: str) -> None:
    from Xlib import X

    _xtest_fake(X.ButtonPress, _BUTTON_NUM.get(button, 1))


def _button_release(button: str) -> None:
    from Xlib import X

    _xtest_fake(X.ButtonRelease, _BUTTON_NUM.get(button, 1))


def _key_press_code(keycode: int) -> None:
    from Xlib import X

    _xtest_fake(X.KeyPress, keycode)


def _key_release_code(keycode: int) -> None:
    from Xlib import X

    _xtest_fake(X.KeyRelease, keycode)


def _modifier_keycode(mod: str) -> int:
    try:
        return _keycode_for_name(mod)
    except _DesktopUnavailable:
        return 0


def _key_down_name(name: str) -> None:
    keycode = _keycode_for_name(name)
    _key_press_code(keycode)
    if name not in _HELD_KEYS:
        _HELD_KEYS.append(name)


def _key_up_name(name: str) -> None:
    try:
        keycode = _keycode_for_name(name)
        _key_release_code(keycode)
    except Exception:
        pass
    if name in _HELD_KEYS:
        _HELD_KEYS.remove(name)


def _release_keys(parts: list[str]) -> None:
    for part in reversed(parts):
        try:
            _key_up_name(part)
        except Exception:
            pass


def _release_held() -> None:
    for name in list(reversed(_HELD_KEYS)):
        try:
            _key_up_name(name)
        except Exception:
            pass
    _HELD_KEYS.clear()
    for button in list(_HELD_MOUSE):
        try:
            _button_release(button)
        except Exception:
            pass
    _HELD_MOUSE.clear()


atexit.register(_release_held)


def _spare_keycode() -> int | None:
    """Find an unused keycode for temporary Unicode keysym binding."""
    global _SPARE_KEYCODE, _SPARE_READY
    with _X_LOCK:
        if _SPARE_READY:
            return _SPARE_KEYCODE
        _SPARE_READY = True
        _SPARE_KEYCODE = None
        try:
            d = _x()
            info = d.display.info
            min_code, max_code = int(info.min_keycode), int(info.max_keycode)
            mapping = d.get_keyboard_mapping(min_code, max_code - min_code + 1)
            for keycode in range(max_code, min_code - 1, -1):
                entry = mapping[keycode - min_code]
                if not any(int(sym) for sym in entry):
                    _SPARE_KEYCODE = keycode
                    break
        except Exception:
            _SPARE_KEYCODE = None
        return _SPARE_KEYCODE


def _type_keysym(keysym: int) -> None:
    """Type one keysym: mapped key (+Shift) when possible, else spare keycode."""
    keycode, index = _keycode_for_sym(keysym)
    if keycode:
        shift = index in (1, 3)
        shift_code = _modifier_keycode("shift") if shift else 0
        if shift and shift_code:
            _key_press_code(shift_code)
            time.sleep(0.005)
        try:
            _key_press_code(keycode)
            time.sleep(0.004)
            _key_release_code(keycode)
        finally:
            if shift and shift_code:
                _key_release_code(shift_code)
        return
    spare = _spare_keycode()
    if not spare:
        raise _DesktopUnavailable(
            "no free X keycode for this character; use method=\"paste\" "
            "(needs xclip, xsel or wl-clipboard installed)"
        )
    with _X_LOCK:
        d = _x()
        try:
            d.change_keyboard_mapping(spare, [(keysym, keysym)])
            d.sync()
            time.sleep(0.02)
            _key_press_code(spare)
            time.sleep(0.01)
            _key_release_code(spare)
            time.sleep(0.02)
        finally:
            try:
                d.change_keyboard_mapping(spare, [(0, 0)])
                d.sync()
            except Exception:
                pass


def _type_text_keys(text: str) -> int:
    """Type text with synthetic keys. Returns number of characters sent."""
    from Xlib import X

    typed = 0
    enter_code = _keycode_for_name("enter")
    tab_code = _keycode_for_name("tab")
    for line_index, line in enumerate(text.split("\n")):
        if line_index:
            _key_press_code(enter_code)
            _key_release_code(enter_code)
            time.sleep(0.01)
        for part_index, part in enumerate(line.split("\t")):
            if part_index:
                _key_press_code(tab_code)
                _key_release_code(tab_code)
                time.sleep(0.01)
            for char in part:
                if char == "\r":
                    continue
                code = ord(char)
                sym = code if code <= 0xFF else 0x01000000 | code
                _type_keysym(sym)
                typed += 1
                time.sleep(0.006)
    return typed


def _hotkey(keys: list[str]) -> None:
    codes = [_keycode_for_name(key) for key in keys]
    try:
        for code in codes:
            _key_press_code(code)
            time.sleep(0.03)
    finally:
        for code in reversed(codes):
            try:
                _key_release_code(code)
            except Exception:
                pass


def _paste_text(text: str) -> None:
    """Paste text with Ctrl+V and restore the previous clipboard text afterwards."""
    previous: str | None = None
    try:
        previous = _clipboard_get()
    except Exception:
        previous = None
    _clipboard_set(text)
    time.sleep(0.15)
    _hotkey(["ctrl", "v"])
    time.sleep(0.3)
    if previous:
        try:
            _clipboard_set(previous)
        except Exception:
            pass


def _type_text_impl(text: str, press_enter: bool = False, method: str = "keys") -> int:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    method = (method or "keys").strip().lower()
    if method not in {"auto", "keys", "paste"}:
        method = "auto"
    if text and (method == "paste" or (method == "auto" and any(ord(ch) > 127 for ch in text))):
        _paste_text(text)
        if press_enter:
            _hotkey(["enter"])
        time.sleep(0.25)
        return len(text)
    typed = _type_text_keys(text)
    if press_enter:
        _key_press_code(_keycode_for_name("enter"))
        _key_release_code(_keycode_for_name("enter"))
    time.sleep(0.25)
    return typed


# --------------------------------------------------------------------------
# Receipts (before/after screen diff of the active window)
# --------------------------------------------------------------------------

_RECEIPT_WIDTH = 480
_RECEIPT_MIN_CHANGED = 20
_NO_CHANGE_STREAK = 0
_NO_CHANGE_WARN = 3


def _receipt_frame() -> dict | None:
    """Cheap before/after frame of the active window (screen pixels)."""
    active = _active_window()
    if active:
        rect = active["rect"]
        title = active["title"]
        win_id = active["hwnd"]
    else:
        rect = tuple(_monitors()[0]["bounds"])
        title = ""
        win_id = 0
    if rect[2] <= 0 or rect[3] <= 0:
        return None
    vx, vy, vw, vh = _monitor_info()["virtual"]
    left = max(rect[0], vx)
    top = max(rect[1], vy)
    right = min(rect[0] + rect[2], vx + vw)
    bottom = min(rect[1] + rect[3], vy + vh)
    if right <= left or bottom <= top:
        return None
    try:
        shot = _grab((left, top, right - left, bottom - top)).convert("RGB")
    except Exception:
        return None
    if shot.size[0] > _RECEIPT_WIDTH:
        height = max(1, int(round(shot.size[1] * _RECEIPT_WIDTH / shot.size[0])))
        shot = shot.resize((_RECEIPT_WIDTH, height), PILImage.LANCZOS)
    windows: dict[int, str] = {}
    try:
        windows = {w["hwnd"]: w["title"] for w in _list_windows()}
    except Exception:
        pass
    return {
        "image": shot,
        "rect": (left, top, right - left, bottom - top),
        "title": title,
        "hwnd": win_id,
        "windows": windows,
    }


def _receipt_start(include_tree: bool = False) -> dict | None:
    frame = _receipt_frame()
    if frame is None:
        return None
    return {"frame": frame, "tree": None}


def _diff_frames(before, after) -> tuple[int, int, tuple | None]:
    from PIL import ImageChops

    if before.size != after.size:
        after = after.resize(before.size, PILImage.LANCZOS)
    diff = ImageChops.difference(before, after).convert("L")
    mask = diff.point(lambda value: 255 if value > 12 else 0)
    changed = mask.histogram()[255]
    total = before.size[0] * before.size[1]
    return changed, total, mask.getbbox()


def _receipt_finish(start: dict | None, include_tree: bool = False) -> str:
    """Compare the current screen with the pre-action frame and describe it."""
    global _NO_CHANGE_STREAK
    if not start:
        return ""
    before = start["frame"]
    after = _receipt_frame()
    if after is None:
        return ""
    parts: list[str] = []
    changed_px = 0
    new_windows = [
        title
        for hwnd, title in after["windows"].items()
        if hwnd not in before["windows"] and title.strip()
    ]
    if after["hwnd"] != before["hwnd"]:
        parts.append(f"active window changed to {after['title']!r}")
    if new_windows:
        parts.append("new window: " + ", ".join(repr(t) for t in new_windows[:2]))
    same_window = after["hwnd"] == before["hwnd"]
    same_rect = before["rect"] == after["rect"]
    if same_window and same_rect:
        changed_px, total, box = _diff_frames(before["image"], after["image"])
        changed_pct = changed_px * 100.0 / max(1, total)
        if changed_px >= _RECEIPT_MIN_CHANGED:
            where = ""
            if box:
                sx = before["rect"][2] / max(1, before["image"].size[0])
                sy = before["rect"][3] / max(1, before["image"].size[1])
                where = (
                    f" at screen ({before['rect'][0] + int(box[0] * sx)},"
                    f"{before['rect'][1] + int(box[1] * sy)},"
                    f"{int((box[2] - box[0]) * sx)},{int((box[3] - box[1]) * sy)})"
                )
            parts.insert(0, f"changed {changed_pct:.2f}% ({changed_px} px){where}")
        else:
            parts.insert(0, f"no visible change ({changed_px} px of {total})")
    elif after["hwnd"] == before["hwnd"] and not same_rect:
        parts.insert(0, "the window moved or resized during the action")
    if parts and (
        changed_px >= _RECEIPT_MIN_CHANGED
        or new_windows
        or after["hwnd"] != before["hwnd"]
    ):
        _NO_CHANGE_STREAK = 0
    elif same_window and same_rect:
        _NO_CHANGE_STREAK += 1
    if _NO_CHANGE_STREAK >= _NO_CHANGE_WARN:
        parts.append(
            f"WARNING: {_NO_CHANGE_STREAK} verified actions changed nothing. "
            "Stop and tell the user this may be beyond reliable control here; "
            "ask whether to continue anyway."
        )
    return "receipt: " + "; ".join(parts) if parts else ""


# --------------------------------------------------------------------------
# MCP instructions and server object
# --------------------------------------------------------------------------

INSTRUCTIONS_UNUSED = None


def _cursor_hint_linux() -> str:
    return (
        "X11/XTEST does not expose cursor shapes, tooltips or an accessibility "
        "tree; judge clickability from the screenshot and use find_text/click_text "
        "(Tesseract) or pixel coordinates"
    )

# --------------------------------------------------------------------------
# Clipboard (Wayland wl-clipboard or X11 xclip/xsel)
# --------------------------------------------------------------------------


def _clipboard_get() -> str:
    """Read the desktop clipboard as text."""
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        try:
            done = subprocess.run(
                ["wl-paste", "--no-newline"], capture_output=True, timeout=5
            )
            if done.returncode == 0:
                return done.stdout.decode("utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("xclip"):
        try:
            done = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                capture_output=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("xclip timed out reading the clipboard")
        if done.returncode == 0:
            return done.stdout.decode("utf-8", errors="replace")
        error = done.stderr.decode("utf-8", errors="replace").strip()
        if "not available" in error.casefold() or "target" in error.casefold():
            return ""
        raise RuntimeError(f"xclip could not read the clipboard: {error or done.returncode}")
    if shutil.which("xsel"):
        try:
            done = subprocess.run(
                ["xsel", "--clipboard", "--output"], capture_output=True, timeout=5
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("xsel timed out reading the clipboard")
        if done.returncode == 0:
            return done.stdout.decode("utf-8", errors="replace")
        error = done.stderr.decode("utf-8", errors="replace").strip()
        if not error:
            return ""
        raise RuntimeError(f"xsel could not read the clipboard: {error}")
    raise RuntimeError(
        "clipboard unavailable: install xclip or xsel (X11) or wl-clipboard (Wayland)"
    )


def _clipboard_set(text: str) -> None:
    """Write text to the desktop clipboard."""
    data = (text or "").encode("utf-8")
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        try:
            done = subprocess.run(
                ["wl-copy"], input=data, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5,
            )
            if done.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("xclip"):
        try:
            done = subprocess.run(
                ["xclip", "-selection", "clipboard", "-in"], input=data,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            if done.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("xsel"):
        try:
            done = subprocess.run(
                ["xsel", "--clipboard", "--input"], input=data,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            if done.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    raise RuntimeError(
        "clipboard unavailable: install xclip or xsel (X11) or wl-clipboard (Wayland)"
    )


def _knowledge_matches(window_title: str, pid: int) -> list[dict]:
    """Notes whose app slug appears in the window title, process or class."""
    title = (window_title or "").casefold()
    process = _process_name(pid).casefold()
    stem = os.path.splitext(process)[0]
    exe = _process_exe(pid).casefold()
    found: list[dict] = []
    for slug in _knowledge_keys():
        if (
            slug == "global"
            or slug in title
            or (stem and slug == stem)
            or (process and slug in process)
            or (exe and slug in exe)
        ):
            data = _knowledge_load(slug)
            if data and data["notes"]:
                found.append(data)
        if len(found) >= 3:
            break
    return found


def _app_key_for_window(query: str = "") -> str:
    info = _pick_window(query) if query.strip() else _pick_window("")
    if not info:
        return ""
    name = info.get("process") or os.path.basename(info.get("exe") or "")
    return _knowledge_slug(name)


# --------------------------------------------------------------------------
# MCP instructions and server object
# --------------------------------------------------------------------------

INSTRUCTIONS = """\
You control a real Linux desktop (X11 or XWayland) through this server.

Backend: mouse and keyboard input use the X11 XTEST extension; screenshots use
mss (or the X11 root window); windows come from EWMH (_NET_CLIENT_LIST and
friends). There is no desktop accessibility tree on this backend, so the
element-level tools (ui_tree, snapshot ids, find_elements, click_element,
invoke_element, set_element_text, read_element, scroll_into_view,
get_element_state, select_element, drag_element, read_table, menu,
file_dialog, wait_for_element, highlight_element) return an explanation
instead of guessing. `explore` and `snapshot` fall back to window details,
a screenshot and optional OCR.

Orientation: call `list_windows` or `explore(window=...)` first. `explore`
reports the window rectangle, EWMH state, any saved knowledge notes and an
optional OCR readout. `snapshot` returns a screenshot plus the same window
summary. `screenshot(window="Title")` captures that window's on-screen
rectangle (it is a screen capture: if another window covers it, that is what
you see).

Acting loop: screenshots carry a coordinate mapping; click/drag/scroll/move
coordinates are in the last screenshot's image space (possibly downscaled)
and are mapped back to screen pixels automatically. Use `click`, `drag`,
`scroll`, `type_text`, `press_keys`, `hold_key`, `key_down`/`key_up` and
`mouse_button` for direct input. `type_text` types ASCII with synthetic keys
and pastes non-ASCII text through the clipboard (restoring the previous
clipboard); paste and non-ASCII typing need xclip/xsel or wl-clipboard.

Receipts: `click`, `drag`, `type_text` and `press_keys` end with a `receipt:`
line saying how much visibly changed, where, and whether a window or panel
changed. A receipt with "no visible change" means the action did not work:
stop, re-observe, and do not repeat the same click. Three no-change receipts
in a row produce a WARNING; then tell the user and ask before continuing.

OCR: `find_text`/`click_text`/`screenshot(ocr=True)` use the optional local
Tesseract CLI (install it or set TESSERACT_CMD). They work on the screenshot
pixels, not on an accessibility tree.

Windows: `list_windows` lists EWMH windows with ids; pass `window="hwnd:<id>"`
to keep targeting a window whose title changes. `focus_window`,
`close_window` (asks the window to close, never a blind Alt+F4),
`window_action` (activate/minimize/maximize/restore/move/resize) and
`wait_for_window` work through Xlib/EWMH. `launch` starts a command in its
own session.

Waits: `wait_for_window` accepts state="appear" | "close"; `wait_for_idle`
watches the window list; `wait_for_change` detects visible pixel changes.
`wait_for_element` is unavailable without an accessibility tree and explains
that. Holds: `key_down`/`key_up` (or `hold_key`) for modifier sequences and
`mouse_button` for custom drags.

Knowledge: `knowledge(action="append", app="firefox", note="...")` records
durable app facts that `explore` shows automatically in later sessions; read
with action="read" and list with action="list".

Exploration is a first pass, not a script: form a hypothesis from the window's
shape, act on the cheapest safe control, and verify what changed.

Safety: parking the pointer in a primary-screen corner aborts the next input
action (failsafe). Prefer `close_window(title)` over a blind Alt+F4.
`pause(action="on")` (or Ctrl+Alt+F12 when the desktop delivers the grab)
freezes automation and releases held input; `release_all` is the emergency
release. `runtime_status` reports display/XTEST/clipboard/OCR readiness and
held input. Every tool call is appended to `.runtime/logs/actions.log` with
typed text redacted. Read-only mode blocks every mouse, keyboard, window and
launch action while keeping the inspection tools available.
"""

if _read_only():
    INSTRUCTIONS += (
        "\nREAD-ONLY MODE is active: inspect with explore/snapshot/screenshot/"
        "list_windows/find_text/read_table/runtime_status, but all mouse, "
        "keyboard, window and launch actions are blocked by the server.\n"
    )

mcp = FastMCP("computer-use", instructions=INSTRUCTIONS, log_level="WARNING")


# --------------------------------------------------------------------------
# Core tools
# --------------------------------------------------------------------------


@mcp.tool()
@_safe
def screenshot(
    monitor: int = 0,
    max_width: int = 1280,
    ocr: bool = False,
    region: list[int] | None = None,
    window: str = "",
) -> list:
    """Capture a screen, a rectangle or a window and return it as an image.

    monitor: 0 = primary, 1..N = that monitor (see screen_info), -1 = all monitors.
    region: optional [left, top, right, bottom] in screen pixels (overrides monitor).
    window: optional title substring, or "hwnd:<id>" from list_windows/explore;
    captures that window's on-screen rectangle (overrides monitor/region).
    Coordinates for click/drag/scroll refer to this image's pixels.
    Set ocr=True to also get text recognized from the screen (if Tesseract is installed).
    """
    global _shot
    max_width = max(320, min(int(max_width), 3840))

    if window.strip():
        target = _pick_window(window)
        if not target:
            return [f"no visible window title contains {window!r}"]
        if target["minimized"]:
            return [f"window {target['title']!r} is minimized; restore it with window_action first"]
        vx, vy, vw, vh = _monitor_info()["virtual"]
        left = max(target["rect"][0], vx)
        top = max(target["rect"][1], vy)
        right = min(target["rect"][0] + target["rect"][2], vx + vw)
        bottom = min(target["rect"][1] + target["rect"][3], vy + vh)
        if right <= left or bottom <= top:
            return [f"window {target['title']!r} is off-screen; move it with window_action first"]
        try:
            shot = _grab((left, top, right - left, bottom - top))
        except Exception as exc:
            return [f"window {target['title']!r}: {exc}"]
        screen_w, screen_h = right - left, bottom - top
        origin_x, origin_y = left, top
        label = f"window {target['title']!r}"
    elif region is not None:
        try:
            values = [int(v) for v in region]
        except Exception:
            return ["region must be [left, top, right, bottom] in screen pixels"]
        if len(values) != 4:
            return ["region must be [left, top, right, bottom] in screen pixels"]
        left, top, right, bottom = values
        vx, vy, vw, vh = _monitor_info()["virtual"]
        left, top = max(left, vx), max(top, vy)
        right, bottom = min(right, vx + vw), min(bottom, vy + vh)
        if right <= left or bottom <= top:
            return ["region is empty after clamping to the visible desktop"]
        try:
            shot = _grab((left, top, right - left, bottom - top))
        except Exception as exc:
            return [f"region ({left},{top},{right},{bottom}): {exc}"]
        screen_w, screen_h = shot.size
        origin_x, origin_y = left, top
        region = (left, top, right, bottom)
        label = f"region {region}"
    else:
        monitors = _monitors()
        if int(monitor) < 0:
            region = tuple(_monitor_info()["virtual"])
            label = "all monitors"
        else:
            wanted = int(monitor)
            chosen = monitors[min(max(0, wanted), len(monitors) - 1)]
            region = tuple(chosen["bounds"])
            label = f"monitor {chosen['index']}" + (" (primary)" if chosen["primary"] else "")
            if wanted != chosen["index"]:
                label += f" - requested monitor {wanted}, only {len(monitors)} present"
        try:
            shot = _grab(region)
        except Exception as exc:
            return [f"{label}: {exc}"]
        screen_w, screen_h = shot.size
        origin_x, origin_y = region[0], region[1]

    if screen_w > max_width:
        height = max(1, int(round(screen_h * max_width / screen_w)))
        shot = shot.resize((max_width, height), PILImage.LANCZOS)

    buf = io.BytesIO()
    shot.save(buf, format="PNG")
    data = buf.getvalue()

    _shot = {
        "img_w": shot.size[0],
        "img_h": shot.size[1],
        "screen_w": screen_w,
        "screen_h": screen_h,
        "origin_x": origin_x,
        "origin_y": origin_y,
    }

    try:
        cx, cy = _cursor_pos()
    except Exception:
        cx, cy = 0, 0
    lines = [
        f"{label}: screenshot {shot.size[0]}x{shot.size[1]} for {screen_w}x{screen_h} "
        f"at screen ({origin_x},{origin_y}) - use this image's coordinates.",
        f"Active window: {_active_window_title() or '(unknown)'}",
        f"Cursor at screen ({cx},{cy}); screen corners abort automation (failsafe).",
    ]
    try:
        monitors = _monitors()
    except Exception:
        monitors = []
    if len(monitors) > 1:
        layout = "; ".join(
            f"{m['index']}{'*' if m['primary'] else ''}={m['bounds']}" for m in monitors
        )
        lines.append(f"{len(monitors)} monitors: {layout}  (* = primary)")
    if ocr:
        text = _ocr(data)
        lines.append("OCR text:\n" + (text if text else "(unavailable: install Tesseract OCR)"))
    return [MCPImage(data=data, format="png"), "\n".join(lines)]


@mcp.tool()
@_safe
def screen_info() -> str:
    """Screen size, monitor layout, active window, cursor position and screenshot mapping."""
    sw, sh = _primary_size()
    try:
        cx, cy = _cursor_pos()
    except Exception:
        cx, cy = 0, 0
    mapping = "none yet - take a screenshot first" if not _shot else json.dumps(_shot)
    layout = "; ".join(
        f"{m['index']}{'*' if m['primary'] else ''}={m['bounds']}" for m in _monitors()
    )
    return (
        f"primary_screen={sw}x{sh}; monitors({layout}, * = primary); "
        f"cursor=({cx},{cy}); "
        f"active_window={_active_window_title()!r}; screenshot_mapping={mapping}"
    )


@mcp.tool()
@_safe
def click(
    x: int,
    y: int,
    button: str = "left",
    clicks: int = 1,
    modifiers: str = "",
    verify: bool = True,
) -> str:
    """Click at (x, y) in the last screenshot's pixel space.

    button: left|right|middle. clicks=2 double-clicks or opens an item (there is
    no separate double_click tool). modifiers: optional ctrl, shift, alt or win,
    for example "ctrl+shift" for multi-select or range selection.

    verify=True (default) returns a receipt: how much of the window changed
    after the click. A receipt that says "no visible change" is the signal to
    stop and reconsider instead of clicking again.
    """
    button = button if button in {"left", "right", "middle"} else "left"
    clicks = max(1, min(int(clicks), 3))
    mods, error = _parse_modifiers(modifiers)
    if error:
        return f"failed: {error}"
    sx, sy = _to_screen(x, y)
    _warp_pointer(sx, sy, 0.08)
    time.sleep(0.05)
    start = _receipt_start() if verify else None
    try:
        for key in mods:
            _key_down_name(key)
            time.sleep(0.03)
        for index in range(clicks):
            _button_press(button)
            time.sleep(0.05)
            _button_release(button)
            if index + 1 < clicks:
                time.sleep(0.08)
    finally:
        _release_keys(mods)
    time.sleep(0.25)
    prefix = f"{'+'.join(mods)}+" if mods else ""
    message = (
        f"{prefix}{button} click x{clicks} at image ({x},{y}) -> screen ({sx},{sy}). "
        f"Active: {_active_window_title()!r}"
    )
    receipt = _receipt_finish(start) if verify else ""
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def move(x: int, y: int, duration: float = 0.2) -> str:
    """Move the pointer to (x, y) in the last screenshot's pixel space (e.g. to hover)."""
    sx, sy = _to_screen(x, y)
    _warp_pointer(sx, sy, max(0.0, min(float(duration), 2.0)))
    return f"pointer at screen ({sx},{sy})"


@mcp.tool()
@_safe
def probe(x: int, y: int, settle: float = 0.25) -> str:
    """Hover before committing: report cursor, element, tooltip and hover feedback.

    On Linux/X11 the cursor shape, tooltip and accessibility element are not
    exposed; probe moves the pointer, waits for hover effects and reports the
    pixels that visibly changed on hover plus a screenshot-based hint.

    settle: seconds to wait for hover effects (0.05..1.0).
    """
    try:
        sx, sy = _to_screen(x, y)
    except ValueError as exc:
        return f"failed: {exc}"
    settle = max(0.05, min(float(settle), 1.0))
    vx, vy, vw, vh = _monitor_info()["virtual"]
    if not (vx <= sx < vx + vw and vy <= sy < vy + vh):
        return f"failed: screen ({sx},{sy}) is outside every monitor"
    left = max(vx, sx - 170)
    top = max(vy, sy - 100)
    right = min(vx + vw, sx + 170)
    bottom = min(vy + vh, sy + 100)
    before = None
    try:
        before = _grab((left, top, right - left, bottom - top)).convert("RGB")
    except Exception:
        before = None
    _warp_pointer(sx, sy, 0.12)
    time.sleep(settle)
    lines = [
        f"probe image ({x},{y}) -> screen ({sx},{sy})",
        "cursor: not exposed by X11/XTEST (check the screenshot for an arrow, I-beam or hand)",
        "element: no accessibility element (AT-SPI tree tools are unavailable on this Linux backend)",
    ]
    if before is not None:
        try:
            after = _grab((left, top, right - left, bottom - top)).convert("RGB")
            changed, total, box = _diff_frames(before, after)
            if changed >= 8:
                where = ""
                if box:
                    where = (
                        f" around screen ({left + box[0]},{top + box[1]},"
                        f"{box[2] - box[0]},{box[3] - box[1]})"
                    )
                lines.append(
                    f"hover: pixels changed {changed * 100.0 / max(1, total):.2f}% "
                    f"({changed} px){where}"
                )
            else:
                lines.append("hover: no visible change")
        except Exception:
            lines.append("hover: comparison unavailable")
    lines.append(f"hint: {_cursor_hint_linux()}")
    return "\n".join(lines)


@mcp.tool()
@_safe
def drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration: float = 0.5,
    button: str = "left",
    verify: bool = True,
) -> str:
    """Press at (x1,y1), drag to (x2,y2), release. All in screenshot pixel space.

    verify=True (default) appends a receipt showing how much visibly changed,
    so a drag that moved nothing (or moved the wrong object) is obvious.
    """
    s1 = _to_screen(x1, y1)
    s2 = _to_screen(x2, y2)
    button = button if button in {"left", "right", "middle"} else "left"
    _warp_pointer(*s1, 0.15)
    time.sleep(0.05)
    start = _receipt_start() if verify else None
    _HELD_MOUSE.add(button)
    try:
        _button_press(button)
        time.sleep(0.1)
        _warp_pointer(*s2, max(0.1, min(float(duration), 3.0)))
        time.sleep(0.1)
    finally:
        try:
            _button_release(button)
        finally:
            _HELD_MOUSE.discard(button)
    time.sleep(0.25)
    message = f"dragged {s1} -> {s2}"
    receipt = _receipt_finish(start) if verify else ""
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def scroll(
    amount: int,
    x: int = -1,
    y: int = -1,
    horizontal: bool = False,
    target: str = "",
    window: str = "",
) -> str:
    """Scroll the wheel. Positive = up/right, negative = down/left; 1 is about one notch.

    Pass x/y (screenshot pixel space) to place the pointer there first; -1 keeps it.
    Pass target (element id or accessible name) and window to scroll a specific list
    or pane: unavailable on this Linux backend (no accessibility tree).
    Set horizontal=True to scroll sideways (e.g. wide pages or timelines).
    """
    notches = max(-50, min(int(amount), 50))
    if (target or "").strip():
        return (
            "failed: target-based scrolling needs an accessibility tree, which this "
            "Linux/X11 backend does not provide; move the pointer with scroll(x=..., y=...) "
            "or move() over the pane instead"
        )
    if x >= 0 and y >= 0:
        px, py = _to_screen(x, y)
        _warp_pointer(px, py, 0.1)
        place = f"at ({px},{py})"
    else:
        px, py = _cursor_pos()
        place = f"at ({px},{py})"
    down = 0 if notches >= 0 else 1
    if horizontal:
        num = 6 if notches > 0 else 7
    else:
        num = 4 if notches > 0 else 5
    from Xlib import X

    for _ in range(abs(notches)):
        _xtest_fake(X.ButtonPress, num)
        _xtest_fake(X.ButtonRelease, num)
        time.sleep(0.02)
    time.sleep(0.2)
    axis = "horizontal" if horizontal else "vertical"
    return f"scrolled {notches} {axis} notch(es) {place}"


@mcp.tool()
@_safe
def type_text(
    text: str, press_enter: bool = False, method: str = "auto", verify: bool = True
) -> str:
    """Type text into the focused control. Handles Unicode, newlines and tabs.

    method: auto (default) types ASCII with synthetic keys and pastes text that
    contains accented or other non-ASCII characters (the clipboard is restored);
    keys forces synthetic keys; paste forces Ctrl+V.
    verify=True (default) appends a receipt showing whether the screen changed.
    """
    if not text and not press_enter:
        return "nothing to type"
    start = _receipt_start() if verify else None
    _type_text_impl(text, press_enter, method)
    message = f"typed {len(text or '')} character(s)" + (
        " and pressed Enter" if press_enter else ""
    )
    receipt = _receipt_finish(start) if verify else ""
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def press_keys(keys: str, verify: bool = True) -> str:
    """Press a key or combination, e.g. "enter", "tab", "esc", "ctrl+c", "alt+f4", "win".

    Combinations are held with a short settle delay and released in reverse order,
    which is more reliable than a single synthesized hotkey for apps that inspect
    modifier state (and it cannot leave a modifier stuck if a name is invalid).
    verify=True (default) appends a receipt showing whether the screen changed.
    """
    parts = _parse_keys(keys)
    if not parts:
        return "no keys given"
    start = _receipt_start() if verify else None
    try:
        codes = [_keycode_for_name(part) for part in parts]
        for code in codes:
            _key_press_code(code)
            time.sleep(0.03)
        for code in reversed(codes):
            _key_release_code(code)
            time.sleep(0.03)
    except Exception:
        _release_held()
        raise
    time.sleep(0.25)
    message = f"pressed {'+'.join(parts)}"
    receipt = _receipt_finish(start) if verify else ""
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def key_down(keys: str) -> str:
    """Hold one or more keys down (e.g. "shift", "ctrl+shift") until key_up.

    Use for Shift-click ranges, Ctrl-drag, or modifier + click sequences.
    """
    parts = _parse_keys(keys)
    if not parts:
        return "no keys given"
    for part in parts:
        _key_down_name(part)
        time.sleep(0.03)
    return f"holding {'+'.join(parts)}; release with key_up"


@mcp.tool()
@_safe
def key_up(keys: str) -> str:
    """Release keys previously held with key_down (same names)."""
    parts = _parse_keys(keys)
    if not parts:
        parts = list(reversed(_HELD_KEYS))
    released = []
    for part in reversed(parts):
        try:
            _key_up_name(part)
            released.append(part)
        except Exception:
            pass
        time.sleep(0.03)
    return f"released {', '.join(released) if released else '(nothing)'}"


@mcp.tool()
@_safe
def hold_key(keys: str, seconds: float = 1.0) -> str:
    """Hold keys for a duration, then release (e.g. hold_key("shift", 0.5))."""
    parts = _parse_keys(keys)
    if not parts:
        return "no keys given"
    seconds = max(0.05, min(float(seconds), 10.0))
    try:
        codes = [_keycode_for_name(part) for part in parts]
        for code in codes:
            _key_press_code(code)
            time.sleep(0.03)
        time.sleep(seconds)
    finally:
        _release_keys(parts)
    return f"held {'+'.join(parts)} for {seconds:g}s and released"


@mcp.tool()
@_safe
def mouse_button(action: str = "down", button: str = "left") -> str:
    """Press or release a mouse button: action down|up, button left|right|middle.

    Use with move() to build custom drags/selections that drag() cannot express.
    """
    action = (action or "down").strip().lower()
    button = button if button in {"left", "right", "middle"} else "left"
    if action == "down":
        _button_press(button)
        _HELD_MOUSE.add(button)
    elif action == "up":
        _button_release(button)
        _HELD_MOUSE.discard(button)
    else:
        return "action must be down or up"
    time.sleep(0.1)
    px, py = _cursor_pos()
    return f"{button} mouse button {action} at ({px},{py})"


@mcp.tool()
@_safe
def clipboard(action: str = "get", text: str = "") -> str:
    """Read or write the Linux clipboard. action: get|set|paste (set + ctrl+v)."""
    action = (action or "get").strip().lower()
    if _read_only() and action != "get":
        return _read_only_block()
    if _PAUSED and action != "get":
        return _paused_block()
    if action == "get":
        value = _clipboard_get()
        return f"clipboard ({len(value)} chars):\n{value}"
    if action in {"set", "paste"}:
        _clipboard_set(text)
        if action == "paste":
            time.sleep(0.15)
            _hotkey(["ctrl", "v"])
            time.sleep(0.2)
            return f"clipboard set ({len(text)} chars) and pasted with Ctrl+V"
        return f"clipboard set ({len(text)} chars)"
    return "action must be get, set or paste"


@mcp.tool()
@_safe
def knowledge(action: str = "read", app: str = "", note: str = "", window: str = "") -> str:
    """Keep durable, per-app facts that `explore` shows automatically.

    action="append" records one short note (for example "zoom control is
    bottom-right; Ctrl+D bookmarks in Firefox"); action="read" lists the notes
    for an app; action="list" shows every app with notes; action="clear" deletes
    one app's notes. `app` is a short key such as "canva", "figma", "firefox";
    explore also matches keys that appear in the window title or process name.
    Notes persist in .runtime/knowledge/ across sessions, so useful discoveries
    do not have to be relearned. Read-only sessions can read but not write.
    """
    action = (action or "read").strip().lower()
    if action not in {"list", "read", "append", "clear"}:
        return "action must be list, read, append or clear"
    if action == "list":
        keys = _knowledge_keys()
        if not keys:
            return (
                'knowledge: no notes yet; add one with '
                'knowledge(action="append", app="firefox", note="...")'
            )
        lines = [f"knowledge: {len(keys)} app(s) in {_knowledge_dir()}"]
        for key in keys[:40]:
            data = _knowledge_load(key)
            count = len(data["notes"]) if data else 0
            lines.append(f"  - {key} ({count} note(s))")
        return "\n".join(lines)
    slug = _knowledge_slug(app) or _app_key_for_window(window)
    if not slug:
        return 'failed: pass app="firefox" (or window="<title>") so the note has a home'
    if action == "read":
        data = _knowledge_load(slug)
        if not data or not data["notes"]:
            return f"knowledge {slug!r}: no notes yet"
        lines = [
            f"knowledge {slug!r}: {len(data['notes'])} note(s), "
            f"updated {data['updated'] or 'unknown'}"
        ]
        for item in data["notes"][-25:]:
            lines.append("  - " + item["text"])
        if len(data["notes"]) > 25:
            lines.append(f"  ({len(data['notes']) - 25} older note(s) omitted)")
        return "\n".join(lines)
    if _read_only():
        return _read_only_block()
    if _PAUSED:
        return _paused_block()
    if action == "append":
        text = re.sub(r"\s+", " ", (note or "").replace("\r", " ").replace("\n", " "))
        text = text.strip()[:_KNOWLEDGE_MAX_TEXT]
        if not text:
            return "failed: note must not be empty"
        data = _knowledge_load(slug) or {"app": slug, "notes": []}
        data["notes"].append(
            {"at": datetime.now().isoformat(timespec="seconds"), "text": text}
        )
        _knowledge_save(slug, data["notes"])
        return (
            f"knowledge {slug!r}: saved note ({len(data['notes'])} total). "
            "explore shows it on matching windows."
        )
    path = _knowledge_path(slug)
    removed = 0
    if path and os.path.isfile(path):
        data = _knowledge_load(slug)
        removed = len(data["notes"]) if data else 0
        os.remove(path)
    return f"knowledge {slug!r}: cleared {removed} note(s)"


@mcp.tool()
@_safe
def list_windows() -> str:
    """List visible top-level windows: handle, title, rectangle, active/minimized."""
    windows = _list_windows()
    if not windows:
        return "no visible windows found"
    lines = [
        f"{'*' if w['active'] else ' '} {w['hwnd']:>10} {w['rect']}  "
        f"{'[min] ' if w['minimized'] else ''}"
        f"{'[off-screen] ' if w['offscreen'] else ''}{w['title']}"
        for w in windows
    ]
    return "(* = active)\n" + "\n".join(lines[:60])


@mcp.tool()
@_safe
def focus_window(title: str) -> str:
    """Bring a visible window to the foreground. `title` is a substring or "hwnd:<id>"."""
    ok, message = _focus_window(title)
    return ("ok: " if ok else "failed: ") + message


@mcp.tool()
@_safe
def close_window(title: str, wait: float = 1.5) -> str:
    """Ask a visible window to close (same as its X button). `title` is a substring or "hwnd:<id>".

    Safer than pressing Alt+F4, which always hits whatever window happens to be
    focused - the mistake that closed an unrelated browser window during a test.
    """
    ok, message = _close_window(title, wait)
    return ("ok: " if ok else "failed: ") + message


@mcp.tool()
@_safe
def launch(
    target: str,
    wait: float = 2.0,
    arguments: str = "",
    wait_for: str = "",
    timeout: float = 15.0,
) -> str:
    """Start an app, file or URL, e.g. "gedit", "https://github.com", "xterm".

    arguments: extra command-line arguments (quoted like a shell command line).
    wait_for:  optional window title substring to wait for; returns its handle.
    timeout:   seconds to wait for wait_for (default 15).
    Without wait_for, waits `wait` seconds and tries to focus the new window.
    """
    target = (target or "").strip()
    if not target:
        return "failed: target must not be empty"
    before = _active_window_title()
    before_hwnds = {w["hwnd"] for w in _list_windows()}
    detach = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
    }
    home = os.path.expanduser("~")
    launch_args = _split_launch_args(arguments)
    url_like = bool(re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I)) or target.startswith("www.")
    try:
        if launch_args:
            subprocess.Popen([target, *launch_args], cwd=home, **detach)
        elif url_like:
            opener = shutil.which("xdg-open")
            if opener:
                subprocess.Popen([opener, target], cwd=home, **detach)
            else:
                subprocess.Popen([target], cwd=home, **detach)
        elif os.path.exists(os.path.expanduser(target)):
            path = os.path.expanduser(target)
            if os.access(path, os.X_OK) and os.path.isfile(path):
                subprocess.Popen([path], cwd=home, **detach)
            else:
                opener = shutil.which("xdg-open")
                if not opener:
                    return "failed: xdg-open is not installed to open files/URLs"
                subprocess.Popen([opener, path], cwd=home, **detach)
        else:
            subprocess.Popen([target], cwd=home, **detach)
    except FileNotFoundError:
        return f"failed: could not find {target!r} (is it installed and on PATH?)"
    except OSError as exc:
        return f"failed: could not start {target!r}: {exc}"
    time.sleep(max(0.0, min(float(wait), 15.0)))

    if wait_for.strip():
        needle = wait_for.strip().lower()
        start = time.monotonic()
        deadline = start + max(0.2, min(float(timeout), 120.0))
        fallback: dict | None = None
        while time.monotonic() < deadline:
            matches = [w for w in _list_windows() if needle in w["title"].casefold()]
            if matches:
                ranked = _rank_title_matches(matches, needle)
                new = [w for w in ranked if w["hwnd"] not in before_hwnds]
                if new:
                    window = new[0]
                    return (
                        f"launched {target!r}; new window appeared: "
                        f"{window['title']!r} hwnd={window['hwnd']} rect={window['rect']}"
                    )
                fallback = fallback or ranked[0]
                # A single-instance app reuses its old window instead of creating one.
                if time.monotonic() - start >= min(2.0, float(timeout)):
                    return (
                        f"launched {target!r}; existing window matched (no new window "
                        f"appeared): {fallback['title']!r} hwnd={fallback['hwnd']}"
                    )
            time.sleep(0.25)
        if fallback:
            return (
                f"launched {target!r}; existing window matched (no new window appeared): "
                f"{fallback['title']!r} hwnd={fallback['hwnd']}"
            )
        visible = ", ".join(w["title"] for w in _list_windows()[:6])
        return (
            f"launched {target!r} but no window title contained {wait_for!r} "
            f"within {timeout:g}s; visible: {visible}"
        )

    note = ""
    after = _active_window_title()
    if after == before:
        stem = os.path.splitext(os.path.basename(target))[0].lower()
        if stem and stem not in {"http:", "https:", "www"}:
            ok, message = _focus_window(stem)
            if ok:
                note = f" ({message})"
    return f"launched {target!r}. Active: {_active_window_title()!r}{note}"


@mcp.tool()
@_safe
def wait(seconds: float) -> str:
    """Sleep so an app can finish loading, then report the active window."""
    seconds = max(0.0, min(float(seconds), 30.0))
    time.sleep(seconds)
    return f"waited {seconds:g}s. Active: {_active_window_title()!r}"


@mcp.tool()
@_safe
def pause(action: str = "toggle") -> str:
    """Pause or resume all desktop automation (also Ctrl+Alt+F12).

    While paused, every action except pause/release_all/status/read-only
    inspection is refused, so a human can take over safely. Pausing releases any
    keys or mouse buttons held by key_down/mouse_button/drag.
    """
    global _PAUSED
    action = (action or "toggle").strip().lower()
    if action in {"on", "pause", "true", "1"}:
        _PAUSED = True
    elif action in {"off", "resume", "false", "0"}:
        _PAUSED = False
    elif action == "toggle":
        _PAUSED = not _PAUSED
    elif action not in {"status", "get"}:
        return "action must be on, off, toggle or status"
    if _PAUSED:
        _release_held()
    return f"automation {'paused' if _PAUSED else 'running'}" + (
        " (Ctrl+Alt+F12 toggles)" if action != "status" else ""
    )


@mcp.tool()
@_safe
def release_all() -> str:
    """Release every key and mouse button held through this server.

    Safety valve after a custom key_down/mouse_button sequence or an interrupted
    drag. Equivalent to pressing/releasing the stuck input, not a global reset.
    """
    keys = list(_HELD_KEYS)
    buttons = sorted(_HELD_MOUSE)
    _release_held()
    return f"released {len(keys)} key(s) and {len(buttons)} mouse button(s)"


@mcp.tool()
@_safe
def window_action(
    title: str,
    action: str = "activate",
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> str:
    """Act on a whole window: activate|minimize|maximize|restore|move|resize|move_resize.

    x/y/width/height are screen pixels and only used by move/resize/move_resize;
    omit them to keep the current value. Negative x/y are valid: monitors can sit
    to the left of or above the primary display. Returns the resulting rectangle.
    """
    return _window_action(title, action, x, y, width, height)


def _health() -> dict:
    """Pre-flight checks that explain most 'nothing happened' failures."""
    health: dict = {
        "paused": _PAUSED,
        "held_keys": list(_HELD_KEYS),
        "held_mouse": sorted(_HELD_MOUSE),
        "audit_log": _AUDIT_PATH,
        "tesseract": _tesseract_exe() or "not installed (OCR disabled)",
        "display": os.environ.get("DISPLAY") or "not set",
        "session_type": os.environ.get("XDG_SESSION_TYPE") or "unknown",
    }
    clipboard = []
    if os.environ.get("WAYLAND_DISPLAY"):
        clipboard.extend(name for name in ("wl-paste", "wl-copy") if shutil.which(name))
    clipboard.extend(name for name in ("xclip", "xsel") if shutil.which(name))
    health["clipboard"] = ", ".join(clipboard) if clipboard else "unavailable (install xclip/xsel or wl-clipboard)"
    try:
        d = _x()
        health["x11"] = "available"
        health["xtest"] = "XTEST" in getattr(d, "extensions", [])
        if "RANDR" not in getattr(d, "extensions", []):
            health["randr"] = "not available (single X screen used)"
    except _DesktopUnavailable as exc:
        health["x11"] = str(exc)
        health["xtest"] = "unavailable"
    return health


@mcp.tool()
@_safe
def runtime_status() -> str:
    """Report native runtime readiness: X11 display, XTEST, clipboard, OCR, lease."""
    lease = bool(os.environ.get(PARENT_ENV))
    active = _active_window()
    active_title = active["title"] if active else ""
    active_pid = active["pid"] if active else 0
    try:
        screen_size = list(_primary_size())
    except Exception:
        screen_size = [0, 0]
    try:
        monitors = _monitors()
    except Exception:
        monitors = []
    return json.dumps(
        {
            "python": sys.executable,
            "platform": platform.platform(),
            "screen": screen_size,
            "monitors": monitors,
            "active_window": active_title,
            "active_app": _process_exe(active_pid) or _process_name(active_pid),
            "screenshot_mapping": _shot,
            "session_token": "active",
            "launcher_lease": "active" if lease else "not configured",
            "read_only": _read_only(),
            "paused": _PAUSED,
            "knowledge_dir": _knowledge_dir(),
            "health": _health(),
        },
        indent=2,
    )

# --------------------------------------------------------------------------
# Capture source helper and optional OCR tools
# --------------------------------------------------------------------------

_NO_TREE = (
    "this Linux/X11 backend has no desktop accessibility tree (AT-SPI is not "
    "implemented), so element-level tools are unavailable. Use screenshot with "
    "coordinate click/drag/scroll/move, list_windows/explore/window_action and "
    "find_text/click_text (optional Tesseract OCR) instead."
)


def _capture_source(
    window: str = "", monitor: int = 0, region: list[int] | None = None
) -> tuple[object, tuple[int, int, int, int], str]:
    """Capture without changing the last-screenshot mapping (used by OCR/waits)."""
    if window.strip():
        target = _pick_window(window)
        if not target:
            raise RuntimeError(f"no visible window title contains {window!r}")
        if target["minimized"]:
            raise RuntimeError(f"window {target['title']!r} is minimized")
        rx, ry, rw, rh = target["rect"]
        vx, vy, vw, vh = _monitor_info()["virtual"]
        left, top = max(rx, vx), max(ry, vy)
        right, bottom = min(rx + rw, vx + vw), min(ry + rh, vy + vh)
        if right <= left or bottom <= top:
            raise RuntimeError(f"window {target['title']!r} is off-screen")
        rect = (left, top, right - left, bottom - top)
        return _grab(rect), rect, f"window {target['title']!r}"
    if region is not None:
        try:
            values = [int(v) for v in region]
        except Exception:
            raise RuntimeError("region must be [left, top, right, bottom] in screen pixels")
        if len(values) != 4:
            raise RuntimeError("region must be [left, top, right, bottom] in screen pixels")
        left, top, right, bottom = values
        vx, vy, vw, vh = _monitor_info()["virtual"]
        left, top = max(left, vx), max(top, vy)
        right, bottom = min(right, vx + vw), min(bottom, vy + vh)
        if right <= left or bottom <= top:
            raise RuntimeError("region is empty after clamping to the visible desktop")
        rect = (left, top, right - left, bottom - top)
        return _grab(rect), rect, f"region {rect}"
    monitors = _monitors()
    if int(monitor) < 0:
        rect = tuple(_monitor_info()["virtual"])
        label = "all monitors"
    else:
        wanted = int(monitor)
        chosen = monitors[min(max(0, wanted), len(monitors) - 1)]
        rect = tuple(chosen["bounds"])
        label = f"monitor {chosen['index']}" + (" (primary)" if chosen["primary"] else "")
        if wanted != chosen["index"]:
            label += f" - requested monitor {wanted}, only {len(monitors)} present"
    return _grab(rect), rect, label


def _ocr_bytes_of_rect(rect: tuple[int, int, int, int]) -> str:
    """OCR a screen rectangle with the optional Tesseract CLI ('' when unavailable)."""
    if not _tesseract_exe():
        return ""
    try:
        image = _grab(rect)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return _ocr(buf.getvalue())
    except Exception:
        return ""


def _notes_lines(title: str, pid: int) -> list[str]:
    lines: list[str] = []
    notes = _knowledge_matches(title, pid)
    if notes:
        for data in notes:
            lines.append(
                f"knowledge {data['app']!r} ({len(data['notes'])} note(s); "
                f'append with knowledge(action="append", app="{data["app"]}")):'
            )
            for item in data["notes"][-4:]:
                lines.append("  - " + item["text"])
    else:
        lines.append(
            "knowledge: no notes for this app yet; keep durable facts with "
            'knowledge(action="append", app="firefox", note="...")'
        )
    return lines


@mcp.tool()
@_safe
def find_text(
    text: str,
    window: str = "",
    monitor: int = 0,
    region: list[int] | None = None,
    max_results: int = 20,
    exact: bool = False,
) -> str:
    """Locate visible text with local OCR and return its screen rectangle.

    Uses the optional Tesseract CLI (install `tesseract` on PATH or set
    TESSERACT_CMD). Searches a window, a region [left,top,right,bottom], or a
    monitor. exact=True matches the whole OCR line; the default matches a
    case-insensitive substring. Reports screen coordinates; take a screenshot
    to use them in screenshot pixel space.
    """
    needle = (text or "").strip()
    if not needle:
        return "text must not be empty"
    if not _tesseract_exe():
        return (
            "OCR unavailable: install Tesseract OCR (or set TESSERACT_CMD) to use "
            "find_text. Coordinate tools work without it."
        )
    try:
        shot, rect, label = _capture_source(window, monitor, region)
    except RuntimeError as exc:
        return f"failed: {exc}"
    matches = _ocr_matches(needle, shot, rect, exact)[: max(1, min(int(max_results), 100))]
    if not matches:
        return f"no text matching {text!r} found in {label}"
    lines = [f"found {len(matches)} match(es) for {text!r} in {label}:"]
    for index, match in enumerate(matches):
        lines.append(
            f"  {index}: {match['text']!r} at screen "
            f"({match['left']},{match['top']},{match['width']},{match['height']}) "
            f"confidence {match['confidence']}"
        )
    return "\n".join(lines)


@mcp.tool()
@_safe
def click_text(
    text: str,
    window: str = "",
    index: int = 0,
    monitor: int = 0,
    region: list[int] | None = None,
    exact: bool = False,
) -> str:
    """OCR the screen and click the center of matching text.

    Use when an app exposes no accessible controls. index selects among multiple
    matches (0 = first, top-to-bottom). Requires the optional Tesseract CLI.
    Prefer click(x, y) from a screenshot when OCR is unavailable or unreliable.
    """
    needle = (text or "").strip()
    if not needle:
        return "text must not be empty"
    if not _tesseract_exe():
        return (
            "OCR unavailable: install Tesseract OCR (or set TESSERACT_CMD) to use "
            "click_text. Coordinate tools work without it."
        )
    try:
        shot, rect, label = _capture_source(window, monitor, region)
    except RuntimeError as exc:
        return f"failed: {exc}"
    matches = _ocr_matches(needle, shot, rect, exact)
    if not matches:
        return f"no text matching {text!r} found in {label}"
    chosen = max(0, min(int(index), len(matches) - 1))
    match = matches[chosen]
    cx = match["left"] + match["width"] // 2
    cy = match["top"] + match["height"] // 2
    _warp_pointer(cx, cy, 0.08)
    time.sleep(0.05)
    _button_press("left")
    time.sleep(0.05)
    _button_release("left")
    time.sleep(0.25)
    return (
        f"clicked text {match['text']!r} (match {chosen} of {len(matches)}) at "
        f"screen ({cx},{cy}) in {label}. Active: {_active_window_title()!r}"
    )


# --------------------------------------------------------------------------
# Element-based tools: explain clearly that this backend has no AT-SPI tree
# --------------------------------------------------------------------------


@mcp.tool()
@_safe
def ui_tree(title: str = "", max_items: int = 140) -> str:
    """Dump accessible controls with eN ids for a window (not available on Linux/X11 here).

    This Linux backend uses X11/EWMH and has no desktop accessibility tree, so
    this returns an explanation instead of controls. Use `explore` for the window
    summary and screenshot, or `screenshot` + coordinate tools.
    """
    target = _pick_window(title)
    where = f" for {target['title']!r} (hwnd={target['hwnd']})" if target else ""
    return "ui_tree: no accessible controls" + where + ": " + _NO_TREE


@mcp.tool()
@_safe
def find_elements(
    query: str = "", window: str = "", control_type: str = "", limit: int = 20
) -> str:
    """Search a window's accessibility tree (not available on this Linux/X11 backend).

    Returns an explanation; use `explore(window=...)` or a screenshot instead.
    """
    return "find_elements: " + _NO_TREE


@mcp.tool()
@_safe
def drag_element(
    source: str,
    destination: str,
    window: str = "",
    duration: float = 0.6,
    button: str = "left",
) -> str:
    """Drag from one accessible element to another (not available on this Linux/X11 backend).

    Use `drag(x1, y1, x2, y2)` with screenshot coordinates instead.
    """
    return "failed: drag_element needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def click_element(
    target: str,
    window: str = "",
    button: str = "left",
    clicks: int = 1,
    modifiers: str = "",
) -> str:
    """Click an accessible element (not available on this Linux/X11 backend).

    Use `click(x, y)` with screenshot coordinates or `click_text` instead.
    """
    return "failed: click_element needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def invoke_element(target: str, window: str = "") -> str:
    """Invoke a UI element through its accessibility pattern (not available on this Linux/X11 backend).

    Use `click(x, y)` with screenshot coordinates instead.
    """
    return "failed: invoke_element needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def set_element_text(
    target: str,
    text: str,
    window: str = "",
    clear: bool = True,
    press_enter: bool = False,
) -> str:
    """Write text into an accessible edit control (not available on this Linux/X11 backend).

    Click the field with `click(x, y)`, select all with `press_keys("ctrl+a")`, then
    use `type_text`.
    """
    return "failed: set_element_text needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def read_element(target: str, window: str = "") -> str:
    """Read an element's text/value (not available on this Linux/X11 backend).

    Use `find_text`, `read_table`, or a screenshot with OCR instead.
    """
    return "read_element: " + _NO_TREE


@mcp.tool()
@_safe
def scroll_into_view(target: str, window: str = "") -> str:
    """Scroll a list/tree/grid so an element becomes visible (not available on this Linux/X11 backend).

    Use `scroll(amount, x=..., y=...)` over the list instead.
    """
    return "failed: scroll_into_view needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def get_element_state(target: str, window: str = "") -> str:
    """Read an element's enabled/visible/focused/checked state (not available on this Linux/X11 backend).

    Verify the result with a screenshot or `find_text` instead.
    """
    return "get_element_state: " + _NO_TREE


@mcp.tool()
@_safe
def select_element(target: str, item_text: str, window: str = "") -> str:
    """Choose an item in a combo box/list/tree/tab strip (not available on this Linux/X11 backend).

    Open the control with `click(x, y)`, then click the item or use `press_keys`.
    """
    return "failed: select_element needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def read_table(
    target: str = "",
    window: str = "",
    max_rows: int = 50,
    offset: int = 0,
    format: str = "tsv",
) -> str:
    """Extract rows from a table/grid/list (not available on this Linux/X11 backend).

    Tables are pixels here: capture a screenshot, or use `find_text` with OCR.
    """
    return "failed: read_table needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def menu(path: str, window: str = "") -> str:
    """Navigate a classic menu bar by path (not available on this Linux/X11 backend).

    Menus are pixels here: click the menu with `click(x, y)` from a screenshot,
    or use the app's keyboard shortcuts via `press_keys`/`click_text`.
    """
    return "failed: menu needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def file_dialog(
    path: str, action: str = "open", window: str = "", confirm: bool = True
) -> str:
    """Fill and confirm a standard Open/Save dialog (not available on this Linux/X11 backend).

    This backend cannot detect dialog controls; click the file-name box from a
    screenshot, paste the path into the focused field, and press Enter.
    """
    return "failed: file_dialog needs an accessibility tree; " + _NO_TREE


@mcp.tool()
@_safe
def highlight_element(target: str, window: str = "", ms: int = 900) -> str:
    """Flash a temporary red border around an element (not available on this Linux/X11 backend).

    Use `screenshot(region=...)` or `screenshot(window=...)` to show the area instead.
    """
    return "highlight_element: " + _NO_TREE


@mcp.tool()
@_safe
def wait_for_element(
    target: str,
    window: str = "",
    timeout: float = 10.0,
    state: str = "appear",
    must_exist: bool = False,
) -> str:
    """Wait for an accessible element to appear/enable (not available on this Linux/X11 backend).

    Poll with `wait_for_change` (pixels), `wait_for_window` (window titles) or
    `find_text` (OCR) instead.
    """
    return "failed: wait_for_element needs an accessibility tree; " + _NO_TREE


# --------------------------------------------------------------------------
# Window/explore/snapshot and wait tools
# --------------------------------------------------------------------------


@mcp.tool()
@_safe
def explore(window: str = "", max_items: int = 600) -> str:
    """Map a window: geometry, EWMH state, saved knowledge notes and optional OCR text.

    This Linux/X11 backend has no accessibility tree, so explore reports the
    window summary, knowledge notes for the app, and OCR text when Tesseract is
    installed; it never scrolls or changes anything. Use `snapshot` for pixels.
    max_items is accepted for parity with the Windows version.
    window: title substring, or "hwnd:<id>" from explore/list_windows.
    """
    window = (window or "").strip()
    target = _pick_window(window)
    if not target:
        label = window or "the active window"
        return f"explore: no visible window matching {label!r}"
    hwnd = target["hwnd"]
    title = target["title"]
    rect = target["rect"]
    pid = int(target.get("pid") or 0)
    lines = [
        f"window: {title!r} hwnd={hwnd} rect={rect}",
        f"active: {bool(target['active'])}; minimized: {bool(target['minimized'])}; "
        f"off-screen: {bool(target['offscreen'])}",
    ]
    exe = target.get("exe") or _process_exe(pid)
    if exe:
        lines.append(f"app: {exe}")
    if target.get("wm_class"):
        lines.append(f"class: {target['wm_class']}")
    if pid:
        lines.append(f"pid: {pid}")
    lines.append(
        "accessibility: unavailable on this Linux/X11 backend (no AT-SPI tree); "
        "use screenshot + coordinate input"
    )
    lines.extend(_notes_lines(title, pid))
    vx, vy, vw, vh = _monitor_info()["virtual"]
    left, top = max(rect[0], vx), max(rect[1], vy)
    right, bottom = min(rect[0] + rect[2], vx + vw), min(rect[1] + rect[3], vy + vh)
    if _tesseract_exe():
        if right > left and bottom > top and not target["minimized"]:
            text = _ocr_bytes_of_rect((left, top, right - left, bottom - top))
            lines.append("OCR text:\n" + (text or "(no text recognized)"))
        else:
            lines.append("OCR text: (unavailable: window is minimized or off-screen)")
    else:
        lines.append(
            "OCR text: (unavailable: install Tesseract OCR or set TESSERACT_CMD "
            "to enable find_text/click_text)"
        )
    return "\n".join(lines)


def _snapshot_capture(
    target: dict, max_width: int, ocr: bool = False
) -> tuple[bytes | None, str]:
    """Capture a window's on-screen rectangle and return (png bytes, summary)."""
    global _shot
    rect = target["rect"]
    vx, vy, vw, vh = _monitor_info()["virtual"]
    left, top = max(rect[0], vx), max(rect[1], vy)
    right, bottom = min(rect[0] + rect[2], vx + vw), min(rect[1] + rect[3], vy + vh)
    if right <= left or bottom <= top:
        return None, f"window {target['title']!r} is off-screen; move it with window_action first"
    if target["minimized"]:
        return None, f"window {target['title']!r} is minimized; restore it with window_action first"
    try:
        shot = _grab((left, top, right - left, bottom - top))
    except Exception as exc:
        return None, f"window {target['title']!r}: {exc}"
    screen_w, screen_h = shot.size
    if screen_w > max_width:
        height = max(1, int(round(screen_h * max_width / screen_w)))
        shot = shot.resize((max_width, height), PILImage.LANCZOS)
    buf = io.BytesIO()
    shot.save(buf, format="PNG")
    data = buf.getvalue()
    _shot = {
        "img_w": shot.size[0],
        "img_h": shot.size[1],
        "screen_w": screen_w,
        "screen_h": screen_h,
        "origin_x": left,
        "origin_y": top,
    }
    extra = ""
    if ocr:
        text = _ocr(data)
        extra = "\nOCR text:\n" + (text if text else "(unavailable: install Tesseract OCR)")
    return data, (
        f"window {target['title']!r}: screenshot {shot.size[0]}x{shot.size[1]} for "
        f"{screen_w}x{screen_h} at screen ({left},{top}) - use this image's coordinates."
        + extra
    )


@mcp.tool()
@_safe
def snapshot(
    window: str = "",
    max_items: int = 100,
    screenshot: bool = True,
    max_width: int = 1280,
    annotate: bool = True,
) -> Any:
    """One-call look: window summary + optional screenshot (no accessibility tree on Linux).

    This preferred first call returns the window geometry/state, saved knowledge
    notes, an OCR note, and a screenshot when screenshot=True. annotate is
    accepted for parity but there are no element boxes to draw on this backend.
    `window` is a title substring or "hwnd:<id>"; empty means the active window.
    """
    max_width = max(320, min(int(max_width), 3840))
    target = _pick_window((window or "").strip())
    if not target:
        label = (window or "").strip() or "the active window"
        return f"snapshot: no visible window matching {label!r}"
    hwnd = target["hwnd"]
    title = target["title"]
    pid = int(target.get("pid") or 0)
    lines = [
        f"window: {title!r} hwnd={hwnd} rect={target['rect']}",
        f"active: {bool(target['active'])}; minimized: {bool(target['minimized'])}; "
        f"off-screen: {bool(target['offscreen'])}",
    ]
    exe = target.get("exe") or _process_exe(pid)
    if exe:
        lines.append(f"app: {exe}")
    lines.append(
        "accessibility: unavailable on this Linux/X11 backend (no AT-SPI tree); "
        "use screenshot pixel coordinates with click/drag/scroll"
    )
    lines.extend(_notes_lines(title, pid))
    if not screenshot:
        return "\n".join(lines)
    data, message = _snapshot_capture(target, max_width)
    if data is None:
        lines.append(message)
        return "\n".join(lines)
    lines.append(message)
    return [MCPImage(data=data, format="png"), "\n".join(lines)]


@mcp.tool()
@_safe
def wait_for_window(title: str, timeout: float = 10.0, state: str = "appear") -> str:
    """Wait for a visible window to appear or close.

    state="appear" (default) waits for a match; state="close" waits until no
    visible window matches. `title` is a substring or "hwnd:<id>". Returns the
    window details, or a timeout listing what is visible.
    """
    needle, hwnd = _parse_window_query(title)
    if not needle and hwnd is None:
        return "title must not be empty"
    state = (state or "appear").strip().lower()
    if state not in {"appear", "close"}:
        return "state must be appear or close"
    timeout = max(0.2, min(float(timeout), 120.0))
    start = time.monotonic()
    seen: dict | None = None
    while True:
        if hwnd is not None:
            matches = [w for w in _list_windows() if w["hwnd"] == hwnd]
        else:
            matches = [w for w in _list_windows() if needle in w["title"].lower()]
        ranked = matches if hwnd is not None else (
            _rank_title_matches(matches, needle) if matches else []
        )
        elapsed = time.monotonic() - start
        if state == "appear" and ranked:
            window = ranked[0]
            return (
                f"appeared after {elapsed:.1f}s: {window['title']!r} "
                f"hwnd={window['hwnd']} rect={window['rect']}"
            )
        if state == "close":
            if ranked:
                seen = ranked[0]
            else:
                if seen:
                    return (
                        f"closed after {elapsed:.1f}s: {seen['title']!r} "
                        "is no longer visible"
                    )
                return (
                    f"already closed after {elapsed:.1f}s: no visible window title "
                    f"contains {title!r}"
                )
        if elapsed >= timeout:
            if state == "close":
                visible = ranked[0]["title"] if ranked else "(none)"
                return (
                    f"timed out after {timeout:g}s waiting for {title!r} to close; "
                    f"still visible: {visible}"
                )
            visible = ", ".join(w["title"] for w in _list_windows()[:6])
            return (
                f"timed out after {timeout:g}s waiting for {title!r}; "
                f"visible: {visible or '(none)'}"
            )
        time.sleep(0.25)


def _window_signature() -> tuple:
    return tuple(
        sorted(
            (
                window["hwnd"],
                window["title"],
                tuple(window["rect"]),
                bool(window["minimized"]),
                bool(window["offscreen"]),
            )
            for window in _list_windows()
        )
    )


@mcp.tool()
@_safe
def wait_for_idle(
    window: str = "",
    idle_ms: int = 800,
    timeout: float = 10.0,
    include_tree: bool = True,
) -> str:
    """Wait until the window list stops changing (there is no accessibility tree on Linux).

    A deterministic replacement for arbitrary sleeps after launch, save,
    navigation or dialog transitions. Returns as soon as the window signature
    has been stable for idle_ms, or reports what is still changing at timeout.
    include_tree is accepted for parity; this backend has no tree to watch.
    """
    idle_ms = max(200, min(int(idle_ms), 10000))
    timeout = max(0.3, min(float(timeout), 120.0))
    start = time.monotonic()
    last_signature = None
    last_change = start
    while True:
        signature = _window_signature()
        now = time.monotonic()
        if signature != last_signature:
            last_signature = signature
            last_change = now
        elapsed = now - start
        stable_ms = int((now - last_change) * 1000)
        if stable_ms >= idle_ms:
            return (
                f"idle after {elapsed:.1f}s (stable {stable_ms}ms): "
                f"{len(_list_windows())} window(s)"
                + (
                    " (window list only; no accessibility tree on this Linux backend)"
                    if include_tree else ""
                )
            )
        if elapsed >= timeout:
            return (
                f"timed out after {timeout:g}s: still changing (last change "
                f"{stable_ms}ms ago); {len(_list_windows())} window(s)"
            )
        time.sleep(0.2)


@mcp.tool()
@_safe
def wait_for_change(
    window: str = "",
    monitor: int = 0,
    region: list[int] | None = None,
    timeout: float = 10.0,
    threshold: float = 0.2,
    interval: float = 0.3,
) -> str:
    """Wait until a window, monitor or region visibly changes.

    threshold is the percentage of pixels that must change (default 0.2%, good
    for spinners, progress bars, page loads and charts). Returns the changed
    screen rectangle. For "has it finished changing", use wait_for_idle instead.
    """
    timeout = max(0.3, min(float(timeout), 120.0))
    threshold = max(0.0, min(float(threshold), 100.0))
    interval = max(0.1, min(float(interval), 5.0))
    try:
        baseline, rect, label = _capture_source(window, monitor, region)
    except RuntimeError as exc:
        return f"failed: {exc}"
    baseline = baseline.convert("RGB")
    start = time.monotonic()
    total_pixels = max(1, baseline.size[0] * baseline.size[1])
    while True:
        time.sleep(interval)
        try:
            current, _, _ = _capture_source(window, monitor, region)
        except RuntimeError as exc:
            return f"failed: {exc}"
        current = current.convert("RGB")
        elapsed = time.monotonic() - start
        if current.size != baseline.size:
            return (
                f"changed after {elapsed:.1f}s: the captured size changed from "
                f"{baseline.size} to {current.size} in {label}"
            )
        from PIL import ImageChops

        diff = ImageChops.difference(baseline, current)
        mask = diff.convert("L").point(lambda value: 255 if value > 8 else 0)
        changed = sum(mask.histogram()[1:])
        percent = changed * 100.0 / total_pixels
        if percent >= threshold:
            box = mask.getbbox()
            if box:
                sx = rect[2] / max(1, baseline.size[0])
                sy = rect[3] / max(1, baseline.size[1])
                where = (
                    f" at screen ({rect[0] + int(box[0] * sx)},"
                    f"{rect[1] + int(box[1] * sy)},"
                    f"{int((box[2] - box[0]) * sx)},{int((box[3] - box[1]) * sy)})"
                )
            else:
                where = ""
            return (
                f"changed after {elapsed:.1f}s: {percent:.2f}% of pixels changed "
                f"in {label}{where}"
            )
        if elapsed >= timeout:
            return (
                f"timed out after {timeout:g}s: only {percent:.2f}% changed in {label} "
                f"(threshold {threshold:g}%)"
            )

# --------------------------------------------------------------------------
# Pause hotkey (best effort) and stdio server entry point
# --------------------------------------------------------------------------


def _start_hotkey() -> None:
    """Ctrl+Alt+F12 toggles pause when X11 lets this process grab the key."""
    if not (os.environ.get("DISPLAY") or "").strip():
        return

    def run() -> None:
        try:
            from Xlib import X, XK, display as xdisplay

            d = xdisplay.Display()
            d.set_error_handler(lambda error, request=None: None)
            root = d.screen().root
            f12 = d.keysym_to_keycode(XK.string_to_keysym("F12"))
            if not f12:
                _log_event("pause hotkey unavailable (no F12 keycode)")
                return
            root.grab_key(
                f12, X.ControlMask | X.Mod1Mask, True, X.GrabModeAsync, X.GrabModeAsync
            )
            d.sync()
            _log_event("pause hotkey armed (Ctrl+Alt+F12, best effort)")
            while True:
                event = d.next_event()
                if event.type == X.KeyPress:
                    global _PAUSED
                    _PAUSED = not _PAUSED
                    if _PAUSED:
                        _release_held()
                    _log_event(
                        f"automation {'paused' if _PAUSED else 'resumed'} via Ctrl+Alt+F12"
                    )
        except Exception as exc:
            _log_event(f"pause hotkey unavailable ({type(exc).__name__}: {exc})")

    threading.Thread(target=run, name="pause-hotkey", daemon=True).start()


def _log_startup() -> None:
    """Append a line to .runtime/logs/sessions.log so the launcher can be verified."""
    lease = os.environ.get(PARENT_ENV, "-")
    _log_event(f"started  launcher={lease}")


if __name__ == "__main__":
    if "--self-check" in sys.argv[1:]:
        tools = mcp._tool_manager.list_tools()
        if not tools:
            sys.stderr.write("[computer-use] self-check failed: no tools registered\n")
            raise SystemExit(1)
        sys.stderr.write(f"[computer-use] self-check ok ({len(tools)} tools)\n")
        raise SystemExit(0)
    _log_startup()
    _start_hotkey()
    sys.stderr.write("[computer-use] MCP server up (session token ok)\n")
    mcp.run("stdio")
