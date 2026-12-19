"""
K12 Class Connect auto-joiner.

Keeps a Chrome window logged in to https://home.k12.com/. Each morning (and every hour)
it reads today's classes from "Today's Focus > Class Connects", saves them to
schedule.json, and sleeps until each class's join time. Then it opens the class's
"Go to Event" link from the Events carousel, allows camera/microphone and clicks
"Join live class". If the schedule can't be read it checks the carousel every minute.

Usage (from the project folder; scripts\\*.bat do the same):
    .venv\\Scripts\\python.exe src\\k12_autojoin.py --set-password   # store the K12 login in Windows Credential Manager
    .venv\\Scripts\\python.exe src\\k12_autojoin.py                  # run (normally started by Task Scheduler at logon)
    .venv\\Scripts\\python.exe src\\k12_autojoin.py --dry-run --ignore-hours   # just show what it detects
    .venv\\Scripts\\python.exe src\\k12_autojoin.py --dump           # save home page HTML + screenshot for troubleshooting
    .venv\\Scripts\\python.exe src\\k12_autojoin.py --schedule       # read today's classes into schedule.json and exit
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import getpass
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import keyring
from playwright.sync_api import BrowserContext, Locator, Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PWTimeout

# The program's own folder: the project folder (this file is in its src\ folder), or the .exe's folder.
HERE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
# Data (settings, log, schedule, browser profile) lives in one per-user folder, shared by the script
# version and K12AutoJoin.exe:  %LOCALAPPDATA%\K12AutoJoin   (K12_AUTOJOIN_DATA overrides it, for tests).
DATA_DIR = Path(os.environ.get("K12_AUTOJOIN_DATA")
                or Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "K12AutoJoin")
CONFIG_PATH = DATA_DIR / "config.json"
CONTROL_PATH = DATA_DIR / "control.json"  # today's Skip / Leave choices from the control panel
PROFILE_DIR = DATA_DIR / "chrome-profile"
LOG_PATH = DATA_DIR / "k12_autojoin.log"
DUMP_DIR = DATA_DIR / "dumps"
SCHEDULE_PATH = DATA_DIR / "schedule.json"
WEEK_PATH = DATA_DIR / "week.json"  # this week's and next week's classes, from K12's calendar (the Week tab)
LEGACY_ITEMS = ("config.json", "k12_autojoin.log", "schedule.json", "control.json", "dumps", "chrome-profile")


def prepare_data_dir() -> None:
    """Create the data folder; the first time, move data from the old location (the script's folder)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False) or HERE.resolve() == DATA_DIR.resolve():
        return
    for name in LEGACY_ITEMS:
        old, new = HERE / name, DATA_DIR / name
        if old.exists() and not new.exists():
            try:
                shutil.move(str(old), str(new))
            except OSError:
                pass  # e.g. the old browser profile is still in use: a new one is made (and logged in) instead
KEYRING_SERVICE = "k12-autojoin"
HOME_URL = "https://home.k12.com/"

DEFAULT_CONFIG = {
    "username": "",                   # asked for on first start (with the password)
    "school_days": [0, 1, 2, 3, 4],   # Monday=0 ... Sunday=6
    "school_start": "08:00",          # browser is opened at this time
    "school_end": "16:45",            # browser is closed after this time
    "join_early_minutes": 5,          # join this many minutes before start (when no other class is open)
    "switch_early_minutes": 1,        # if the previous class is still running, leave it this many minutes before the next start
    "close_previous_class": True,     # close the previous class tab when joining the next one
    "default_class_minutes": 30,      # used when the end time is unknown
    "poll_seconds": 60,               # only used if the schedule can't be read
    "schedule_refresh_minutes": 60,   # re-read today's schedule this often (catches changes)
    "waiting_reload_minutes": 10,     # still in Engageli's waiting room this long after start -> reload and rejoin
    "browser_mode": "controlled",     # "controlled" = its own browser; "normal" = the user's normal Chrome (managed PCs)
    "tray_icon": True,                # 🎓 in the notification area (needed for notifications and the alarm)
    "notifications": True,            # Windows notifications: in class, couldn't join, stopped, ...
    "late_alarm": True,               # alarm if the child isn't in class N minutes after the start
    "late_alarm_minutes": 2,
    "late_alarm_sound": True,
    "camera_off": True,               # join with the camera switched off
    "mic_off": True,                  # join with the microphone switched off
    "skip_classes": ["Recess"],       # text fragments; matching classes are never auto-joined (Recess isn't required)
    "chrome_channel": "chrome",       # "chrome", "msedge", or "" for Playwright's bundled Chromium
    "keep_pc_awake": True,
    "mute_home_page": True,           # the dashboard is reloaded every poll; keep its bell sound quiet during class
}

# Injected into home.k12.com only: silences the dashboard's alarm sound.
MUTE_HOME_JS = """
if (location.hostname === 'home.k12.com') {
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () { this.muted = true; return play.apply(this, arguments); };
  for (const name of ['AudioContext', 'webkitAudioContext']) {
    const AC = window[name];
    if (AC) window[name] = class extends AC {
      constructor(...a) { super(...a); this.suspend(); }
      resume() { return Promise.resolve(); }
    };
  }
}
"""

MAX_JOIN_ATTEMPTS = 3
GO_RE = re.compile(r"go\s*to\s*event", re.I)
EVENT_CARD_RE = re.compile(r"event\s+\d+\s+of\s+\d+", re.I)
TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*([AP])\.?\s*M\.?", re.I)
NOISE_LINES = {"required", "optional", "now live", "go to event", "view recording", "live"}

log = logging.getLogger("k12")


# ----------------------------------------------------------------------------- helpers

def now_local() -> dt.datetime:
    return dt.datetime.now().astimezone()


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        cfg.update(saved)
        if not saved.get("recess_skipped_by_default"):  # one time: Recess isn't required, skip it like new setups
            if not any("recess" in s.lower() for s in cfg["skip_classes"]):
                cfg["skip_classes"] = list(cfg["skip_classes"]) + ["Recess"]
            cfg["recess_skipped_by_default"] = True
            try:
                CONFIG_PATH.write_text(json.dumps({**saved, "skip_classes": cfg["skip_classes"],
                                                   "recess_skipped_by_default": True}, indent=2), encoding="utf-8")
            except OSError:
                pass
    else:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps({**DEFAULT_CONFIG, "recess_skipped_by_default": True}, indent=2),
                               encoding="utf-8")
    return cfg


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.INFO)
    handlers = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
    if sys.stdout is not None:  # no console when started hidden (pythonw / from the GUI)
        handlers.append(logging.StreamHandler(sys.stdout))
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)


def hhmm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def in_school_hours(cfg: dict, now: dt.datetime) -> bool:
    if now.weekday() not in cfg["school_days"]:
        return False
    return hhmm(cfg["school_start"]) <= now.time() <= hhmm(cfg["school_end"])


def log_console_events() -> None:
    """Write a log line if the console window is closed or Windows ends the process (otherwise a stop is silent)."""
    if sys.platform != "win32":
        return
    names = {0: "Ctrl+C", 1: "Ctrl+Break", 2: "console window closed", 5: "user logged off", 6: "Windows shutting down"}
    handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)

    def handler(event: int) -> int:
        log.warning("Stopping: %s", names.get(event, f"console event {event}"))
        for h in log.handlers:
            h.flush()
        return 0  # let Windows continue with the default action

    log_console_events.handler = handler_type(handler)  # keep a reference
    ctypes.windll.kernel32.SetConsoleCtrlHandler(log_console_events.handler, True)


def keep_awake(on: bool) -> None:
    """Ask Windows not to sleep / turn off the display while classes may run."""
    if sys.platform != "win32":
        return
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x1, 0x2
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0)
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


def parse_iso(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def times_from_text(text: str, today: dt.date) -> list[dt.datetime]:
    out = []
    for h, m, ap in TIME_RE.findall(text):
        h = int(h) % 12 + (12 if ap.upper() == "P" else 0)
        out.append(dt.datetime.combine(today, dt.time(h, int(m))).astimezone())
    return out


# ----------------------------------------------------------------------------- data

@dataclass
class ClassEvent:
    key: str
    label: str
    text: str
    available: bool
    href: str | None
    start: dt.datetime | None
    end: dt.datetime | None
    item_index: int | None  # index of its [data-slot=carousel-item], None in fallback mode

    def short(self) -> str:
        t = self.start.strftime("%H:%M") if self.start else "??:??"
        return f"{t} {self.label}"


@dataclass
class JoinRecord:
    event: ClassEvent
    page: Page
    end: dt.datetime
    state: str = ""                         # "waiting" (Engageli queue), "room" (in class), "lobby" (bounced back)
    last_action: dt.datetime | None = None  # last join / reload, for the stuck-waiting check
    rejoins: int = 0
    closed_noted: bool = False              # tab closed (by us when switching, or by someone) - don't warn twice
    dry: bool = False
    left: bool = False                      # closed because the user chose Leave in the control panel
    class_url: str = ""                     # the Engageli room address, to reopen it directly if the tab closes


# ----------------------------------------------------------------------------- K12 home page

def ensure_home(page: Page, cfg: dict, state: dict) -> bool:
    """Load home.k12.com, logging in if needed. Returns True when the dashboard is shown."""
    page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60_000)
    password_box = page.locator("input[type='password']")
    dashboard = page.locator('[data-slot="card"]')
    try:
        password_box.or_(dashboard).first.wait_for(state="visible", timeout=45_000)
    except PWTimeout:
        log.warning("Home page did not load (url=%s)", page.url)
        return False

    if password_box.count() and password_box.first.is_visible():
        if not login(page, cfg, state):
            return False
    try:
        dashboard.first.wait_for(state="visible", timeout=45_000)
    except PWTimeout:
        log.warning("Dashboard did not appear (url=%s)", page.url)
        return False
    # let the widgets fetch their data
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PWTimeout:
        pass
    return True


def login(page: Page, cfg: dict, state: dict) -> bool:
    pw = keyring.get_password(KEYRING_SERVICE, cfg["username"])
    if not pw or state.get("login_failures", 0) >= 2:
        reason = "no saved password" if not pw else "automatic login failed twice"
        log.warning("Login needed (%s). Please log in by hand in the browser window; waiting...", reason)
        try:
            page.wait_for_url(re.compile(r"home\.k12\.com"), timeout=10 * 60_000)
            state["login_failures"] = 0
            return True
        except PWTimeout:
            return False

    log.info("Logging in as %s", cfg["username"])
    user_box = page.locator(
        "input:not([type='password']):not([type='hidden']):not([type='checkbox'])"
        ":not([type='submit']):not([type='button'])"
    ).first
    user_box.fill(cfg["username"])
    page.locator("input[type='password']").first.fill(pw)
    page.get_by_role("button", name=re.compile(r"log\s*in", re.I)).first.click()
    try:
        page.wait_for_url(re.compile(r"home\.k12\.com"), timeout=60_000)
        state["login_failures"] = 0
        log.info("Logged in")
        return True
    except PWTimeout:
        state["login_failures"] = state.get("login_failures", 0) + 1
        log.error("Login did not reach home.k12.com (url=%s)", page.url)
        return False


def events_card(page: Page) -> Locator | None:
    cards = page.locator('[data-slot="card"]').filter(has=page.locator('[data-slot="carousel-next"]'))
    with_label = cards.filter(has_text=EVENT_CARD_RE)
    if with_label.count():
        return with_label.first
    if cards.count():
        return cards.first
    return None


def go_button(scope: Locator) -> Locator:
    return scope.locator("a, button, [role='button'], [role='link']").filter(has_text=GO_RE)


def describe(scope: Locator, index: int | None, today: dt.date) -> ClassEvent:
    try:
        text = scope.inner_text(timeout=3_000).strip()
    except PlaywrightError:
        text = (scope.text_content() or "").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    meaningful = [ln for ln in lines if not EVENT_CARD_RE.fullmatch(ln) and ln.lower() not in NOISE_LINES
                  and not TIME_RE.search(ln)]
    label = " - ".join(meaningful[:2]) or text[:60]

    href, available = None, False
    go = go_button(scope)
    if go.count():
        info = go.first.evaluate(
            """el => {
                const a = el.closest('a') || el.querySelector('a');
                const dis = el.disabled || el.getAttribute('aria-disabled') === 'true'
                            || !!el.closest('[aria-disabled="true"]');
                return {href: a ? a.href : null, disabled: dis};
            }"""
        )
        href, available = info["href"], not info["disabled"]

    start = end = None
    session = None
    if href:
        q = parse_qs(urlparse(href).query)
        start = parse_iso(q.get("startTime", [None])[0])
        end = parse_iso(q.get("endTime", [None])[0])
        session = q.get("sessionId", [None])[0]
    if start is None:
        ts = times_from_text(text, today)
        if ts:
            start = ts[0]
            end = ts[1] if len(ts) > 1 else None
    key = f"{session}@{start.isoformat() if start else ''}" if session else f"{label}@{start.isoformat() if start else ''}"
    return ClassEvent(key, label, text, available, href, start, end, index)


def scan_events(page: Page, card: Locator) -> list[ClassEvent]:
    today = now_local().date()
    items = card.locator('[data-slot="carousel-item"]')
    n = items.count()
    if n:
        return [describe(items.nth(i), i, today) for i in range(n)]

    # Fallback: only the visible slide is in the DOM -> step through with the arrows.
    events, seen = [], set()
    prev = card.locator('[data-slot="carousel-previous"]')
    nxt = card.locator('[data-slot="carousel-next"]')
    for _ in range(20):
        if prev.is_disabled():
            break
        prev.click()
        page.wait_for_timeout(300)
    for _ in range(20):
        ev = describe(card, None, today)
        if ev.text in seen:
            break
        seen.add(ev.text)
        events.append(ev)
        if nxt.is_disabled():
            break
        nxt.click()
        page.wait_for_timeout(400)
    return events


# ----------------------------------------------------------------------------- daily schedule

STARTS_RE = re.compile(r"starts:?\s*(\d{1,2}:\d{2}\s*[AP]\.?\s*M\.?)", re.I)

# Rows of "Today's Focus > Class Connects": the largest element around each "Starts: 9:30 AM"
# that contains only that one start time.
FOCUS_ROWS_JS = r"""
() => {
  const re = /starts:?\s*\d{1,2}:\d{2}\s*[ap]\.?\s*m/ig;
  const count = el => ((el.textContent || '').match(re) || []).length;
  const leaves = [...document.querySelectorAll('body *')]
      .filter(el => count(el) === 1 && ![...el.children].some(c => count(c) === 1));
  const rows = new Set();
  for (let el of leaves) {
    while (el.parentElement && count(el.parentElement) === 1) el = el.parentElement;
    rows.add(el);
  }
  return [...rows].map(r => r.innerText || r.textContent || '');
}
"""


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


@dataclass
class Slot:
    """One class in today's schedule."""
    title: str
    course: str
    start: dt.datetime
    end: dt.datetime | None
    sources: list[str]

    def to_json(self) -> dict:
        return {"title": self.title, "course": self.course, "start": self.start.isoformat(),
                "end": self.end.isoformat() if self.end else None, "sources": self.sources}


def parse_focus_row(text: str, today: dt.date) -> Slot | None:
    m = STARTS_RE.search(text)
    if not m:
        return None
    start = times_from_text(m.group(1), today)[0]
    # e.g. "KF HOMEROOM | REQUIRED · Starts: 8:30 AM" / "Recess K_Faust_HR F" -> pieces without the noise
    parts = []
    for ln in STARTS_RE.sub(" ", text).splitlines():
        for piece in re.split(r"[|·•]", ln):
            piece = piece.strip(" -–\t")
            if piece and piece.lower() not in NOISE_LINES:
                parts.append(piece)
    if not parts:
        return None
    title = parts[-1]
    course = parts[0] if len(parts) > 1 else ""
    return Slot(title, course, start, None, ["todays_focus"])


def read_todays_focus(page: Page) -> list[Slot]:
    """Today's class connects from the 'Today's Focus' card (Class Connects tab)."""
    tab_re = re.compile(r"^\s*class\s*connects", re.I)
    for tab in (page.get_by_role("tab", name=tab_re), page.get_by_role("button", name=tab_re),
                page.get_by_text(tab_re)):
        try:
            if tab.count() and tab.first.is_visible():
                tab.first.click()
                page.wait_for_timeout(1_500)
                break
        except PlaywrightError:
            continue
    today = now_local().date()
    slots = []
    for text in page.evaluate(FOCUS_ROWS_JS):
        s = parse_focus_row(text, today)
        if s:
            slots.append(s)
    return slots


def event_title(ev: ClassEvent) -> str:
    parts = ev.label.split(" - ", 1)
    return parts[1] if len(parts) == 2 else parts[0]


def build_schedule(focus: list[Slot], events: list[ClassEvent]) -> list[Slot]:
    """Merge Today's Focus rows with the Events carousel (which adds end times once a link is open)."""
    merged: dict[tuple[str, str], Slot] = {}
    for s in focus:
        merged.setdefault((norm(s.title), s.start.isoformat()), s)
    today = now_local().date()
    for ev in events:
        if not ev.start or ev.start.date() != today:
            continue
        title = event_title(ev)
        key = (norm(title), ev.start.isoformat())
        if key in merged:
            s = merged[key]
            s.end = s.end or ev.end
            if "carousel" not in s.sources:
                s.sources.append("carousel")
        else:
            course = ev.label.split(" - ", 1)[0] if " - " in ev.label else ""
            merged[key] = Slot(title, course, ev.start, ev.end, ["carousel"])
    return sorted(merged.values(), key=lambda s: s.start)


def calendar_range(today: dt.date | None = None) -> tuple[dt.date, dt.date]:
    """The days read from K12's calendar: Monday of this week to Sunday of next week (the Week tab)."""
    today = today or now_local().date()
    monday = today - dt.timedelta(days=today.weekday())
    return monday, monday + dt.timedelta(days=13)


def calendar_url(first: dt.date, last: dt.date | None = None) -> str:
    """K12's own calendar data (what the Calendar page shows): every class with its real start and end."""
    last = last or first
    return f"https://home.k12.com/api/student/calendar/native-events?from={first:%Y-%m-%d}&to={last:%Y-%m-%d}"


def save_week(data: dict | None) -> int:
    """Keep the calendar's classes for the Week tab (week.json). Returns how many were saved."""
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return 0
    first, last = calendar_range()
    events = [{"title": e.get("title") or "", "course": e.get("courseName") or "", "start": e.get("startAt"),
               "end": e.get("endAt"), "platform": e.get("platform") or "", "attendance": e.get("attendance") or ""}
              for e in data["events"] if e.get("startAt") and not e.get("allDay")]
    WEEK_PATH.write_text(json.dumps({"fetched_at": now_local().isoformat(timespec="seconds"), "from": first.isoformat(),
                                     "to": last.isoformat(), "events": events}, indent=1), encoding="utf-8")
    return len(events)


def apply_calendar(slots: list[Slot], data: dict | None) -> int:
    """Set each class's end time from K12's calendar data. Returns how many classes it matched."""
    events = []
    for e in (data or {}).get("events", []) if isinstance(data, dict) else []:
        start, end = parse_iso(e.get("startAt")), parse_iso(e.get("endAt"))
        if start and end:
            events.append((norm(e.get("title") or ""), start, end))
    matched = 0
    for s in slots:
        same_time = [ev for ev in events if ev[1] == s.start]
        hit = next((ev for ev in same_time if ev[0] == norm(s.title)),
                   same_time[0] if len(same_time) == 1 else None)
        if hit:
            s.end = hit[2]
            matched += 1
            if "calendar" not in s.sources:
                s.sources.append("calendar")
    return matched


def read_calendar(home: Page) -> dict | None:
    """K12's calendar data for this week and next (today's end times + the Week tab), fetched with the
    browser's K12 login (no page is opened)."""
    try:
        r = home.context.request.get(calendar_url(*calendar_range()), timeout=30_000)
        if r.ok:
            data = r.json()
            save_week(data)
            return data
        log.warning("K12's calendar didn't answer (HTTP %s); end times come from the class links", r.status)
    except (PlaywrightError, ValueError) as e:
        log.warning("Could not read K12's calendar: %s", str(e).splitlines()[0])
    return None


def fetch_schedule(home: Page, cfg: dict, state: dict) -> tuple[list[Slot], bool] | None:
    """Read today's classes and save them to schedule.json.
    Returns (classes, whether Today's Focus could be read), or None if the dashboard failed."""
    if not ensure_home(home, cfg, state):
        return None
    try:
        focus = read_todays_focus(home)
    except PlaywrightError as e:
        log.warning("Could not read Today's Focus: %s", e)
        focus = []
    card = events_card(home)
    events = scan_events(home, card) if card is not None else []
    slots = build_schedule(focus, events)
    apply_calendar(slots, read_calendar(home))  # the real end times, as on the Calendar page
    if not slots and state.get("schedule"):
        # e.g. the internet dropped or K12 is slow: an empty read must not wipe today's good schedule
        log.warning("Today's classes couldn't be read (nothing found); keeping the earlier schedule")
        return None
    data = {"date": now_local().date().isoformat(), "fetched_at": now_local().isoformat(timespec="seconds"),
            "classes": [s.to_json() for s in slots]}
    SCHEDULE_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    table = "; ".join(f"{s.start:%H:%M}{'-' + format(s.end, '%H:%M') if s.end else ''} {s.title}" for s in slots)
    log.info("Schedule (%d from Today's Focus, %d from Events, %d end times from the calendar): %s", len(focus),
             len(events), sum("calendar" in s.sources for s in slots), table or "(none)")
    return slots, bool(focus)


def class_key(title: str, start: dt.datetime | None) -> str:
    """Identifies one class today, e.g. 'math k_faust_t1_hr f@11:30' (used by control.json)."""
    return f"{norm(title)}@{start:%H:%M}" if start else f"{norm(title)}@"


def skipped_today() -> set[str]:
    """Classes the user chose to Skip / Leave today in the control panel."""
    try:
        data = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if data.get("date") != now_local().date().isoformat():
        return set()
    return set(data.get("skip", []))


def pending_play(state: dict) -> dict | None:
    """A 'play recording' request from the control panel (control.json), if one is new."""
    try:
        data = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    req = data.get("play")
    if not req or req.get("requested") == state.get("play_done"):
        return None
    try:
        if now_local() - dt.datetime.fromisoformat(req["requested"]) > dt.timedelta(minutes=15):
            return None  # stale
    except (KeyError, ValueError, TypeError):
        return None
    state["play_done"] = req["requested"]
    return req


def nap(seconds: float) -> None:
    """Sleep, but wake up at once when the control panel writes a request (control.json changes)."""
    def stamp():
        try:
            return CONTROL_PATH.stat().st_mtime
        except OSError:
            return None
    start, end = stamp(), time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(min(1.0, max(0.0, end - time.monotonic())))
        if stamp() != start:
            return


def slot_done(s: Slot, state: dict) -> bool:
    t = norm(s.title)
    for j in state["joined"].values():
        if j.event.start == s.start and t in norm(j.event.text):
            return True
    return any(g.get("start") == s.start and t in g.get("text", "") for g in state["gave_up"])


def bring_into_view(page: Page, card: Locator, item: Locator, max_steps: int) -> bool:
    viewport = card.locator('[data-slot="carousel-content"]')
    viewport = viewport.first if viewport.count() else card
    prev = card.locator('[data-slot="carousel-previous"]')
    nxt = card.locator('[data-slot="carousel-next"]')

    def visible_now() -> bool:
        vb, ib = viewport.bounding_box(), item.bounding_box()
        if not vb or not ib:
            return False
        cx = ib["x"] + ib["width"] / 2
        return vb["x"] <= cx <= vb["x"] + vb["width"]

    for arrow in (prev, nxt):
        for _ in range(max_steps + 1):
            if visible_now():
                return True
            if not arrow.count() or arrow.is_disabled():
                break
            arrow.click()
            page.wait_for_timeout(400)
    return visible_now()


def open_event(ctx: BrowserContext, home: Page, ev: ClassEvent) -> Page | None:
    """Open the class room for an event; returns the Engageli page."""
    if ev.href and ev.href.startswith("http"):
        p = ctx.new_page()
        p.goto(ev.href, wait_until="domcontentloaded", timeout=60_000)
        return p

    # No usable link: click the real button like a person would.
    card = events_card(home)
    if card is None:
        return None
    if ev.item_index is not None:
        items = card.locator('[data-slot="carousel-item"]')
        item = items.nth(ev.item_index)
        if not bring_into_view(home, card, item, items.count()):
            log.warning("Could not scroll the carousel to %s", ev.short())
        target = go_button(item).first
    else:
        target = None
        nxt = card.locator('[data-slot="carousel-next"]')
        prev = card.locator('[data-slot="carousel-previous"]')
        for _ in range(20):
            if prev.is_disabled():
                break
            prev.click()
            home.wait_for_timeout(300)
        for _ in range(20):
            if ev.label in card.inner_text():
                target = go_button(card).first
                break
            if nxt.is_disabled():
                break
            nxt.click()
            home.wait_for_timeout(400)
        if target is None:
            return None

    try:
        with ctx.expect_page(timeout=15_000) as info:
            target.click()
        return info.value
    except PWTimeout:
        # it navigated in the same tab
        return home if "engageli" in home.url else None


# ----------------------------------------------------------------------------- Engageli

# (CSS selector or None, role-name pattern, visible-text pattern) for each Engageli control.
# The join button is <button id="join-classroom-button">Join live class</button> (older screens: "Join class").
JOIN_PATTERNS = ('#join-classroom-button, [data-testid="join-classroom-button"]',
                 re.compile(r"\bjoin\s+(live\s+)?class\b", re.I),
                 re.compile(r"^\s*join\s+(live\s+)?class\s*$", re.I))
ALLOW_PATTERNS = (None, re.compile(r"^\s*allow\s*$", re.I), re.compile(r"^\s*allow\s*$", re.I))
WITHOUT_PATTERNS = (None, re.compile(r"continue without access", re.I), re.compile(r"continue without access", re.I))


def classroom_pages(ctx: BrowserContext, first: Page) -> list[Page]:
    """The page we opened plus any Engageli tab it may have spawned."""
    pages = [] if first.is_closed() else [first]
    pages += [p for p in ctx.pages if p is not first and not p.is_closed() and "engageli" in p.url]
    return pages


def find_control(pages: list[Page], patterns) -> tuple[Page, Locator] | None:
    """Find a visible, enabled control in any page/frame: by its id first, then button/link role, then
    visible text (Engageli may render clickable <div>s without a button role, or put the app in an iframe)."""
    css, role_re, text_re = patterns
    for p in pages:
        for fr in p.frames:
            locs = [fr.locator(css)] if css else []
            locs += [fr.get_by_role("button", name=role_re), fr.get_by_role("link", name=role_re),
                     fr.get_by_text(text_re)]
            for loc in locs:
                try:
                    for i in range(min(loc.count(), 5)):
                        el = loc.nth(i)
                        if el.is_visible() and el.is_enabled() and el.get_attribute("aria-disabled") != "true" \
                                and el.get_attribute("aria-busy") != "true":
                            return p, el
                except PlaywrightError:
                    continue
    return None


WAITING_JS = r"""
() => {
  const b = document.querySelector('#join-classroom-button, [data-testid="join-classroom-button"]');
  const busy = !!(b && b.offsetParent !== null && (b.disabled || b.getAttribute('aria-busy') === 'true' || b.getAttribute('aria-disabled') === 'true'));
  return busy || /waiting for opening|entering\.\.\.|entering…/i.test(document.body ? document.body.innerText : '');
}
"""


def in_waiting_room(page: Page) -> bool:
    """After 'Join live class': Engageli shows 'Entering...' and 'waiting for opening' until the teacher opens."""
    for fr in page.frames:
        try:
            if fr.evaluate(WAITING_JS):
                return True
        except PlaywrightError:
            continue
    return False


def describe_pages(pages: list[Page]) -> str:
    parts = []
    for p in pages:
        frames = [f.url[:100] for f in p.frames[1:]]
        parts.append(f"{p.url[:120]}" + (f" (frames: {', '.join(frames)})" if frames else ""))
    return "; ".join(parts) or "(no page)"


def dump_pages(pages: list[Page], tag: str) -> None:
    DUMP_DIR.mkdir(exist_ok=True)
    stamp = now_local().strftime("%Y%m%d_%H%M%S")
    for i, p in enumerate(pages):
        try:
            p.screenshot(path=str(DUMP_DIR / f"{tag}_{stamp}_tab{i}.png"))
            for j, fr in enumerate(p.frames):
                html = f"<!-- {fr.url} -->\n" + fr.content()
                (DUMP_DIR / f"{tag}_{stamp}_tab{i}_frame{j}.html").write_text(html, encoding="utf-8")
        except PlaywrightError as e:
            log.warning("Could not save tab %d: %s", i, e)
    log.info("Saved the class page to dumps\\%s_%s_* for troubleshooting", tag, stamp)


MEDIA_BUTTONS = (("camera", "toggle-camera-button"), ("microphone", "toggle-mic-button"))


def turn_off_media(page: Page, camera: bool = True, mic: bool = True) -> None:
    """Switch Engageli's camera / microphone off if they're on. The buttons say "Turn camera off" /
    "Turn microphone off" while the device is on."""
    for (what, testid), wanted in zip(MEDIA_BUTTONS, (camera, mic)):
        if not wanted:
            continue
        sel = f'[data-testid="{testid}"], #{testid}-contained, button[aria-label="Turn {what} off" i]'
        for fr in page.frames:
            try:
                loc = fr.locator(sel)
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    label = (el.get_attribute("aria-label") or "").lower()
                    if el.is_visible() and re.search(rf"turn {what} off", label):
                        el.click(timeout=5_000)
                        page.wait_for_timeout(500)
                        after = (el.get_attribute("aria-label") or "").lower() if el.count() else ""
                        if re.search(rf"turn {what} off", after):
                            log.warning("Tried to turn the %s off, but it still looks on", what)
                        else:
                            log.info("Turned the %s off", what)
                        break
            except PlaywrightError as e:
                log.debug("%s button: %s", what, e)


def enter_classroom(ctx: BrowserContext, first: Page, timeout_s: int = 120,
                    media_off: tuple[bool, bool] = (True, True)) -> Page | None:
    """Allow camera/mic, switch them off (media_off = camera, mic), and click 'Join class'.
    Returns the joined page, or None."""
    try:
        first.wait_for_load_state("domcontentloaded", timeout=60_000)
    except (PWTimeout, PlaywrightError):
        pass
    log.info("Class page: %s", describe_pages(classroom_pages(ctx, first)))
    allow_clicks = join_clicks = 0
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        pages = classroom_pages(ctx, first)
        try:
            found = find_control(pages, JOIN_PATTERNS)
            if found:
                page, el = found
                page.bring_to_front()
                turn_off_media(page, *media_off)
                join_clicks += 1
                log.info("Clicking 'Join class' (try %d)", join_clicks)
                el.click(timeout=10_000)
                page.wait_for_timeout(5_000)
                if in_waiting_room(page):
                    log.info("Engageli is waiting for the teacher to open the class ('Entering...'); "
                             "staying in the queue - it enters by itself when the class opens")
                    return page
                if not find_control([page], JOIN_PATTERNS):
                    return page
                continue
            found = find_control(pages, ALLOW_PATTERNS)
            if found:
                page, el = found
                if allow_clicks < 3:
                    log.info("Clicking 'Allow' (camera + microphone)")
                    el.click(timeout=10_000)
                    allow_clicks += 1
                else:
                    without = find_control([page], WITHOUT_PATTERNS)
                    if without:
                        log.warning("Camera/mic permission not accepted; continuing without them")
                        without[1].click(timeout=10_000)
        except PlaywrightError as e:
            log.debug("classroom page busy: %s", e)
        time.sleep(1.5)

    pages = classroom_pages(ctx, first)
    log.error("'Join class' not found or did not work. Open tabs: %s", describe_pages(pages))
    dump_pages(pages, "class")
    return None


# ----------------------------------------------------------------------------- main loop

BROWSER_NAMES = {"chrome": "Google Chrome", "msedge": "Microsoft Edge", None: "Chromium"}


class DriverDied(Exception):
    """Playwright's own connection (its driver) is gone: start a fresh one."""


def launch(pw, cfg: dict, bad: set) -> tuple[BrowserContext, Page]:
    """Start the browser and check it really stays up (some computers close it right away); a browser
    that fails is skipped from then on (`bad`). Order: the chosen browser, then the other of Chrome/Edge."""
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    wanted = cfg["chrome_channel"] or None
    order = [wanted] + [c for c in ("chrome", "msedge") if c != wanted] if wanted else [None]
    last = "no browser left to try"
    tried = False
    for channel in order:
        if channel in bad:
            continue
        name = BROWSER_NAMES[channel]
        ctx = None
        first, tried = not tried, True
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR), channel=channel, headless=False, no_viewport=True,
                permissions=["camera", "microphone"],
                args=["--start-maximized", "--autoplay-policy=no-user-gesture-required"])
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.wait_for_timeout(2_500)  # a policy-blocked browser closes itself within moments
            page.evaluate("1")
        except PlaywrightError as e:
            last = str(e).splitlines()[0][:140]
            if "connection closed" in last.lower():
                if first:  # it took the driver down on its own: don't try it again
                    bad.add(channel)
                    log.warning("%s didn't work (%s); trying the next browser", name, last)
                raise DriverDied(last) from e
            bad.add(channel)
            log.warning("%s closed right after starting (%s); trying the next browser", name, last)
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
            continue
        if cfg["mute_home_page"]:
            ctx.add_init_script(MUTE_HOME_JS)
        log.info("Browser started (%s)", name)
        return ctx, page
    raise PlaywrightError(f"No browser could be started ({last})")


def poll(ctx: BrowserContext, cfg: dict, state: dict, dry_run: bool, wanted: list[Slot] | None = None) -> None:
    """Reload the dashboard and join the first joinable class (only those in `wanted`, if given)."""
    home: Page = state["home"]
    if home.is_closed():
        home = state["home"] = ctx.new_page()
    if not ensure_home(home, cfg, state):
        return
    card = events_card(home)
    if card is None:
        log.info("No Events card on the dashboard (no classes today?)")
        return

    events = scan_events(home, card)
    summary = "; ".join(f"{e.short()}{' [open]' if e.available else ''}" for e in events)
    if summary != state.get("last_summary"):
        log.info("Events: %s", summary or "(none)")
        state["last_summary"] = summary

    now = now_local()
    joined: dict[str, JoinRecord] = state["joined"]
    active = [j for j in joined.values() if not j.page.is_closed() and j.end > now]
    skip = [s.lower() for s in cfg["skip_classes"]]

    chosen = skipped_today()
    for ev in sorted(events, key=lambda e: e.start or now):
        if not ev.available or ev.key in joined:
            continue
        if class_key(event_title(ev), ev.start) in chosen:
            continue
        if any(s in ev.text.lower() for s in skip):
            continue
        if wanted is not None:
            matches = [w for w in wanted if norm(w.title) in norm(ev.text) and (ev.start is None or ev.start == w.start)]
            if not matches:
                continue
            for w in matches:  # the open link carries the real end time
                w.end = w.end or ev.end
        end = ev.end or ((ev.start or now) + dt.timedelta(minutes=cfg["default_class_minutes"]))
        if now >= end:
            continue
        others = [j for j in active if j.event.key != ev.key]
        lead = dt.timedelta(minutes=cfg["switch_early_minutes"] if others else cfg["join_early_minutes"])
        if ev.start and now < ev.start - lead:
            if state.get("waiting_for") != ev.key:
                log.info("Link for %s is open; will join at %s", ev.short(), (ev.start - lead).strftime("%H:%M"))
                state["waiting_for"] = ev.key
            continue

        if dry_run:
            log.info("[dry-run] would join %s (%s)", ev.short(), ev.href or "button click")
            joined[ev.key] = JoinRecord(ev, home, end, dry=True)
            return

        if ev.href and ev.href.startswith("http") and not re.search(r"invited-occurrence|engageli", ev.href):
            # e.g. Recess: its Go to Event opens a teacher's page (Canva), not a live class
            if ev.key not in state.setdefault("no_class", set()):
                state["no_class"].add(ev.key)
                log.info("No live class for %s (its Go to Event opens %s); not joining it",
                         ev.short(), urlparse(ev.href).netloc)
                state["gave_up"].append({"start": ev.start, "text": norm(ev.text)})
            continue
        attempts = state["attempts"].get(ev.key, 0)
        if attempts >= MAX_JOIN_ATTEMPTS:
            continue
        state["attempts"][ev.key] = attempts + 1
        log.info("Joining %s (attempt %d of %d)", ev.short(), attempts + 1, MAX_JOIN_ATTEMPTS)
        before = set(ctx.pages)
        class_page = open_event(ctx, home, ev)
        if class_page is None:
            log.error("Could not open the class link for %s", ev.short())
            return
        if class_page is home:
            state["home"] = ctx.new_page()
        joined_page = enter_classroom(ctx, class_page, media_off=media_prefs(cfg))
        if joined_page:
            log.info("Joined %s", ev.short())
            if cfg["close_previous_class"]:
                for j in others:
                    if not j.page.is_closed() and j.page is not joined_page:
                        log.info("Closing previous class %s", j.event.short())
                        j.closed_noted = True
                        j.page.close()
            # close a leftover redirect tab, if the class opened in another one
            if class_page is not joined_page and not class_page.is_closed() and class_page is not state["home"]:
                class_page.close()
            rec = JoinRecord(ev, joined_page, end, last_action=now_local(), class_url=joined_page.url)
            rec.state = classroom_state(joined_page)
            log.info("%s: %s", "Waiting room" if rec.state == "waiting" else "In class", ev.short())
            if rec.state == "room":
                turn_off_media(joined_page, *media_prefs(cfg))
            joined[ev.key] = rec
            state["attempts"][ev.key] = 0  # a later rejoin (tab closed, bounced) gets fresh attempts
        else:
            left = MAX_JOIN_ATTEMPTS - attempts - 1
            log.error("Could not join %s; %s", ev.short(),
                      f"will retry ({left} left)" if left else "giving up on this class - please join by hand")
            if not left:
                state["gave_up"].append({"start": ev.start, "text": norm(ev.text)})
            for p in ctx.pages:  # close the tabs this attempt opened
                if p not in before and p is not state["home"] and not p.is_closed():
                    p.close()
        return  # one join per poll


def media_prefs(cfg: dict) -> tuple[bool, bool]:
    return bool(cfg.get("camera_off", True)), bool(cfg.get("mic_off", True))


PLAYBACK_PATTERNS = ('#playback-join-classroom-button, [data-testid="playback-join-classroom-button"]',
                     re.compile(r"\bjoin playback room\b", re.I), re.compile(r"^\s*join playback room\s*$", re.I))
TOUR_PATTERNS = ('#skip-tour-welcome-page', re.compile(r"^\s*skip tour\s*$", re.I), re.compile(r"^\s*skip tour\s*$", re.I))
VIEW_RECORDING_RE = re.compile(r"view\s*recording", re.I)


def open_recording(ctx: BrowserContext, cfg: dict, state: dict, req: dict) -> None:
    """Open a class recording: the dashboard's 'View Recording' for that class, then Engageli's playback room."""
    title, nth = req["title"], int(req.get("nth", 0))
    log.info("Opening the recording of %s", title)
    home = state["home"]
    if not ensure_home(home, cfg, state):
        return
    card = events_card(home)
    items = card.locator('[data-slot="carousel-item"]') if card is not None else None
    found = [i for i in range(items.count()) if title in (items.nth(i).text_content() or "")] if items else []
    if not found:
        log.error("No 'View Recording' found for %s on the dashboard", title)
        return
    item = items.nth(found[min(nth, len(found) - 1)])
    btn = item.locator("a, button, [role='button'], [role='link']").filter(has_text=VIEW_RECORDING_RE)
    if not btn.count():
        log.error("%s has no recording on the dashboard (yet)", title)
        return
    bring_into_view(home, card, item, items.count())
    try:
        with ctx.expect_page(timeout=20_000) as info:
            btn.first.click()
        page = info.value
        page.wait_for_load_state("domcontentloaded", timeout=60_000)
    except (PWTimeout, PlaywrightError) as e:
        log.error("The recording didn't open: %s", str(e).splitlines()[0][:150])
        return
    state.setdefault("playback", []).append(page)
    page.bring_to_front()
    if "engageli" in page.url:
        enter_playback(page)
    else:
        log.info("Opened the recording link for %s: %s", title, page.url[:100])


def enter_playback(page: Page, timeout_s: int = 90) -> bool:
    """Engageli playback lobby: no camera/mic needed -> 'Join playback room', then skip the welcome tour."""
    joined = False
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            without = find_control([page], WITHOUT_PATTERNS)
            if without:
                without[1].click(timeout=10_000)
                page.wait_for_timeout(2_000)
                continue
            if not joined:
                turn_off_media(page, True, True)
                found = find_control([page], PLAYBACK_PATTERNS)
                if found:
                    found[1].click(timeout=10_000)
                    joined = True
                    page.wait_for_timeout(5_000)
                    continue
            else:
                tour = find_control([page], TOUR_PATTERNS)
                if tour:
                    tour[1].click(timeout=10_000)
                    page.wait_for_timeout(1_000)
                unavailable = page.get_by_text(re.compile(r"recording is unavailable", re.I))
                if unavailable.count() and unavailable.first.is_visible():
                    log.warning("Playback room opened, but Engageli says the recording is unavailable (not ready yet?)")
                else:
                    log.info("Playback room opened - the recording is ready to watch")
                return True
        except PlaywrightError as e:
            log.debug("playback page busy: %s", e)
        page.wait_for_timeout(1_500)
    log.error("Couldn't open the playback room")
    return False


def classroom_state(page: Page) -> str:
    """'closed', 'waiting' (queued until the teacher opens), 'lobby' (Join button usable again) or 'room'."""
    if page.is_closed():
        return "closed"
    if in_waiting_room(page):
        return "waiting"
    if find_control([page], JOIN_PATTERNS):
        return "lobby"
    return "room"


def page_alive(page: Page) -> bool:
    """False if the tab was closed. Pings the page, because the 'closed' signal only arrives
    with the next call into the browser - without this, a closed tab is noticed a cycle late."""
    if page.is_closed():
        return False
    try:
        page.evaluate("1")
        return True
    except PlaywrightError:
        return not page.is_closed()  # an error while navigating is not a closed tab


def rejoin_directly(ctx: BrowserContext, cfg: dict, j: JoinRecord) -> bool:
    """Reopen the class room at its known Engageli address - seconds, instead of going through the
    K12 dashboard again. Returns False if that didn't work (then the dashboard route is used)."""
    if not j.class_url.startswith("http"):
        return False
    started = time.monotonic()
    page = ctx.new_page()
    try:
        page.goto(j.class_url, wait_until="domcontentloaded", timeout=60_000)
        joined = enter_classroom(ctx, page, timeout_s=90, media_off=media_prefs(cfg))
    except PlaywrightError as e:
        log.warning("Reopening the class room failed: %s", str(e).splitlines()[0][:150])
        joined = None
    if joined is None:
        if not page.is_closed():
            page.close()
        return False
    j.page, j.closed_noted, j.last_action = joined, False, now_local()
    j.state = classroom_state(joined)
    log.info("Joined %s (rejoined in %d s)", j.event.short(), time.monotonic() - started)
    log.info("%s: %s", "Waiting room" if j.state == "waiting" else "In class", j.event.short())
    if j.state == "room":
        turn_off_media(joined, *media_prefs(cfg))
    return True


def watch_classes(ctx: BrowserContext, cfg: dict, state: dict) -> bool:
    """Check every class we joined that is still running: log when the room opens, rejoin if Engageli
    drops back to its lobby, reload if it's stuck waiting. Returns True while a class is running."""
    now = now_local()
    active = False
    stuck = dt.timedelta(minutes=cfg["waiting_reload_minutes"])
    skip = skipped_today()
    for key, j in list(state["joined"].items()):
        if j.dry or now >= j.end:
            continue
        name = j.event.short()
        chosen_skip = class_key(event_title(j.event), j.event.start) in skip
        if chosen_skip and not j.page.is_closed():
            log.info("Leaving %s (Leave was chosen in the control panel)", name)
            j.left = j.closed_noted = True
            j.page.close()
            continue
        if j.left and not chosen_skip:  # the Leave was undone while the class is still on
            log.info("Leave undone for %s; joining it again", name)
            del state["joined"][key]
            continue
        if not page_alive(j.page):
            if not j.closed_noted:  # closed by someone (we mark the tabs we close ourselves)
                log.warning("The class tab for %s was closed; joining it again", name)
                if not rejoin_directly(ctx, cfg, j):
                    del state["joined"][key]  # fall back: the schedule loop opens the class link again
            continue
        active = True
        try:
            st = classroom_state(j.page)
            if st != j.state:
                if st == "room":
                    log.info("In class: %s (the room is open)", name)
                    turn_off_media(j.page, *media_prefs(cfg))  # once, on entering; later changes are left alone
                elif st == "waiting":
                    log.info("Waiting room: %s", name)
                elif st == "lobby":
                    log.warning("Engageli is back at the 'Join live class' screen for %s; joining again", name)
                j.state = st

            if st == "lobby":
                if j.rejoins >= 5:
                    continue
                j.rejoins += 1
                j.last_action = now
                if enter_classroom(ctx, j.page, timeout_s=60, media_off=media_prefs(cfg)) is None:
                    log.error("Could not rejoin %s; opening its class link again", name)
                    j.closed_noted = True
                    j.page.close()
                    del state["joined"][key]  # the schedule loop opens the link again
                else:
                    j.state = classroom_state(j.page)
                    log.info("%s: %s (rejoined)", "Waiting room" if j.state == "waiting" else "In class", name)

            elif st == "waiting":
                started = j.event.start or j.last_action or now
                if now >= started + stuck and now - (j.last_action or now) >= stuck:
                    log.warning("Still waiting for the teacher to open %s; reloading the class page", name)
                    j.last_action = now
                    j.page.reload(wait_until="domcontentloaded", timeout=60_000)
                    if enter_classroom(ctx, j.page, timeout_s=90, media_off=media_prefs(cfg)):
                        j.state = classroom_state(j.page)
        except PlaywrightError as e:
            log.debug("class check failed for %s: %s", name, e)
    return active


def lead_time(cfg: dict, state: dict, now: dt.datetime) -> dt.timedelta:
    in_class = any(not j.page.is_closed() and j.end > now for j in state["joined"].values())
    return dt.timedelta(minutes=cfg["switch_early_minutes"] if in_class else cfg["join_early_minutes"])


def scheduled_step(ctx: BrowserContext, cfg: dict, state: dict, dry_run: bool) -> float:
    """Schedule mode: refresh the schedule when needed, join classes that are due.
    Returns how many seconds to sleep before the next step."""
    now = now_local()
    if now >= state["schedule_refresh_at"]:
        result = fetch_schedule(state["home"], cfg, state)
        if result is None:
            state["schedule_refresh_at"] = now + dt.timedelta(minutes=5)
        else:
            state["schedule"], focus_ok = result
            state["schedule_ok"] = focus_ok
            state["schedule_refresh_at"] = now + dt.timedelta(minutes=cfg["schedule_refresh_minutes"])
            if not focus_ok:
                log.warning("Today's Focus could not be read; checking the Events card every %ds instead",
                            cfg["poll_seconds"])

    in_class = watch_classes(ctx, cfg, state)
    cap = 10 if in_class else 60  # check a running class every 10 s

    if not state["schedule_ok"]:  # fallback: the old minute-by-minute check
        poll(ctx, cfg, state, dry_run)
        return min(cfg["poll_seconds"], cap)

    now = now_local()
    skip = [s.lower() for s in cfg["skip_classes"]]
    chosen = skipped_today()
    default_len = dt.timedelta(minutes=cfg["default_class_minutes"])
    pending = [s for s in state["schedule"]
               if not slot_done(s, state) and now < (s.end or s.start + default_len)
               and class_key(s.title, s.start) not in chosen
               and not any(k in f"{s.course} {s.title}".lower() for k in skip)]
    lead = lead_time(cfg, state, now)
    due = [s for s in pending if now >= s.start - lead]
    if due:
        poll(ctx, cfg, state, dry_run, wanted=due)
        still = [s for s in due if not slot_done(s, state)]
        for s in still:
            if state["waiting_link"].get(s.title) != s.start:
                log.info("%s %s is not joined yet; trying again every 30 s", f"{s.start:%H:%M}", s.title)
                state["waiting_link"][s.title] = s.start
        return min(30, cap) if still else 1

    upcoming = [s.start - lead for s in pending]
    wake = min(upcoming + [state["schedule_refresh_at"]])
    nxt = min(pending, key=lambda s: s.start) if pending else None
    msg = f"Next: {nxt.title} at {nxt.start:%H:%M} (joining {nxt.start - lead:%H:%M})" if nxt else "No more classes today"
    if state.get("last_next_msg") != msg:
        log.info(msg)
        state["last_next_msg"] = msg
    return max(1.0, min((wake - now_local()).total_seconds(), cap))


def run(cfg: dict, args) -> None:
    state = {"joined": {}, "attempts": {}, "day": None, "home": None, "bad_browsers": set()}
    while True:  # one Playwright driver per pass; a new one if it dies
        try:
            if run_with_driver(cfg, args, state):
                return
        except DriverDied as e:
            log.warning("Playwright's connection was lost (%s); starting it again", e)
            state["home"] = None
            time.sleep(3)


def run_with_driver(cfg: dict, args, state: dict) -> bool:
    """The main loop on one Playwright driver. Returns True when finished (tool runs)."""
    ctx: BrowserContext | None = None
    closed = {"flag": False}
    tool = args.once or args.schedule or args.dump

    cfg_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else None
    with sync_playwright() as pw:
        while True:
            # pick up config.json edits without a restart
            mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else None
            if mtime != cfg_mtime:
                cfg_mtime = mtime
                try:
                    cfg = load_config()
                    log.info("Reloaded config.json (hours %s-%s)", cfg["school_start"], cfg["school_end"])
                except (ValueError, OSError) as e:
                    log.error("config.json has an error, keeping the previous settings: %s", e)

            now = now_local()
            if state["day"] != now.date():
                state.update(day=now.date(), joined={}, attempts={}, last_summary=None, waiting_for=None,
                             schedule=[], schedule_ok=False, schedule_refresh_at=now, waiting_link={},
                             gave_up=[], last_next_msg=None)

            outside = not args.ignore_hours and not in_school_hours(cfg, now)
            play = None if tool else pending_play(state)  # "play recording" from the control panel
            state["playback"] = [p for p in state.get("playback", []) if not p.is_closed()]
            if outside and not play:
                if ctx is not None and not state["playback"]:  # keep it while a recording is being watched
                    log.info("Outside school hours: closing browser")
                    try:
                        ctx.close()
                    except PlaywrightError:
                        pass
                    ctx = None
                    keep_awake(False)
                if args.once:
                    log.info("Outside school hours (use --ignore-hours to test now)")
                    return True
                nap(60)
                continue

            try:
                if ctx is None or closed["flag"] or state["home"] is None:
                    if ctx is not None:  # the old browser is gone or unusable: start cleanly
                        try:
                            ctx.close()
                        except Exception:
                            pass
                    ctx, closed["flag"] = None, False
                    new_ctx, page = launch(pw, cfg, state["bad_browsers"])
                    new_ctx.on("close", lambda _: closed.__setitem__("flag", True))
                    ctx, state["home"], state["joined"] = new_ctx, page, {}
                    if cfg["keep_pc_awake"]:
                        keep_awake(True)
                if play:
                    open_recording(ctx, cfg, state, play)
                    if outside:
                        continue
                if args.dump:
                    dump(state["home"], cfg, state)
                    return True
                if args.schedule:
                    fetch_schedule(state["home"], cfg, state)
                    log.info("Saved to %s", SCHEDULE_PATH.name)
                    return True
                if args.once:
                    fetch_schedule(state["home"], cfg, state)
                    poll(ctx, cfg, state, args.dry_run)
                    return True
                sleep_s = scheduled_step(ctx, cfg, state, args.dry_run)
            except DriverDied:
                raise
            except PlaywrightError as e:
                sleep_s = cfg["poll_seconds"]
                msg = str(e).splitlines()[0][:200]
                if "connection closed" in msg.lower():
                    raise DriverDied(msg) from e
                if closed["flag"]:
                    log.warning("Browser window was closed; reopening")
                elif ctx is None:
                    log.error("Could not start a browser: %s - trying again in a minute", msg)
                else:
                    log.error("Error during poll: %s", msg)
                if ctx is not None and (closed["flag"] or state["home"] is None or not page_alive(state["home"])):
                    state["home"] = None  # restart the browser on the next pass
                if tool:
                    return True
            except Exception:
                sleep_s = cfg["poll_seconds"]
                log.exception("Unexpected error")
                if tool:
                    return True

            nap(sleep_s)


def dump(home: Page, cfg: dict, state: dict) -> None:
    DUMP_DIR.mkdir(exist_ok=True)
    stamp = now_local().strftime("%Y%m%d_%H%M%S")
    ok = ensure_home(home, cfg, state)
    (DUMP_DIR / f"home_{stamp}.html").write_text(home.content(), encoding="utf-8")
    home.screenshot(path=str(DUMP_DIR / f"home_{stamp}.png"), full_page=True)
    log.info("Saved dumps/home_%s.html/.png (dashboard loaded: %s)", stamp, ok)
    card = events_card(home) if ok else None
    if card is None:
        log.info("Events card not found")
        return
    for ev in scan_events(home, card):
        log.info("  %-5s %s | start=%s end=%s | href=%s", "OPEN" if ev.available else "-", ev.label,
                 ev.start, ev.end, ev.href)


def credentials_saved(cfg: dict) -> bool:
    """A K12 username in the settings and its password in Windows Credential Manager."""
    try:
        return bool(cfg.get("username") and keyring.get_password(KEYRING_SERVICE, cfg["username"]))
    except Exception:
        return False


def wait_for_credentials(cfg: dict) -> dict:
    """Nothing is opened or joined until the K12 username and password are saved (in the app's first-start
    prompt or Settings). Checks once a minute; returns the settings once they are there."""
    log.warning("No K12 username/password saved yet - open K12 AutoJoin and save them. "
                "Nothing is joined until then; waiting...")
    while not credentials_saved(cfg):
        nap(60)
        cfg = load_config()
    log.info("K12 username and password saved (user=%s) - starting", cfg["username"])
    return cfg


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Auto-join K12 Class Connect sessions")
    ap.add_argument("--set-password", action="store_true", help="save the K12 password in Windows Credential Manager")
    ap.add_argument("--dry-run", action="store_true", help="detect classes but do not join")
    ap.add_argument("--once", action="store_true", help="run a single check and exit")
    ap.add_argument("--ignore-hours", action="store_true", help="run even outside school days/hours")
    ap.add_argument("--dump", action="store_true", help="save the home page HTML/screenshot and list detected events")
    ap.add_argument("--schedule", action="store_true", help="read today's classes, save schedule.json and exit")
    args = ap.parse_args(argv)
    if args.schedule:
        args.ignore_hours = True

    prepare_data_dir()
    cfg = load_config()
    if args.set_password:
        if not cfg["username"]:
            cfg["username"] = input("K12 username: ").strip()
            CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        pw = getpass.getpass(f"K12 password for {cfg['username']}: ")
        keyring.set_password(KEYRING_SERVICE, cfg["username"], pw)
        print("Saved in Windows Credential Manager (service 'k12-autojoin').")
        return

    setup_logging()
    log_console_events()
    log.info("K12 auto-join started (user=%s, hours %s-%s)", cfg["username"] or "(none yet)",
             cfg["school_start"], cfg["school_end"])
    try:
        if not credentials_saved(cfg):
            if args.once or args.schedule or args.dump or args.dry_run:
                log.error("No K12 username/password saved yet - save them in K12 AutoJoin first")
                return
            cfg = wait_for_credentials(cfg)
        if cfg.get("browser_mode") == "normal" and not args.dump:
            import normal_mode  # the user's normal Chrome, via Windows UI Automation
            normal_mode.run(cfg, args)
        else:
            run(cfg, args)
    except KeyboardInterrupt:
        log.info("Stopped")
    except BaseException:
        log.exception("Crashed")
        raise
    finally:
        keep_awake(False)


if __name__ == "__main__":
    main()
