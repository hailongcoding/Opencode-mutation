# Security policy and threat model

This launcher exists to give one OpenCode session native desktop control, with
the smallest possible footprint. This document states what that boundary does
and does not protect you from.

## Reporting a vulnerability

Open a private security advisory at
<https://github.com/hailongcoding/Opencode-mutation/security/advisories/new>,
or open an issue with only a high-level description if the advisory form is
not available. Please include the launcher version (`VERSION`), platform
(Windows / Linux backend: AT-SPI2/Wayland/X11), and steps to reproduce. Do not
paste live session tokens, clipboard contents, typed secrets, or screen
captures of sensitive desktops.

## Design boundaries that are enforced

- **Session scope.** The MCP server refuses to start without the launcher's
  random session token (`COMPUTER_USE_SESSION_TOKEN`, exported only to that
  child process through `OPENCODE_CONFIG_CONTENT` / the pair runtime entry).
  No global `opencode.json` is modified and no PATH entries are added.
- **Launcher lease.** `COMPUTER_USE_PARENT_PID` is checked on tool calls; if the
  launcher disappears, the server refuses further calls and exits on its own.
  Closing the launcher therefore turns the ability off.
- **Read-only mode.** `-ReadOnly` / `--read-only` / `COMPUTER_USE_READ_ONLY=1`
  makes the server itself reject every mutating tool with `BLOCKED: ...`, not
  just ask the model not to use them. The complete allow/deny list is in the
  README ("Read-only mode"). This is an action guardrail, **not a privacy
  filter or a sandbox** - inspection tools still expose whatever is on screen,
  in the accessibility tree, or on the clipboard to the model.
- **Pause and bounded holds.** Ctrl+Alt+F12 (where a root-window grab is
  available) and the `pause` tool stop all input immediately and release held
  keys/buttons. Holds on Linux are bounded by `COMPUTER_USE_HOLD_SECONDS`
  (default 20 s) and `COMPUTER_USE_HOLD_MAX_SECONDS` (default 60 s); a
  watchdog auto-releases stuck input and logs it. `release_all` releases
  everything the server holds, including while paused.
- **Password fields on Linux AT-SPI.** Element-level tools never return or
  write values of `password text` roles; `read_element` reports
  `value_redacted: true` and `set_element_text` refuses. Note that other
  inspection paths (screenshots, pixel typing, OCR) can still see what is on
  screen if the user explicitly asks for that.
- **Structured refusals.** Missing helpers or a vanished target produce
  `REFUSED[<code>]: ...` (e.g. `atspi_unavailable`, `stale_target`,
  `wayland_keyboard_unavailable`, `wayland_hold_unavailable`) instead of
  silently sending input to the wrong place.
- **Audit trail.** Every call is appended to `.runtime/logs/actions.log`
  (rotated at 5 MB). Typed text is stored as `<N chars>`, not its contents;
  other string arguments are truncated. The log still reveals app names,
  window titles and coordinates - review it before sharing.
- **Updates.** Release ZIPs are verified against `SHA256SUMS` and the manifest
  inside the ZIP (SHA-256 per tracked file). Git checkouts are fast-forwarded
  only when clean and strictly behind; local edits are never overwritten. The
  `--doctor` diagnostic prints local capability JSON only and never prints the
  session token.

## What is NOT a security boundary

- **The desktop is the user's full session.** The server can start programs,
  type into terminals, read the clipboard and click anything the user can. It
  runs with the user's privileges - on Windows also note UIPI: a non-elevated
  server cannot send input to elevated windows. Treat any session like handing
  someone your desktop.
- **The model sees what the tools return.** Screenshots, `ui_tree`/`explore`
  output, `read_element`, `read_table`, clipboard reads and OCR expose screen
  contents to the model provider you have configured in OpenCode. Do not
  point it at secrets you would not paste into that chat.
- **X11 has no app isolation.** On X11/XWayland any client that can open the
  display (including XTEST input injection and `mss`/Xlib screen reads) can
  drive and observe the session. Flatpak/Snap or display-manager sandboxes may
  restrict this; the launcher does not try to bypass them. On native Wayland
  the compositor helpers (`wtype`, `dotool`/`ydotool`, `grim`,
  `swaymsg`/`hyprctl`) grant equivalent reach when installed.
- **Pair/remote mode exposes the server to paired devices.** `--remote`
  creates a public tunnel URL; anyone with a valid pairing link can act as the
  paired client. Use `--read-only` for observation-only pair sessions, keep the
  launcher window open only while needed, and treat pairing links like
  passwords. The MCP lease makes a stale runtime entry inert after the
  launcher exits.
- **Local runtime compromise.** The private venv (`.runtime/venv`) and tool
  cache (`.runtime/tools`) are under your user profile. A process that can
  write there can influence the server; protect your account accordingly.
- **Hooks and app data.** OpenCode writes its own logs, auth and session data
  under your user profile as any OpenCode run does.

## Hardening checklist

- Use `-ReadOnly` / `--read-only` for inspection-only sessions, especially over
  `pair --remote`.
- Prefer `--no-update` / `-NoUpdate` when you want to pin a known revision.
- Close the launcher window to end the grant; confirm with `runtime_status`
  that the lease is active before trusting a session.
- Review `.runtime/logs/actions.log` after sensitive sessions, and do not post
  it publicly without redacting app/window names.
- Install optional helpers (`tesseract`, `wl-clipboard`/`xclip`, `wtype`,
  `dotool`, `grim`, `swaymsg`/`hyprctl`) from your distribution's packages;
  the launcher never installs system-wide software on Linux.
