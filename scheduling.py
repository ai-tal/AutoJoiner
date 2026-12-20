"""
Today's classes and when to join them: the rules both browser modes share (k12_autojoin.py for its own
browser, normal_mode.py for the user's normal Chrome), and the control panel's skip rule.
No browser code here, so it is tested offline (tests\\test_scheduling.py).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


def norm(text: str) -> str:
    return " ".join(text.lower().split())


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


def class_key(title: str, start: dt.datetime | None) -> str:
    """Identifies one class today, e.g. 'math k_faust_t1_hr f@11:30' (Skip / Leave in control.json)."""
    return f"{norm(title)}@{start:%H:%M}" if start else f"{norm(title)}@"


def blocked(cfg: dict, *text: str) -> bool:
    """Never auto-joined: the text (course, title...) contains a 'Never auto-join' entry, e.g. Recess."""
    joined = " ".join(text).lower()
    return any(term.lower() in joined for term in cfg.get("skip_classes", []))


def parse_iso(s: str | None) -> dt.datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def apply_calendar(slots: list[Slot], data: dict | None) -> int:
    """Set each class's end time from K12's calendar data. The event with the same start and title wins (the
    first one, if listed twice); a different title only when it is the one event at that time (renamed).
    Returns how many classes it matched."""
    exact, at = {}, {}
    for e in (data.get("events") or []) if isinstance(data, dict) else []:
        start, end = (parse_iso(e.get("startAt")), parse_iso(e.get("endAt"))) if isinstance(e, dict) else (None, None)
        if start and end:
            exact.setdefault((start, norm(str(e.get("title") or ""))), end)
            at[start] = None if start in at else end  # None: more than one event at that time
    matched = 0
    for s in slots:
        end = exact.get((s.start, norm(s.title))) or at.get(s.start)
        if end:
            s.end, matched = end, matched + 1
            if "calendar" not in s.sources:
                s.sources.append("calendar")
    return matched


def plan(slots: list[Slot], cfg: dict, now: dt.datetime, in_class: bool, skipped: set[str],
         done) -> tuple[list[Slot], Slot | None, dt.timedelta]:
    """(classes to join now, the next class after them, how early classes are joined). A class is left out
    when it is over, skipped today (`skipped` keys), never auto-joined (setting) or done(slot, key) says
    the mode has joined it or given up. In a class, the next one is joined later (switch_early_minutes)."""
    lead = dt.timedelta(minutes=cfg["switch_early_minutes" if in_class else "join_early_minutes"])
    length = dt.timedelta(minutes=cfg["default_class_minutes"])
    due, upcoming = [], None
    for s in slots:
        key = class_key(s.title, s.start)
        if now >= (s.end or s.start + length) or key in skipped or blocked(cfg, s.course, s.title) or done(s, key):
            continue
        if now >= s.start - lead:
            due.append(s)
        elif upcoming is None or s.start < upcoming.start:
            upcoming = s
    return due, upcoming, lead


def sleep_seconds(upcoming: Slot | None, lead: dt.timedelta, refresh_at: dt.datetime, now: dt.datetime,
                  cap: float) -> float:
    """Sleep until the next class's join time or the next schedule read, whichever is first (1 s to `cap`)."""
    wake = min(refresh_at, upcoming.start - lead) if upcoming else refresh_at
    return max(1.0, min((wake - now).total_seconds(), cap))


def schedule_table(slots: list[Slot]) -> str:
    """'09:00-09:30 Recess; 10:00 Homeroom ...' for the log."""
    return "; ".join(f"{s.start:%H:%M}{'-' + format(s.end, '%H:%M') if s.end else ''} {s.title}" for s in slots)
