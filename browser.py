"""How dbman opens a URL: a Notion row, a PR, a dev server, a URL cell.

Configured per project in `dbman.sqlite`'s single `workspace` row (schema
v8), edited by browsing that file (`./dbman dbman.sqlite`, table
`workspace`):

- `browser`: empty (the default) is the system's default browser, through
  Python's `webbrowser`, which honours `$BROWSER`. `chrome` is Google Chrome.
  Anything else is a shell command; `{url}` in it is replaced by the quoted
  url, else the url is appended (`~/bin/term-open-url` works as is). A
  setting here wins over `$BROWSER`, the way git's `core.editor` wins over
  `$EDITOR`: the env var is a machine-wide default, this is the project's
  choice.
- `browser_window` (Chrome only): `tab` (default) opens a new tab in
  Chrome's front window; `dbman` opens every url as a tab in one window
  dbman owns - opened on first use, reopened if it's been closed, and kept
  across dbman restarts (its id is `browser_window_id`, maintained by dbman);
  `new` opens a new window every time.

A command's output would land on the TUI's screen, so it's captured, and
shown only if the command fails.
"""
import shlex
import subprocess
import sys
import webbrowser
from dataclasses import dataclass
from typing import Optional

from meta_db import MetaDb

CHROME = "chrome"
WINDOW_TAB = "tab"
WINDOW_DBMAN = "dbman"
WINDOW_NEW = "new"
WINDOW_MODES = (WINDOW_TAB, WINDOW_DBMAN, WINDOW_NEW)

_TIMEOUT = 15


@dataclass
class BrowserSettings:
    browser: str = ""
    window: str = WINDOW_TAB
    window_id: Optional[str] = None


def normalize_browser(value) -> Optional[str]:
    text = str(value if value is not None else "").strip()
    if text.lower() in ("chrome", "google chrome"):
        return CHROME
    if text.lower() in ("", "default"):
        return None
    return text


def normalize_window(value) -> Optional[str]:
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return None
    if text not in WINDOW_MODES:
        raise ValueError(f"browser_window must be one of: {', '.join(WINDOW_MODES)}")
    return text


def read_settings(db: MetaDb) -> BrowserSettings:
    with db.read() as conn:
        row = None if conn is None else conn.execute(
            "SELECT browser, browser_window, browser_window_id FROM workspace WHERE id = 1"
        ).fetchone()
    if row is None:
        return BrowserSettings()
    browser, window, window_id = row
    return BrowserSettings(
        browser=(browser or "").strip(),
        window=(window or WINDOW_TAB).strip().lower(),
        window_id=window_id,
    )


def _save_window_id(db: MetaDb, window_id: str) -> None:
    with db.write() as conn:
        conn.execute(
            "INSERT INTO workspace (id, browser_window_id) VALUES (1, ?)"
            " ON CONFLICT(id) DO UPDATE SET browser_window_id = excluded.browser_window_id",
            (window_id,),
        )


def open_url(url: str, db: Optional[MetaDb] = None) -> None:
    """Open `url` the way this project is configured to. Raises with a
    readable message on failure; callers notify it."""
    db = db or MetaDb()
    settings = read_settings(db)
    browser = normalize_browser(settings.browser)
    if browser is None:
        if not webbrowser.open(url):
            raise RuntimeError("no browser could be found")
    elif browser == CHROME:
        window_id = _open_in_chrome(url, settings)
        if window_id and window_id != settings.window_id:
            _save_window_id(db, window_id)
    else:
        _run_command(browser, url)


def _run_command(command: str, url: str) -> None:
    quoted = shlex.quote(url)
    cmd = command.replace("{url}", quoted) if "{url}" in command else f"{command} {quoted}"
    _run(cmd, shell=True)


def _run(args, input_text: Optional[str] = None, shell: bool = False) -> str:
    try:
        result = subprocess.run(
            args, shell=shell, input=input_text, capture_output=True, text=True,
            timeout=_TIMEOUT, stdin=None if input_text is not None else subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"browser command took over {_TIMEOUT}s")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(detail[-1] if detail else f"browser command exited {result.returncode}")
    return result.stdout.strip()


# One script for every window mode. argv: url, mode, the dbman window's id
# (or ""). Returns the id of the window the tab landed in. Variable names
# avoid Chrome's own dictionary terms: inside `tell application "Google
# Chrome"`, a variable called `mode` reads as a window's normal/incognito
# property instead (error -1728, "Can't get mode").
_CHROME_SCRIPT = """
on run argv
    set theUrl to item 1 of argv
    set openMode to item 2 of argv
    set wantedId to item 3 of argv
    set wasRunning to application "Google Chrome" is running
    tell application "Google Chrome"
        set theWindow to missing value
        set isFresh to false
        if not wasRunning then
            -- Launched for this url: Chrome opens a window of its own, and
            -- using it beats leaving an empty one behind.
            repeat 20 times
                if (count of windows) > 0 then exit repeat
                delay 0.1
            end repeat
            if (count of windows) > 0 then
                set theWindow to front window
                set isFresh to true
            end if
        else if openMode is "dbman" and wantedId is not "" then
            repeat with w in windows
                if (id of w as text) is wantedId then
                    set theWindow to contents of w
                    exit repeat
                end if
            end repeat
        else if openMode is "tab" and (count of windows) > 0 then
            set theWindow to front window
        end if
        if theWindow is missing value then
            set theWindow to make new window
            set isFresh to true
        end if
        if isFresh then
            set URL of active tab of theWindow to theUrl
        else
            tell theWindow to make new tab with properties {URL:theUrl}
        end if
        set index of theWindow to 1
        activate
        return id of theWindow as text
    end tell
end run
"""


def _open_in_chrome(url: str, settings: BrowserSettings) -> Optional[str]:
    mode = settings.window if settings.window in WINDOW_MODES else WINDOW_TAB
    if sys.platform != "darwin":
        # No AppleScript: the closest webbrowser gets. There's no window to
        # address, so "dbman" degrades to a tab in the front window.
        for name in ("google-chrome", "chrome", "chromium"):
            try:
                controller = webbrowser.get(name)
            except webbrowser.Error:
                continue
            (controller.open_new if mode == WINDOW_NEW else controller.open_new_tab)(url)
            return None
        raise RuntimeError("Google Chrome wasn't found")
    window_id = settings.window_id if mode == WINDOW_DBMAN else ""
    return _run(["osascript", "-", url, mode, window_id or ""], input_text=_CHROME_SCRIPT) or None
