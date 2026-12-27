#!/usr/bin/env python3
"""Native AT-SPI2 accessibility client for the Linux computer-use backend.

Talks AT-SPI2 directly over D-Bus (session bus -> org.a11y.Bus -> a11y bus)
with the pure-Python ``jeepney`` package. No ``pyatspi``, ``gi``, GObject
introspection typelibs, or system packages are required, and the same client
works for X11, XWayland and native Wayland applications because AT-SPI is
display-server independent.

The client is intentionally read-only at import time; the backend decides when
to build an observation and caches the element table for ``eN`` ids.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

try:  # optional at import so --self-check works on machines without jeepney
    from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call
    from jeepney.io.blocking import open_dbus_connection

    _JEEPNEY = True
except Exception:  # pragma: no cover - exercised on machines without jeepney
    _JEEPNEY = False

ATSPI = "org.a11y.atspi"
SERVICE = ATSPI
ACCESSIBLE = f"{ATSPI}.Accessible"
ACTION = f"{ATSPI}.Action"
COMPONENT = f"{ATSPI}.Component"
TEXT = f"{ATSPI}.Text"
EDITABLE_TEXT = f"{ATSPI}.EditableText"
VALUE = f"{ATSPI}.Value"
SELECTION = f"{ATSPI}.Selection"
TABLE = f"{ATSPI}.Table"
APPLICATION = f"{ATSPI}.Application"
PROPERTIES = "org.freedesktop.DBus.Properties"
REGISTRY = f"{ATSPI}.Registry"
REGISTRY_ROOT = "/org/a11y/atspi/accessible/root"
NULL_PATH = "/org/a11y/atspi/null"

STATE_NAMES = (
    "invalid", "active", "armed", "busy", "checked", "collapsed", "defunct",
    "editable", "enabled", "expandable", "expanded", "focusable", "focused",
    "has_tooltip", "horizontal", "iconified", "modal", "multi_line",
    "multiselectable", "opaque", "pressed", "resizable", "selectable",
    "selected", "sensitive", "showing", "single_line", "stale", "transient",
    "vertical", "visible", "manages_descendants", "indeterminate", "required",
    "truncated", "animated", "invalid_entry", "supports_autocompletion",
    "selectable_text", "is_default", "visited", "checkable", "has_popup",
    "read_only",
)

WINDOW_ROLES = {
    "frame", "window", "dialog", "alert", "file chooser", "color chooser",
    "font chooser", "terminal", "popup menu", "menu", "tool tip", "notification",
}

# Roles whose Text-interface content is meaningful as a value/label in a map.
_TEXT_VALUE_ROLES = {
    "entry", "text", "password text", "terminal", "label", "static", "status bar",
    "heading", "link", "paragraph", "document web", "document frame",
    "text frame", "spin button", "combo box", "table cell", "column header",
    "row header", "list item", "menu item", "check box", "radio button",
    "toggle button", "push button", "page tab", "tree item", "mark",
}
_CONTAINER_SKIP_TEXT = {
    "application", "frame", "filler", "panel", "scroll pane", "viewport",
    "split pane", "list", "tree", "tree table", "table", "menu bar", "tool bar",
    "window", "dialog", "form", "section", "grouping", "redundant object",
}
_ACTION_ROLES = {
    "push button", "toggle button", "check box", "radio button", "menu item",
    "check menu item", "radio menu item", "page tab", "link", "entry", "text",
    "combo box", "spin button", "slider", "list item", "tree item", "table cell",
    "push button menu", "color chooser", "font chooser", "menu", "scroll bar",
    "scroll bar pane", "splitter", "tool bar", "window", "frame", "dialog",
    "alert", "panel", "section", "heading",
}
_PASSWORD_ROLE = "password"


class AtspiUnavailable(RuntimeError):
    """The accessibility bus or the AT-SPI dependency is not available."""


class AtspiGone(RuntimeError):
    """The cached accessible object no longer exists (stale element)."""


class AtspiCallError(RuntimeError):
    """A D-Bus method returned an error reply."""


@dataclass
class Element:
    bus: str
    path: str
    role: str
    name: str
    description: str = ""
    value: str | None = None
    value_redacted: bool = False
    states: frozenset[str] = frozenset()
    actions: tuple[str, ...] = ()
    bounds: tuple[int, int, int, int] | None = None
    interfaces: frozenset[str] = frozenset()
    app_bus: str = ""
    app_name: str = ""
    pid: int = 0
    frame_path: str = ""
    frame_name: str = ""
    depth: int = 0
    parent_path: str = ""
    child_count: int = 0
    index: int = 0

    @property
    def id(self) -> str:
        return f"e{self.index}" if self.index else ""

    @property
    def showing(self) -> bool:
        return "showing" in self.states or "visible" in self.states

    @property
    def enabled(self) -> bool:
        return "enabled" in self.states or "sensitive" in self.states

    @property
    def has_action(self) -> bool:
        return bool(self.actions) and "Action" in self.interfaces

    def short_role(self) -> str:
        return self.role or "unknown"

    def line(self) -> str:
        bits = [f"[{self.id}] {self.role}"]
        if self.name:
            bits.append(repr(self.name))
        elif self.description:
            bits.append(f"({self.description!r})")
        if self.bounds:
            x, y, w, h = self.bounds
            bits.append(f"@({x},{y},{w},{h})")
        if self.value is not None and self.value != self.name:
            snippet = self.value.replace("\n", "\\n")
            if len(snippet) > 140:
                snippet = snippet[:137] + "..."
            bits.append(f"value={snippet!r}")
        if self.value_redacted:
            bits.append("value=<protected password field>")
        extras: list[str] = []
        if self.actions:
            extras.append("actions=" + ",".join(self.actions[:4]))
        bits.extend(extras)
        flags = []
        if "showing" in self.states:
            flags.append("showing")
        elif "visible" in self.states:
            flags.append("visible")
        if "enabled" in self.states or "sensitive" in self.states:
            flags.append("enabled")
        else:
            flags.append("disabled")
        for state in ("focused", "checked", "selected", "editable", "expanded", "collapsed",
                      "expandable", "checkable", "pressed", "modal", "defunct", "stale",
                      "offscreen"):
            if state in self.states:
                flags.append(state)
        bits.append("state=" + ",".join(flags))
        if self.child_count:
            bits.append(f"children={self.child_count}")
        return "  ".join(bits)


@dataclass
class Observation:
    ok: bool
    elements: list[Element] = field(default_factory=list)
    apps: list[dict[str, Any]] = field(default_factory=list)
    degraded: str = ""
    truncated: bool = False
    truncated_reason: str = ""
    elapsed_ms: int = 0
    window: str = ""
    pid: int = 0
    seq: int = 0

    def by_id(self) -> dict[str, Element]:
        return {element.id: element for element in self.elements if element.id}

    def tree_text(self, max_elements: int | None = None) -> str:
        lines: list[str] = []
        stack: list[tuple[int, Element]] = []
        for element in self.elements[: max_elements or len(self.elements)]:
            stack.append((element.depth, element))
        # Elements are already stored in pre-order. Render with tree bullets.
        for depth, element in stack:
            lines.append("  " * max(0, depth) + "- " + element.line())
        if self.truncated:
            reason = self.truncated_reason or "budget"
            lines.append(
                f"... tree truncated ({reason}); call again with a larger max_items, "
                "scroll/reveal content, or target the exact window"
            )
        return "\n".join(lines)


# --------------------------------------------------------------------------
# Low-level D-Bus client
# --------------------------------------------------------------------------

_CLIENT_LOCK = threading.RLock()
_CLIENT: "AtspiConnection | None" = None
_CLIENT_FAILURE = ""


def disabled_by_env() -> bool:
    return os.environ.get("COMPUTER_USE_NO_ATSPI", "").strip().lower() in {"1", "true", "yes", "on"}


def _variant_value(body: Any) -> Any:
    """Unwrap jeepney's ``(('signature', value),)`` variant reply body."""
    if isinstance(body, (tuple, list)) and len(body) == 1:
        first = body[0]
        if isinstance(first, (tuple, list)) and len(first) == 2 and isinstance(first[0], str):
            return first[1]
        return first
    return body


def _as_bool(body: Any) -> bool:
    if isinstance(body, (tuple, list)) and body:
        return bool(body[0])
    return bool(body)


def _as_str(body: Any) -> str:
    if isinstance(body, (tuple, list)) and body:
        value = body[0]
        return "" if value is None else str(value)
    return "" if body is None else str(body)


class AtspiConnection:
    def __init__(self) -> None:
        if not _JEEPNEY:
            raise AtspiUnavailable(
                "jeepney is not installed in this runtime (re-run Computer-Use.sh "
                "to rebuild the private venv)"
            )
        self.lock = threading.RLock()
        self._session = None
        self._conn = None
        self.address = ""

    def _connect(self) -> None:
        if self._conn is not None:
            return
        if disabled_by_env():
            raise AtspiUnavailable("AT-SPI disabled by COMPUTER_USE_NO_ATSPI")
        if not (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or "").strip():
            if not os.environ.get("XDG_RUNTIME_DIR") and not os.path.exists("/run/user"):
                raise AtspiUnavailable("no D-Bus session bus (DBUS_SESSION_BUS_ADDRESS is not set)")
        try:
            self._session = open_dbus_connection(bus="SESSION")
        except Exception as exc:
            raise AtspiUnavailable(f"cannot connect to the D-Bus session bus: {exc}")
        address = (os.environ.get("AT_SPI_BUS_ADDRESS") or "").strip()
        if not address:
            try:
                addr = DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Bus")
                reply = self._session.send_and_get_reply(
                    new_method_call(addr, "GetAddress"), timeout=2.0
                )
                if reply.header.message_type == MessageType.error:
                    raise AtspiUnavailable(
                        "org.a11y.Bus.GetAddress failed: "
                        + str(reply.header.fields.get(HeaderFields.error_name, "error"))
                    )
                address = _as_str(reply.body)
            except AtspiUnavailable:
                raise
            except Exception as exc:
                raise AtspiUnavailable(
                    "the accessibility bus is not running (org.a11y.Bus.GetAddress: "
                    f"{type(exc).__name__}: {exc})"
                )
        try:
            self._conn = open_dbus_connection(bus=address)
        except Exception as exc:
            raise AtspiUnavailable(f"cannot connect to the accessibility bus {address!r}: {exc}")
        self.address = address

    def _reset(self) -> None:
        for attr in ("_conn", "_session"):
            conn = getattr(self, attr)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            setattr(self, attr, None)
        self.address = ""

    def call(
        self,
        dest: str,
        path: str,
        iface: str,
        method: str,
        signature: str | None = None,
        body: tuple = (),
        timeout: float = 2.0,
    ) -> Any:
        with self.lock:
            self._connect()
            addr = DBusAddress(path, bus_name=dest, interface=iface)
            message = new_method_call(addr, method, signature, body)
            try:
                reply = self._conn.send_and_get_reply(message, timeout=timeout)
            except TimeoutError:
                raise AtspiCallError(f"{method} on {path} timed out after {timeout:g}s")
            except Exception as exc:
                if isinstance(exc, AtspiUnavailable):
                    raise
                self._reset()
                raise AtspiUnavailable(f"accessibility bus connection failed: {exc}")
            if reply.header.message_type == MessageType.error:
                name = str(reply.header.fields.get(HeaderFields.error_name, "error"))
                detail = ""
                try:
                    if reply.body:
                        detail = str(reply.body[0])
                except Exception:
                    detail = ""
                if any(token in name for token in ("UnknownObject", "NoSuchObject", "UnknownMethod")):
                    raise AtspiGone(f"{name}: {detail or method}")
                raise AtspiCallError(f"{name}: {detail or method}")
            return reply.body

    def get_prop(
        self, dest: str, path: str, iface: str, prop: str, timeout: float = 2.0
    ) -> Any:
        body = self.call(
            dest, path, PROPERTIES, "Get", "ss", (iface, prop), timeout=timeout
        )
        return _variant_value(body)

    def set_prop(
        self, dest: str, path: str, iface: str, prop: str, signature: str, value: Any,
        timeout: float = 2.0,
    ) -> None:
        self.call(
            dest, path, PROPERTIES, "Set", "ssv", (iface, prop, (signature, value)),
            timeout=timeout,
        )

    def close(self) -> None:
        with self.lock:
            self._reset()


def _client() -> AtspiConnection:
    global _CLIENT, _CLIENT_FAILURE
    with _CLIENT_LOCK:
        if _CLIENT is not None:
            return _CLIENT
        conn = AtspiConnection()
        conn._connect()
        _CLIENT = conn
        _CLIENT_FAILURE = ""
        return _CLIENT


def reset_connection() -> None:
    global _CLIENT, _CLIENT_FAILURE
    with _CLIENT_LOCK:
        if _CLIENT is not None:
            _CLIENT.close()
        _CLIENT = None
        _CLIENT_FAILURE = ""


def close() -> None:
    reset_connection()


def available() -> tuple[bool, str]:
    """Whether AT-SPI is reachable and enabled. Returns (ok, detail)."""
    if disabled_by_env():
        return False, "AT-SPI disabled by COMPUTER_USE_NO_ATSPI"
    if not _JEEPNEY:
        return False, "jeepney is not installed in this runtime"
    try:
        conn = _client()
        refs = conn.call("org.a11y.atspi.Registry", REGISTRY_ROOT, ACCESSIBLE, "GetChildren", timeout=1.5)
        children = refs[0] if refs else []
        return True, f"reachable; {len(children)} application(s) registered"
    except AtspiUnavailable as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _call(dest: str, path: str, iface: str, method: str, signature: str | None = None,
          body: tuple = (), timeout: float = 2.0) -> Any:
    try:
        return _client().call(dest, path, iface, method, signature, body, timeout=timeout)
    except AtspiUnavailable:
        raise
    except AtspiGone:
        raise
    except AtspiCallError:
        raise


# Walk context is passed explicitly instead of through a global so the client
# stays re-entrant; helper functions below take bus/path arguments.


def _name(bus: str, path: str, timeout: float = 2.0) -> str:
    try:
        value = _client().get_prop(bus, path, ACCESSIBLE, "Name", timeout=timeout)
        return "" if value is None else str(value)
    except Exception:
        return ""


def _description(bus: str, path: str, timeout: float = 2.0) -> str:
    try:
        value = _client().get_prop(bus, path, ACCESSIBLE, "Description", timeout=timeout)
        return "" if value is None else str(value)
    except Exception:
        return ""


def _role(bus: str, path: str, timeout: float = 2.0) -> str:
    try:
        return _as_str(_client().call(bus, path, ACCESSIBLE, "GetRoleName", timeout=timeout)).strip()
    except Exception:
        return ""


def _interfaces(bus: str, path: str, timeout: float = 2.0) -> frozenset[str]:
    try:
        body = _client().call(bus, path, ACCESSIBLE, "GetInterfaces", timeout=timeout)
        names = body[0] if body else []
        return frozenset(str(name).replace(f"{ATSPI}.", "") for name in names)
    except Exception:
        return frozenset()


def _states(bus: str, path: str, timeout: float = 2.0) -> frozenset[str]:
    try:
        body = _client().call(bus, path, ACCESSIBLE, "GetState", timeout=timeout)
        words = body[0] if body else []
        bits: set[str] = set()
        for word_index, word in enumerate(words):
            word = int(word) & 0xFFFFFFFF
            for bit in range(32):
                if word & (1 << bit):
                    position = word_index * 32 + bit
                    if position < len(STATE_NAMES):
                        bits.add(STATE_NAMES[position])
        return frozenset(bits)
    except Exception:
        return frozenset()


def _child_refs(bus: str, path: str, timeout: float = 2.0) -> list[tuple[str, str]]:
    try:
        body = _client().call(bus, path, ACCESSIBLE, "GetChildren", timeout=timeout)
        refs = body[0] if body else []
        result: list[tuple[str, str]] = []
        for ref in refs:
            if isinstance(ref, (tuple, list)) and len(ref) >= 2:
                child_bus, child_path = str(ref[0]), str(ref[1])
                if child_path != NULL_PATH and child_bus:
                    result.append((child_bus, child_path))
        return result
    except Exception:
        return []


def _actions(bus: str, path: str, timeout: float = 2.0) -> tuple[str, ...]:
    try:
        body = _client().call(bus, path, ACTION, "GetActions", timeout=timeout)
        entries = body[0] if body else []
        names = []
        for entry in entries:
            if isinstance(entry, (tuple, list)) and entry:
                name = str(entry[0]).strip()
                if name:
                    names.append(name)
        return tuple(names)
    except Exception:
        return ()


def _bounds(bus: str, path: str, timeout: float = 2.0) -> tuple[int, int, int, int] | None:
    try:
        body = _client().call(bus, path, COMPONENT, "GetExtents", "u", (0,), timeout=timeout)
        rect = body[0] if body else None
        if isinstance(rect, (tuple, list)) and len(rect) == 4:
            x, y, w, h = (int(v) for v in rect)
            if w <= 0 or h <= 0 or x < -100000 or y < -100000:
                return None
            return (x, y, w, h)
    except Exception:
        pass
    return None


def _text_content(bus: str, path: str, timeout: float = 2.0) -> str | None:
    try:
        count_body = _client().get_prop(bus, path, TEXT, "CharacterCount", timeout=timeout)
        count = int(count_body)
        if count <= 0:
            return ""
        end = min(count, 4096)
        body = _client().call(bus, path, TEXT, "GetText", "ii", (0, end), timeout=timeout)
        value = _as_str(body)
        if "\ufffc" in value and not value.replace("\ufffc", "").strip():
            return ""
        return value
    except Exception:
        return None


def _number(bus: str, path: str, timeout: float = 2.0) -> str | None:
    try:
        value = _client().get_prop(bus, path, VALUE, "CurrentValue", timeout=timeout)
        if isinstance(value, float):
            return f"{value:g}"
        return str(value)
    except Exception:
        return None


def _node(bus: str, path: str, timeout: float = 2.0) -> Element | None:
    """Read one accessible object into an Element (without app context)."""
    try:
        name = _name(bus, path, timeout=timeout)
        role = _role(bus, path, timeout=timeout)
        ifaces = _interfaces(bus, path, timeout=timeout)
        states = _states(bus, path, timeout=timeout)
        description = _description(bus, path, timeout=timeout) if ifaces else ""
        bounds = _bounds(bus, path, timeout=timeout) if "Component" in ifaces else None
        actions = _actions(bus, path, timeout=timeout) if "Action" in ifaces else ()
        child_count = 0
        try:
            child_count = int(_client().get_prop(bus, path, ACCESSIBLE, "ChildCount", timeout=timeout))
        except Exception:
            child_count = 0
    except AtspiGone:
        return None
    except Exception:
        return None
    role_l = role.lower()
    password = _PASSWORD_ROLE in role_l
    value: str | None = None
    redacted = False
    if password:
        redacted = True
    elif "Value" in ifaces:
        value = _number(bus, path, timeout=timeout)
    if value is None and not password and "Text" in ifaces:
        if role_l in _TEXT_VALUE_ROLES and role_l not in _CONTAINER_SKIP_TEXT:
            value = _text_content(bus, path, timeout=timeout)
    return Element(
        bus=bus,
        path=path,
        role=role or "unknown",
        name=name,
        description=description,
        value=value,
        value_redacted=redacted,
        states=states,
        actions=actions,
        bounds=bounds,
        interfaces=ifaces,
        child_count=child_count,
    )


def list_applications(timeout: float = 2.0) -> list[dict[str, Any]]:
    """Applications registered on the accessibility bus."""
    body = _call("org.a11y.atspi.Registry", REGISTRY_ROOT, ACCESSIBLE, "GetChildren", timeout=timeout)
    refs = body[0] if body else []
    apps: list[dict[str, Any]] = []
    for ref in refs:
        if not isinstance(ref, (tuple, list)) or len(ref) < 2:
            continue
        bus, path = str(ref[0]), str(ref[1])
        if not bus or path == NULL_PATH:
            continue
        name = _name(bus, path, timeout=timeout)
        pid = 0
        try:
            pid = int(_client().get_prop(bus, path, APPLICATION, "ProcessId", timeout=timeout))
        except Exception:
            pid = _pid_from_bus(bus)
        frames: list[tuple[str, str]] = []
        for child_bus, child_path in _child_refs(bus, path, timeout=timeout):
            child_role = _role(child_bus, child_path, timeout=timeout).lower()
            if child_role in WINDOW_ROLES or child_role not in {"menu", "menu bar", "popup menu", "tool tip"}:
                frames.append((child_bus, child_path))
        apps.append({"bus": bus, "path": path, "name": name, "pid": pid, "frames": frames})
    return apps


def _pid_from_bus(bus: str) -> int:
    """Best-effort pid from a unique bus name (``:1.42`` means pid 42)."""
    try:
        if bus.startswith(":") and "." in bus:
            return int(bus.rsplit(".", 1)[1])
    except Exception:
        pass
    return 0


def list_windows(timeout: float = 2.0) -> list[dict[str, Any]]:
    """Top-level windows enumerated from AT-SPI (Wayland-safe window inventory)."""
    result: list[dict[str, Any]] = []
    for app in list_applications(timeout=timeout):
        for frame_bus, frame_path in app.get("frames", []):
            name = _name(frame_bus, frame_path, timeout=timeout)
            role = _role(frame_bus, frame_path, timeout=timeout)
            bounds = _bounds(frame_bus, frame_path, timeout=timeout)
            states = _states(frame_bus, frame_path, timeout=timeout)
            result.append(
                {
                    "title": name,
                    "role": role,
                    "bus": frame_bus,
                    "path": frame_path,
                    "app_bus": app["bus"],
                    "app_name": app["name"],
                    "pid": app["pid"],
                    "bounds": bounds,
                    "showing": "showing" in states or "visible" in states,
                    "active": "active" in states,
                }
            )
    return result


def _matches_title(title: str, needle: str) -> bool:
    needle = (needle or "").strip().casefold()
    return not needle or needle in (title or "").casefold()


def _select_scope(apps: list[dict[str, Any]], window_title: str, pid: int) -> list[dict[str, Any]]:
    """Pick apps and frames relevant to a window hint.

    Returns a list of scoped app dicts with ``scope_frames`` set.
    """
    needle = (window_title or "").strip()
    needle_l = needle.casefold()
    selected: list[dict[str, Any]] = []
    if pid:
        selected = [app for app in apps if int(app.get("pid") or 0) == int(pid)]
    if not selected and needle:
        selected = [
            app for app in apps
            if needle_l in (app.get("name") or "").casefold()
            or any(needle_l in (_name(b, p) or "").casefold() for b, p in app.get("frames", []))
        ]
    if not selected and needle:
        # Match frame titles across every app.
        for app in apps:
            hits = [(b, p) for b, p in app.get("frames", []) if needle_l in (_name(b, p) or "").casefold()]
            if hits:
                copy = dict(app)
                copy["scope_frames"] = hits
                selected.append(copy)
    if not selected and not needle and not pid:
        return apps
    for app in selected:
        if "scope_frames" in app:
            continue
        frames = app.get("frames", [])
        hits = [(b, p) for b, p in frames if needle_l and needle_l in (_name(b, p) or "").casefold()]
        app["scope_frames"] = hits if hits else (frames if not needle else [])
    return [app for app in selected if app.get("scope_frames")]


def _build(apps: list[dict[str, Any]], max_items: int, deadline: float) -> tuple[list[Element], bool, str]:
    elements: list[Element] = []
    truncated = False
    reason = ""
    app_list = []
    for app in apps:
        frames = app.get("frames", [])
        # Only top-level windows are roots of the public tree; menu bars and
        # other application children are reached through their window.
        root_children = app.get("scope_frames") or frames
        app_list.append(
            {
                "bus": app["bus"], "path": app["path"], "name": app["name"],
                "pid": app["pid"], "frames": len(frames),
            }
        )
        for frame_bus, frame_path in root_children:
            if time.monotonic() >= deadline:
                truncated, reason = True, "timeout"
                break
            stack: list[tuple[str, str, int, str, str]] = [
                (frame_bus, frame_path, 0, "", app["bus"])
            ]
            while stack:
                if time.monotonic() >= deadline:
                    truncated, reason = True, "timeout"
                    break
                if len(elements) >= max_items:
                    truncated, reason = True, "node_budget"
                    break
                bus, path, depth, parent_path, frame_root = stack.pop()
                element = _node(bus, path, timeout=min(1.5, max(0.2, deadline - time.monotonic())))
                if element is None:
                    continue
                element.index = len(elements) + 1
                element.depth = depth
                element.parent_path = parent_path
                element.app_bus = app["bus"]
                element.app_name = app["name"]
                element.pid = int(app.get("pid") or 0)
                if depth == 0:
                    element.frame_path = path
                    element.frame_name = element.name
                elif parent_path:
                    parent = next(
                        (e for e in reversed(elements) if e.path == parent_path), None
                    )
                    if parent is not None:
                        element.frame_path = parent.frame_path
                        element.frame_name = parent.frame_name
                elements.append(element)
                if element.child_count <= 0:
                    continue
                # Do not descend into closed menu popup children? They are kept
                # discoverable (needed for menu/select) but count toward budget.
                children = _child_refs(bus, path, timeout=min(1.0, max(0.2, deadline - time.monotonic())))
                if len(children) > 2048:
                    children = children[:2048]
                    truncated, reason = True, "huge_container"
                for child_bus, child_path in reversed(children):
                    stack.append((child_bus, child_path, depth + 1, path, frame_root))
            if truncated and reason == "node_budget":
                break
        if truncated and reason in {"timeout", "node_budget"}:
            break
    return elements, truncated, reason


_SEQ_LOCK = threading.Lock()
_SEQ = 0


def _next_seq() -> int:
    global _SEQ
    with _SEQ_LOCK:
        _SEQ += 1
        return _SEQ


def observe(
    window_title: str = "",
    pid: int = 0,
    max_items: int = 600,
    timeout: float = 4.0,
) -> Observation:
    """Walk the AT-SPI tree for the window hint (or all apps if no hint).

    Never raises for expected AT-SPI problems; returns ``ok=False`` with a
    machine-readable ``degraded`` reason instead.
    """
    started = time.monotonic()
    max_items = max(1, min(int(max_items), 3000))
    timeout = max(0.3, min(float(timeout), 20.0))
    try:
        apps = list_applications(timeout=min(2.0, timeout))
    except AtspiUnavailable as exc:
        return Observation(ok=False, degraded=f"atspi_unavailable: {exc}", seq=_next_seq())
    except Exception as exc:
        return Observation(
            ok=False, degraded=f"atspi_unavailable: {type(exc).__name__}: {exc}",
            seq=_next_seq(),
        )
    scoped = _select_scope(apps, window_title, pid)
    if not scoped:
        detail = f"title={window_title!r}" if window_title else f"pid={pid}"
        if not apps:
            reason = "no applications are registered on the accessibility bus yet"
        else:
            reason = (
                f"no AT-SPI application/window matches {detail}; registered: "
                + ", ".join(
                    f"{app['name'] or '(unnamed)'}[pid {app['pid']}]"
                    for app in apps[:6]
                )
            )
        return Observation(
            ok=False, apps=apps, degraded=f"atspi_window_not_found: {reason}",
            elapsed_ms=int((time.monotonic() - started) * 1000), window=window_title,
            pid=pid, seq=_next_seq(),
        )
    deadline = time.monotonic() + timeout
    elements, truncated, reason = _build(scoped, max_items, deadline)
    if not elements:
        return Observation(
            ok=False, apps=apps, elements=[], truncated=truncated, truncated_reason=reason,
            degraded="atspi_empty_tree: the matching application exposed no accessible nodes "
                     "(it may have AT-SPI disabled, e.g. NO_AT_BRIDGE=1 in its environment, or still be starting)",
            elapsed_ms=int((time.monotonic() - started) * 1000), window=window_title,
            pid=pid, seq=_next_seq(),
        )
    return Observation(
        ok=True,
        elements=elements,
        apps=scoped,
        truncated=truncated,
        truncated_reason=reason,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        window=window_title,
        pid=pid,
        seq=_next_seq(),
    )


# --------------------------------------------------------------------------
# Element queries / actions
# --------------------------------------------------------------------------

def find_matches(
    observation: Observation,
    query: str,
    control_type: str = "",
    window: str = "",
    visible_only: bool = True,
    max_results: int = 40,
) -> list[Element]:
    """Search an observation by name, role/type or id. Deterministic order."""
    needle = (query or "").strip()
    role_filter = (control_type or "").strip().casefold()
    window_l = (window or "").strip().casefold()
    matches: list[Element] = []
    for element in observation.elements:
        if window_l and window_l not in (element.frame_name or "").casefold():
            continue
        if role_filter and role_filter not in (element.role or "").casefold():
            continue
        if needle and not re_id(needle.casefold()):
            hay_names = [element.name, element.description, element.value or ""]
            if not any(needle.casefold() in (text or "").casefold() for text in hay_names):
                continue
        matches.append(element)
    if visible_only:
        showing = [e for e in matches if "showing" in e.states or not e.states]
        if showing:
            matches = showing
    # Exact name matches first, then actionable, then document order.
    needle_l = needle.casefold()
    matches.sort(
        key=lambda e: (
            0 if e.name.casefold() == needle_l and needle else 1,
            0 if (not needle or needle_l in e.name.casefold()) else 1,
            0 if e.has_action else 1,
            0 if e.bounds else 1,
            e.index,
        )
    )
    return matches[: max(1, min(int(max_results), 200))]


def select_target(
    observation: Observation,
    target: str,
    control_type: str = "",
    window: str = "",
) -> Element | None:
    target = (target or "").strip()
    if not target:
        return None
    low = target.casefold()
    by_id = observation.by_id()
    if re_id(low):
        element = by_id.get(low)
        if element is None:
            raise AtspiGone(
                f"stale_target: element {target} is not in the current accessibility "
                "observation; take a fresh explore/snapshot/ui_tree/find_elements"
            )
        return element
    matches = find_matches(observation, target, control_type, window, visible_only=False)
    if not matches:
        showing = find_matches(observation, target, control_type, window, visible_only=True)
        matches = showing
    if not matches:
        return None
    # Prefer exact names, then elements with real screen bounds and actions.
    t_l = target.casefold()
    matches.sort(
        key=lambda e: (
            0 if e.name.casefold() == t_l else 1,
            0 if e.showing else 1,
            0 if e.bounds else 1,
            0 if e.has_action else 1,
            0 if e.enabled else 1,
            e.index,
        )
    )
    return matches[0]


def re_id(text: str) -> bool:
    if len(text) < 2 or text[0] != "e":
        return False
    return text[1:].isdigit()


def live_check(element: Element, need_showing: bool = False) -> None:
    """Raise AtspiGone when a cached element vanished or became defunct."""
    states = _states(element.bus, element.path, timeout=1.0)
    if not states or "defunct" in states or "stale" in states:
        # Empty state set can mean a transient D-Bus error; verify role/name.
        role = _role(element.bus, element.path, timeout=1.0)
        if not role:
            raise AtspiGone(
                f"stale_target: element {element.id} ({element.role} {element.name!r}) "
                "no longer exists; take a fresh observation"
            )
        return
    if need_showing and "showing" not in states and "visible" not in states:
        raise AtspiGone(
            f"stale_target: element {element.id} ({element.role} {element.name!r}) is "
            "no longer showing; take a fresh observation or scroll it into view"
        )


def do_action(element: Element, index: int = 0) -> tuple[bool, str]:
    try:
        body = _call(element.bus, element.path, ACTION, "DoAction", "i", (int(index),), timeout=1.5)
        ok = _as_bool(body)
        name = element.actions[index] if 0 <= index < len(element.actions) else f"action {index}"
        if ok:
            return True, f"performed {name!r} on {element.id} {element.role} {element.name!r}"
        return False, (
            f"failed: the application refused {name!r} on {element.id} ({element.role} "
            f"{element.name!r}); it may be disabled or not currently actionable"
        )
    except AtspiGone:
        raise
    except Exception as exc:
        return False, f"failed: action on {element.id} ({element.role} {element.name!r}): {exc}"


def primary_action_index(element: Element) -> int:
    if not element.actions:
        return 0
    for preferred in ("click", "press", "activate", "toggle", "open", "check", "select"):
        for index, name in enumerate(element.actions):
            if name.casefold() == preferred:
                return index
    return 0


def grab_focus(element: Element) -> tuple[bool, str]:
    try:
        ok = _as_bool(
            _call(element.bus, element.path, COMPONENT, "GrabFocus", timeout=1.5)
        )
        if ok:
            return True, f"focused {element.id} ({element.role} {element.name!r})"
        return False, f"the application refused focus on {element.id} ({element.role} {element.name!r})"
    except AtspiGone:
        raise
    except Exception as exc:
        return False, f"focus failed: {exc}"


def scroll_to(element: Element) -> tuple[bool, str]:
    try:
        ok = _as_bool(_call(element.bus, element.path, COMPONENT, "ScrollTo", "u", (6,), timeout=1.5))
        if ok:
            return True, f"scrolled {element.id} ({element.role} {element.name!r}) into view"
        return False, f"the application refused ScrollTo on {element.id} ({element.role} {element.name!r})"
    except AtspiGone:
        raise
    except Exception as exc:
        return False, f"scroll_into_view failed: {exc}"


def read_element(element: Element) -> dict[str, Any]:
    """Read fresh name/role/value/state/actions for a target element."""
    fresh = _node(element.bus, element.path, timeout=1.5)
    if fresh is None:
        raise AtspiGone(
            f"stale_target: element {element.id} ({element.role} {element.name!r}) no longer exists"
        )
    fresh.index = element.index
    fresh.app_bus = element.app_bus
    fresh.app_name = element.app_name
    fresh.pid = element.pid
    fresh.frame_name = element.frame_name or element.frame_name
    fresh.frame_path = element.frame_path
    fresh.depth = element.depth
    # Live text even when the role isn't in the tree's value subset.
    role_l = fresh.role.lower()
    if _PASSWORD_ROLE in role_l:
        fresh.value = None
        fresh.value_redacted = True
    elif "Text" in fresh.interfaces and fresh.value is None:
        fresh.value = _text_content(element.bus, element.path, timeout=1.5)
    return {
        "element": fresh,
        "role": fresh.role,
        "name": fresh.name,
        "description": fresh.description,
        "value": None if fresh.value_redacted else fresh.value,
        "value_redacted": fresh.value_redacted,
        "states": sorted(fresh.states),
        "actions": list(fresh.actions),
        "bounds": fresh.bounds,
        "interfaces": sorted(fresh.interfaces),
    }


def set_text(element: Element, text: str) -> tuple[bool, str]:
    """Set text through EditableText.SetTextContents; else Value numeric set."""
    role_l = element.role.lower()
    if _PASSWORD_ROLE in role_l:
        return False, (
            f"failed: {element.id} ({element.role} {element.name!r}) is a password field; "
            "its value is never read or written by element-level tools"
        )
    ifaces = _interfaces(element.bus, element.path, timeout=1.5)
    if "EditableText" in ifaces:
        try:
            ok = _as_bool(
                _call(element.bus, element.path, EDITABLE_TEXT, "SetTextContents", "s", (text,), timeout=1.5)
            )
            if ok:
                readback = None
                try:
                    readback = _text_content(element.bus, element.path, timeout=1.0)
                except Exception:
                    pass
                suffix = ""
                if readback is not None and readback != text:
                    suffix = f" (readback differs: {readback[:80]!r})"
                return True, f"set text on {element.id} ({element.role} {element.name!r}) to {text!r}{suffix}"
        except AtspiGone:
            raise
        except Exception as exc:
            return False, f"failed: EditableText.SetTextContents on {element.id}: {exc}"
    if "Value" in ifaces:
        try:
            number = float(text)
        except ValueError:
            number = None
        if number is not None:
            try:
                _client().set_prop(element.bus, element.path, VALUE, "CurrentValue", "d", number, timeout=1.5)
                return True, f"set value on {element.id} ({element.role} {element.name!r}) to {number:g}"
            except AtspiGone:
                raise
            except Exception as exc:
                return False, f"failed: Value.CurrentValue on {element.id}: {exc}"
        return False, (
            f"failed: {element.id} ({element.role} {element.name!r}) exposes a numeric Value "
            f"interface, so it cannot take text {text!r}"
        )
    return False, (
        f"failed: {element.id} ({element.role} {element.name!r}) exposes no EditableText or "
        "Value interface; click/focus it and use type_text instead"
    )


def selected_children(element: Element) -> list[int]:
    try:
        count = int(_client().get_prop(element.bus, element.path, SELECTION, "NSelectedChildren", timeout=1.0))
    except Exception:
        return []
    result: list[int] = []
    for selected_index in range(max(0, count)):
        try:
            body = _call(
                element.bus, element.path, SELECTION, "GetSelectedChild", "i", (selected_index,), timeout=1.0
            )
            ref = body[0] if body else None
            if not ref or str(ref[1]) == NULL_PATH:
                continue
            if str(ref[1]) == element.path:
                result.append(-1)
        except Exception:
            continue
    return result


def selection_select_child(element: Element, child_index: int) -> bool:
    try:
        return _as_bool(
            _call(element.bus, element.path, SELECTION, "SelectChild", "i", (int(child_index),), timeout=1.5)
        )
    except Exception:
        return False


def table_info(element: Element) -> dict[str, Any]:
    """Read a Table/TreeTable through the AT-SPI Table interface."""
    rows = int(_client().get_prop(element.bus, element.path, TABLE, "NRows", timeout=1.5))
    cols = int(_client().get_prop(element.bus, element.path, TABLE, "NColumns", timeout=1.5))
    return {"rows": max(0, rows), "cols": max(0, cols)}


def table_cell(element: Element, row: int, col: int) -> Element | None:
    try:
        body = _call(
            element.bus, element.path, TABLE, "GetAccessibleAt", "ii", (int(row), int(col)), timeout=1.5
        )
        ref = body[0] if body else None
        if not ref or str(ref[1]) == NULL_PATH:
            return None
        cell = _node(str(ref[0]), str(ref[1]), timeout=1.2)
        if cell and "Text" in cell.interfaces and cell.value is None and _PASSWORD_ROLE not in cell.role.lower():
            cell.value = _text_content(cell.bus, cell.path, timeout=1.0)
        return cell
    except Exception:
        return None


def cell_text(cell: Element | None) -> str:
    if cell is None:
        return ""
    if cell.value is not None:
        return cell.value
    if cell.name:
        return cell.name
    return cell.description or ""


def menu_path_action(element: Element) -> tuple[bool, str]:
    """Open a menu item with its advertised action (first advertised action)."""
    if not element.actions:
        return False, f"{element.id} ({element.role} {element.name!r}) has no advertised action"
    index = 0
    for wanted in ("click", "press", "open", "activate"):
        for i, name in enumerate(element.actions):
            if name.casefold() == wanted:
                index = i
                break
        else:
            continue
        break
    return do_action(element, index)
