"""
"My normal Chrome" mode of the auto-joiner (setting browser_mode = "normal").

For computers that close any browser the auto-joiner controls (e.g. school-managed laptops): classes are
opened in the user's regular Chrome and joined through Windows UI Automation (chrome_ui.py).
Same schedule, timing, Skip/Leave and log lines as the normal auto-joiner, so the control panel,
tray, notifications and late-join alarm work unchanged.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import chrome_ui as cu
import k12_autojoin as core
from k12_autojoin import log

MAX_ATTEMPTS = 3


@dataclass
class Joined:
    slot: core.Slot
    url: str
    title: str
    end: dt.datetime
    waiting: bool
    left: bool = False


def short(s: core.Slot) -> str:
    return f"{s.start:%H:%M} {s.course} - {s.title}"


def save_schedule(slots: list[core.Slot], st: dict) -> None:
    table = core.save_schedule(slots)
    if table != st.get("last_table"):  # log only changes (the dashboard is read before every join)
        st["last_table"] = table
        log.info("Schedule (%d from Today's Focus, %d end times from the calendar, read in normal Chrome): %s",
                 len(slots), sum("calendar" in s.sources for s in slots), table or "(none)")


def read(cfg: dict, st: dict) -> list | None:
    """Read the dashboard in Chrome; update the schedule (keeping it if the read came back empty)."""
    now = core.now_local()
    in_class = next((j.title for j in st.get("joined", {}).values() if not j.left and j.title and now < j.end), None)
    result = cu.read_dashboard(cfg, restore=in_class)  # then show the class tab again
    if result is None:
        return None
    slots, links = result
    # the real end times, from K12's calendar data - opened in Chrome once a day, then reused
    if slots and st.get("calendar_day") != now.date():
        data = cu.read_calendar()
        cu.back_to(in_class)
        if core.apply_calendar(slots, data):
            st.update(calendar=data, calendar_day=now.date())
        else:
            log.warning("Couldn't read K12's calendar in Chrome; end times come from the class links")
    else:
        core.apply_calendar(slots, st.get("calendar"))
    # otherwise from the class links once they're open, else from the earlier read (the first match wins)
    link_end = {l.start: l.end for l in reversed(links)}
    old_end = {(o.title, o.start): o.end for o in reversed(st["schedule"])}
    for s in slots:
        s.end = s.end or link_end.get(s.start) or old_end.get((s.title, s.start))
    if slots or not st["schedule"]:
        st["schedule"] = slots
        save_schedule(slots, st)
    else:
        log.warning("Today's classes couldn't be read (nothing found); keeping the earlier schedule")
    return links


def run(cfg: dict, args) -> None:
    if not cu.chrome_path():
        log.error("'My normal Chrome' needs Google Chrome, which isn't installed")
        return
    log.info("Mode: my normal Chrome (classes open in your regular Chrome)")
    st = {"day": None}
    for cfg in core.live_settings(cfg):
        now = core.now_local()
        if st["day"] != now.date():
            st.update(day=now.date(), schedule=[], refresh_at=now, joined={}, attempts={}, waiting_link=set())
        play = None if (args.once or args.schedule) else core.pending_play(st)
        if play:  # "play recording" from the control panel - also outside school hours
            try:
                titles = [c["title"] for c in core.read_json(core.SCHEDULE_PATH).get("classes", [])]
                cu.open_recording(cfg, play["title"], int(play.get("nth", 0)), titles or [play["title"]])
            except Exception:
                log.exception("Opening the recording failed")
        if not args.ignore_hours and not core.in_school_hours(cfg, now):
            if args.once or args.schedule:
                log.info("Outside school hours (use --ignore-hours to test now)")
                return
            core.nap(60)
            continue
        try:
            sleep_s = step(cfg, st, args)
        except Exception:
            log.exception("Unexpected error")
            sleep_s = 60
        if args.once or args.schedule:
            return
        core.nap(sleep_s)


def step(cfg: dict, st: dict, args) -> float:
    now = core.now_local()
    if now >= st["refresh_at"] or args.schedule:
        links = read(cfg, st)
        st["refresh_at"] = now + dt.timedelta(minutes=cfg["schedule_refresh_minutes"] if links is not None else 5)
        if args.schedule:
            return 0

    chosen = core.skipped_today()
    media = core.media_prefs(cfg)
    # ---- watch the classes we joined
    in_class = False
    for key, j in list(st["joined"].items()):
        if args.dry_run or now >= j.end:  # a test run joined nothing: nothing to watch
            continue
        if key in chosen:
            if not j.left:
                log.info("Leaving %s (Leave was chosen in the control panel)", short(j.slot))
                cu.close_tab(j.title)
                j.left = True
            continue
        if j.left:  # Leave undone
            log.info("Leave undone for %s; joining it again", short(j.slot))
            del st["joined"][key]
            continue
        in_class = True
        if j.waiting and cu.state_of(j.title) == "room":
            j.waiting = False
            log.info("In class: %s (the room is open)", short(j.slot))
        if not cu.tab_open(j.title):
            log.warning("The class tab for %s was closed; joining it again", short(j.slot))
            again = cu.join(j.url, *media)
            if again:
                j.title, j.waiting = again.title, again.waiting
                log.info("Joined %s (rejoined)", short(j.slot))
                log.info("%s: %s", "Waiting room" if again.waiting else "In class", short(j.slot))
            else:
                del st["joined"][key]  # take the dashboard route again

    # ---- join what's due
    default_len = dt.timedelta(minutes=cfg["default_class_minutes"])
    due, upcoming, lead = core.plan(st["schedule"], cfg, now, in_class, chosen,
                                    lambda _, key: key in st["joined"] or st["attempts"].get(key, 0) >= MAX_ATTEMPTS)
    if due:
        s = due[0]
        key = core.class_key(s.title, s.start)
        links = read(cfg, st)  # fresh dashboard: the class link appears 15 min before the start
        link = next((l for l in links or [] if l.start == s.start), None)
        if not link:
            if now > s.start + dt.timedelta(minutes=15):  # never appeared: ended early / no live session
                log.warning("No class link appeared for %s; not trying any more (check K12)", short(s))
                st["attempts"][key] = MAX_ATTEMPTS
                return 1
            if key not in st["waiting_link"]:
                log.info("%s is not joined yet (no class link yet); trying again every minute", short(s))
                st["waiting_link"].add(key)
            return 60  # each check opens the dashboard in Chrome, so not too often
        if args.dry_run:
            log.info("[dry-run] would join %s (%s)", short(s), link.url)
            st["joined"][key] = Joined(s, link.url, "", link.end or s.end or s.start + default_len, False, left=True)
            return 1
        n = st["attempts"][key] = st["attempts"].get(key, 0) + 1
        log.info("Joining %s (attempt %d of %d)", short(s), n, MAX_ATTEMPTS)
        joined = cu.join(link.url, *media)
        if joined:
            if cfg["close_previous_class"]:
                for other in st["joined"].values():
                    if not other.left and other.title and other.title != joined.title:
                        log.info("Closing previous class %s", short(other.slot))
                        cu.close_tab(other.title)
                        other.left = True
            st["joined"][key] = Joined(s, joined.url, joined.title, link.end or s.end or s.start + default_len,
                                       joined.waiting)
            log.info("Joined %s", short(s))
            log.info("%s: %s", "Waiting room" if joined.waiting else "In class", short(s))
        else:
            left = MAX_ATTEMPTS - n
            log.error("Could not join %s; %s", short(s),
                      f"will retry ({left} left)" if left else "giving up on this class - please join by hand")
        return 1

    if args.once:
        log.info("Nothing to join right now")
    return core.sleep_seconds(upcoming, lead, st["refresh_at"], core.now_local(), 20 if in_class else 60)
