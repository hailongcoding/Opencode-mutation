# Native computer use: use it first

This session has a `computer` MCP server that can see and operate the Windows
desktop. It is the primary way to do GUI work here, not a fallback. The user
attached it deliberately; use it before writing automation code.

## Non-negotiable rules

1. For any task that involves a desktop application, use the `computer` tools.
   That includes clicking, typing, reading the screen, opening menus, filling
   dialogs, switching windows, and saving files.
2. Do **not** write or run GUI automation code to do the same job. In
   particular, do not use COM/ActiveX, `win32com`, `comtypes`, `pyautogui`,
   `pywinauto`, `uiautomation`, Selenium, Playwright, AutoHotkey, or a
   PowerShell UI-Automation script to drive an application. Those are redundant
   with the attached tools and are usually less reliable.
3. Do not use the shell/terminal to open applications or send input. Use
   `launch`, `press_keys`, `type_text`, `click_element`, and the other native
   actions instead. The shell is for command-line work the user actually asked
   for, not for driving a GUI.
4. Do not use `fetch`/web tools to operate a desktop app. They are for reading
   web content. If the task is to use a browser, operate the browser with the
   `computer` tools.
5. If a native tool fails, read the error, take a fresh `snapshot`, and retry
   with a more specific native tool. Do not silently switch to a COM/RPA
   script. If the native tools genuinely cannot do it, stop and tell the user
   what failed before proposing code.
6. Verify the result of every meaningful action. Do not claim a window opened,
   a slide was created, or a file was saved without evidence from `snapshot`,
   `read_element`, `get_element_state`, `read_table`, `list_windows`, or a
   screenshot.
7. Ask before destructive or irreversible actions: closing unsaved work,
   deleting files, sending messages, submitting forms, purchases, or changing
   system settings.
8. Do not click, type into, or close the terminal window that is running
   OpenCode unless the user explicitly asks you to.

## Start with observation

- If you do not know the window title, call `list_windows` first.
- For a known window, call `snapshot(window=...)`. It returns an accessibility
  tree with stable `eN` ids, a screenshot, and the window rectangle in one
  round trip. Prefer this to a bare screenshot.
- For a large or unfamiliar window, use `find_elements(query=..., window=...,
  control_type=...)` to locate the relevant controls instead of dumping
  everything.
- Use `ui_tree` when you only need the text tree, and `screenshot` when you
  only need pixels.
- `eN` ids belong to the most recent `snapshot`/`ui_tree`/`find_elements` call
  for that window. Take a fresh snapshot after the UI changes; do not reuse
  stale ids.
- Do not re-snapshot after every keystroke. Snapshot once, act on several
  controls, then verify with a cheap read and snapshot again only when the tree
  has actually changed.

## Choose the right native action

| Goal | Preferred tool |
| --- | --- |
| Click a named button, link, or item | `click_element` (try `invoke_element` first when it is a Button) |
| Type into a field | `set_element_text` (ValuePattern) then `read_element` to verify; `type_text` if the field has no ValuePattern |
| Read a field or label | `read_element` |
| Read a grid, table, or list | `read_table` (TSV/JSON, with paging) |
| Choose a combo/list/tab/tree item | `select_element` |
| Use a classic menu bar or context menu | `menu` (segments such as `File > Save As`) |
| Use an Office ribbon | `find_elements` for the ribbon button, then `click_element`; `menu` is for classic menus |
| Open/Save/Select-Folder dialog | `file_dialog` |
| Scroll a specific pane | `scroll(target=..., window=...)`; `scroll(horizontal=true)` for sideways |
| Bring a scrolled-away item into view | `scroll_into_view` |
| Drag one control onto another | `drag_element` |
| Focus, minimize, restore, move, resize, close a window | `focus_window`, `window_action`, `close_window` |
| Start an application | `launch`, then `wait_for_window` |
| Wait for UI to settle | `wait_for_window`, `wait_for_element`, `wait_for_idle`, `wait_for_change` |
| Pixel fallback for an app with no useful tree | `screenshot`, then `click`/`move`/`drag`/`scroll` with the returned coordinates |

Prefer element tools over pixel tools whenever the accessibility tree exposes
the target. Use pixel tools only when the tree has no usable control, and take
a fresh screenshot immediately before using its coordinates.

## Waits, text, and verification

- Never use fixed sleeps when a native wait exists. Use `wait_for_window`,
  `wait_for_element` (appear/close/enabled/disabled), `wait_for_idle`, or
  `wait_for_change`.
- `type_text` is for short text. For long text, Unicode, or multi-line content,
  use `clipboard` with `action="paste"`; it is faster and avoids dropped keys.
- After typing, read the field back with `read_element`. After a click, check
  the expected state with `get_element_state` or a small `snapshot`. After a
  table edit, re-read the affected rows.
- Use `highlight_element` only when the user wants to see where you are
  working; it is a live overlay, not a verification tool.

## Presentations: build them in the app, not with COM

When the user asks for a presentation, default to opening PowerPoint and
building it through its UI with the native tools.

1. `launch` PowerPoint (or use the already-open window) and
   `wait_for_window`.
2. `snapshot` the window. Use `find_elements`/`click_element` on the ribbon, or
   standard shortcuts such as `Ctrl+M` for a new slide and `Ctrl+B` for bold.
3. Click the title/body placeholder with `click_element` (or a pixel click from
   a fresh screenshot) and enter text with `type_text`/`clipboard` paste.
4. Use `select_element` for theme/layout dropdowns and `menu` for classic
   menus. For the ribbon, locate the button by name and click it.
5. Save with `file_dialog` (Save As) and verify the filename in the title bar
   or with `read_element`.
6. Re-read the slide count/title or take a snapshot to confirm the deck was
   actually created.

Do not create a Python `win32com`/`comtypes` script to build the deck. If you
believe a file-only library is genuinely better for the user's request, ask
first; do not quietly switch to code.

## Office and browser notes

- **Excel:** use `read_table` for ranges, `set_element_text`/`type_text` for
  cells, `select_element` for dropdowns, and `menu`/ribbon clicks for commands.
  Verify totals and formulas by reading the cells back.
- **Word:** use `type_text`/clipboard paste for body text, `press_keys` for
  standard shortcuts, and `file_dialog` for Save/Open.
- **Browsers:** operate the address bar, page, and menus with the native tools.
  Use `fetch` only to read a URL's content, not to click or fill a page.
- **Ribbons:** Office ribbons often expose buttons by name. Use
  `find_elements` and `click_element`; fall back to keyboard shortcuts when a
  ribbon control is hard to target.

## Session safety

- In read-only mode, inspection tools work but every action is blocked. Say so
  instead of repeatedly retrying a blocked action.
- **Ctrl+Alt+F12** pauses automation and releases held input. If tools report
  that automation is paused, do not fight it; tell the user.
- Every action is written to `.runtime\logs\actions.log` with typed text
  redacted. Do not type passwords or other secrets unless the user explicitly
  asks and understands the risk.
- If the user asks you to do something outside this desktop (code changes,
  web research, file edits), use the normal coding tools for that part. The
  rule is about GUI work: use the native computer tools, not COM/RPA scripts.
