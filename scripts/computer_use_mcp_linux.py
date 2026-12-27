#!/usr/bin/env python3
"""
Computer-use MCP server for Linux (X11, XWayland and native Wayland).

This process is only ever started by OpenCode when
`scripts/launcher_linux.py` (or `Computer-Use.sh`) injected it into a single,
private session. It refuses to run without a session token, so it cannot be
used as a permanent, global capability.

Transport: MCP over stdio (never print to stdout; logs go to stderr).

Linux backend notes:
- Mouse/keyboard input uses the X11 XTEST extension through python-xlib on
  X11/XWayland, or native Wayland helpers (wtype, dotool, ydotool) when there
  is no X11 display or COMPUTER_USE_WAYLAND_INPUT=1 forces native input.
- Screenshots use mss or the X11 root window, or grim / gnome-screenshot /
  spectacle on Wayland sessions.
- Windows are enumerated with EWMH on X11, swaymsg/hyprctl on Sway/Hyprland,
  and AT-SPI as a last resort on other Wayland compositors.
- Element-level tools (ui_tree, click_element, invoke_element, set_element_text,
  read_element, select_element, read_table, menu, file_dialog, ...) use a native
  AT-SPI2 client over D-Bus (scripts/atspi_linux.py + jeepney; no pyatspi, no
  gi, no system packages). They work on X11, XWayland and native Wayland apps.
  When the accessibility bus or a pattern is unavailable they return a
  structured `REFUSED[<code>]: ...` message instead of guessing.
- OCR is optional: find_text/click_text/screenshot(ocr=True) use the Tesseract
  CLI when it is on PATH (or TESSERACT_CMD is set).
- Clipboard uses wl-clipboard, xclip or xsel when available.
- Held keys/buttons auto-release after a bounded timeout (default 20 s, max
  60 s; override with COMPUTER_USE_HOLD_SECONDS / COMPUTER_USE_HOLD_MAX_SECONDS)
  and on exit/lease loss/pause.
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

if not os.environ.get(SESSION_ENV) and "--doctor" not in sys.argv[1:]:
    sys.stderr.write(
        "[computer-use] Refusing to start: no active launcher session.\n"
        "[computer-use] Start 'Computer-Use.sh' in the launcher folder instead.\n"
    )
    raise SystemExit(2)


class _DesktopUnavailable(RuntimeError):
    """The X11 desktop, XTEST, or input source this action needs is unavailable."""


class _FailSafeError(RuntimeError):
    """The pointer is parked in a screen corner (user interrupt failsafe)."""


class _AtspiUnavailableFallback(RuntimeError):
    """AT-SPI refusal used when scripts/atspi_linux.py itself could not import."""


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
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import atspi_linux as _atspi
    _ATSPI_IMPORT_ERROR = ""
except Exception as _exc:  # pragma: no cover - only when files are missing
    _atspi = None
    _ATSPI_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"
try:
    import wayland_linux as _wayland
    _WAYLAND_IMPORT_ERROR = ""
except Exception as _exc:  # pragma: no cover - only when files are missing
    _wayland = None
    _WAYLAND_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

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


def _refuse(code: str, message: str) -> str:
    """Machine-readable refusal: REFUSED[<code>]: <human explanation>."""
    safe = re.sub(r"[^a-z0-9_]+", "_", (code or "unsupported").strip().lower()).strip("_")
    return f"REFUSED[{safe or 'unsupported'}]: {message}"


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
                stripped = result.lstrip()
                if stripped.startswith("REFUSED[") and "]" in stripped[:80]:
                    outcome = "refused"
                else:
                    head = result.split(":", 1)[0].strip().lower()
                    if head in {
                        "failed", "error", "blocked", "detached", "paused", "aborted",
                        "timed out", "no", "already", "nothing", "unknown", "refused",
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
            wayland_error = getattr(_wayland, "WaylandError", ()) if _wayland else ()
            atspi_unavailable = (
                getattr(_atspi, "AtspiUnavailable", _AtspiUnavailableFallback)
                if _atspi else _AtspiUnavailableFallback
            )
            atspi_gone = getattr(_atspi, "AtspiGone", ()) if _atspi else ()
            if wayland_error and isinstance(exc, wayland_error):
                result = _refuse(getattr(exc, "code", "wayland_error"), str(exc))
                outcome = "refused"
            elif atspi_unavailable and isinstance(exc, atspi_unavailable):
                result = _refuse("atspi_unavailable", str(exc))
                outcome = "refused"
            elif atspi_gone and isinstance(exc, atspi_gone):
                result = _refuse("stale_target", str(exc))
                outcome = "refused"
            else:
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
# Backend selection (X11/XWayland via XTEST, or native Wayland helpers)
# --------------------------------------------------------------------------


def _x11_display_env() -> bool:
    return bool((os.environ.get("DISPLAY") or "").strip())


def _wayland_active() -> bool:
    """True inside a Wayland session when scripts/wayland_linux.py imported."""
    if _wayland is None:
        return False
    try:
        return bool(_wayland.present())
    except Exception:
        return False


def _wayland_force_input() -> bool:
    return _wayland_active() and bool(_wayland.force_input())


def _wayland_force_capture() -> bool:
    return _wayland_active() and (bool(_wayland.force_capture()) or not _x11_display_env())


_INPUT_BACKEND: str | None = None
_LAST_POINTER: tuple[int, int] | None = None


def _input_backend() -> str:
    """Choose 'x11' (XTEST) or 'wayland' (wtype/dotool/ydotool) for this session."""
    global _INPUT_BACKEND
    if _INPUT_BACKEND is not None:
        return _INPUT_BACKEND
    wayland = _wayland_active()
    if wayland and (_wayland.force_input() or not _x11_display_env()):
        _INPUT_BACKEND = "wayland"
        return _INPUT_BACKEND
    if _x11_display_env():
        try:
            _x()
            _INPUT_BACKEND = "x11"
            return _INPUT_BACKEND
        except _DesktopUnavailable:
            if wayland:
                _INPUT_BACKEND = "wayland"
                return _INPUT_BACKEND
            _INPUT_BACKEND = "x11"
            return _INPUT_BACKEND
    if wayland:
        _INPUT_BACKEND = "wayland"
        return _INPUT_BACKEND
    _INPUT_BACKEND = "x11"
    return _INPUT_BACKEND


def _backend_label() -> str:
    """Human-readable active backend for runtime_status/doctor."""
    if _input_backend() == "wayland":
        return "wayland-native"
    if _wayland_active():
        return "xwayland"
    return "x11"


# --------------------------------------------------------------------------
# Monitors, capture and pointer
# --------------------------------------------------------------------------


def _x11_monitors() -> list[dict]:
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


def _wayland_monitor_list() -> list[dict]:
    """Monitor layout from swaymsg / hyprctl / wlr-randr (native Wayland)."""
    if not _wayland_active():
        return []
    try:
        raw = _wayland.outputs()
    except Exception:
        return []
    monitors: list[dict] = []
    for entry in raw or []:
        try:
            x, y = int(entry.get("x", 0)), int(entry.get("y", 0))
            w, h = int(entry.get("width", 0)), int(entry.get("height", 0))
        except Exception:
            continue
        if w <= 0 or h <= 0:
            continue
        monitors.append(
            {
                "name": str(entry.get("name") or f"output-{len(monitors) + 1}"),
                "primary": bool(entry.get("primary")),
                "bounds": [x, y, w, h],
                "source": str(entry.get("source") or "wayland"),
            }
        )
    if not monitors:
        return []
    if not any(m["primary"] for m in monitors):
        monitors[0]["primary"] = True
    monitors.sort(key=lambda m: (m["bounds"][1], m["bounds"][0]))
    for index, monitor in enumerate(monitors, 1):
        monitor["index"] = index
        monitor["size"] = [monitor["bounds"][2], monitor["bounds"][3]]
    return monitors


def _monitors() -> list[dict]:
    """Monitor layout: X11 RandR when available, else native Wayland outputs."""
    if _wayland_force_capture():
        wayland = _wayland_monitor_list()
        if wayland:
            return wayland
    x_error = ""
    if _x11_display_env():
        try:
            monitors = _x11_monitors()
            if monitors:
                return monitors
        except _DesktopUnavailable as exc:
            x_error = str(exc)
        except Exception as exc:
            x_error = f"{type(exc).__name__}: {exc}"
    if _wayland_active():
        wayland = _wayland_monitor_list()
        if wayland:
            return wayland
        if _input_backend() == "wayland" or not _x11_display_env():
            raise _DesktopUnavailable(
                "no monitor layout available: no usable X11 display, and no Wayland "
                "output helper succeeded (install swaymsg, hyprctl or wlr-randr)"
            )
    if x_error:
        raise _DesktopUnavailable(x_error)
    # No DISPLAY and no Wayland: let _x() produce its standard explanation.
    return _x11_monitors()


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


def _grab_wayland(left: int, top: int, width: int, height: int):
    """Capture through scripts/wayland_linux.py (grim / gnome-screenshot / spectacle)."""
    if _wayland is None:
        raise RuntimeError("Wayland helpers are not available")
    data, tool = _wayland.capture((left, top, width, height))
    try:
        image = PILImage.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        raise RuntimeError(f"{tool} returned an unreadable screenshot: {exc}")
    image = image.convert("RGB")
    if tool != "grim" and image.size != (width, height):
        # GNOME/KDE helpers capture the whole desktop; crop the requested region.
        if image.size[0] >= left + width and image.size[1] >= top + height:
            image = image.crop((left, top, left + width, top + height))
        else:
            right = min(image.size[0], left + width)
            bottom = min(image.size[1], top + height)
            if right <= left or bottom <= top:
                raise RuntimeError(
                    f"{tool} captured {image.size[0]}x{image.size[1]}, which does not "
                    f"cover region ({left},{top},{width},{height})"
                )
            image = image.crop((left, top, right, bottom))
    return image


def _grab(region: tuple[int, int, int, int]):
    """Capture (left, top, width, height) screen pixels as an RGB PIL image."""
    left, top, width, height = (int(v) for v in region)
    if width <= 0 or height <= 0:
        raise RuntimeError("capture region has no area (the window is minimized or off-screen)")
    if _wayland_force_capture():
        sources = ["wayland", "x11"]
    elif _wayland_active():
        sources = ["x11", "wayland"]
    else:
        sources = ["x11"]
    errors: list[str] = []
    for source in sources:
        try:
            if source == "wayland":
                return _grab_wayland(left, top, width, height)
            image = _grab_mss(left, top, width, height)
            if image is not None:
                return image
            return _grab_xlib(left, top, width, height)
        except Exception as exc:  # noqa: BLE001 - try the next capture source
            errors.append(f"{source}: {exc}")
    raise RuntimeError("; ".join(errors) or "screenshot capture failed")


def _cursor_pos() -> tuple[int, int]:
    global _LAST_POINTER
    if _input_backend() == "wayland":
        # Native Wayland does not expose a global pointer query; track our last warp.
        if _LAST_POINTER is None:
            try:
                info = _monitor_info()
                primary = next(
                    (m for m in info["monitors"] if m["primary"]), info["monitors"][0]
                )
                bx, by, bw, bh = primary["bounds"]
                return bx + bw // 2, by + bh // 2
            except Exception:
                return 0, 0
        return _LAST_POINTER
    with _X_LOCK:
        pointer = _x().screen().root.query_pointer()
        position = (int(pointer.root_x), int(pointer.root_y))
    _LAST_POINTER = position
    return position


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


def _list_windows_x11() -> list[dict]:
    """Visible (and minimized) top-level X11/XWayland windows, top-most first."""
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


_A11Y_WIN_CACHE: dict[str, Any] = {"at": 0.0, "windows": []}


def _wayland_windows() -> list[dict]:
    """Window inventory from swaymsg / hyprctl compositor adapters."""
    if not _wayland_active():
        return []
    try:
        raw = _wayland.windows()
    except Exception:
        return []
    result: list[dict] = []
    for entry in raw or []:
        try:
            rect = [int(v) for v in (entry.get("rect") or [0, 0, 0, 0])][:4]
            if len(rect) != 4:
                continue
            pid = int(entry.get("pid") or 0)
            result.append(
                {
                    "hwnd": str(entry.get("id", "")),
                    "title": str(entry.get("title") or f"window {entry.get('id', '')}"),
                    "rect": tuple(rect),
                    "active": bool(entry.get("focused")),
                    "minimized": bool(entry.get("minimized")),
                    "offscreen": False,
                    "pid": pid,
                    "process": _process_name(pid),
                    "exe": _process_exe(pid),
                    "wm_class": str(entry.get("wm_class") or entry.get("app_id") or ""),
                    "source": str(entry.get("source") or "wayland"),
                }
            )
        except Exception:
            continue
    if result and not any(w["active"] for w in result):
        result[0]["active"] = True
    return result


def _a11y_windows() -> list[dict]:
    """Window inventory from the AT-SPI registry (last-resort, Wayland-safe)."""
    if _atspi is None or _atspi.disabled_by_env():
        return []
    now = time.monotonic()
    if now - float(_A11Y_WIN_CACHE.get("at") or 0.0) <= 0.4:
        return list(_A11Y_WIN_CACHE.get("windows") or [])
    try:
        raw = _atspi.list_windows(timeout=1.2)
    except Exception:
        raw = []
    result: list[dict] = []
    for index, entry in enumerate(raw or [], 1):
        try:
            bounds = entry.get("bounds")
            rect = tuple(int(v) for v in bounds) if bounds and len(bounds) == 4 else (0, 0, 0, 0)
            if rect[2] <= 0 or rect[3] <= 0:
                continue
            pid = int(entry.get("pid") or 0)
            title = str(entry.get("title") or "").strip()
            if not title:
                continue
            showing = bool(entry.get("showing", True))
            result.append(
                {
                    "hwnd": f"atspi:{index}",
                    "title": title,
                    "rect": rect,
                    "active": bool(entry.get("active")),
                    "minimized": not showing,
                    "offscreen": False,
                    "pid": pid,
                    "process": _process_name(pid),
                    "exe": _process_exe(pid),
                    "wm_class": str(entry.get("app_name") or ""),
                    "source": "atspi",
                    "atspi_bus": str(entry.get("bus") or ""),
                    "atspi_path": str(entry.get("path") or ""),
                }
            )
        except Exception:
            continue
    if result and not any(w["active"] for w in result):
        result[0]["active"] = True
    _A11Y_WIN_CACHE["at"] = time.monotonic()
    _A11Y_WIN_CACHE["windows"] = result
    return list(result)


def _list_windows() -> list[dict]:
    """Visible (and minimized) top-level windows: X11 EWMH, Wayland compositor, or AT-SPI."""
    windows: list[dict] = []
    if _x11_display_env():
        try:
            windows = _list_windows_x11()
        except Exception:
            windows = []
    if not windows and _wayland_active():
        try:
            windows = _wayland_windows()
        except Exception:
            windows = []
    if not windows:
        try:
            windows = _a11y_windows()
        except Exception:
            windows = []
    return windows


def _active_window() -> dict | None:
    windows = _list_windows()
    for window in windows:
        if window["active"]:
            return window
    return windows[0] if windows else None


def _active_window_title() -> str:
    window = _active_window()
    return window["title"] if window else ""


def _parse_window_query(substring: str) -> tuple[str, str | None]:
    text = (substring or "").strip()
    match = re.fullmatch(r"(?:hwnd|window|id)\s*[:=]\s*(\S+)", text, re.I)
    if match:
        return "", match.group(1)
    match = re.fullmatch(r"0x[0-9a-f]+", text, re.I)
    if match:
        return "", str(int(text, 16))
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
        return (exact, prefix, in_title, in_class, len(title), title, str(window["hwnd"]))

    return sorted(matches, key=score)


def _matching_windows(substring: str) -> list[dict]:
    windows = _list_windows()
    needle, hwnd = _parse_window_query(substring)
    if hwnd is not None:
        return [w for w in windows if str(w["hwnd"]) == hwnd]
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
                if str(window["hwnd"]) == hwnd:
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
    source = str(target.get("source") or "")
    if source in {"sway", "hyprland"} and _wayland is not None:
        try:
            return _wayland.focus_window(str(target["hwnd"]), source)
        except Exception as exc:
            return False, f"focus {target['title']!r} via {source} failed: {exc}"
    if source == "atspi":
        if _atspi is not None and target.get("atspi_bus") and target.get("atspi_path"):
            try:
                frame = _atspi.Element(
                    bus=str(target["atspi_bus"]), path=str(target["atspi_path"]),
                    role="frame", name=str(target["title"]),
                )
                ok, message = _atspi.grab_focus(frame)
                if ok:
                    return True, f"focused {target['title']!r} (AT-SPI)"
                return False, message
            except Exception as exc:
                return False, f"AT-SPI focus of {target['title']!r} failed: {exc}"
        return False, (
            f"{target['title']!r} is only visible through AT-SPI; use click_element/"
            "set_element_text/invoke_element instead of focusing it"
        )
    try:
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
    except Exception as exc:
        return False, f"could not focus {target['title']!r}: {exc}"
    deadline = time.monotonic() + 1.2
    active = _active_window()
    while time.monotonic() < deadline:
        active = _active_window()
        if active and str(active["hwnd"]) == str(target["hwnd"]):
            return True, f"focused {target['title']!r} (hwnd={target['hwnd']})"
        time.sleep(0.05)
    active = _active_window()
    if active and str(active["hwnd"]) == str(target["hwnd"]):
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
    source = str(target.get("source") or "")
    if source == "atspi":
        return False, (
            f"{target['title']!r} is only known through AT-SPI; ask the app to close "
            "with its own Close/Quit control via invoke_element/click_element or its "
            "shortcut key instead"
        )
    if source in {"sway", "hyprland"} and _wayland is not None:
        try:
            ok, message = _wayland.close_window(str(target["hwnd"]), source)
        except Exception as exc:
            return False, f"could not ask {target['title']!r} to close via {source}: {exc}"
        if not ok:
            raise _wayland.WaylandError("wayland_close_failed", message)
    else:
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
    source = str(target.get("source") or "")
    left0, top0, width0, height0 = (int(v) for v in target["rect"])
    if source == "atspi":
        return (
            f"failed: {target['title']!r} is only known through AT-SPI, so it has no "
            f"X11/compositor window handle for {action}; use invoke_element/"
            "click_element on its controls, or press_keys for its shortcuts"
        )
    if source in {"sway", "hyprland"} and _wayland is not None:
        new_x = left0 if x is None else int(x)
        new_y = top0 if y is None else int(y)
        new_w = width0 if width is None or int(width) <= 0 else int(width)
        new_h = height0 if height is None or int(height) <= 0 else int(height)
        ok, message = _wayland.window_action(
            str(win_id), source, action, new_x, new_y, new_w, new_h
        )
        if not ok:
            return f"failed: {message}"
        time.sleep(0.25)
        current = next((w for w in _list_windows() if w["hwnd"] == win_id), None)
        left, top, cur_w, cur_h = current["rect"] if current else target["rect"]
        return f"{action}: {target['title']!r} -> ({left},{top},{cur_w},{cur_h})"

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

# Bounded holds: key_down/mouse_button/drag releases automatically so a lost
# model turn can never leave a modifier or mouse button stuck down.
_HOLD_LOCK = threading.Lock()
_HOLD_STARTED: float | None = None
_HOLD_DEADLINE: float | None = None
_HOLD_WATCHDOG: threading.Thread | None = None


def _env_seconds(name: str, default: float, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    return max(low, min(value, high))


def _hold_seconds() -> float:
    return _env_seconds("COMPUTER_USE_HOLD_SECONDS", 20.0, 0.5, 600.0)


def _hold_max_seconds() -> float:
    return max(
        _hold_seconds(),
        _env_seconds("COMPUTER_USE_HOLD_MAX_SECONDS", 60.0, 1.0, 1800.0),
    )


def _hold_state() -> dict:
    with _HOLD_LOCK:
        deadline = _HOLD_DEADLINE
        if deadline is None or not (_HELD_KEYS or _HELD_MOUSE):
            return {
                "active": False,
                "expires_in_ms": None,
                "held_seconds": _hold_seconds(),
                "max_seconds": _hold_max_seconds(),
            }
        return {
            "active": True,
            "expires_in_ms": max(0, int((deadline - time.monotonic()) * 1000)),
            "held_seconds": _hold_seconds(),
            "max_seconds": _hold_max_seconds(),
        }


def _disarm_hold() -> None:
    global _HOLD_STARTED, _HOLD_DEADLINE
    with _HOLD_LOCK:
        _HOLD_STARTED = None
        _HOLD_DEADLINE = None


def _arm_hold() -> None:
    """(Re)start the bounded-hold deadline for currently held input."""
    global _HOLD_STARTED, _HOLD_DEADLINE, _HOLD_WATCHDOG
    with _HOLD_LOCK:
        now = time.monotonic()
        hold = _hold_seconds()
        cap = _hold_max_seconds()
        if _HOLD_STARTED is None:
            _HOLD_STARTED = now
        _HOLD_DEADLINE = min(_HOLD_STARTED + cap, now + hold)
        if _HOLD_WATCHDOG is not None and _HOLD_WATCHDOG.is_alive():
            return
        _HOLD_WATCHDOG = threading.Thread(
            target=_hold_watch, name="computer-use-hold-watchdog", daemon=True
        )
        _HOLD_WATCHDOG.start()


def _hold_watch() -> None:
    """Release held input at the deadline even when no further tool is called."""
    while True:
        time.sleep(0.2)
        with _HOLD_LOCK:
            deadline = _HOLD_DEADLINE
        if deadline is None:
            continue
        if not (_HELD_KEYS or _HELD_MOUSE):
            _disarm_hold()
            continue
        if time.monotonic() < deadline:
            continue
        _log_event("hold deadline reached; auto-released held keys/mouse buttons")
        _release_held()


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
    global _LAST_POINTER
    _failsafe_check()
    sx, sy = int(sx), int(sy)
    duration = max(0.0, min(float(duration or 0.0), 2.0))
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        info = _monitor_info()
        primary = next((m for m in info["monitors"] if m["primary"]), info["monitors"][0])
        bounds = tuple(int(v) for v in primary["bounds"])
        start_x, start_y = _cursor_pos()
        steps = 1 if duration <= 0.01 else max(2, min(10, int(duration / 0.02) + 1))
        for index in range(1, steps + 1):
            ratio = index / steps
            x = int(round(start_x + (sx - start_x) * ratio))
            y = int(round(start_y + (sy - start_y) * ratio))
            _wayland.move_abs(x, y, bounds)
            _LAST_POINTER = (x, y)
            if index < steps:
                time.sleep(duration / max(1, steps - 1))
        return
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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.button(button, True)
        return
    from Xlib import X

    _xtest_fake(X.ButtonPress, _BUTTON_NUM.get(button, 1))


def _button_release(button: str) -> None:
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.button(button, False)
        return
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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.key_event(name, True)
        if name not in _HELD_KEYS:
            _HELD_KEYS.append(name)
            _arm_hold()
        return
    keycode = _keycode_for_name(name)
    _key_press_code(keycode)
    if name not in _HELD_KEYS:
        _HELD_KEYS.append(name)
        _arm_hold()


def _key_up_name(name: str) -> None:
    if _input_backend() == "wayland":
        try:
            if _wayland is not None:
                _wayland.key_event(name, False)
        finally:
            if name in _HELD_KEYS:
                _HELD_KEYS.remove(name)
            if not (_HELD_KEYS or _HELD_MOUSE):
                _disarm_hold()
        return
    try:
        keycode = _keycode_for_name(name)
        _key_release_code(keycode)
    except Exception:
        pass
    finally:
        if name in _HELD_KEYS:
            _HELD_KEYS.remove(name)
        if not (_HELD_KEYS or _HELD_MOUSE):
            _disarm_hold()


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
    if _input_backend() == "wayland" and _wayland is not None:
        try:
            _wayland.release_all()
        except Exception:
            pass
    _disarm_hold()


atexit.register(_release_held)


def _press_named_key(name: str) -> None:
    """Press and release one key name through the active input backend."""
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.press_chord([name])
        return
    keycode = _keycode_for_name(name)
    _key_press_code(keycode)
    _key_release_code(keycode)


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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        return _wayland.type_text(text)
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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.press_chord(keys)
        return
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
        _press_named_key("enter")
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
    if _atspi is not None and not _atspi.disabled_by_env():
        ok, _detail = _atspi.available()
        if ok:
            return (
                "AT-SPI accessibility is available: use explore/ui_tree/find_elements and "
                "the element tools (click_element, invoke_element, set_element_text, "
                "read_element) before pixel clicks; cursor shapes are still not exposed"
            )
    if _input_backend() == "wayland":
        return (
            "native Wayland input (wtype/dotool/ydotool) exposes no cursor shapes or "
            "tooltips; judge clickability from the screenshot and use find_text/click_text "
            "(OCR) or explore/ui_tree when the app exposes AT-SPI"
        )
    return (
        "X11/XTEST does not expose cursor shapes or tooltips; judge clickability from the "
        "screenshot and use find_text/click_text (OCR) or explore/ui_tree (AT-SPI) when available"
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
You control a real Linux desktop through this server: X11, XWayland or native
Wayland (Sway/Hyprland/wlroots adapters).

Backends: on X11/XWayland, input uses the X11 XTEST extension and screenshots
use mss or the X11 root window. On native Wayland (no DISPLAY, or
COMPUTER_USE_WAYLAND_INPUT=1), input uses wtype/dotool/ydotool and capture
uses grim/gnome-screenshot/spectacle. Call `runtime_status` (or run
`Computer-Use.sh --doctor`) to see the active backend, AT-SPI, jeepney and
Wayland-tool readiness. When a backend or pattern is unavailable the server
answers with a structured `REFUSED[<code>]: ...` explanation instead of
guessing.

Accessibility tree: element-level tools use a native AT-SPI2 accessibility tree
over D-Bus (works on X11, XWayland and Wayland apps with a GTK/Qt bridge).
`explore(window=...)` and `ui_tree(title=...)` dump accessible controls with
eN ids; `snapshot` returns a screenshot plus the tree summary; `find_elements`
searches by name/role; `click_element`, `invoke_element`, `set_element_text`,
`read_element`, `get_element_state`, `scroll_into_view`, `select_element`,
`drag_element`, `read_table`, `menu`, `file_dialog`, `highlight_element` and
`wait_for_element` act on eN ids or accessible names. eN ids belong to the
latest observation: if an id is stale you get REFUSED[stale_target]; take a
fresh explore/ui_tree/snapshot. Password fields are never read or written by
element tools. If the accessibility bus is missing you get
REFUSED[atspi_unavailable]; pixel tools still work.

Orientation: call `list_windows` or `explore(window=...)` first. `explore`
reports the window rectangle, EWMH/compositor state, accessibility tree,
saved knowledge notes and an optional OCR readout. `snapshot` returns a
screenshot plus the same window summary. `screenshot(window="Title")`
captures that window's on-screen rectangle (it is a screen capture: if another
window covers it, that is what you see). `probe(x, y)` hovers and reports the
AT-SPI element under the pointer, hover pixel changes, and a hint.

Acting loop: screenshots carry a coordinate mapping; click/drag/scroll/move
coordinates are in the last screenshot's image space (possibly downscaled)
and are mapped back to screen pixels automatically. Prefer element tools when
the app exposes an accessibility tree, and `click`/`drag`/`scroll`/`move`/
`type_text`/`press_keys`/`hold_key`/`key_down`/`key_up`/`mouse_button` for
direct input. `type_text` handles Unicode: ASCII is typed with synthetic keys
and non-ASCII text is pasted through the clipboard (restoring the previous
clipboard); paste needs xclip/xsel or wl-clipboard. On native Wayland, wtype
types directly; ydotool needs ydotoold running.

Receipts: `click`, `drag`, `type_text`, `press_keys` and element clicks end
with a `receipt:` line saying how much visibly changed, where, and whether a
window or panel changed. A receipt with "no visible change" means the action
did not work: stop, re-observe, and do not repeat the same click. Three
no-change receipts in a row produce a WARNING; then tell the user and ask
before continuing.

OCR: `find_text`/`click_text`/`screenshot(ocr=True)` use the optional local
Tesseract CLI (install it or set TESSERACT_CMD). They work on screenshot
pixels, so they also cover apps with no accessibility tree.

Windows: `list_windows` lists windows with ids (X11 hwnds, compositor ids, or
atspi:<n>); pass `window="hwnd:<id>"` to keep targeting a window whose title
changes. `focus_window`, `close_window` (asks the window to close, never a
blind Alt+F4), `window_action` (activate/minimize/maximize/restore/move/resize/
move_resize) and `wait_for_window` work through Xlib/EWMH, swaymsg/hyprctl, or
AT-SPI as available. `launch` starts a command in its own session.

Waits: `wait_for_window` accepts state="appear" | "close"; `wait_for_element`
waits for an accessible element to appear/close/become enabled/disabled;
`wait_for_idle` watches the window list and the accessibility tree;
`wait_for_change` detects visible pixel changes.

Holds are bounded: `key_down`/`key_up` (or `hold_key`) for modifier sequences
and `mouse_button` for custom drags are released automatically at the hold
deadline (default 20 s, capped at 60 s; COMPUTER_USE_HOLD_SECONDS /
COMPUTER_USE_HOLD_MAX_SECONDS override) and on pause, release_all, lease loss
or exit. On native Wayland, holding needs dotool or ydotool; wtype/ydotool
cannot hold a mouse button (REFUSED[wayland_hold_unavailable]).

Knowledge: `knowledge(action="append", app="firefox", note="...")` records
durable app facts that `explore` shows automatically in later sessions; read
with action="read" and list with action="list".

Exploration is a first pass, not a script: form a hypothesis from the window's
shape, act on the cheapest safe control, and verify what changed.

Safety: parking the pointer in a primary-screen corner aborts the next input
action (failsafe). Prefer `close_window(title)` over a blind Alt+F4.
`pause(action="on")` (or Ctrl+Alt+F12 when X11 lets the server grab the key)
freezes automation and releases held input; `release_all` is the emergency
release. `runtime_status` reports display/XTEST/backend/AT-SPI/Wayland/
clipboard/OCR readiness and held-input deadlines. Every tool call is appended
to `.runtime/logs/actions.log` with typed text redacted. Read-only mode
blocks every mouse, keyboard, window and launch action while keeping the
inspection tools available.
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
    cursor_line = (
        "cursor: not exposed on native Wayland (check the screenshot for an arrow, "
        "I-beam or hand)"
        if _input_backend() == "wayland"
        else "cursor: not exposed by X11/XTEST (check the screenshot for an arrow, "
        "I-beam or hand)"
    )
    lines = [f"probe image ({x},{y}) -> screen ({sx},{sy})", cursor_line]
    element_line = "element: no accessibility element (AT-SPI is disabled in this session)"
    if _atspi is not None and not _atspi.disabled_by_env():
        try:
            obs = _a11y_observe_target(
                "", max_items=700, timeout=2.5, fresh=True, all_if_active_missing=True
            )
            if obs.ok:
                hits = []
                for candidate in obs.elements:
                    bounds = candidate.bounds
                    if not bounds or bounds[2] <= 0 or bounds[3] <= 0:
                        continue
                    if not candidate.showing:
                        continue
                    if (
                        bounds[0] <= sx < bounds[0] + bounds[2]
                        and bounds[1] <= sy < bounds[1] + bounds[3]
                    ):
                        hits.append(candidate)
                if hits:
                    smallest = min(
                        hits, key=lambda e: (e.bounds[2] * e.bounds[3], -e.depth)
                    )
                    actions = (
                        "; actions=" + ",".join(smallest.actions[:4])
                        if smallest.actions
                        else ""
                    )
                    element_line = (
                        f"element: {_element_label(smallest)} at {smallest.bounds} "
                        f"states=[{','.join(sorted(smallest.states))}]{actions}"
                    )
                else:
                    element_line = "element: no accessibility element covers this point"
            else:
                element_line = f"element: no accessibility element ({obs.degraded})"
        except Exception as exc:  # noqa: BLE001
            element_line = f"element: no accessibility element ({type(exc).__name__}: {exc})"
    lines.append(element_line)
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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        if not _wayland.pointer_hold_supported():
            raise _wayland.WaylandError(
                "wayland_hold_unavailable",
                "native Wayland dragging needs dotool (ydotool cannot hold a button "
                "across moves); install dotool or use click()/press_keys instead",
            )
    _warp_pointer(*s1, 0.15)
    time.sleep(0.05)
    start = _receipt_start() if verify else None
    _HELD_MOUSE.add(button)
    _arm_hold()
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
            if not (_HELD_KEYS or _HELD_MOUSE):
                _disarm_hold()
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
    Pass target (element id or accessible name) and window to place the wheel over
    that accessible control (AT-SPI); native Wayland needs dotool.
    Set horizontal=True to scroll sideways (e.g. wide pages or timelines).
    """
    notches = max(-50, min(int(amount), 50))
    if (target or "").strip():
        element, error = _a11y_resolve(target, window)
        if element is None:
            return f"failed: {error}"
        if element.bounds is None or not element.showing:
            try:
                ok, message = _atspi.scroll_to(element)
            except Exception as exc:  # noqa: BLE001
                return f"failed: {exc}"
            if not ok:
                return message if message.startswith("failed:") else f"failed: {message}"
            time.sleep(0.25)
            element = _a11y_refresh(element)
        bounds = element.bounds
        if not bounds:
            return (
                f"failed: {_element_label(element)} has no screen bounds; cannot place "
                "the wheel over it (try invoke_element or click_element)"
            )
        px, py = int(bounds[0]) + int(bounds[2]) // 2, int(bounds[1]) + int(bounds[3]) // 2
        _warp_pointer(px, py, 0.08)
        place = f"over {_element_label(element)} at ({px},{py})"
    elif x >= 0 and y >= 0:
        px, py = _to_screen(x, y)
        _warp_pointer(px, py, 0.1)
        place = f"at ({px},{py})"
    else:
        px, py = _cursor_pos()
        place = f"at ({px},{py})"
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.scroll(notches, horizontal)
        time.sleep(0.25)
    else:
        from Xlib import X

        if notches >= 0:
            num = 6 if horizontal else 4
        else:
            num = 7 if horizontal else 5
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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        _wayland.press_chord(parts)
    else:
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
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        if _wayland.keyboard_tool() not in {"dotool", "ydotool"}:
            raise _wayland.WaylandError(
                "wayland_hold_unavailable",
                "holding keys across time needs dotool or ydotool; wtype destroys its "
                "virtual keyboard after each chord - use press_keys or type_text instead",
            )
        _wayland.validate_keys(parts)
        pressed: list[str] = []
        try:
            for part in parts:
                _wayland.key_event(part, True)
                pressed.append(part)
                time.sleep(0.03)
            time.sleep(seconds)
        finally:
            for part in reversed(pressed):
                try:
                    _wayland.key_event(part, False)
                except Exception:
                    pass
        return f"held {'+'.join(parts)} for {seconds:g}s and released"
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
        if _input_backend() == "wayland":
            if _wayland is None:
                raise _DesktopUnavailable("Wayland input helpers are not available")
            if not _wayland.pointer_hold_supported():
                raise _wayland.WaylandError(
                    "wayland_hold_unavailable",
                    "native Wayland mouse-button holds need dotool (ydotool only "
                    "clicks); install dotool or use click()/drag() instead",
                )
        _button_press(button)
        _HELD_MOUSE.add(button)
        _arm_hold()
    elif action == "up":
        _button_release(button)
        _HELD_MOUSE.discard(button)
        if not (_HELD_KEYS or _HELD_MOUSE):
            _disarm_hold()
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


def _atspi_status() -> dict:
    """Machine-readable AT-SPI readiness (never raises)."""
    if _atspi is None:
        return {
            "available": False,
            "detail": f"atspi_linux import failed: {_ATSPI_IMPORT_ERROR}",
            "disabled_by_env": False,
            "jeepney": False,
        }
    try:
        disabled = bool(_atspi.disabled_by_env())
    except Exception:
        disabled = False
    try:
        ok, detail = _atspi.available()
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    return {
        "available": bool(ok),
        "detail": detail,
        "disabled_by_env": disabled,
        "jeepney": bool(getattr(_atspi, "_JEEPNEY", False)),
    }


def _wayland_status() -> dict:
    """Machine-readable native Wayland helper readiness (never raises)."""
    if _wayland is None:
        return {
            "present": False,
            "detail": f"wayland_linux import failed: {_WAYLAND_IMPORT_ERROR}",
            "tools": {},
        }
    try:
        status = _wayland.status()
    except Exception as exc:  # noqa: BLE001
        return {"present": False, "detail": f"{type(exc).__name__}: {exc}", "tools": {}}
    return status if isinstance(status, dict) else {"present": bool(status), "tools": {}}


def _runtime_version() -> str:
    try:
        with open(os.path.join(ROOT, "VERSION"), "r", encoding="utf-8") as handle:
            return handle.read().strip() or "unknown"
    except Exception:
        return "unknown"


def _health() -> dict:
    """Pre-flight checks that explain most 'nothing happened' failures."""
    health: dict = {
        "paused": _PAUSED,
        "held_keys": list(_HELD_KEYS),
        "held_mouse": sorted(_HELD_MOUSE),
        "hold": _hold_state(),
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
    backend = _backend_label()
    health["backend"] = backend
    health["input"] = "wayland" if _input_backend() == "wayland" else "xtest"
    if _wayland_force_capture():
        health["capture_source"] = "wayland"
    elif _x11_display_env() and health["x11"] == "available":
        health["capture_source"] = "x11"
    elif _wayland_active():
        health["capture_source"] = "wayland"
    else:
        health["capture_source"] = "unavailable"
    atspi = _atspi_status()
    health["atspi_available"] = atspi["available"]
    health["jeepney"] = atspi.get("jeepney", False)
    health["atspi"] = (
        "available: " + str(atspi.get("detail") or "")
        if atspi["available"]
        else "unavailable: " + str(atspi.get("detail") or "")
    )
    if _wayland is None:
        health["wayland"] = f"unavailable: wayland_linux import failed: {_WAYLAND_IMPORT_ERROR}"
        health["wayland_tools"] = {}
    else:
        try:
            health["wayland"] = "present" if _wayland_active() else "not present"
            health["wayland_tools"] = _wayland.tools()
        except Exception as exc:  # noqa: BLE001
            health["wayland"] = f"error: {type(exc).__name__}: {exc}"
            health["wayland_tools"] = {}
    return health


def _doctor() -> dict:
    """Full environment report used by --doctor and embedded in runtime_status."""
    health = _health()
    wayland = _wayland_status()
    if _wayland_active():
        try:
            wayland = dict(wayland)
            wayland["active"] = True
            if "compositor" not in wayland and _wayland is not None:
                wayland["compositor"] = _wayland.compositor()
        except Exception as exc:  # noqa: BLE001
            wayland["error"] = f"{type(exc).__name__}: {exc}"
    return {
        "version": _runtime_version(),
        "python": sys.executable,
        "platform": platform.platform(),
        "root": ROOT,
        "backend": health.get("backend"),
        "input": health.get("input"),
        "capture_source": health.get("capture_source"),
        "display": health.get("display"),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY") or "not set",
        "session_type": health.get("session_type"),
        "x11": {
            "available": health.get("x11") == "available",
            "detail": health.get("x11"),
            "xtest": health.get("xtest"),
            "randr": health.get("randr", "available"),
        },
        "wayland": wayland,
        "atspi": _atspi_status(),
        "clipboard": health.get("clipboard"),
        "ocr": health.get("tesseract"),
        "hold": _hold_state(),
        "read_only": _read_only(),
        "paused": _PAUSED,
        "runtime": {"venv_python": sys.executable, "audit_log": _AUDIT_PATH},
    }


@mcp.tool()
@_safe
def runtime_status() -> str:
    """Report native runtime readiness: backend, AT-SPI, Wayland, holds, lease.

    JSON with health details plus the full doctor report (AT-SPI/jeepney,
    Wayland tools, X11/XTEST, clipboard, OCR, bounded-hold deadlines).
    """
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
    health = _health()
    return json.dumps(
        {
            "python": sys.executable,
            "platform": platform.platform(),
            "backend": health.get("backend"),
            "screen": screen_size,
            "monitors": monitors,
            "active_window": active_title,
            "active_app": _process_exe(active_pid) or _process_name(active_pid),
            "screenshot_mapping": _shot,
            "session_token": "active",
            "launcher_lease": "active" if lease else "not configured",
            "read_only": _read_only(),
            "paused": _PAUSED,
            "hold": _hold_state(),
            "knowledge_dir": _knowledge_dir(),
            "health": health,
            "doctor": _doctor(),
        },
        indent=2,
    )

# --------------------------------------------------------------------------
# Accessibility (AT-SPI2): observation cache and element helpers
# --------------------------------------------------------------------------

_A11Y_CACHE: dict[str, Any] = {
    "obs": None, "at": 0.0, "query": "", "hint": "", "pid": 0, "hwnd": "",
}


def _a11y_require() -> None:
    if _atspi is None:
        raise _AtspiUnavailableFallback(
            f"AT-SPI helper module scripts/atspi_linux.py failed to import "
            f"({_ATSPI_IMPORT_ERROR or 'missing'})"
        )
    if _atspi.disabled_by_env():
        raise _atspi.AtspiUnavailable("AT-SPI is disabled by COMPUTER_USE_NO_ATSPI")


def _a11y_observe(
    query: str = "",
    max_items: int = 800,
    timeout: float = 4.0,
    title_hint: str = "",
    pid: int = 0,
    hwnd: str = "",
):
    """Run one AT-SPI observation, cache it for eN targets, and return it."""
    _a11y_require()
    obs = _atspi.observe(title_hint, pid, max_items=max_items, timeout=timeout)
    _A11Y_CACHE.update(
        {
            "obs": obs,
            "at": time.monotonic(),
            "query": query,
            "hint": title_hint,
            "pid": int(pid or 0),
            "hwnd": str(hwnd or ""),
        }
    )
    return obs


def _a11y_hint(window: str) -> tuple[str, int, str]:
    """Resolve a window query to (title_hint, pid, hwnd) for AT-SPI scoping."""
    window = (window or "").strip()
    if not window:
        return "", 0, ""
    target = _pick_window(window)
    if not target:
        return "", 0, ""
    return str(target.get("title") or ""), int(target.get("pid") or 0), str(target.get("hwnd") or "")


def _a11y_cache_matches(window: str) -> bool:
    """Whether the cached observation can answer a query for `window`."""
    query = str(_A11Y_CACHE.get("query") or "")
    window = (window or "").strip()
    if not window:
        return True
    if not query:
        hint = str(_A11Y_CACHE.get("hint") or "").casefold()
        if not hint:
            return True
        title, _pid, hwnd = _a11y_hint(window)
        if hwnd and _A11Y_CACHE.get("hwnd") and hwnd == _A11Y_CACHE.get("hwnd"):
            return True
        title_l = (title or window).casefold()
        return bool(title_l) and (title_l == hint or title_l in hint or hint in title_l)
    if query.casefold() == window.casefold():
        return True
    title, _pid, hwnd = _a11y_hint(window)
    if hwnd and _A11Y_CACHE.get("hwnd") and hwnd == _A11Y_CACHE.get("hwnd"):
        return True
    hint = str(_A11Y_CACHE.get("hint") or "").casefold()
    title_l = (title or window).casefold()
    return bool(hint and title_l) and (title_l == hint or title_l in hint or hint in title_l)


def _a11y_observe_target(
    window: str = "",
    max_items: int = 800,
    timeout: float = 4.0,
    fresh: bool = True,
    all_if_active_missing: bool = False,
):
    """Observe a window (or the active window; optionally all apps)."""
    _a11y_require()
    window = (window or "").strip()
    if not fresh:
        cached = _A11Y_CACHE.get("obs")
        if (
            cached is not None
            and time.monotonic() - float(_A11Y_CACHE.get("at") or 0.0) <= 0.8
            and _a11y_cache_matches(window)
        ):
            return cached
    if window:
        title_hint, pid, hwnd = _a11y_hint(window)
        if not title_hint:
            title_hint = window
        return _a11y_observe(window, max_items, timeout, title_hint=title_hint, pid=pid, hwnd=hwnd)
    active = _active_window()
    if active and active.get("title"):
        title = str(active["title"])
        hwnd = str(active.get("hwnd") or "")
        obs = _a11y_observe(
            "", max_items, timeout, title_hint=title, pid=int(active.get("pid") or 0), hwnd=hwnd
        )
        if obs.ok or not all_if_active_missing:
            return obs
        if not obs.degraded.startswith(("atspi_window_not_found", "atspi_empty_tree")):
            return obs
    return _a11y_observe("", max_items, timeout, title_hint="", pid=0, hwnd="")


def _a11y_refresh(element):
    """Re-observe the element's app and return the same node if it still exists."""
    try:
        obs = _a11y_observe(
            "",
            1000,
            3.0,
            title_hint=element.frame_name or "",
            pid=element.pid,
            hwnd=str(_A11Y_CACHE.get("hwnd") or ""),
        )
    except Exception:
        return element
    if getattr(obs, "ok", False):
        for candidate in obs.elements:
            if candidate.bus == element.bus and candidate.path == element.path:
                return candidate
    return element


def _a11y_obs_refusal(obs) -> str | None:
    """Return an explanation when the observation failed with a non-refusal reason."""
    detail = getattr(obs, "degraded", "") or "AT-SPI observation failed"
    if detail.startswith("atspi_unavailable"):
        detail = detail.split(":", 1)[1].strip() if ":" in detail else detail
        raise _atspi.AtspiUnavailable(detail)
    if detail.startswith("atspi_window_not_found"):
        reason = detail.split(":", 1)[1].strip() if ":" in detail else detail
        return (
            f"no AT-SPI application matches the requested window ({reason}). "
            "The app may not expose accessibility (GTK/Qt need their AT-SPI bridge; "
            "NO_AT_BRIDGE must not be set); use explore to see what is registered"
        )
    if detail.startswith("atspi_empty_tree"):
        reason = detail.split(":", 1)[1].strip() if ":" in detail else detail
        return (
            f"the AT-SPI application exposed no accessible nodes ({reason}). "
            "Wait for the app to finish loading and try again, or use pixel tools"
        )
    return detail


def _a11y_not_found(obs, target: str, control_type: str = "") -> str:
    extra = f" with control_type={control_type!r}" if control_type else ""
    hidden = []
    try:
        hidden = _atspi.find_matches(obs, target, control_type, visible_only=False, max_results=5)
    except Exception:
        hidden = []
    if hidden and any(not e.showing for e in hidden):
        names = ", ".join(_element_label(e) for e in hidden)
        return (
            f"no showing element matches {target!r}{extra}; hidden/offscreen matches: "
            f"{names}. Call scroll_into_view or ui_tree to inspect them"
        )
    sample = ", ".join(_element_label(e) for e in obs.elements[:8])
    return (
        f"no accessible element matches {target!r}{extra} in the accessibility tree "
        f"({len(obs.elements)} elements; first: {sample or '(none)'}). Call ui_tree, "
        "find_elements or explore to list what is there"
    )


def _a11y_resolve(target: str, window: str = "", control_type: str = ""):
    """Resolve an eN id from the cached observation or an accessible name.

    Raises AtspiGone for stale ids (turned into REFUSED[stale_target] by _safe).
    Returns (element | None, error message).
    """
    _a11y_require()
    target = (target or "").strip()
    if not target:
        return None, "empty element target"
    cached = _A11Y_CACHE.get("obs")
    if _atspi.re_id(target.casefold()):
        if cached is None:
            raise _atspi.AtspiGone(
                f"stale_target: no accessibility observation is cached; call explore, "
                f"snapshot, ui_tree or find_elements first to get ids (cannot resolve {target!r})"
            )
        if (window or "").strip() and not _a11y_cache_matches(window):
            wanted = _a11y_hint(window)[0] or window
            raise _atspi.AtspiGone(
                f"stale_target: {target} belongs to the cached observation for "
                f"{_A11Y_CACHE.get('hint') or '(active window)'!r}, not {wanted!r}; "
                "call explore/ui_tree/snapshot for the requested window first"
            )
        element = _atspi.select_target(cached, target)
        return element, ""  # type: ignore[return-value]
    obs = _a11y_observe_target(window, max_items=900, fresh=True)
    if not obs.ok:
        return None, _a11y_obs_refusal(obs) or "AT-SPI observation failed"
    element = _atspi.select_target(obs, target, control_type=control_type)
    if element is None:
        return None, _a11y_not_found(obs, target, control_type)
    return element, ""


def _element_label(element) -> str:
    name = f" {element.name!r}" if element.name else ""
    return f"{element.id} ({element.role}{name})"


def _element_center(element) -> tuple[int, int] | None:
    bounds = element.bounds
    if not bounds:
        return None
    x, y, w, h = (int(v) for v in bounds)
    if w <= 0 or h <= 0:
        return None
    return x + w // 2, y + h // 2


def _focus_element_window(element) -> tuple[bool, str]:
    """Bring the element's window forward, falling back to AT-SPI GrabFocus."""
    if element.frame_name:
        try:
            ok, message = _focus_window(element.frame_name)
            if ok:
                return True, message
        except Exception:
            pass
    try:
        return _atspi.grab_focus(element)
    except Exception as exc:  # noqa: BLE001
        return False, f"could not focus {element.frame_name or 'window'}: {exc}"


def _click_screen(sx: int, sy: int, button: str = "left", clicks: int = 1,
                  mods: list[str] | None = None) -> None:
    """Click screen pixels through the active backend (modifiers held/released)."""
    _warp_pointer(int(sx), int(sy), 0.08)
    time.sleep(0.05)
    mods = list(mods or [])
    try:
        for key in mods:
            _key_down_name(key)
            time.sleep(0.03)
        for index in range(max(1, min(int(clicks), 3))):
            _button_press(button)
            time.sleep(0.05)
            _button_release(button)
            if index + 1 < clicks:
                time.sleep(0.08)
    finally:
        _release_keys(mods)


def _a11y_ensure_visible(element):
    """Scroll an element into view when it is not showing or has no bounds."""
    if element.showing and _element_center(element) is not None:
        return element, True, ""
    try:
        ok, message = _atspi.scroll_to(element)
    except Exception as exc:  # noqa: BLE001
        ok, message = False, str(exc)
    time.sleep(0.25)
    refreshed = _a11y_refresh(element)
    if refreshed.showing and _element_center(refreshed) is not None:
        return refreshed, True, message if ok else ""
    return refreshed, False, message or f"{_element_label(refreshed)} is not showing"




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

# --------------------------------------------------------------------------
# Element-based tools (AT-SPI2 accessibility tree)
# --------------------------------------------------------------------------


def _a11y_fallback_hint() -> str:
    return (
        "Pixel tools still work: screenshot with click/drag/scroll/move, find_text/"
        "click_text (OCR), list_windows/explore/window_action. Check AT-SPI readiness "
        "with runtime_status or Computer-Use.sh --doctor (needs a D-Bus session bus "
        "and an at-spi2-core accessibility bus)."
    )


def _is_password_element(element) -> bool:
    return "password" in (element.role or "").casefold()


def _activate_item(item) -> str:
    """Activate a menu/list/radio item through its action or a center click."""
    if item.actions:
        try:
            ok, _message = _atspi.do_action(item, _atspi.primary_action_index(item))
            if ok:
                time.sleep(0.2)
                return "AT-SPI action"
        except Exception:
            pass
    center = _element_center(item)
    if center is not None and item.showing:
        _click_screen(*center, button="left", clicks=1)
        time.sleep(0.2)
        return f"click at {center}"
    return ""


@mcp.tool()
@_safe
def ui_tree(title: str = "", max_items: int = 140) -> str:
    """Dump accessible controls with eN ids for a window (AT-SPI2 accessibility tree).

    title is a window title substring or "hwnd:<id>"; empty uses the active window.
    Each line has the eN id, role, name, bounds, value, state, advertised actions and
    child count. Use the eN ids with click_element/invoke_element/set_element_text/
    read_element/get_element_state, or accessible names directly. The ids belong to
    this observation; a renumbered tree makes old ids stale (REFUSED[stale_target]).
    """
    title = (title or "").strip()
    max_items = max(1, min(int(max_items), 2000))
    try:
        obs = _a11y_observe_target(title, max_items=max_items, fresh=True)
    except _AtspiUnavailableFallback as exc:
        return f"ui_tree: accessibility unavailable: {exc}. {_a11y_fallback_hint()}"
    except Exception as exc:  # noqa: BLE001
        if _atspi is not None and isinstance(exc, _atspi.AtspiUnavailable):
            return f"ui_tree: accessibility unavailable: {exc}. {_a11y_fallback_hint()}"
        raise
    if not obs.ok:
        return f"ui_tree: {obs.degraded}. {_a11y_fallback_hint()}"
    apps = ", ".join(
        f"{app.get('name') or '(unnamed)'}[pid {app.get('pid', 0)}]"
        for app in (obs.apps or [])[:4]
    )
    where = f" for {title!r}" if title else ""
    header = (
        f"ui_tree{where}: {len(obs.elements)} element(s) in {obs.elapsed_ms}ms"
        + (f" from {apps}" if apps else "")
        + "; use these eN ids with click_element/invoke_element/set_element_text/"
        "read_element"
    )
    return header + "\n" + obs.tree_text(max_items)


@mcp.tool()
@_safe
def find_elements(
    query: str = "", window: str = "", control_type: str = "", limit: int = 20
) -> str:
    """Search a window's AT-SPI accessibility tree by name, description, value or role.

    query matches a name/description/value substring (case-insensitive), or an eN id
    to check it still exists. control_type filters by role (e.g. "push button",
    "text", "check box", "menu item"). window scopes to a window title substring.
    Returns eN ids, roles, names, bounds, states and actions for the best matches
    (exact names and actionable controls first). Showing controls are preferred;
    hidden matches are included when nothing is showing.
    """
    query = (query or "").strip()
    control_type = (control_type or "").strip()
    window = (window or "").strip()
    limit = max(1, min(int(limit), 100))
    try:
        obs = _a11y_observe_target(window, max_items=1000, fresh=True)
    except _AtspiUnavailableFallback as exc:
        return f"find_elements: accessibility unavailable: {exc}. {_a11y_fallback_hint()}"
    except Exception as exc:  # noqa: BLE001
        if _atspi is not None and isinstance(exc, _atspi.AtspiUnavailable):
            return f"find_elements: accessibility unavailable: {exc}. {_a11y_fallback_hint()}"
        raise
    if not obs.ok:
        return f"find_elements: {obs.degraded}. {_a11y_fallback_hint()}"
    matches = _atspi.find_matches(
        obs, query, control_type, window="", visible_only=True, max_results=limit
    )
    hidden_note = ""
    if not matches:
        matches = _atspi.find_matches(
            obs, query, control_type, window="", visible_only=False, max_results=limit
        )
        if matches:
            hidden_note = " (hidden/offscreen; use scroll_into_view or click_element)"
    if not matches:
        return (
            f"find_elements: no accessible element matches query={query!r}"
            + (f" control_type={control_type!r}" if control_type else "")
            + f" in {len(obs.elements)} element(s)"
            + (f" of window {window!r}" if window else "")
            + "; call ui_tree/explore to list roles and names"
        )
    lines = [
        f"find_elements: {len(matches)} match(es) for query={query!r}"
        + (f" control_type={control_type!r}" if control_type else "")
        + f" ({len(obs.elements)} elements observed){hidden_note}"
    ]
    for element in matches:
        lines.append(
            f"  {element.id:<5} {element.role:<16} {element.name!r}"
            + (f" desc={element.description!r}" if element.description else "")
            + (f" bounds={element.bounds}" if element.bounds else "")
            + f" state=[{'showing' if element.showing else 'hidden'},"
            f"{'enabled' if element.enabled else 'disabled'}]"
            + (f" actions=[{','.join(element.actions[:4])}]" if element.actions else "")
        )
    return "\n".join(lines)


@mcp.tool()
@_safe
def drag_element(
    source: str,
    destination: str,
    window: str = "",
    duration: float = 0.6,
    button: str = "left",
) -> str:
    """Drag from one accessible element to another in the same window.

    source/destination are eN ids from explore/snapshot/ui_tree or accessible names.
    Uses each control's live center, focuses their window first, and always releases
    the mouse button even when the drag raises. On native Wayland this needs dotool
    (REFUSED[wayland_hold_unavailable] otherwise).
    """
    source_el, error = _a11y_resolve(source, window)
    if source_el is None:
        return f"failed: source {error}"
    dest_el, error = _a11y_resolve(destination, window)
    if dest_el is None:
        return f"failed: destination {error}"
    if source_el.bus != dest_el.bus or source_el.frame_path != dest_el.frame_path:
        return "failed: source and destination must belong to the same window"
    if source_el.path == dest_el.path:
        return "failed: source and destination are the same element"
    button = button if button in {"left", "right", "middle"} else "left"
    duration = max(0.1, min(float(duration), 3.0))
    if _input_backend() == "wayland":
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        if not _wayland.pointer_hold_supported():
            raise _wayland.WaylandError(
                "wayland_hold_unavailable",
                "native Wayland dragging needs dotool (ydotool cannot hold a button "
                "across moves); install dotool or use click_element/press_keys instead",
            )
    source_el, visible, note = _a11y_ensure_visible(source_el)
    if not visible:
        return f"failed: source {_element_label(source_el)} is not visible ({note})"
    dest_el, visible, note = _a11y_ensure_visible(dest_el)
    if not visible:
        return f"failed: destination {_element_label(dest_el)} is not visible ({note})"
    ok, message = _focus_element_window(source_el)
    if not ok:
        return f"failed: {message}"
    sxy, dxy = _element_center(source_el), _element_center(dest_el)
    if sxy is None or dxy is None:
        return "failed: an element has no screen bounds to drag from/to"
    start = _receipt_start()
    _warp_pointer(*sxy, 0.15)
    time.sleep(0.05)
    _HELD_MOUSE.add(button)
    _arm_hold()
    try:
        _button_press(button)
        time.sleep(0.1)
        _warp_pointer(*dxy, duration)
        time.sleep(0.1)
    finally:
        try:
            _button_release(button)
        finally:
            _HELD_MOUSE.discard(button)
            if not (_HELD_KEYS or _HELD_MOUSE):
                _disarm_hold()
    time.sleep(0.25)
    message = (
        f"dragged {_element_label(source_el)} at {sxy} -> {_element_label(dest_el)} at {dxy}"
    )
    receipt = _receipt_finish(start)
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def click_element(
    target: str,
    window: str = "",
    button: str = "left",
    clicks: int = 1,
    modifiers: str = "",
) -> str:
    """Click the center of an accessible element (AT-SPI id eN or accessible name).

    Focuses the element's window, scrolls it into view when needed, clicks its live
    bounds center through the active input backend with optional modifiers, then
    returns a changed-pixels receipt. On native Wayland click modifiers need dotool
    or ydotool (REFUSED[wayland_hold_unavailable] with wtype).
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    button = button if button in {"left", "right", "middle"} else "left"
    clicks = max(1, min(int(clicks), 3))
    mods, error = _parse_modifiers(modifiers)
    if error:
        return f"failed: {error}"
    if _input_backend() == "wayland" and mods:
        if _wayland is None:
            raise _DesktopUnavailable("Wayland input helpers are not available")
        if _wayland.keyboard_tool() not in {"dotool", "ydotool"}:
            raise _wayland.WaylandError(
                "wayland_hold_unavailable",
                "modified element clicks need dotool or ydotool; wtype cannot hold "
                "a modifier while a mouse button is clicked",
            )
    element, visible, note = _a11y_ensure_visible(element)
    if not visible:
        return f"failed: {_element_label(element)} is not visible ({note})"
    ok, message = _focus_element_window(element)
    if not ok:
        return f"failed: {message}"
    center = _element_center(element)
    if center is None:
        return f"failed: {_element_label(element)} has no screen bounds to click"
    sx, sy = center
    start = _receipt_start()
    _click_screen(sx, sy, button=button, clicks=clicks, mods=mods)
    time.sleep(0.25)
    prefix = f"{'+'.join(mods)}+" if mods else ""
    message = (
        f"{prefix}{button} clicked {_element_label(element)} x{clicks} at screen ({sx},{sy})"
    )
    receipt = _receipt_finish(start)
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def invoke_element(target: str, window: str = "") -> str:
    """Invoke an element's advertised AT-SPI action (button press, menu item, check box...).

    Preferable to click_element for buttons/menu items because it does not depend on
    pointer position or occlusion. Picks Click/Press/Activate/Toggle/Open first; if
    the element advertises no action, use click_element or press_keys instead.
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    _atspi.live_check(element)
    if not element.actions:
        return (
            f"failed: {_element_label(element)} advertises no accessibility action "
            f"(interfaces: {', '.join(sorted(element.interfaces)) or 'none'}); use "
            "click_element with its bounds or press_keys instead"
        )
    index = _atspi.primary_action_index(element)
    start = _receipt_start()
    ok, message = _atspi.do_action(element, index)
    time.sleep(0.25)
    receipt = _receipt_finish(start)
    return message + ("\n" + receipt if receipt else "")


@mcp.tool()
@_safe
def set_element_text(
    target: str,
    text: str,
    window: str = "",
    clear: bool = True,
    press_enter: bool = False,
) -> str:
    """Write text into an accessible edit control (eN id or accessible name).

    Uses AT-SPI EditableText.SetTextContents (or a numeric Value interface) without
    touching the clipboard. Password fields are refused. When a text control exposes
    no editable interface, falls back to focusing it, selecting all (clear=True),
    typing through the active input backend, and optionally pressing Enter.
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    _atspi.live_check(element)
    start = _receipt_start()
    ok, message = _atspi.set_text(element, text)
    if ok:
        if press_enter:
            _focus_element_window(element)
            _press_named_key("enter")
            message += " and pressed Enter"
        time.sleep(0.25)
        receipt = _receipt_finish(start)
        return message + ("\n" + receipt if receipt else "")
    if "password field" in message:
        return message
    if "numeric Value interface" in message:
        return message
    editable_roles = {
        "text", "entry", "paragraph", "document text", "combo box",
        "spin button", "password text",
    }
    if element.role.casefold() not in editable_roles and "Text" not in element.interfaces:
        return message
    element, visible, note = _a11y_ensure_visible(element)
    if not visible:
        return message + f"; fallback click unavailable: {note}"
    ok_focus, focus_message = _focus_element_window(element)
    if not ok_focus:
        return message + f"; fallback click unavailable: {focus_message}"
    center = _element_center(element)
    if center is None:
        return message + "; fallback click unavailable: element has no bounds"
    _click_screen(*center, button="left", clicks=1)
    if clear:
        try:
            _hotkey(["ctrl", "a"])
        except Exception:
            pass
    _type_text_impl(text, False, "auto")
    if press_enter:
        _press_named_key("enter")
    time.sleep(0.25)
    preview = (text[:60] + "...") if len(text) > 60 else text
    receipt = _receipt_finish(start)
    return (
        f"set text on {_element_label(element)} to {preview!r} via click + synthetic "
        "typing (no EditableText interface)" + ("\n" + receipt if receipt else "")
    )


@mcp.tool()
@_safe
def read_element(target: str, window: str = "") -> str:
    """Read an accessible element's fresh role, name, value, states, actions and bounds.

    target is an eN id or accessible name. Values of password fields are never
    returned (value_redacted=true). Shows the live text of entries, labels, list
    rows and documents without a screenshot.
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    info = _atspi.read_element(element)
    fresh = info.pop("element")
    payload = {
        "id": fresh.id,
        "role": info.get("role"),
        "name": info.get("name"),
        "description": info.get("description", ""),
        "value": None if info.get("value_redacted") else info.get("value"),
        "value_redacted": bool(info.get("value_redacted")),
        "states": info.get("states", []),
        "actions": info.get("actions", []),
        "bounds": list(info["bounds"]) if info.get("bounds") else None,
        "interfaces": info.get("interfaces", []),
        "window": fresh.frame_name,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


@mcp.tool()
@_safe
def scroll_into_view(target: str, window: str = "") -> str:
    """Scroll a list/tree/grid/scroll pane so an accessible element becomes visible.

    target is an eN id or accessible name. Uses AT-SPI Component.ScrollTo. If the
    element already has showing state (or visible bounds), reports that it is
    already visible.
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    _atspi.live_check(element)
    if element.showing and element.bounds:
        bx, by, bw, bh = element.bounds
        return f"{_element_label(element)} is already visible at ({bx},{by},{bw},{bh})"
    ok, message = _atspi.scroll_to(element)
    if not ok:
        return message if message.startswith("failed:") else f"failed: {message}"
    time.sleep(0.3)
    fresh = _a11y_refresh(element)
    bounds = fresh.bounds
    where = f" at {bounds}" if bounds else ""
    return f"scrolled {_element_label(fresh)} into view{where}; showing={bool(fresh.showing)}"


@mcp.tool()
@_safe
def get_element_state(target: str, window: str = "") -> str:
    """Read an accessible element's enabled/visible/focused/checked/selected/expanded state.

    Returns JSON (element, role, name, states, value, actions, bounds and convenience
    booleans enabled/showing/visible/focused/checked/selected/pressed/expanded/
    editable/checkable). Cheaper than a screenshot to verify a checkbox, radio, tab
    or combo changed. Works on eN ids or accessible names.
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    info = _atspi.read_element(element)
    fresh = info.pop("element")
    states = set(info.get("states") or [])
    role_l = str(info.get("role") or "").casefold()
    # GTK3 check boxes expose role "check box" without the AT-SPI checkable
    # state, so the role implies checkability as well.
    checkable = "checkable" in states or role_l in {
        "check box", "radio button", "toggle button",
        "check menu item", "radio menu item",
    }
    state = {
        "element": fresh.id,
        "role": info.get("role"),
        "name": info.get("name"),
        "window": fresh.frame_name,
        "bounds": list(info["bounds"]) if info.get("bounds") else None,
        "states": sorted(states),
        "enabled": bool(states & {"enabled", "sensitive"}),
        "showing": bool(states & {"showing", "visible"}),
        "visible": "visible" in states,
        "focused": "focused" in states,
        "checked": ("checked" in states) if checkable else None,
        "selected": ("selected" in states) if ("selectable" in states or "selected" in states) else None,
        "pressed": ("pressed" in states) if (checkable or "pressed" in states) else None,
        "expanded": (("expanded" in states) if "expanded" in states
                     else ("collapsed" in states) if "collapsed" in states
                     else None) if (states & {"expandable", "expanded", "collapsed"}) else None,
        "editable": "editable" in states,
        "checkable": checkable,
        "actions": info.get("actions", []),
        "value": None if info.get("value_redacted") else info.get("value"),
        "value_redacted": bool(info.get("value_redacted")),
    }
    return json.dumps(state, indent=2, ensure_ascii=False)


@mcp.tool()
@_safe
def select_element(target: str, item_text: str, window: str = "") -> str:
    """Choose an item in an accessible combo box, list, tree, tab strip or radio group.

    target is the container's eN id or accessible name; item_text is the item's
    label (exact first, then substring). Strategy: select an already-present child
    through AT-SPI Selection, activate a showing matching child/item, or open the
    control with its advertised action and activate the matching item in the
    refreshed tree; falls back to clicking the matching item's center.
    """
    container, error = _a11y_resolve(target, window)
    if container is None:
        return f"failed: {error}"
    item_text = (item_text or "").strip()
    if not item_text:
        return "item_text must not be empty"
    _atspi.live_check(container)
    observed = _A11Y_CACHE.get("obs")
    needle = item_text.casefold()
    item_roles = {
        "menu item", "check menu item", "radio menu item", "list item", "tree item",
        "table cell", "radio button", "tab", "page tab", "check box",
    }

    def _label_matches(candidate) -> bool:
        labels = [candidate.name or "", candidate.value or "", candidate.description or ""]
        exact = any(label.strip().casefold() == needle for label in labels)
        if exact:
            return True
        return any(needle in label.casefold() for label in labels if label)

    def _children_of(element, obs):
        if obs is None:
            return []
        return [
            e for e in obs.elements
            if e.parent_path == element.path and e.bus == element.bus
        ]

    def _prefer_item(elements):
        return sorted(
            elements,
            key=lambda e: (
                0 if (e.name or "").strip().casefold() == needle else 1,
                0 if e.role.casefold() in item_roles else 1,
                0 if e.showing else 1,
                0 if e.has_action else 1,
                e.index,
            ),
        )

    # 1) Already-present children selected through the Selection interface.
    children = _children_of(container, observed)
    child_matches = [c for c in children if _label_matches(c)]
    if child_matches and "Selection" in container.interfaces:
        child = _prefer_item(child_matches)[0]
        paths = [c.path for c in children]
        try:
            child_index = paths.index(child.path)
        except ValueError:
            child_index = -1
        if child_index >= 0 and _atspi.selection_select_child(container, child_index):
            time.sleep(0.2)
            return (
                f"selected {child.name!r} ({child.role}) in {_element_label(container)} "
                "via AT-SPI Selection"
            )

    # 2) A showing matching child that can be activated directly.
    if child_matches:
        showing = next((c for c in _prefer_item(child_matches) if c.showing), None)
        if showing is not None:
            used = _activate_item(showing)
            if used:
                return (
                    f"selected {showing.name!r} ({showing.role}) in "
                    f"{_element_label(container)} via {used}"
                )

    # 3) Open the container (combo box / menu button), re-observe the app, activate item.
    opened = False
    if container.actions:
        ok, _message = _atspi.do_action(container, _atspi.primary_action_index(container))
        opened = bool(ok)
        if opened:
            time.sleep(0.35)
    if opened:
        obs2 = None
        try:
            obs2 = _a11y_observe(
                "", 1200, 3.0, title_hint="", pid=int(container.pid or 0),
                hwnd=str(_A11Y_CACHE.get("hwnd") or ""),
            )
        except Exception:
            obs2 = None
        if obs2 is not None and obs2.ok:
            matches = _atspi.find_matches(obs2, item_text, "", visible_only=False, max_results=20)
            role_matches = [m for m in matches if m.role.casefold() in item_roles]
            for candidate in _prefer_item(role_matches or matches):
                if candidate.path == container.path and candidate.bus == container.bus:
                    continue
                used = _activate_item(candidate)
                if used:
                    return (
                        f"selected {candidate.name!r} ({candidate.role}) in "
                        f"{_element_label(container)} via {used} after opening it"
                    )

    # 4) Matching item elsewhere in the cached observation (same app popup/menu).
    if observed is not None and getattr(observed, "ok", False):
        matches = _atspi.find_matches(observed, item_text, "", visible_only=False, max_results=20)
        for candidate in _prefer_item([m for m in matches if m.role.casefold() in item_roles]):
            if candidate.bus != container.bus or candidate.path == container.path:
                continue
            used = _activate_item(candidate)
            if used:
                return (
                    f"selected {candidate.name!r} ({candidate.role}) in "
                    f"{_element_label(container)} via {used}"
                )
    return (
        f"failed: could not select {item_text!r} in {_element_label(container)}"
        + (
            " (opened the control but no matching item appeared)"
            if opened
            else " (no matching child or item found; call ui_tree to inspect)"
        )
    )


@mcp.tool()
@_safe
def read_table(
    target: str = "",
    window: str = "",
    max_rows: int = 50,
    offset: int = 0,
    format: str = "tsv",
) -> str:
    """Extract rows from an accessible table/grid/tree as TSV or JSON (AT-SPI Table).

    target is a table element's eN id or accessible name; empty picks the first
    element exposing the Table interface in the window (or active window). max_rows
    caps output rows, offset skips leading rows. format: tsv (default) or json.
    Cells are read through AT-SPI Table.GetAccessibleAt and Text.GetText.
    """
    fmt = (format or "tsv").strip().lower()
    if fmt not in {"tsv", "json"}:
        return "format must be tsv or json"
    max_rows = max(1, min(int(max_rows), 500))
    offset = max(0, int(offset))
    container = None
    if (target or "").strip():
        container, error = _a11y_resolve(target, window)
        if container is None:
            return f"failed: {error}"
    else:
        obs = _a11y_observe_target(window, max_items=900, fresh=True)
        if not obs.ok:
            refusal = _a11y_obs_refusal(obs)
            return f"failed: {refusal or 'AT-SPI observation failed'}"
        table_roles = {"table", "tree table", "grid", "tree", "list", "list box"}
        candidates = [
            e for e in obs.elements
            if "Table" in e.interfaces or e.role.casefold() in table_roles
        ]
        container = next(
            (e for e in candidates if "Table" in e.interfaces and e.showing), None
        )
        if container is None:
            container = next((e for e in candidates if "Table" in e.interfaces), None)
        if container is None:
            return (
                f"read_table: no accessible Table/Grid/List in "
                f"{window or 'the active window'}; call ui_tree/explore to see roles, "
                "or pass target=<element>"
            )
    try:
        info = _atspi.table_info(container)
    except Exception as exc:  # noqa: BLE001
        return (
            f"failed: {_element_label(container)} does not expose an accessible Table "
            f"({exc}); use ui_tree/read_element on its rows instead"
        )
    rows, cols = int(info.get("rows", 0)), int(info.get("cols", 0))
    start = min(offset, rows)
    end = min(rows, start + max_rows)
    grid: list[list[str]] = []
    for row in range(start, end):
        cells: list[str] = []
        for col in range(cols):
            cell = _atspi.table_cell(container, row, col)
            text = _atspi.cell_text(cell) if cell is not None else ""
            text = re.sub(r"\s+", " ", str(text or "")).strip()
            cells.append(text)
        grid.append(cells)
    label = (
        f"{_element_label(container)} in {container.frame_name!r}"
        if container.frame_name
        else _element_label(container)
    )
    header = (
        f"{label}: {rows} row(s) x {cols} column(s)"
        + (f", showing rows {start + 1}-{end}" if end > start else ", no rows in range")
    )
    if fmt == "json":
        return json.dumps(
            {"table": label, "rows": rows, "columns": cols, "offset": start, "data": grid},
            indent=2,
            ensure_ascii=False,
        )
    lines = [header]
    if not grid:
        lines.append("(no rows)")
    for cells in grid:
        lines.append("\t".join(cells))
    return "\n".join(lines)


@mcp.tool()
@_safe
def menu(path: str, window: str = "") -> str:
    """Navigate a menu bar by path, e.g. "File > Save As" (AT-SPI menu items).

    Each segment is matched by exact/prefix/substring accessible name among showing
    menu/menu-item controls. Intermediate segments are opened with their advertised
    action (Click/Press), then the app's tree is re-observed for the next level; the
    last segment is activated. Use click_element/invoke_element when the menu item
    is already visible in ui_tree.
    """
    segments = [
        part.strip() for part in re.split(r"\s*(?:>|->|\|)\s*", path or "") if part.strip()
    ]
    if not segments:
        return "path must not be empty"
    window = (window or "").strip()
    activated: list[str] = []
    app_pid = 0
    menu_roles = {"menu", "menu item", "check menu item", "radio menu item", "menu bar"}
    for segment in segments:
        if app_pid:
            try:
                obs = _a11y_observe(
                    "", 1200, 3.0, title_hint="", pid=app_pid,
                    hwnd=str(_A11Y_CACHE.get("hwnd") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                return f"failed: {type(exc).__name__}: {exc}"
        else:
            try:
                obs = _a11y_observe_target(window, max_items=1200, timeout=3.0, fresh=True)
            except _AtspiUnavailableFallback as exc:
                return f"failed: accessibility unavailable: {exc}"
            except Exception as exc:  # noqa: BLE001
                if _atspi is not None and isinstance(exc, _atspi.AtspiUnavailable):
                    return f"failed: accessibility unavailable: {exc}"
                raise
        if not obs.ok:
            refusal = _a11y_obs_refusal(obs)
            where = f" after {' > '.join(activated)}" if activated else ""
            return f"failed: no menu item {segment!r}{where}: {refusal or obs.degraded}"
        needle = segment.casefold()
        matches = [
            e for e in obs.elements
            if e.name and needle in e.name.casefold()
            and (e.role.casefold() in menu_roles or e.actions)
        ]
        if not matches:
            matches = _atspi.find_matches(obs, segment, "", visible_only=False, max_results=8)

        def score(e):
            name_l = e.name.strip().casefold()
            return (
                0 if name_l == needle else 1 if name_l.startswith(needle) else 2 if needle in name_l else 3,
                0 if e.role.casefold() in menu_roles else 1,
                0 if e.actions else 1,
                0 if e.showing else 1,
                e.index,
            )

        if not matches:
            where = f" after {' > '.join(activated)}" if activated else ""
            return (
                f"failed: no menu item {segment!r}{where} in "
                f"{obs.window or window or 'the active window'!r}; call ui_tree to see menus"
            )
        matches.sort(key=score)
        choice = matches[0]
        _atspi.live_check(choice)
        if not activated:
            app_pid = int(choice.pid or 0)
        if not choice.actions:
            center = _element_center(choice)
            if center is None or not choice.showing:
                return f"failed: found menu item {choice.name!r} but it advertises no action"
            _click_screen(*center, button="left", clicks=1)
            activated.append(choice.name or segment)
            time.sleep(0.35)
            continue
        ok, message = _atspi.do_action(choice, _atspi.primary_action_index(choice))
        if not ok:
            return message if message.startswith("failed:") else f"failed: {message}"
        activated.append(choice.name or segment)
        time.sleep(0.35)
    return f"menu: {' > '.join(activated)} (activated via AT-SPI actions)"


@mcp.tool()
@_safe
def file_dialog(
    path: str, action: str = "open", window: str = "", confirm: bool = True
) -> str:
    """Fill and confirm a standard Open/Save/Select-Folder dialog through AT-SPI.

    Finds a showing editable text field (role text/entry/combo box or EditableText)
    in the dialog, sets the path via EditableText.SetTextContents (no clipboard),
    then confirms with the dialog's Open/Save/Select/OK button action or Enter.
    Set confirm=False to only fill the box. window selects the dialog title
    substring; empty checks the active window then dialog-like windows.
    """
    action = (action or "open").strip().lower()
    if action not in {"open", "save", "select_folder"}:
        return "action must be open, save or select_folder"
    if not (path or "").strip():
        return "path must not be empty"
    value = path.strip().strip('"')
    window = (window or "").strip()
    candidates: list[str] = []
    if window:
        candidates = [window]
    else:
        active = _active_window()
        if active and active.get("title"):
            candidates.append(str(active["title"]))
        try:
            for entry in _list_windows():
                title = str(entry.get("title") or "").strip()
                if not title or title in candidates:
                    continue
                low = title.casefold()
                if any(
                    word in low
                    for word in ("open", "save", "select", "choose", "browse", "folder", "file")
                ):
                    candidates.append(title)
                if len(candidates) >= 8:
                    break
        except Exception:
            pass
    if not candidates:
        return "failed: no file dialog found (pass window=<dialog title>)"
    wanted = {
        "open": ("open", "ok", "confirm", "choose", "select"),
        "save": ("save", "ok", "confirm"),
        "select_folder": ("select", "choose", "open", "ok", "confirm"),
    }[action]

    def button_rank(e):
        name_l = (e.name or "").strip().casefold()
        if name_l in wanted:
            rank = 0
        elif any(word in name_l for word in wanted):
            rank = 1
        else:
            rank = 2
        return (rank, 0 if e.actions else 1, e.index)

    chosen = None
    reasons: list[str] = []
    for title in candidates[:8]:
        try:
            obs = _a11y_observe_target(title, max_items=500, timeout=3.0, fresh=True)
        except Exception as exc:  # noqa: BLE001
            reasons.append(f"{title!r}: {type(exc).__name__}: {exc}")
            continue
        if not obs.ok:
            reasons.append(f"{title!r}: {obs.degraded}")
            continue
        edits = []
        buttons = []
        for element in obs.elements:
            role_l = element.role.casefold()
            if (
                element.showing
                and not _is_password_element(element)
                and ("EditableText" in element.interfaces or role_l in {"text", "entry", "combo box"})
            ):
                edits.append(element)
            if element.showing and role_l in {"push button", "button", "toggle button"}:
                buttons.append(element)
        if not edits:
            reasons.append(f"{title!r}: no editable file-name field found")
            continue

        def edit_rank(e):
            name_l = (e.name or "").casefold()
            desc_l = (e.description or "").casefold()
            hints = ("file name", "filename", "name:", "name", "location", "folder", "path")
            named = any(h in name_l or h in desc_l for h in hints)
            return (
                0 if named else 1,
                0 if e.role.casefold() in {"text", "entry"} else 1,
                e.index,
            )

        file_edit = min(edits, key=edit_rank)
        buttons.sort(key=button_rank)
        best_button = buttons[0] if buttons and button_rank(buttons[0])[0] <= 1 else None
        dialog_like = any(
            word in title.casefold()
            for word in ("open", "save", "select", "choose", "browse", "folder", "file")
        )
        score = (
            (2 if best_button is not None else 0)
            + (2 if file_edit is not None else 0)
            + (1 if dialog_like else 0)
        )
        if chosen is None or score > chosen[0]:
            chosen = (score, obs, file_edit, best_button, title)
        if score >= 4 and dialog_like:
            break
    if chosen is None:
        return (
            "failed: no accessible file dialog found ("
            + "; ".join(reasons[:3] or ["no dialog-like window"])
            + "); pass window=<exact title>"
        )
    _score, obs, file_edit, button, title = chosen
    ok, message = _atspi.set_text(file_edit, value)
    used = "EditableText/Value"
    if not ok:
        center = _element_center(file_edit)
        if center is None or not file_edit.showing:
            return f"failed: could not set the file-name field in {title!r}: {message}"
        _click_screen(*center, button="left", clicks=1)
        _hotkey(["ctrl", "a"])
        _type_text_impl(value, False, "auto")
        used = "click + typing"
    time.sleep(0.25)
    if not confirm:
        return f"filled {title!r} file field with {value!r} via {used} (not confirmed)"
    if button is not None and button.actions:
        ok, _button_message = _atspi.do_action(
            button, _atspi.primary_action_index(button)
        )
        if ok:
            used += f" + {button.name!r} action"
        else:
            _press_named_key("enter")
            used += " + Enter"
    else:
        _press_named_key("enter")
        used += " + Enter"
    time.sleep(0.35)
    return f"file_dialog: filled {value!r} in {title!r} via {used}"


def _flash_rect_linux(left: int, top: int, width: int, height: int, ms: int = 900) -> bool:
    """Draw a temporary topmost red border around a screen rectangle (Tk)."""
    if _input_backend() == "wayland" and not _x11_display_env():
        return False
    try:
        import tkinter as tk
    except Exception:
        return False
    try:
        root = tk.Tk()
    except Exception:
        return False
    width, height = max(8, int(width)), max(8, int(height))
    try:
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", "#010203")
        except Exception:
            pass
        root.configure(bg="#010203")
        root.geometry(f"{width}x{height}+{int(left)}+{int(top)}")
        canvas = tk.Canvas(root, bg="#010203", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        canvas.create_rectangle(
            1, 1, width - 2, height - 2, outline="#ff2d2d", width=4
        )
        root.after(max(200, int(ms)), root.destroy)
        root.mainloop()
        return True
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        return False


@mcp.tool()
@_safe
def highlight_element(target: str, window: str = "", ms: int = 900) -> str:
    """Flash a temporary red border around an accessible element for visual confirmation.

    target is an eN id or accessible name. Draws a topmost border around the
    element's live bounds through Tk when an X display is available; otherwise
    reports the bounds and suggests screenshot(window=...) instead.
    """
    element, error = _a11y_resolve(target, window)
    if element is None:
        return f"failed: {error}"
    _atspi.live_check(element)
    bounds = element.bounds
    if not bounds:
        return f"failed: {_element_label(element)} has no screen bounds to highlight"
    left, top, width, height = (int(v) for v in bounds)
    ms = max(200, min(int(ms), 10000))
    drawn = False
    try:
        drawn = _flash_rect_linux(left, top, width, height, ms)
    except Exception:
        drawn = False
    if drawn:
        return (
            f"highlighted {_element_label(element)} at ({left},{top},{width},{height}) "
            f"for {ms}ms"
        )
    return (
        f"{_element_label(element)} is at ({left},{top},{width},{height}); overlay "
        "unavailable (needs Tk + X display): use screenshot(window=...) to view it"
    )


@mcp.tool()
@_safe
def wait_for_element(
    target: str,
    window: str = "",
    timeout: float = 10.0,
    state: str = "appear",
    must_exist: bool = False,
) -> str:
    """Wait for an accessible element to appear, close, become enabled or disabled.

    target is an accessible name (preferred while the tree changes) or an eN id
    resolved by name before polling. state="appear" (default), "close", "enabled"
    or "disabled". Polls fresh AT-SPI observations, so a successful wait leaves a
    fresh tree cache for follow-up element calls. state="close" with must_exist=True
    first waits for the element to appear.
    """
    needle = (target or "").strip()
    if not needle:
        return "target must not be empty"
    state = (state or "appear").strip().lower()
    if state not in {"appear", "close", "enabled", "disabled"}:
        return "state must be appear, close, enabled or disabled"
    timeout = max(0.2, min(float(timeout), 120.0))
    _a11y_require()
    start = time.monotonic()
    cached = _A11Y_CACHE.get("obs")
    original = None
    if _atspi.re_id(needle.casefold()) and cached is not None:
        original = cached.by_id().get(needle.casefold())
        if original is None:
            raise _atspi.AtspiGone(
                f"stale_target: {needle} is not in the cached accessibility observation; "
                "take a fresh explore/ui_tree/snapshot"
            )
    stable_name = original.name if original is not None else needle
    stable_role = original.role if original is not None else ""
    stable_path = original.path if original is not None else ""
    seen = None
    last_reason = ""
    item = None

    def _locate(obs):
        if obs is None or not obs.ok:
            return None
        if original is not None:
            for e in obs.elements:
                if (stable_path and e.path == stable_path) or (
                    e.name == stable_name and (not stable_role or e.role == stable_role)
                ):
                    return e
        return _atspi.select_target(obs, stable_name)

    while True:
        try:
            obs = _a11y_observe_target(window, max_items=900, timeout=3.0, fresh=True)
        except _AtspiUnavailableFallback as exc:
            raise _atspi.AtspiUnavailable(str(exc))
        elapsed = time.monotonic() - start
        if not obs.ok:
            last_reason = obs.degraded
            if obs.degraded.startswith("atspi_unavailable"):
                _a11y_obs_refusal(obs)
            item = None
        else:
            item = _locate(obs)
        if item is not None:
            seen = item
            where = f" in {item.frame_name!r}" if item.frame_name else ""
            label = f"{_element_label(item)} at {item.bounds}{where}"
            if state == "appear":
                return f"appeared after {elapsed:.1f}s: {label}"
            if state == "enabled" and item.enabled:
                return f"enabled after {elapsed:.1f}s: {label}"
            if state == "disabled" and not item.enabled:
                return f"disabled after {elapsed:.1f}s: {label}"
        elif state == "close":
            if seen is not None:
                return (
                    f"closed after {elapsed:.1f}s: {stable_name!r} is no longer in the "
                    "accessibility tree"
                )
            if not must_exist and obs.ok:
                return (
                    f"already closed after {elapsed:.1f}s: no accessible element "
                    f"matching {needle!r} in {window or 'the accessibility tree'} (it was "
                    "not present at the start; pass must_exist=true to require it first)"
                )
        if elapsed >= timeout:
            detail = f"; last observation: {last_reason}" if last_reason else ""
            if state == "close":
                return (
                    f"timed out after {timeout:g}s waiting for {needle!r} to close; it is "
                    f"still present{detail}"
                )
            return (
                f"timed out after {timeout:g}s waiting for {needle!r} to become {state}; "
                + (
                    f"still present (showing={item.showing}, enabled={item.enabled})"
                    if item is not None
                    else "not present"
                )
                + detail
            )
        time.sleep(0.25)



# --------------------------------------------------------------------------
# Window/explore/snapshot and wait tools
# --------------------------------------------------------------------------


def _a11y_explore_lines(
    target: dict, max_items: int = 140, want_obs: bool = False
) -> tuple[list[str], Any]:
    """Accessibility section for explore/snapshot: AT-SPI tree or a clear unavailable note."""
    max_items = max(1, min(int(max_items), 2000))
    pid = int(target.get("pid") or 0)
    title = str(target.get("title") or "")
    hwnd = str(target.get("hwnd") or "")
    if _atspi is None:
        return [f"accessibility: unavailable (AT-SPI helper import failed: {_ATSPI_IMPORT_ERROR})"], None
    if _atspi.disabled_by_env():
        return ["accessibility: unavailable (disabled by COMPUTER_USE_NO_ATSPI)"], None
    try:
        obs = _a11y_observe(
            title, max_items=max(max_items, 400), timeout=3.5,
            title_hint=title, pid=pid, hwnd=hwnd,
        )
    except Exception as exc:  # noqa: BLE001
        return [f"accessibility: unavailable ({type(exc).__name__}: {exc})"], None
    if not obs.ok:
        return [f"accessibility: unavailable ({obs.degraded})"], None
    shown = obs.tree_text(max_items)
    more = len(obs.elements) - min(len(obs.elements), max_items)
    lines = [
        f"accessibility tree (AT-SPI, {len(obs.elements)} elements, {obs.elapsed_ms}ms) "
        f"for {title!r}; use these eN ids with click_element/invoke_element/"
        f"set_element_text/read_element or accessible names:",
        shown,
    ]
    if more > 0:
        lines.append(
            f"  ... {more} more element(s) truncated; call explore(window=..., max_items=...) "
            "or ui_tree(title=...) for more"
        )
    return lines, obs


@mcp.tool()
@_safe
def explore(window: str = "", max_items: int = 600) -> str:
    """Map a window: geometry, compositor/EWMH state, AT-SPI accessibility tree, knowledge notes and OCR text.

    Observation only; never scrolls or changes anything. Includes the backend
    (xwayland/x11/wayland-native), the active AT-SPI accessibility tree with eN
    ids for element tools (up to max_items, default 600) when an accessibility bus
    is available, saved knowledge notes for the app, and OCR text when Tesseract is
    installed. Use `snapshot` when you also need pixels of this window.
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
        f"backend: {_backend_label()} (input via {_input_backend()}); "
        f"window source: {target.get('source') or 'x11'}",
    ]
    exe = target.get("exe") or _process_exe(pid)
    if exe:
        lines.append(f"app: {exe}")
    if target.get("wm_class"):
        lines.append(f"class: {target['wm_class']}")
    if pid:
        lines.append(f"pid: {pid}")
    a11y_lines, _obs = _a11y_explore_lines(target, max_items)
    lines.extend(a11y_lines)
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
    target: dict,
    max_width: int,
    ocr: bool = False,
    overlays: list[tuple[int, int, int, int, str]] | None = None,
) -> tuple[bytes | None, str]:
    """Capture a window's on-screen rectangle and return (png bytes, summary).

    overlays are (screen_x, screen_y, w, h, label) boxes drawn on the image
    (annotate=True) so eN ids from the accessibility tree are visible.
    """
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
    scale = 1.0
    if screen_w > max_width:
        height = max(1, int(round(screen_h * max_width / screen_w)))
        shot = shot.resize((max_width, height), PILImage.LANCZOS)
        scale = shot.size[0] / float(screen_w)
    if overlays:
        try:
            from PIL import ImageDraw

            draw = ImageDraw.Draw(shot)
            for bx, by, bw, bh, label in overlays:
                x0 = int(round((bx - left) * scale))
                y0 = int(round((by - top) * scale))
                x1 = int(round((bx + bw - left) * scale)) - 1
                y1 = int(round((by + bh - top) * scale)) - 1
                if x1 <= x0 or y1 <= y0:
                    continue
                if x1 < 0 or y1 < 0 or x0 >= shot.size[0] or y0 >= shot.size[1]:
                    continue
                draw.rectangle([x0, y0, x1, y1], outline=(255, 45, 45), width=2)
                if label:
                    draw.text((max(0, x0 + 2), max(0, y0 + 1)), label, fill=(255, 220, 0))
        except Exception:
            pass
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
    """One-call look: window summary + AT-SPI accessibility tree + optional annotated screenshot.

    This preferred first call returns the window geometry/state, backend, the
    active AT-SPI accessibility tree with eN ids (up to max_items, default 100),
    saved knowledge notes, an OCR note, and a screenshot when screenshot=True.
    With annotate=True red eN boxes for the observed elements are drawn on the
    screenshot. `window` is a title substring or "hwnd:<id>"; empty means the
    active window. Returns [image, text] when a screenshot is captured.
    """
    max_width = max(320, min(int(max_width), 3840))
    max_items = max(1, min(int(max_items), 2000))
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
        f"backend: {_backend_label()} (input via {_input_backend()}); "
        f"window source: {target.get('source') or 'x11'}",
    ]
    exe = target.get("exe") or _process_exe(pid)
    if exe:
        lines.append(f"app: {exe}")
    a11y_lines, obs = _a11y_explore_lines(target, max_items)
    lines.extend(a11y_lines)
    lines.extend(_notes_lines(title, pid))
    if not screenshot:
        return "\n".join(lines)
    overlays: list[tuple[int, int, int, int, str]] | None = None
    if annotate and obs is not None and getattr(obs, "ok", False):
        overlays = []
        for element in obs.elements[:max_items]:
            bounds = element.bounds
            if not bounds or bounds[2] <= 0 or bounds[3] <= 0 or not element.showing:
                continue
            overlays.append((int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3]), element.id))
    data, message = _snapshot_capture(target, max_width, overlays=overlays)
    if data is None:
        lines.append(message)
        return "\n".join(lines)
    if overlays:
        lines.append(
            f"annotated {len(overlays)} accessible element box(es) in red on the screenshot"
        )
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


def _a11y_signature(window: str = "") -> tuple:
    """Cheap AT-SPI tree signature for wait_for_idle (role/name/states, no eN ids)."""
    if _atspi is None or _atspi.disabled_by_env():
        return ()
    try:
        ok, _detail = _atspi.available()
        if not ok:
            return ()
        obs = _a11y_observe_target(window, max_items=120, timeout=1.0, fresh=True)
        if not obs.ok:
            return ()
        states = tuple(
            (
                element.role,
                element.name,
                element.value if not _is_password_element(element) else "",
                bool(element.showing),
                bool(element.enabled),
                bool(element.bounds),
                bool(element.actions),
            )
            for element in obs.elements[:120]
        )
        return (len(obs.apps), len(obs.elements), states)
    except Exception:
        return ()


@mcp.tool()
@_safe
def wait_for_idle(
    window: str = "",
    idle_ms: int = 800,
    timeout: float = 10.0,
    include_tree: bool = True,
) -> str:
    """Wait until the window list and (with include_tree) the AT-SPI tree stop changing.

    A deterministic replacement for arbitrary sleeps after launch, save,
    navigation or dialog transitions. Returns as soon as the combined signature
    (windows + accessible app/element count, roles, names, values, states) has
    been stable for idle_ms, or reports what is still changing at timeout.
    include_tree=False watches the window list only. A successful wait leaves
    the fresh AT-SPI observation cached for follow-up element calls.
    """
    idle_ms = max(200, min(int(idle_ms), 10000))
    timeout = max(0.3, min(float(timeout), 120.0))
    window = (window or "").strip()
    start = time.monotonic()
    last_signature = None
    last_change = start
    tree_watched = False
    while True:
        signature: tuple = (_window_signature(),)
        if include_tree:
            tree = _a11y_signature(window)
            if tree:
                tree_watched = True
            signature = (signature, tree)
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
                    ", accessibility tree stable (AT-SPI)"
                    if tree_watched
                    else ", window list only (AT-SPI tree not observed)"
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
    """Ctrl+Alt+F12 toggles pause when X11 XTEST lets this process grab the key.

    Native Wayland sessions have no X11 key grab; pause stays reachable through
    the pause tool. Failures are logged and never fatal.
    """
    if not (os.environ.get("DISPLAY") or "").strip():
        return
    if _input_backend() != "x11":
        _log_event(
            "pause hotkey not armed (native Wayland input; use the pause tool)"
        )
        return
    try:
        d = _x()
        if "XTEST" not in getattr(d, "extensions", []):
            _log_event("pause hotkey not armed (XTEST extension unavailable)")
            return
    except Exception as exc:  # noqa: BLE001
        _log_event(f"pause hotkey unavailable ({type(exc).__name__}: {exc})")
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
    if "--doctor" in sys.argv[1:]:
        try:
            report = _doctor()
        except Exception as exc:  # noqa: BLE001
            report = {"error": f"{type(exc).__name__}: {exc}"}
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        raise SystemExit(0)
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
