"""
K12 AutoJoin tray icon (🎓 in the notification area). It lives inside the app (gui.py): closing the
window hides it here, and Open / double-click shows it again.

- The dot on the icon shows the status: green = in class / running, amber = joining or waiting,
  red = stopped or not in class when it should be, grey = outside school hours.
- Menu: status line, Open K12 AutoJoin, Start / Stop auto-joiner, Quit (closes the app; the
  auto-joiner keeps running in the background).
- Windows notifications (setting "notifications") from what the auto-joiner logs.
- Late-join alarm (setting "late_alarm"): a notification + sound when the child isn't in class
  `late_alarm_minutes` after a class started; repeats every 5 minutes until it's fixed.
"""
from __future__ import annotations

import datetime as dt
import re
import threading
import time
from collections.abc import Callable

import backend as be
import k12_autojoin as core

ALARM_REPEAT = dt.timedelta(minutes=5)
CLASS_RE = re.compile(r"(\d{2}:\d{2}) .*? - (.+?)(?: \(.*\))?$")


def nice_class(text: str) -> str:
    """'11:30 KF MATH K - Math K_Faust_T1_HR F (the room is open)' -> 'Math K_Faust_T1_HR F (11:30)'"""
    m = CLASS_RE.search(text)
    return f"{m.group(2)} ({m.group(1)})" if m else text


def notification_for(line: str) -> tuple[str, str] | None:
    """Map an auto-joiner log line to a (title, message) notification, or None."""
    msg = line[28:] if len(line) > 28 else line  # strip "2026-12-15 11:42:51 INFO    "
    if msg.startswith("In class: "):
        return "In class ✔", nice_class(msg[len("In class: "):])
    if "giving up on this class" in msg:
        return "Couldn't join a class", nice_class(msg.split("Could not join ", 1)[-1].split(";")[0]) + \
            " - please join it by hand"
    if "was closed; joining it again" in msg:
        return "Class tab was closed", "Joining it again..."
    if msg.startswith(("Stop requested", "stop.ps1 is stopping", "Stopping:")):
        return "Auto-joiner stopped", "Classes won't be joined until it's started again"
    if msg.startswith("Crashed"):
        return "Auto-joiner crashed", "Open the control panel and press Start"
    if msg.startswith("Login needed"):
        return "K12 login needed", "Please log in by hand in the auto-joiner's browser window"
    return None


TOOLTIP_MAX = 127  # Windows limit for a tray icon's hover text (line breaks allowed)


def current_class(rows: list[dict], now: dt.datetime) -> dict | None:
    """The class running right now (not skipped / left), if any."""
    return next((r for r in rows if r["_start"] <= now < r["_end"] and r["action"] != "undo"
                 and not r["status"].startswith(("Skipped", "Left"))), None)


def fit_tooltip(lines: list[str], title: str) -> str:
    """Join lines for the tooltip within Windows' 127 characters. If it's too long: first drop the
    'Today' tally (last line), then shorten the class name, then drop the 'K12 AutoJoin' header."""
    def size(ls: list[str]) -> int:
        return len("\n".join(ls))
    if size(lines) > TOOLTIP_MAX and len(lines) > 2 and lines[-1].startswith("Today:"):
        lines = lines[:-1]
    if size(lines) > TOOLTIP_MAX and title and len(title) > 18:
        short = title[:max(18, len(title) - (size(lines) - TOOLTIP_MAX) - 1)].rstrip() + "…"
        lines = [ln.replace(title, short) for ln in lines]
    if size(lines) > TOOLTIP_MAX and lines and lines[0] == "K12 AutoJoin":
        lines = lines[1:]
    return "\n".join(lines)[:TOOLTIP_MAX]


def status_summary(rows: list[dict], now: dt.datetime, cfg: dict, running: bool,
                   school_hours: bool) -> tuple[str, str, str]:
    """(icon dot, one-line menu status, multi-line hover tooltip with numbers)."""
    counted = [r for r in rows if not r["status"].startswith(("Skipped", "Left"))]
    joined = sum(r["color"] in ("positive", "info") for r in counted)
    to_go = sum(r["color"] in ("primary", "warning") for r in counted)
    tally = f"Today: {joined} joined · {to_go} to go" if rows else ""
    lead = dt.timedelta(minutes=cfg.get("join_early_minutes", 5))
    cur = current_class(rows, now)
    nxt = next((r for r in counted if r["color"] == "primary"), None)

    def next_line() -> str:
        if not nxt:
            return "No more classes today" if rows else ""
        join_at = nxt["_start"] - lead
        when = f"joins in {be.until(join_at - now)}" if running else f"starts in {be.until(nxt['_start'] - now)}"
        return f"Next: {nxt['title']} at {be.t12(nxt['_start'])} ({when})"

    if cur:
        total = (cur["_end"] - cur["_start"]).total_seconds()
        pct = int(min(max((now - cur["_start"]).total_seconds() / total, 0), 1) * 100) if total > 0 else 0
        left = f"{be.until(cur['_end'] - now)} left (ends {be.t12(cur['_end'])})"
        if cur["status"] == "In class now":
            dot, head = "green", f"In class: {cur['title']}"
            detail = f"{pct}% done · {left}"
        elif cur["status"] == "Waiting for teacher":
            dot, head = "amber", f"Waiting for teacher: {cur['title']}"
            detail = f"Class {pct}% through · {left}"
        else:
            dot = "red" if not running else "amber"
            head = f"{cur['title']}: {cur['status']}"
            mins = int((now - cur["_start"]).total_seconds() // 60)
            detail = f"Started {mins} min ago · {left}"
        menu = f"{head} · {pct}%"
        lines = ["K12 AutoJoin", head, detail, tally]
        title = cur["title"]
    elif running:
        dot = "green" if school_hours else "grey"
        head = "Running" if school_hours else "Running (outside school hours)"
        menu = f"Running · next: {nxt['title']} in {be.until(nxt['_start'] - lead - now)}" if nxt else head
        lines = ["K12 AutoJoin", head, next_line(), tally]
        title = nxt["title"] if nxt else ""
    else:
        dot = "red" if school_hours else "grey"
        menu = "Auto-joiner stopped"
        lines = ["K12 AutoJoin", "Auto-joiner stopped", next_line(), tally]
        title = nxt["title"] if nxt else ""
    return dot, menu, fit_tooltip([ln for ln in lines if ln], title)


def play_alarm() -> None:
    try:
        import winsound
        for _ in range(3):
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS)
            time.sleep(0.4)
    except Exception:
        pass


class Tray:
    def __init__(self, on_open: Callable[[], None], on_quit: Callable[[], None]) -> None:
        import pystray
        self.pystray = pystray
        self.on_open = on_open
        self.on_quit = on_quit
        self.running = False
        self.text = "Starting..."
        self.dot = "grey"
        self.log_pos = core.LOG_PATH.stat().st_size if core.LOG_PATH.exists() else 0
        self.alarmed: dict[str, dt.datetime] = {}
        self.autostart: bool | None = None  # starts with Windows: True / paused: False / not installed: None
        self.ticks = 0
        self.stop_event = threading.Event()
        item = pystray.MenuItem
        self.icon = pystray.Icon(
            "K12AutoJoin", be.render_icon(64, self.dot), "K12 AutoJoin",
            pystray.Menu(
                item(lambda _: self.text, None, enabled=False),
                pystray.Menu.SEPARATOR,
                item("Open K12 AutoJoin", self.open_panel, default=True),
                item(lambda _: "Stop auto-joining" if self.running else "Start auto-joining", self.toggle_joiner),
                item("Start with Windows", self.toggle_autostart, checked=lambda _: bool(self.autostart),
                     enabled=lambda _: self.autostart is not None),
                pystray.Menu.SEPARATOR,
                # Quit closes only the app (window + tray); a running auto-joiner is a separate program
                item(lambda _: "Quit (the auto-joiner keeps running)" if self.running else "Quit", self.quit),
            ))

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        threading.Thread(target=self.icon.run, kwargs={"setup": self.loop}, daemon=True, name="tray").start()

    def stop(self) -> None:
        self.stop_event.set()
        try:
            self.icon.stop()
        except Exception:
            pass

    # ---------------------------------------------------------------- menu actions
    def open_panel(self, *_):
        self.on_open()

    def toggle_joiner(self, *_):
        if not self.running and not core.credentials_saved(core.load_config()):
            self.notify("K12 AutoJoin", be.NEED_CREDENTIALS)
            self.on_open()  # the app asks for them
            return
        action = (lambda: be.stop_joiner("the tray icon")) if self.running else be.start_joiner
        self.running = not self.running  # show the new state at once; tick() confirms it
        self.icon.update_menu()
        threading.Thread(target=action, daemon=True).start()

    def toggle_autostart(self, *_):
        def work():
            be.set_autostart(not self.autostart)
            self.autostart = be.autostart_enabled()
            self.icon.update_menu()
        threading.Thread(target=work, daemon=True).start()

    def quit(self, *_):
        self.stop()
        self.on_quit()

    def notify(self, title: str, message: str) -> None:
        try:
            self.icon.notify(message, title)
        except Exception:
            pass

    # ---------------------------------------------------------------- watching
    def new_log_lines(self) -> list[str]:
        if not core.LOG_PATH.exists():
            return []
        size = core.LOG_PATH.stat().st_size
        if size < self.log_pos:
            self.log_pos = 0
        if size == self.log_pos:
            return []
        with core.LOG_PATH.open("rb") as f:
            f.seek(self.log_pos)
            chunk = f.read().decode("utf-8", "replace")
        self.log_pos = size
        return [ln for ln in chunk.splitlines() if ln.strip()]

    def tick(self) -> None:
        cfg = core.load_config()
        now = dt.datetime.now()
        status = be.joiner_status()
        self.running = status["running"] and not status["tool"]
        rows, _ = be.class_rows(cfg, now, be.read_log(150_000), self.running)

        # notifications from new log lines
        for ln in self.new_log_lines():
            n = notification_for(ln)
            if n and cfg.get("notifications", True):
                self.notify(*n)

        # current state -> icon dot, menu status line, hover tooltip
        dot, self.text, tooltip = status_summary(rows, now, cfg, self.running,
                                                 core.in_school_hours(cfg, now.astimezone()))
        current = current_class(rows, now)

        # late-join alarm
        if cfg.get("late_alarm", True) and current and current["status"] not in be.IN_CLASS:
            late = dt.timedelta(minutes=int(cfg.get("late_alarm_minutes", 2)))
            last = self.alarmed.get(current["key"])
            if now >= current["_start"] + late and (last is None or now - last >= ALARM_REPEAT):
                self.alarmed[current["key"]] = now
                mins = int((now - current["_start"]).total_seconds() // 60)
                self.notify(f"Not in class: {current['title']}",
                            f"Started {mins} min ago - {current['status']}. Open the control panel.")
                if cfg.get("late_alarm_sound", True):
                    threading.Thread(target=play_alarm, daemon=True).start()

        if dot != self.dot:
            self.dot = dot
            self.icon.icon = be.render_icon(64, dot)
        if tooltip != self.icon.title:
            self.icon.title = tooltip
        self.icon.update_menu()

    def loop(self, icon) -> None:
        icon.visible = True
        while not self.stop_event.is_set():
            try:
                if self.ticks % 6 == 0:  # every ~30 s: is starting with Windows on or paused?
                    self.autostart = be.autostart_enabled()
                if self.ticks == 1:  # Windows has registered the icon by now: show it next to the clock
                    be.promote_tray_icon()
                self.ticks += 1
                self.tick()
            except Exception:
                pass
            self.stop_event.wait(5)
