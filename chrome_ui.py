"""
Drives the user's NORMAL Chrome (its default profile, already logged in to K12) through Windows UI Automation -
the accessibility interface screen readers use. No remote debugging, so computers that block automated
browsers still allow it. Used by normal_mode.py ("My normal Chrome" setting).

What it can do: open a link in Chrome, read the K12 dashboard (Today's Focus rows + the Go to Event links),
join an Engageli class (permission prompt, camera/mic off, Join live class), find and close the tabs it opened.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time
import winreg
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlparse

import psutil
import uiautomation as auto

import k12_autojoin as core

HOME_URL = "https://home.k12.com/"
CHROME_CLASS = "Chrome_WidgetWin_1"
JOIN_RE = re.compile(r"^\s*join\s+(live\s+)?class\s*$", re.I)
WAITING_RE = re.compile(r"waiting for opening|entering\.\.\.|entering…", re.I)
PERMISSION_RE = re.compile(r"^allow( while visiting the site| this time)?$", re.I)  # Chrome's camera/mic prompt
NOISE = {"required", "optional", "now live", "go to event", "view recording", "|", "·", "•"}

auto.SetGlobalSearchTimeout(1)


# ============================================================================ Chrome windows and tabs

def chrome_path() -> str | None:
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                path = winreg.QueryValue(k, None)
                if path and Path(path).exists():
                    return path
        except OSError:
            pass
    return None


def normal_chrome_pids() -> set[int]:
    """Browser processes of the user's own Chrome - not the auto-joiner's controlled one (own profile)."""
    pids = set()
    for p in psutil.process_iter(["name", "cmdline"]):
        cmd = p.info.get("cmdline") or []
        if (p.info.get("name") or "").lower() == "chrome.exe" and cmd and not any(
                a.startswith(("--type=", "--remote-debugging", "--user-data-dir")) for a in cmd):
            pids.add(p.pid)
    return pids


def windows() -> list[auto.Control]:
    pids = normal_chrome_pids()
    return [w for w in auto.GetRootControl().GetChildren()
            if w.ClassName == CHROME_CLASS and w.ProcessId in pids and w.Name]


def document(win: auto.Control) -> auto.Control | None:
    """The web page shown in a Chrome window (only the active tab's page is exposed). Its content lives
    under the page's own window (Chrome_RenderWidgetHostHWND), not under the outer window's document."""
    pane = win.PaneControl(searchDepth=12, ClassName="Chrome_RenderWidgetHostHWND")
    if not pane.Exists(0, 0):
        return None
    doc = pane.DocumentControl(searchDepth=2)
    return doc if doc.Exists(0, 0) else None


def url_of(ctrl: auto.Control) -> str:
    try:
        return ctrl.GetValuePattern().Value or ""
    except Exception:
        return ""


def page_url(win: auto.Control) -> str:
    """The active tab's address, from Chrome's address bar (the page itself doesn't expose it)."""
    bar = win.EditControl(searchDepth=15, ClassName="OmniboxViewViews")
    if not bar.Exists(0, 0):
        return ""
    url = url_of(bar).strip()
    return url if not url or "://" in url else "https://" + url


def open_url(url: str) -> None:
    """Open a link in the normal Chrome, like clicking it (a new tab; starts Chrome if needed)."""
    exe = chrome_path()
    if not exe:
        raise RuntimeError("Google Chrome is not installed")
    subprocess.Popen([exe, url], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def wait_for_page(match, timeout: float = 45) -> tuple[auto.Control, auto.Control] | None:
    """Wait until an active tab's address satisfies match(url); returns (window, document)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for w in windows():
            doc = document(w)
            if doc and match(page_url(w)):
                return w, doc
        time.sleep(0.7)
    return None


def settle(win: auto.Control, seconds: float = 20) -> str:
    """Wait until the page has stopped redirecting (its address unchanged for ~3 s); returns the address."""
    last, same, deadline = None, 0, time.monotonic() + seconds
    while time.monotonic() < deadline:
        url = page_url(win)
        same = same + 1 if url == last else 0
        last = url
        if same >= 3:
            break
        time.sleep(1)
    return last or ""


def tabs() -> list[auto.Control]:
    """All tabs (tab strip items) of the normal Chrome windows; Name = page title."""
    out = []
    for w in windows():
        strip = w.TabControl(searchDepth=8)
        if strip.Exists(0, 0):
            out += [t for t in strip.GetChildren() if t.ControlTypeName == "TabItemControl"]
    return out


def find_tab(part: str | re.Pattern) -> tuple[auto.Control, auto.Control] | None:
    """(window, tab) of the first tab whose title contains `part` (text or pattern)."""
    for w in windows():
        strip = w.TabControl(searchDepth=8)
        if not strip.Exists(0, 0):
            continue
        for t in strip.GetChildren():
            name = t.Name or ""
            if t.ControlTypeName == "TabItemControl" and (part.search(name) if isinstance(part, re.Pattern)
                                                          else part in name):
                return w, t
    return None


def select_tab(tab: auto.Control) -> None:
    try:
        tab.GetSelectionItemPattern().Select()
    except Exception:
        tab.Click(simulateMove=False)
    time.sleep(0.8)


def close_tab(part: str) -> bool:
    """Close the tab whose title contains `part` (its × button)."""
    hit = find_tab(part) if part else None
    if hit:
        btn = hit[1].ButtonControl(searchDepth=2, Name="Close")
        if btn.Exists(0, 0):
            press(btn)
            return True
    return False


def active_tab_title(win: auto.Control) -> str:
    strip = win.TabControl(searchDepth=8)
    if strip.Exists(0, 0):
        for t in strip.GetChildren():
            try:
                if t.GetSelectionItemPattern().IsSelected:
                    return t.Name
            except Exception:
                continue
    return ""


def press(ctrl: auto.Control) -> None:
    try:
        ctrl.GetInvokePattern().Invoke()
    except Exception:
        ctrl.Click(simulateMove=False)


def walk(root: auto.Control, max_depth: int = 80):
    for ctrl, _ in auto.WalkControl(root, includeTop=False, maxDepth=max_depth):
        yield ctrl


def find(root: auto.Control, control_type: str, name_re: re.Pattern) -> auto.Control | None:
    for c in walk(root):
        if c.ControlTypeName == control_type and name_re.search(c.Name or ""):
            return c
    return None


# ============================================================================ K12 dashboard

@dataclass
class EventLink:
    url: str
    start: dt.datetime
    end: dt.datetime | None
    session: str


def _login_if_needed(win: auto.Control, doc: auto.Control, cfg: dict) -> bool:
    """On the K12 login page: type the saved username/password and press LOG IN."""
    if "login.k12.com" not in page_url(win):
        return True
    import keyring
    pw = keyring.get_password(core.KEYRING_SERVICE, cfg["username"])
    if not pw:
        core.log.warning("Login needed in Chrome (no saved password); please log in to K12 in Chrome")
        return False
    edits = [c for c in walk(doc) if c.ControlTypeName == "EditControl"]
    if len(edits) < 2:
        return False
    core.log.info("Logging in to K12 in Chrome as %s", cfg["username"])
    for box, text in ((edits[0], cfg["username"]), (edits[1], pw)):
        box.SetFocus()
        auto.SendKeys("{Ctrl}a", waitTime=0.1)
        auto.SendKeys(text.replace("{", "{{}").replace("}", "{}}"), interval=0.02, waitTime=0.2)
    btn = find(doc, "ButtonControl", re.compile(r"log\s*in", re.I))
    if btn:
        press(btn)
    return wait_for_page(lambda u: "home.k12.com" in u, 60) is not None


DASH_TAB_RE = re.compile(r"k12 launch pad|k12 ols login", re.I)  # titles of home.k12.com / its login page


def open_dashboard(cfg: dict) -> tuple[auto.Control, auto.Control] | None:
    """Show the K12 dashboard in Chrome, logged in. Reuses one dashboard tab (and keeps it open): closing
    Chrome's last tab would quit Chrome and lose the K12 login, making every visit slow."""
    hit = find_tab(DASH_TAB_RE)
    if hit:
        win, tab = hit
        select_tab(tab)
        try:  # reload it, so the dashboard is current
            win.SetActive()
            auto.SendKeys("{F5}", waitTime=0.5)
        except Exception:
            open_url(HOME_URL)
    else:
        open_url(HOME_URL)
    found = wait_for_page(lambda u: "home.k12.com" in u or "login.k12.com" in u, 45)
    if not found:
        core.log.warning("Chrome didn't show the K12 dashboard")
        return None
    win, doc = found
    settle(win)  # home.k12.com redirects to the login page when Chrome isn't logged in
    doc = document(win) or doc
    if not _login_if_needed(win, doc, cfg):
        return None
    return wait_for_page(lambda u: "home.k12.com" in u, 30) or (win, doc)


def page_text(doc: auto.Control) -> str:
    """All text of a page (its text pattern, else its text pieces joined)."""
    try:
        return doc.GetTextPattern().DocumentRange.GetText(-1) or ""
    except Exception:
        return "".join(c.Name or "" for c in walk(doc) if c.ControlTypeName == "TextControl")


def read_json(url: str, part: str, timeout: float = 30) -> dict | None:
    """Open a JSON address (e.g. K12's calendar data) in a new tab, read it, and close that tab."""
    open_url(url)
    found = wait_for_page(lambda u: part in u, timeout)
    if not found:
        return None
    win, doc = found
    data, deadline = None, time.monotonic() + 15
    try:
        while data is None and time.monotonic() < deadline:
            text = page_text(document(win) or doc)
            try:
                data = json.loads(text[text.find("{"):text.rfind("}") + 1])
            except ValueError:
                time.sleep(1)
        return data
    finally:
        if not close_tab(part) and part in page_url(win):  # its title is normally its address
            win.SetActive()
            auto.SendKeys("{Ctrl}w", waitTime=0.3)


def read_calendar() -> dict | None:
    """K12's calendar data for this week and next (the real start and end of every class), read in Chrome;
    also kept for the Week tab."""
    data = read_json(core.calendar_url(*core.calendar_range()), "native-events")  # this week and next
    core.save_week(data)
    return data


def back_to(part: str | None) -> None:
    """Show the class tab again after using the dashboard tab."""
    hit = find_tab(part) if part else None
    if hit:
        select_tab(hit[1])


def read_dashboard(cfg: dict, restore: str | None = None) -> tuple[list[core.Slot], list[EventLink]] | None:
    """Read Today's Focus + the Go to Event links on the dashboard tab, then show tab `restore` again."""
    found = open_dashboard(cfg)
    if not found:
        back_to(restore)
        return None
    win, doc = found
    try:
        # wait for the widgets to load, and select the "Class Connects" tab of Today's Focus
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            tab = find(doc, "TabItemControl", re.compile(r"^class\s*connects", re.I)) or \
                find(doc, "ButtonControl", re.compile(r"^class\s*connects", re.I))
            if tab:
                try:
                    tab.GetSelectionItemPattern().Select()
                except Exception:
                    press(tab)
                time.sleep(1.5)
                break
            time.sleep(1)
        texts, links = [], []
        for c in walk(doc):
            if c.ControlTypeName == "HyperlinkControl":
                u = url_of(c)
                if "invited-occurrence" in u:
                    links.append(u)
            elif c.ControlTypeName == "TextControl" and (c.Name or "").strip():
                texts.append(c.Name.strip())
        return parse_rows(texts), parse_links(links)
    finally:
        back_to(restore)  # the dashboard tab stays open (reused next time)


def parse_rows(texts: list[str]) -> list[core.Slot]:
    """Today's Focus rows from the page's texts: ... 'KF MATH K' '|' 'REQUIRED' 'Starts: 11:30 AM' 'Math ...'"""
    today = core.now_local().date()
    slots, seen = [], set()
    for i, t in enumerate(texts):
        m = core.STARTS_RE.search(t)
        if not m:
            continue
        start = core.times_from_text(m.group(1), today)[0]
        after = [x for x in texts[i + 1:i + 4] if x.lower() not in NOISE and not core.STARTS_RE.search(x)]
        before = [x for x in reversed(texts[max(0, i - 5):i]) if x.lower() not in NOISE]
        if not after:
            continue
        title, course = after[0], (before[0] if before else "")
        key = (core.norm(title), start)
        if key not in seen:
            seen.add(key)
            slots.append(core.Slot(title, course, start, None, ["todays_focus"]))
    return slots


def parse_links(urls: list[str]) -> list[EventLink]:
    out = {}
    for u in urls:
        q = parse_qs(urlparse(u).query)
        start = core.parse_iso(q.get("startTime", [None])[0])
        if start:
            out[u] = EventLink(u, start, core.parse_iso(q.get("endTime", [None])[0]), q.get("sessionId", [""])[0])
    return list(out.values())


# ============================================================================ Engageli

@dataclass
class Joined:
    url: str     # the room's address (to reopen it if the tab is closed)
    title: str   # how to find its tab: the room name, which stays in the tab title
    waiting: bool


def room_name(url: str) -> str:
    return unquote_plus(parse_qs(urlparse(url).query).get("R", [""])[0])


def tab_key(win: auto.Control) -> str:
    """What identifies the class tab: Engageli's room name (the tab title changes, e.g. '... - Lobby' ->
    '... - Classroom', but always contains it); the full title as a fallback."""
    return room_name(page_url(win)) or active_tab_title(win)


def shown(c: auto.Control | None) -> bool:
    """Present and on screen (pages keep some hidden elements in the accessibility tree)."""
    try:
        return c is not None and not c.IsOffscreen
    except Exception:
        return False


def join(link: str, camera_off: bool = True, mic_off: bool = True, timeout: float = 120) -> Joined | None:
    """Open a class link in Chrome and join the class: allow camera/mic if Chrome asks, switch them off,
    press Join live class. Returns where it joined, or None."""
    open_url(link)
    found = wait_for_page(lambda u: "engageli" in u, 60)
    if not found:
        core.log.error("The class page didn't open in Chrome")
        return None
    win, doc = found
    clicked = False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        win, doc = wait_for_page(lambda u: "engageli" in u, 10) or (win, doc)
        # Chrome's own permission prompt for camera/microphone (outside the page)
        prompt = find(win, "ButtonControl", PERMISSION_RE)
        if shown(prompt):
            core.log.info("Allowing camera + microphone in Chrome")
            press(prompt)
            time.sleep(1)
            continue
        btn = find(doc, "ButtonControl", JOIN_RE)
        if not btn and not clicked:  # Engageli's own "please allow camera/mic" card comes first
            allow = find(doc, "ButtonControl", re.compile(r"^allow$", re.I))
            if shown(allow):
                press(allow)
                time.sleep(1.5)
                continue
        if btn and btn.IsEnabled:
            for wanted, what in ((camera_off, "camera"), (mic_off, "microphone")):
                toggle = find(doc, "ButtonControl", re.compile(rf"^turn {what} off$", re.I)) if wanted else None
                if toggle:
                    press(toggle)
                    core.log.info("Turned the %s off", what)
            core.log.info("Clicking 'Join live class'")
            press(btn)
            clicked = True
            time.sleep(5)
        if clicked:  # only after our click: no Join button any more = waiting room or in the room
            state = room_state(doc)
            if state in ("waiting", "room"):
                return Joined(page_url(win), tab_key(win), state == "waiting")
        time.sleep(1.5)
    return None


def open_recording(cfg: dict, title: str, nth: int, all_titles: list[str]) -> bool:
    """Open a class recording in Chrome: the dashboard's 'View Recording' for the nth class with this title,
    then Engageli's playback room (continue without camera/mic, Join playback room, skip the tour)."""
    core.log.info("Opening the recording of %s (in normal Chrome)", title)
    found = open_dashboard(cfg)
    if not found:
        return False
    win, doc = found
    time.sleep(4)  # let the widgets load
    doc = document(win) or doc
    titles, current, seen, target = set(all_titles), None, {}, None
    for c in walk(doc):  # each View Recording belongs to the last class title before it (page order)
        name = (c.Name or "").strip()
        if c.ControlTypeName == "TextControl" and name in titles:
            current = name
        elif c.ControlTypeName in ("ButtonControl", "HyperlinkControl") and re.search(r"view\s*recording", name, re.I):
            if current == title:
                if seen.get(title, 0) == nth:
                    target = c
                    break
                seen[title] = seen.get(title, 0) + 1
            current = None
    if target is None:
        core.log.error("No 'View Recording' found for %s on the dashboard", title)
        return False
    press(target)
    opened = wait_for_page(lambda u: bool(u) and "home.k12.com" not in u, 30)
    if not opened:
        core.log.error("The recording didn't open")
        return False
    win, doc = opened
    if "engageli" not in page_url(win):
        # K12 often goes through a launch page (classconnect-api.k12.com/session-launch) first
        win, doc = wait_for_page(lambda u: "engageli" in u, 30) or (win, doc)
    if "engageli" not in page_url(win):
        core.log.info("Opened the recording link for %s: %s", title, page_url(win)[:100])
        return True
    joined, withouts, deadline = False, 0, time.monotonic() + 90
    while time.monotonic() < deadline:
        win, doc = wait_for_page(lambda u: "engageli" in u, 10) or (win, doc)
        btn = None if joined else find(doc, "ButtonControl", re.compile(r"^\s*join playback room\s*$", re.I))
        if not joined and not btn and withouts < 3:  # the camera/mic card comes before the playback lobby
            without = find(doc, "ButtonControl", re.compile(r"continue without access", re.I)) or \
                find(doc, "HyperlinkControl", re.compile(r"continue without access", re.I))
            if shown(without):
                press(without)
                withouts += 1
                time.sleep(2)
                continue
        if not joined:
            if btn and btn.IsEnabled:
                for what in ("camera", "microphone"):
                    toggle = find(doc, "ButtonControl", re.compile(rf"^turn {what} off$", re.I))
                    if toggle:
                        press(toggle)
                press(btn)
                joined = True
                time.sleep(5)
                continue
        else:
            tour = find(doc, "ButtonControl", re.compile(r"^\s*skip tour\s*$", re.I)) or \
                find(doc, "HyperlinkControl", re.compile(r"^\s*skip tour\s*$", re.I))
            if tour:
                press(tour)
                time.sleep(1)
            if any(c.ControlTypeName == "TextControl" and re.search(r"recording is unavailable", c.Name or "", re.I)
                   for c in walk(document(win) or doc)):
                core.log.warning("Playback room opened, but Engageli says the recording is unavailable (not ready yet?)")
            else:
                core.log.info("Playback room opened - the recording is ready to watch")
            return True
        time.sleep(1.5)
    core.log.error("Couldn't open the playback room")
    return False


def room_state(doc: auto.Control) -> str:
    """'waiting' (queued until the teacher opens), 'lobby' (Join button usable) or 'room'."""
    btn = None
    for c in walk(doc):
        if c.ControlTypeName in ("TextControl", "ButtonControl") and WAITING_RE.search(c.Name or ""):
            return "waiting"
        if c.ControlTypeName == "ButtonControl" and JOIN_RE.search(c.Name or ""):
            btn = c
    return "lobby" if btn is not None and btn.IsEnabled else "room"


def tab_open(part: str) -> bool:
    return bool(part) and find_tab(part) is not None


def state_of(part: str) -> str | None:
    """'waiting' / 'room' / 'lobby' for the class tab whose title contains `part` - only while it's the
    active tab (Chrome exposes only the active tab's page); None if that can't be seen right now."""
    for w in windows():
        if part and part in active_tab_title(w):
            doc = document(w)
            if doc:
                return room_state(doc)
    return None
