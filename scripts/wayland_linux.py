#!/usr/bin/env python3
"""Native Wayland helpers for the Linux computer-use backend.

Pure standard library. Wayland has no single global input/capture API, so this
module adapts the small, well-known command-line tools compositors support:

  capture   grim (wlroots), gnome-screenshot (GNOME), spectacle (KDE)
  outputs   swaymsg (Sway), hyprctl (Hyprland), wlr-randr (wlroots)
  windows   swaymsg (Sway), hyprctl (Hyprland)
  keyboard  wtype (virtual-keyboard protocol), ydotool / dotool (uinput)
  pointer   dotool / ydotool (uinput)

Every helper returns plain Python data or raises ``WaylandError(code, message)``
with a machine-readable code so the MCP backend can emit ``REFUSED[code]``.
Missing tools never fail at import time; they only surface as refusals when a
tool that needs them is called.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

_MISSING = object()


class WaylandError(RuntimeError):
    """A native Wayland helper failed or is unavailable (with a refusal code)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------
# Session / tool detection
# --------------------------------------------------------------------------

_CAPTURE_TOOLS = ("grim", "gnome-screenshot", "spectacle")
_WINDOW_TOOLS = ("swaymsg", "hyprctl")
_KEYBOARD_TOOLS = ("wtype", "ydotool", "dotool")
_POINTER_TOOLS = ("dotool", "ydotool")
_OUTPUT_TOOLS = ("swaymsg", "hyprctl", "wlr-randr")


def which(name: str) -> str | None:
    return shutil.which(name)


def present() -> bool:
    """Whether this process is running in a Wayland session (native or XWayland)."""
    return bool(
        (os.environ.get("WAYLAND_DISPLAY") or "").strip()
        or (os.environ.get("XDG_SESSION_TYPE") or "").strip().lower() == "wayland"
    )


def force_input() -> bool:
    """Force native Wayland input helpers even when XWayland/XTEST is present."""
    value = (os.environ.get("COMPUTER_USE_WAYLAND_INPUT") or "").strip().lower()
    return value in {"1", "true", "yes", "on", "native", "wtype", "ydotool", "dotool", "force"}


def force_capture() -> bool:
    value = (os.environ.get("COMPUTER_USE_WAYLAND_CAPTURE") or "").strip().lower()
    return value in {"1", "true", "yes", "on", "native", "force"}


def prefer_x11_capture() -> bool:
    value = (os.environ.get("COMPUTER_USE_WAYLAND_CAPTURE") or "").strip().lower()
    return value in {"0", "false", "no", "off", "x11"}


def compositor() -> str:
    """Best-effort compositor family name: sway|hyprland|gnome|kwin|wlroots|wayland."""
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    if (os.environ.get("SWAYSOCK") or "").strip() or "sway" in desktop:
        return "sway"
    if (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip() or "hyprland" in desktop:
        return "hyprland"
    if "gnome" in desktop or (os.environ.get("GNOME_DESKTOP_SESSION_ID") or "").strip():
        return "gnome"
    if "kde" in desktop or (os.environ.get("KDE_FULL_SESSION") or "").strip():
        return "kwin"
    if any(which(name) for name in ("swaymsg", "wlr-randr")):
        return "wlroots"
    return "wayland"


def tools() -> dict[str, bool]:
    names = _CAPTURE_TOOLS + _WINDOW_TOOLS + _KEYBOARD_TOOLS + _POINTER_TOOLS + ("wlr-randr",)
    return {name: bool(which(name)) for name in names}


def capture_tool() -> str | None:
    for name in _CAPTURE_TOOLS:
        if which(name):
            return name
    return None


def window_tool() -> str | None:
    comp = compositor()
    if comp == "sway" and which("swaymsg"):
        return "swaymsg"
    if comp == "hyprland" and which("hyprctl"):
        return "hyprctl"
    # Tools may exist even when detection missed the env (e.g. nested session).
    for name in _WINDOW_TOOLS:
        if which(name):
            return name
    return None


def keyboard_tool() -> str | None:
    for name in _KEYBOARD_TOOLS:
        if which(name):
            return name
    return None


def pointer_tool() -> str | None:
    for name in _POINTER_TOOLS:
        if which(name):
            return name
    return None


def status() -> dict[str, Any]:
    present_now = present()
    return {
        "present": present_now,
        "wayland_display": os.environ.get("WAYLAND_DISPLAY") or "",
        "session_type": os.environ.get("XDG_SESSION_TYPE") or "unknown",
        "compositor": compositor() if present_now else "",
        "force_input": force_input(),
        "force_capture": force_capture(),
        "tools": tools() if present_now else {},
        "capture": capture_tool(),
        "keyboard": keyboard_tool(),
        "pointer": pointer_tool(),
        "windows": window_tool(),
    }


# --------------------------------------------------------------------------
# Subprocess helper
# --------------------------------------------------------------------------


def _run(args: list[str], *, input_text: str | None = None, timeout: float = 6.0,
         binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            args,
            input=input_text if input_text is not None else None,
            capture_output=True,
            text=not binary,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise WaylandError(
            "wayland_tool_missing", f"helper {args[0]!r} is not installed"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise WaylandError(
            "wayland_tool_timeout", f"{args[0]} timed out after {timeout:g}s"
        ) from exc
    except OSError as exc:
        raise WaylandError("wayland_tool_failed", f"{args[0]} failed: {exc}") from exc


def _stderr(proc: subprocess.CompletedProcess, limit: int = 240) -> str:
    text = proc.stderr
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    text = (text or "").strip().replace("\n", " ")
    return text[:limit]


# --------------------------------------------------------------------------
# Capture
# --------------------------------------------------------------------------


def capture(region: tuple[int, int, int, int] | None = None) -> tuple[bytes, str]:
    """Capture the Wayland desktop (or a region) and return (png_bytes, tool).

    ``grim`` honors the region exactly. The GNOME/KDE fallbacks capture the
    whole screen; the caller may crop using the returned tool name.
    """
    tool = capture_tool()
    if tool is None:
        raise WaylandError(
            "wayland_capture_unavailable",
            "no Wayland screenshot helper found; install grim (wlroots), "
            "gnome-screenshot (GNOME) or spectacle (KDE)",
        )
    if tool == "grim":
        args = ["grim", "-t", "png"]
        if region is not None:
            left, top, width, height = (int(v) for v in region)
            args += ["-g", f"{left},{top} {width}x{height}"]
        args.append("-")
        proc = _run(args, timeout=8.0, binary=True)
        data = proc.stdout if isinstance(proc.stdout, (bytes, bytearray)) else b""
        if proc.returncode != 0 or not data.startswith(b"\x89PNG"):
            raise WaylandError(
                "wayland_capture_failed",
                f"grim failed ({proc.returncode}): {_stderr(proc) or 'no PNG output'}",
            )
        return bytes(data), "grim"
    fd, temp_path = tempfile.mkstemp(prefix="cu-wayland-shot-", suffix=".png")
    os.close(fd)
    try:
        if tool == "gnome-screenshot":
            proc = _run(["gnome-screenshot", "-f", temp_path], timeout=10.0)
        else:
            proc = _run(["spectacle", "-b", "-n", "-o", temp_path], timeout=10.0)
        try:
            with open(temp_path, "rb") as handle:
                data = handle.read()
        except OSError:
            data = b""
        if proc.returncode != 0 or not data.startswith(b"\x89PNG"):
            raise WaylandError(
                "wayland_capture_failed",
                f"{tool} failed ({proc.returncode}): {_stderr(proc) or 'no PNG output'}",
            )
        return data, tool
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Monitors / outputs
# --------------------------------------------------------------------------


def _normalize_outputs(raw: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        if entry.get("enabled") is False or entry.get("disabled") is True:
            continue
        x = int(entry.get("x") or 0)
        y = int(entry.get("y") or 0)
        width = int(entry.get("width") or 0)
        height = int(entry.get("height") or 0)
        if width <= 0 or height <= 0:
            continue
        result.append(
            {
                "name": str(entry.get("name") or f"output-{len(result) + 1}"),
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "primary": bool(entry.get("primary")),
                "scale": float(entry.get("scale") or 1.0),
                "source": source,
            }
        )
    return result


def _parse_sway_outputs(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except Exception:
        return []
    entries: list[dict[str, Any]] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict) or not item.get("active", True):
            continue
        rect = item.get("rect") or {}
        entries.append(
            {
                "name": item.get("name", ""),
                "x": rect.get("x", 0),
                "y": rect.get("y", 0),
                "width": rect.get("width", 0),
                "height": rect.get("height", 0),
                "primary": bool(item.get("primary")),
                "scale": item.get("scale", 1.0),
                "enabled": True,
            }
        )
    return _normalize_outputs(entries, "swaymsg")


def _parse_hypr_monitors(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except Exception:
        return []
    entries = [
        {
            "name": item.get("name", ""),
            "x": item.get("x", 0),
            "y": item.get("y", 0),
            "width": item.get("width", 0),
            "height": item.get("height", 0),
            "primary": bool(item.get("focused")),
            "scale": item.get("scale", 1.0),
            "enabled": not bool(item.get("disabled")),
        }
        for item in (data if isinstance(data, list) else [])
        if isinstance(item, dict)
    ]
    return _normalize_outputs(entries, "hyprctl")


def _parse_wlr_randr(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except Exception:
        return []
    entries: list[dict[str, Any]] = []
    if isinstance(data, dict):
        items = list(data.values()) if "name" not in data else [data]
    elif isinstance(data, list):
        items = data
    else:
        return []
    for item in items:
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        position = item.get("position") or {}
        current = None
        for mode in item.get("modes") or []:
            if isinstance(mode, dict) and mode.get("current"):
                current = mode
                break
        if current is None and item.get("modes"):
            modes = [m for m in item["modes"] if isinstance(m, dict)]
            current = modes[-1] if modes else {}
        entries.append(
            {
                "name": item.get("name", ""),
                "x": position.get("x", 0),
                "y": position.get("y", 0),
                "width": (current or {}).get("width", 0),
                "height": (current or {}).get("height", 0),
                "scale": item.get("scale", 1.0),
                "enabled": True,
            }
        )
    return _normalize_outputs(entries, "wlr-randr")


def outputs() -> list[dict[str, Any]]:
    """Wayland output rectangles, or [] when no output helper understands the session."""
    if not present():
        return []
    comp = compositor()
    if comp == "sway" and which("swaymsg"):
        proc = _run(["swaymsg", "-r", "-t", "get_outputs"], timeout=4.0)
        if proc.returncode == 0:
            parsed = _parse_sway_outputs(str(proc.stdout or ""))
            if parsed:
                return parsed
    if comp == "hyprland" and which("hyprctl"):
        proc = _run(["hyprctl", "monitors", "-j"], timeout=4.0)
        if proc.returncode == 0:
            parsed = _parse_hypr_monitors(str(proc.stdout or ""))
            if parsed:
                return parsed
    if which("wlr-randr"):
        proc = _run(["wlr-randr", "--json"], timeout=4.0)
        if proc.returncode == 0:
            parsed = _parse_wlr_randr(str(proc.stdout or ""))
            if parsed:
                return parsed
    return []


# --------------------------------------------------------------------------
# Window inventory (Sway / Hyprland)
# --------------------------------------------------------------------------


def _parse_sway_tree(raw: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except Exception:
        return []
    windows: list[dict[str, Any]] = []

    def walk(node: Any, visible: bool) -> None:
        if not isinstance(node, dict):
            return
        node_type = node.get("type")
        props = node.get("window_properties") or {}
        own_visible = bool(node.get("visible", visible))
        rect = node.get("rect") or {}
        pid = int(node.get("pid") or 0)
        app_id = node.get("app_id") or ""
        is_leaf = (
            node_type in {"con", "floating_con"}
            and not node.get("nodes")
            and not node.get("floating_nodes")
            and pid > 0
            and bool(app_id or props or node.get("window") is not None)
        )
        if is_leaf:
            width = int(rect.get("width") or 0)
            height = int(rect.get("height") or 0)
            title = node.get("name") or props.get("title") or app_id or f"window {node.get('id')}"
            windows.append(
                {
                    "id": str(node.get("id", "")),
                    "title": str(title),
                    "rect": [int(rect.get("x") or 0), int(rect.get("y") or 0), width, height],
                    "pid": pid,
                    "focused": bool(node.get("focused")),
                    "visible": own_visible and (width > 1 and height > 1),
                    "minimized": not own_visible,
                    "app_id": str(app_id),
                    "wm_class": str(props.get("class") or app_id or ""),
                    "source": "sway",
                }
            )
            return
        for child in list(node.get("nodes") or []) + list(node.get("floating_nodes") or []):
            walk(child, own_visible)

    walk(data, True)
    return windows


def _parse_hypr_clients(raw: str, active_address: str = "") -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except Exception:
        return []
    windows: list[dict[str, Any]] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        at = item.get("at") or [0, 0]
        size = item.get("size") or [0, 0]
        width, height = int(size[0] or 0), int(size[1] or 0)
        pid = int(item.get("pid") or 0)
        mapped = bool(item.get("mapped", True))
        hidden = bool(item.get("hidden", False))
        address = str(item.get("address") or "")
        focused = bool(active_address and address.lower() == active_address.lower())
        if not focused:
            focused = int(item.get("focusHistoryID", -1) or 0) == 0 and "focusHistoryID" in item
        windows.append(
            {
                "id": address,
                "title": str(item.get("title") or item.get("initialTitle") or item.get("class") or address),
                "rect": [int(at[0] or 0), int(at[1] or 0), width, height],
                "pid": pid,
                "focused": focused,
                "visible": mapped and not hidden and width > 1 and height > 1,
                "minimized": (not mapped) or hidden,
                "app_id": str(item.get("class") or ""),
                "wm_class": str(item.get("class") or ""),
                "source": "hyprland",
            }
        )
    return windows


def windows() -> list[dict[str, Any]]:
    """Top-level windows from the compositor inventory (Sway/Hyprland), else []."""
    if not present():
        return []
    comp = compositor()
    if comp == "sway" and which("swaymsg"):
        proc = _run(["swaymsg", "-r", "-t", "get_tree"], timeout=4.0)
        if proc.returncode == 0:
            parsed = _parse_sway_tree(str(proc.stdout or ""))
            # focused windows first, then visible ones, then minimized
            parsed.sort(key=lambda w: (not w["focused"], not w["visible"]))
            return parsed
    if comp == "hyprland" and which("hyprctl"):
        active_address = ""
        active = _run(["hyprctl", "-j", "activewindow"], timeout=3.0)
        if active.returncode == 0:
            try:
                active_address = str((json.loads(str(active.stdout or "{}")) or {}).get("address") or "")
            except Exception:
                active_address = ""
        proc = _run(["hyprctl", "clients", "-j"], timeout=4.0)
        if proc.returncode == 0:
            parsed = _parse_hypr_clients(str(proc.stdout or ""), active_address)
            parsed.sort(key=lambda w: (not w["focused"], not w["visible"]))
            return parsed
    return []


def focus_window(window_id: str, source: str) -> tuple[bool, str]:
    """Focus a compositor window by id from windows() (Sway/Hyprland)."""
    if source == "sway" and which("swaymsg"):
        proc = _run(["swaymsg", "-q", f"[con_id={window_id}] focus"], timeout=4.0)
        if proc.returncode == 0:
            return True, f"focused sway container {window_id}"
        return False, f"swaymsg focus failed: {_stderr(proc)}"
    if source == "hyprland" and which("hyprctl"):
        proc = _run(
            ["hyprctl", "dispatch", "focuswindow", f"address:{window_id}"], timeout=4.0
        )
        if proc.returncode == 0 and "not found" not in str(proc.stdout or "").lower():
            return True, f"focused Hyprland window {window_id}"
        return False, f"hyprctl focuswindow failed: {_stderr(proc) or str(proc.stdout or '').strip()}"
    return False, f"no compositor focus helper for source {source!r}"


def close_window(window_id: str, source: str) -> tuple[bool, str]:
    if source == "sway" and which("swaymsg"):
        proc = _run(["swaymsg", "-q", f"[con_id={window_id}] kill"], timeout=4.0)
        if proc.returncode == 0:
            return True, f"closed sway container {window_id}"
        return False, f"swaymsg kill failed: {_stderr(proc)}"
    if source == "hyprland" and which("hyprctl"):
        proc = _run(["hyprctl", "dispatch", "closewindow", f"address:{window_id}"], timeout=4.0)
        if proc.returncode == 0 and "not found" not in str(proc.stdout or "").lower():
            return True, f"closed Hyprland window {window_id}"
        return False, f"hyprctl closewindow failed: {_stderr(proc) or str(proc.stdout or '').strip()}"
    return False, f"no compositor close helper for source {source!r}"


def window_action(window_id: str, source: str, action: str, x: int | None = None,
                  y: int | None = None, width: int | None = None,
                  height: int | None = None) -> tuple[bool, str]:
    """Activate/move/resize compositor windows; other actions are refused."""
    action = (action or "activate").strip().lower()
    if action == "activate":
        return focus_window(window_id, source)
    if action == "minimize":
        return False, (
            "minimize is not exposed by the swaymsg/hyprctl window adapters; "
            "use focus_window/close_window or the compositor keybindings"
        )
    if action in {"maximize", "restore"}:
        return False, (
            f"{action} is not exposed by the swaymsg/hyprctl window adapters; "
            "use press_keys(\"win+up\") or the compositor keybindings"
        )
    if action not in {"move", "resize", "move_resize"}:
        return False, f"unknown window action {action!r}"
    if source == "sway":
        commands = []
        if action in {"move", "move_resize"} and x is not None and y is not None:
            commands.append(f"[con_id={window_id}] move position {int(x)} {int(y)}")
        if action in {"resize", "move_resize"} and width is not None and height is not None:
            commands.append(f"[con_id={window_id}] resize set {int(width)} {int(height)}")
        if not commands:
            return False, "move needs x and y; resize needs width and height"
        proc = _run(["swaymsg", *commands], timeout=4.0)
        if proc.returncode == 0:
            return True, "; ".join(commands)
        return False, f"swaymsg failed: {_stderr(proc)}"
    if source == "hyprland":
        dispatchers: list[list[str]] = []
        if action in {"move", "move_resize"} and x is not None and y is not None:
            dispatchers.append(["movewindowpixel", f"exact {int(x)} {int(y)},address:{window_id}"])
        if action in {"resize", "move_resize"} and width is not None and height is not None:
            dispatchers.append(["resizeactive", f"exact {int(width)} {int(height)},address:{window_id}"])
        if not dispatchers:
            return False, "move needs x and y; resize needs width and height"
        for dispatcher in dispatchers:
            proc = _run(["hyprctl", "dispatch", *dispatcher], timeout=4.0)
            if proc.returncode != 0:
                return False, f"hyprctl {dispatcher[0]} failed: {_stderr(proc)}"
        return True, "; ".join(" ".join(d) for d in dispatchers)
    return False, f"no compositor window helper for source {source!r}"


# --------------------------------------------------------------------------
# Keyboard / pointer input
# --------------------------------------------------------------------------

# Logical key names (same vocabulary as the backend _parse_keys) -> XKB keysym names.
XKB_KEY_NAMES = {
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
}
for _n in range(1, 25):
    XKB_KEY_NAMES[f"f{_n}"] = f"F{_n}"
_MODIFIER_NAMES = {"ctrl", "ctrlleft", "ctrlright", "shift", "shiftleft", "shiftright",
                   "alt", "altleft", "altright", "winleft", "winright", "altgr"}

# Linux input event codes (uinput) for ydotool key events.
_LINUX_KEYCODES = {
    "escape": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9,
    "9": 10, "0": 11, "minus": 12, "equal": 13, "backspace": 14, "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23,
    "o": 24, "p": 25, "bracketleft": 26, "bracketright": 27, "enter": 28,
    "ctrl": 29, "ctrlleft": 29, "a": 30, "s": 31, "d": 32, "f": 33, "g": 34,
    "h": 35, "j": 36, "k": 37, "l": 38, "semicolon": 39, "apostrophe": 40,
    "grave": 41, "shift": 42, "shiftleft": 42, "backslash": 43, "z": 44, "x": 45,
    "c": 46, "v": 47, "b": 48, "n": 49, "m": 50, "comma": 51, "period": 52,
    "slash": 53, "shiftright": 54, "kp_multiply": 55, "multiply": 55, "alt": 56,
    "altleft": 56, "space": 57, "capslock": 58, "f1": 59, "f2": 60, "f3": 61,
    "f4": 62, "f5": 63, "f6": 64, "f7": 65, "f8": 66, "f9": 67, "f10": 68,
    "numlock": 69, "scrolllock": 70, "kp_divide": 98, "divide": 98,
    "kp_decimal": 83, "decimal": 83, "ctrlright": 97, "altright": 100,
    "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106, "end": 107,
    "down": 108, "pagedown": 109, "insert": 110, "delete": 111, "printscreen": 99,
    "winleft": 125, "winright": 126, "menu": 127, "apps": 127, "pause": 119,
    "f11": 87, "f12": 88, "f13": 183, "f14": 184, "f15": 185,
    "kp_add": 78, "plus": 78,
}

_HOLD_PROC: subprocess.Popen | None = None


def _xkb(name: str) -> str:
    name = (name or "").strip()
    if name in XKB_KEY_NAMES:
        return XKB_KEY_NAMES[name]
    if len(name) == 1:
        return name
    return name


def validate_keys(parts: list[str]) -> None:
    """Raise before any key event when a name is not understood by the adapter."""
    tool = keyboard_tool()
    if tool is None:
        raise WaylandError(
            "wayland_keyboard_unavailable",
            "no native Wayland keyboard helper found; install wtype (wlroots) "
            "or ydotool/dotool (uinput, needs /dev/uinput permission), or run "
            "inside an XWayland session with X11 input",
        )
    for part in parts:
        if not part:
            continue
        if tool == "ydotool":
            if part not in _LINUX_KEYCODES and part not in {"plus", "minus"}:
                raise WaylandError(
                    "unsupported_key",
                    f"key {part!r} has no Linux keycode mapping for ydotool; "
                    "use wtype or a single character",
                )
        elif len(part) > 1 and part not in XKB_KEY_NAMES and part not in _LINUX_KEYCODES:
            # wtype accepts many XKB keysym names directly (e.g. "XF86AudioPlay").
            if not part[0].isalpha():
                raise WaylandError("unsupported_key", f"unknown key name {part!r}")


def _dotool_hold_proc() -> subprocess.Popen:
    """Keep one dotool process alive for keydown/keyup and pointer holds."""
    global _HOLD_PROC
    if _HOLD_PROC is not None and _HOLD_PROC.poll() is None:
        return _HOLD_PROC
    try:
        _HOLD_PROC = subprocess.Popen(
            ["dotool"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        raise WaylandError("wayland_tool_failed", f"cannot start dotool: {exc}") from exc
    return _HOLD_PROC


def _dotool_write(commands: list[str]) -> None:
    proc = _dotool_hold_proc()
    if proc.stdin is None:
        raise WaylandError("wayland_tool_failed", "dotool stdin is unavailable")
    try:
        proc.stdin.write("\n".join(commands) + "\n")
        proc.stdin.flush()
    except OSError as exc:
        global _HOLD_PROC
        _HOLD_PROC = None
        raise WaylandError("wayland_tool_failed", f"dotool write failed: {exc}") from exc


def _wtype_args_for_chord(parts: list[str]) -> list[str]:
    args: list[str] = []
    mods: list[str] = []
    keys: list[str] = []
    for part in parts:
        if part in _MODIFIER_NAMES:
            if part not in mods:
                mods.append(part)
        else:
            keys.append(part)
    for mod in mods:
        args += ["-M", _xkb(mod)]
    for key in keys or ["shift"]:
        args += ["-k", _xkb(key)]
    for mod in reversed(mods):
        args += ["-m", _xkb(mod)]
    return args


def _ydotool_chord(parts: list[str]) -> None:
    codes: list[int] = []
    for part in parts:
        code = _LINUX_KEYCODES.get(part)
        if code is None:
            raise WaylandError(
                "unsupported_key", f"key {part!r} has no Linux keycode mapping for ydotool"
            )
        codes.append(code)
    sequence = [f"{code}:1" for code in codes] + [f"{code}:0" for code in reversed(codes)]
    proc = _run(["ydotool", "key", *sequence], timeout=8.0)
    if proc.returncode != 0:
        raise WaylandError(
            "wayland_input_failed",
            f"ydotool key failed ({proc.returncode}): {_stderr(proc)}; "
            "is ydotoold running with /dev/uinput access?",
        )


def press_chord(parts: list[str]) -> None:
    """Press and release a key combination through the native keyboard helper."""
    validate_keys(parts)
    tool = keyboard_tool()
    if tool == "wtype":
        proc = _run(["wtype", *_wtype_args_for_chord(parts)], timeout=8.0)
        if proc.returncode != 0:
            raise WaylandError(
                "wayland_input_failed",
                f"wtype failed ({proc.returncode}): {_stderr(proc)}",
            )
        return
    if tool == "ydotool":
        _ydotool_chord(parts)
        return
    if tool == "dotool":
        chord = "+".join("x:" + _xkb(part) for part in parts)
        _dotool_write([f"key {chord}"])
        return
    raise WaylandError("wayland_keyboard_unavailable", "no native Wayland keyboard helper found")


def key_event(name: str, down: bool) -> None:
    """Hold or release one key across calls (needs dotool or ydotool)."""
    validate_keys([name])
    tool = keyboard_tool()
    if tool == "dotool":
        _dotool_write([("keydown" if down else "keyup") + " x:" + _xkb(name)])
        return
    if tool == "ydotool":
        code = _LINUX_KEYCODES.get(name)
        if code is None:
            raise WaylandError("unsupported_key", f"key {name!r} has no Linux keycode mapping")
        proc = _run(["ydotool", "key", f"{code}:{'1' if down else '0'}"], timeout=5.0)
        if proc.returncode != 0:
            raise WaylandError(
                "wayland_input_failed", f"ydotool key failed: {_stderr(proc)}"
            )
        return
    raise WaylandError(
        "wayland_hold_unavailable",
        f"{tool or 'no keyboard helper'} cannot hold keys across calls "
        "(the virtual keyboard is destroyed after each command); use "
        "press_keys(\"ctrl+...\") or hold_key(...) for a timed hold instead",
    )


def type_text(text: str) -> int:
    """Type text through the native keyboard helper. Returns characters sent."""
    tool = keyboard_tool()
    if tool is None:
        raise WaylandError(
            "wayland_keyboard_unavailable",
            "no native Wayland keyboard helper found; install wtype or ydotool",
        )
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    sent = 0
    lines = text.split("\n")
    for line_index, line in enumerate(lines):
        if line_index:
            press_chord(["enter"])
        parts = line.split("\t")
        for part_index, part in enumerate(parts):
            if part_index:
                press_chord(["tab"])
            if not part:
                continue
            if tool == "wtype":
                proc = _run(["wtype", "--", part], timeout=max(8.0, len(part) * 0.05))
                if proc.returncode != 0:
                    raise WaylandError(
                        "wayland_input_failed",
                        f"wtype failed ({proc.returncode}): {_stderr(proc)}",
                    )
            elif tool == "ydotool":
                proc = _run(["ydotool", "type", part], timeout=max(8.0, len(part) * 0.05))
                if proc.returncode != 0:
                    raise WaylandError(
                        "wayland_input_failed",
                        f"ydotool type failed ({proc.returncode}): {_stderr(proc)}; "
                        "is ydotoold running?",
                    )
            else:
                _dotool_write(["type " + part])
            sent += len(part)
    return sent


def move_abs(x: float, y: float, bounds: tuple[int, int, int, int] | None = None) -> None:
    """Move the pointer to absolute screen pixel coordinates."""
    tool = pointer_tool()
    if tool is None:
        raise WaylandError(
            "wayland_pointer_unavailable",
            "no native Wayland pointer helper found; install dotool or ydotool "
            "(both need /dev/uinput access) or use an XWayland session",
        )
    if tool == "dotool":
        if bounds and bounds[2] > 0 and bounds[3] > 0:
            left, top, width, height = bounds
            nx = max(0.0, min(1.0, (float(x) - left) / width))
            ny = max(0.0, min(1.0, (float(y) - top) / height))
        else:
            nx = ny = 0.5
        proc = _run(["dotool"], input_text=f"mouseto {nx:.5f} {ny:.5f}\n", timeout=6.0)
        if proc.returncode != 0:
            raise WaylandError(
                "wayland_input_failed",
                f"dotool mouseto failed ({proc.returncode}): {_stderr(proc)}; "
                "does this user have /dev/uinput access (input group)?",
            )
        return
    proc = _run(
        ["ydotool", "mousemove", "--absolute", "-x", str(int(x)), "-y", str(int(y))],
        timeout=6.0,
    )
    if proc.returncode != 0:
        raise WaylandError(
            "wayland_input_failed",
            f"ydotool mousemove failed ({proc.returncode}): {_stderr(proc)}; "
            "is ydotoold running?",
        )


def button(button_name: str, down: bool) -> None:
    """Press or release a mouse button (dotool) or click it (ydotool fallback)."""
    button_name = button_name if button_name in {"left", "middle", "right"} else "left"
    tool = pointer_tool()
    if tool is None:
        raise WaylandError(
            "wayland_pointer_unavailable",
            "no native Wayland pointer helper found; install dotool or ydotool",
        )
    if tool == "dotool":
        _dotool_write([("buttondown " if down else "buttonup ") + button_name])
        return
    if not down:
        # ydotool has no separate release command: click() already sent both.
        return
    code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}[button_name]
    proc = _run(["ydotool", "click", code], timeout=6.0)
    if proc.returncode != 0:
        raise WaylandError(
            "wayland_input_failed", f"ydotool click failed ({proc.returncode}): {_stderr(proc)}"
        )


def pointer_hold_supported() -> bool:
    return pointer_tool() == "dotool"


def scroll(notches: int, horizontal: bool = False) -> None:
    """Scroll the wheel through dotool (uinput)."""
    tool = pointer_tool()
    if tool != "dotool":
        raise WaylandError(
            "wayland_scroll_unavailable",
            "native Wayland scrolling needs dotool (uinput); wtype/ydotool do not "
            "expose a separate wheel command here. Use press_keys (PageDown/arrows) instead",
        )
    amount = int(notches)
    command = f"{'hwheel' if horizontal else 'wheel'} {amount}"
    _dotool_write([command])


def release_all() -> None:
    """Best effort: drop the persistent dotool process (which releases its inputs)."""
    global _HOLD_PROC
    proc, _HOLD_PROC = _HOLD_PROC, None
    if proc is not None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
