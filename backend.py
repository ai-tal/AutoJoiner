"""
Shared logic for the K12 AutoJoin control panel (gui.py) and tray (tray.py):
process status, start/stop, the logon tasks, today's class rows, Skip/Leave choices and the icon.

Works both from source (.venv) and as the packaged K12AutoJoin.exe, where the same exe runs
the panel, `--tray` and `--joiner` (the auto-joiner itself).
"""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import keyring
import keyring.errors
import psutil

import k12_autojoin as core
from k12_autojoin import blocked, read_json, write_json

FROZEN = getattr(sys, "frozen", False)
HERE = core.HERE                      # the program's folder
DATA = core.DATA_DIR                  # %LOCALAPPDATA%\K12AutoJoin: config, log, schedule, browser profile
CODE = Path(__file__).resolve().parent
APP_ID = "K12AutoJoin.ControlPanel"   # Windows app identity: taskbar grouping + name shown on notifications
SCRIPT = CODE / "k12_autojoin.py"
GUI_SCRIPT = CODE / "gui.py"
TASK = "K12 AutoJoin"                 # starts the auto-joiner at logon
TRAY_TASK = "K12 AutoJoin Tray"       # starts the tray icon at logon
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
TOOL_FLAGS = {"--dry-run": "test run", "--dump": "troubleshooting dump", "--schedule": "schedule read",
              "--once": "single check", "--set-password": "password setup"}
# Log lines after which a joined class is no longer open (the browser or its tab went away)
SESSION_ENDS = ("K12 auto-join started", "Stopping:", "stop.ps1 is stopping", "Stop requested", "closing browser",
                "Browser window was closed", "Crashed")
TAB_ENDS = ("was closed", "Closing previous class", "Could not rejoin", "Leaving ")


# ============================================================================ commands

def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def joiner_cmd(*args: str) -> list[str]:
    """Command line that runs the auto-joiner (hidden, no console)."""
    return [sys.executable, "--joiner", *args] if FROZEN else [_pythonw(), str(SCRIPT), *args]


def app_cmd(*args: str) -> list[str]:
    """Command line that runs the app: window + tray (no args), or tray only (--hidden)."""
    return [sys.executable, *args] if FROZEN else [_pythonw(), str(GUI_SCRIPT), *args]


def child_env() -> dict:
    """Environment for launching our own exe again: a packaged (one-file) exe must start as a fresh,
    independent instance, not as a child sharing this process's unpacked files."""
    return dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")


def spawn(cmd: list[str]) -> None:
    subprocess.Popen(cmd, cwd=HERE, env=child_env(), creationflags=DETACHED | NO_WINDOW, close_fds=True)


def _run(*cmd: str) -> subprocess.CompletedProcess:
    """Run a command without a console window and capture its output."""
    return subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW)


def _ps(script: str) -> str | None:
    """Run a PowerShell script; returns its first error line, or None if it worked."""
    r = _run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script)
    err = (r.stderr or "").strip()
    return (err.splitlines()[0] if err else "unknown error") if r.returncode or err else None


def _task_action(args: list[str]) -> tuple[str, str]:
    exe, *rest = args
    return exe, " ".join(f'"{a}"' if " " in a or "\\" in a else a for a in rest)


# ============================================================================ processes

def _is_joiner(cmd: list[str]) -> bool:
    return any(str(a).endswith("k12_autojoin.py") for a in cmd) or "--joiner" in cmd


def _procs(pred) -> list[psutil.Process]:
    out = []
    for p in psutil.process_iter(["name", "cmdline", "create_time"]):
        name = (p.info.get("name") or "").lower()
        cmd = p.info.get("cmdline") or []
        if (name.startswith("python") or name == "k12autojoin.exe") and pred(cmd):
            out.append(p)
    return out


def joiner_status() -> dict:
    """Is the auto-joiner running? (or a one-off tool run of it)"""
    procs = _procs(_is_joiner)
    if not procs:
        return {"running": False, "since": None, "tool": None}
    first = min(procs, key=lambda p: p.info["create_time"])
    cmd = first.info["cmdline"] or []
    tool = next((label for flag, label in TOOL_FLAGS.items() if flag in cmd), None)
    return {"running": True, "since": dt.datetime.fromtimestamp(first.info["create_time"]), "tool": tool}


def log_line(level: str, text: str) -> None:
    """Append a line to the auto-joiner's log in its own format."""
    with suppress(OSError), core.LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {level:<7} {text}\n")


NEED_CREDENTIALS = "Save your K12 username and password first (Settings → K12 account)"


def start_joiner() -> str:
    if not core.credentials_saved(core.load_config()):
        return NEED_CREDENTIALS  # it wouldn't be able to log in to K12
    if task_state():
        _run("schtasks", "/Run", "/TN", TASK)
        return "Started through the K12 AutoJoin task"
    spawn(joiner_cmd())
    return "Started"


def stop_joiner(source: str = "the control panel") -> str:
    """Stop the auto-joiner and its browser (never the panel or the tray)."""
    joiners = _procs(_is_joiner)
    profile = str(core.PROFILE_DIR).lower()
    browsers = [p for p in psutil.process_iter(["name", "cmdline"])
                if (p.info.get("name") or "").lower() in ("chrome.exe", "msedge.exe")
                and profile in " ".join(p.info.get("cmdline") or []).lower()]
    if not joiners and not browsers:
        return "K12 AutoJoin is not running."
    log_line("WARNING", f"Stop requested from {source} ({len(joiners)} auto-joiner processes)")
    if task_state():
        _run("schtasks", "/End", "/TN", TASK)
    victims = list(browsers)
    for p in joiners:
        victims.append(p)
        with suppress(psutil.Error):
            victims += p.children(recursive=True)
    for p in victims:
        with suppress(psutil.Error):
            p.kill()
    psutil.wait_procs(victims, timeout=5)
    return "K12 AutoJoin stopped."


def run_tool(args: list[str], timeout: int = 900) -> str:
    """Run the auto-joiner once with tool flags; returns the log lines it wrote."""
    tail = LogTail()
    subprocess.run(joiner_cmd(*args), cwd=HERE, env=child_env(), creationflags=NO_WINDOW, timeout=timeout)
    return "\n".join(tail.read() or [])


# ============================================================================ logon tasks

def task_state(name: str = TASK) -> str | None:
    """State of a logon task (Ready / Running / Disabled), or None if not installed."""
    r = _run("schtasks", "/Query", "/TN", name, "/FO", "CSV", "/NH")
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return r.stdout.strip().splitlines()[-1].split(",")[-1].strip('" ')


def install_tasks() -> str:
    """Register both logon tasks for the current user (no admin rights needed)."""
    script = []
    for name, cmd, desc in ((TASK, joiner_cmd(), "Auto-join K12 Class Connect sessions"),
                            (TRAY_TASK, app_cmd("--hidden"), "K12 AutoJoin tray icon (window hidden)")):
        exe, arg = _task_action(cmd)
        script.append(
            f"$a = New-ScheduledTaskAction -Execute '{exe}'" + (f" -Argument '{arg}'" if arg else "") +
            f" -WorkingDirectory '{HERE}'; "
            "$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
            "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) "
            "-MultipleInstances IgnoreNew; "
            "$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited; "
            f"Register-ScheduledTask -TaskName '{name}' -Action $a -Trigger $t -Settings $s -Principal $p "
            f"-Description '{desc}' -Force | Out-Null")
    err = _ps("; ".join(script))
    return f"Could not install: {err}" if err else "Installed: the auto-joiner and the tray start when you log on"


def task_program(name: str = TASK) -> str | None:
    """The program a logon task runs (e.g. ...\\K12AutoJoin.exe or ...\\pythonw.exe), or None."""
    r = _run("schtasks", "/Query", "/TN", name, "/XML")
    m = re.search(r"<Command>(.*?)</Command>", r.stdout or "", re.S)
    return m.group(1).strip().strip('"') if r.returncode == 0 and m else None


def tasks_use_other_program() -> str | None:
    """If the logon tasks start a different program than this one (the Python files instead of this exe,
    or another copy of the exe), say which - pressing Reinstall points them at this program."""
    mine = Path(joiner_cmd()[0]).resolve()
    for name in (TASK, TRAY_TASK):
        prog = task_program(name)
        if prog and Path(prog).resolve() != mine:
            return "the Python version" if Path(prog).name.lower().startswith("python") else prog
    return None


def autostart_enabled() -> bool | None:
    """True/False = the logon task is installed and enabled/paused; None = not installed."""
    state = task_state()
    return None if state is None else state != "Disabled"


def set_autostart(on: bool) -> str:
    """Pause or resume starting with Windows, without removing the tasks."""
    for name in (TASK, TRAY_TASK):
        if task_state(name):
            _run("schtasks", "/Change", "/TN", name, "/ENABLE" if on else "/DISABLE")
    return "Starts with Windows again" if on else "Paused: won't start with Windows (until you switch it back on)"


def promote_tray_icon() -> bool:
    """Ask Windows 11 to show our tray icon next to the clock (new icons start hidden, and some PCs have no
    'hidden icons' arrow). Only our own entry, and only if the user hasn't chosen anything for it yet."""
    if sys.platform != "win32":
        return False
    import winreg
    root = r"Control Panel\NotifyIconSettings"
    try:
        parent = winreg.OpenKey(winreg.HKEY_CURRENT_USER, root)
    except OSError:
        return False
    changed, i = False, 0
    while True:
        try:
            sub = winreg.EnumKey(parent, i)
        except OSError:
            break
        i += 1
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{root}\{sub}", 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
                def val(name):
                    try:
                        return winreg.QueryValueEx(k, name)[0]
                    except OSError:
                        return None
                ours = str(val("InitialTooltip") or "").startswith("K12 AutoJoin") or \
                    str(val("ExecutablePath") or "").lower().endswith("k12autojoin.exe")
                if ours and val("IsPromoted") is None:
                    winreg.SetValueEx(k, "IsPromoted", 0, winreg.REG_DWORD, 1)
                    changed = True
        except OSError:
            continue
    return changed


# ============================================================================ Desktop / Start menu shortcuts

SHORTCUT_NAME = "K12 AutoJoin.lnk"
SHORTCUT_PLACES = {"desktop": ("Desktop", 0x10), "start_menu": ("Start menu", 0x02)}  # CSIDL_DESKTOPDIRECTORY / PROGRAMS
SHORTCUT_DIRS: dict[str, Path] = {}  # tests point these elsewhere


def shortcut_path(place: str) -> Path:
    """Where the shortcut goes: the user's Desktop, or Start menu > Programs (asked from Windows, so a
    Desktop moved to OneDrive is found too)."""
    if place in SHORTCUT_DIRS:
        return SHORTCUT_DIRS[place] / SHORTCUT_NAME
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, SHORTCUT_PLACES[place][1], None, 0, buf)
    return Path(buf.value) / SHORTCUT_NAME


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def create_shortcut(place: str) -> str:
    """Create (or update) the shortcut that opens the app, with the 🎓 icon."""
    path = shortcut_path(place)
    cmd = app_cmd()
    target, args = _task_action(cmd)
    # the icon: the exe's own (built in), or from source the icon file the app draws in the data folder
    icon = f"{sys.executable},0" if FROZEN else icon_ico_path()
    script = (f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut({_ps_quote(path)}); "
              f"$s.TargetPath = {_ps_quote(target)}; $s.Arguments = {_ps_quote(args)}; "
              f"$s.WorkingDirectory = {_ps_quote(HERE)}; $s.IconLocation = {_ps_quote(icon)}; "
              f"$s.Description = 'Joins K12 Class Connect sessions on time'; $s.Save()")
    path.parent.mkdir(parents=True, exist_ok=True)
    err = _ps(script) or (None if path.exists() else "unknown error")
    name = SHORTCUT_PLACES[place][0]
    return f"Could not create the {name} shortcut: {err}" if err else f"{name} shortcut created"


def remove_shortcut(place: str) -> str:
    try:
        shortcut_path(place).unlink(missing_ok=True)
    except OSError as e:
        return f"Could not remove the {SHORTCUT_PLACES[place][0]} shortcut: {e}"
    return f"{SHORTCUT_PLACES[place][0]} shortcut removed"


def shortcut_target(place: str) -> str | None:
    """The program an existing shortcut opens (None if there is no shortcut)."""
    path = shortcut_path(place)
    if not path.exists():
        return None
    return _run("powershell", "-NoProfile", "-Command",
                f"(New-Object -ComObject WScript.Shell).CreateShortcut({_ps_quote(path)}).TargetPath").stdout.strip()


def shortcut_states() -> dict[str, tuple[bool, bool]]:
    """{place: (exists, opens another program)} - e.g. a shortcut made by the Python version or another copy."""
    mine = Path(app_cmd()[0]).resolve()
    out = {}
    for place in SHORTCUT_PLACES:
        target = shortcut_target(place)
        out[place] = (target is not None, bool(target) and Path(target).resolve() != mine)
    return out


def remove_tasks() -> str:
    for name in (TASK, TRAY_TASK):
        _run("schtasks", "/Delete", "/TN", name, "/F")
    return "Removed: nothing starts with Windows any more"


# ============================================================================ account

def remove_login() -> None:
    """Forget the K12 login: the password from Windows Credential Manager, the username from config.json."""
    cfg = core.load_config()
    if cfg.get("username"):
        with suppress(keyring.errors.PasswordDeleteError):  # (no password was saved)
            keyring.delete_password(core.KEYRING_SERVICE, cfg["username"])
    write_json(core.CONFIG_PATH, {**cfg, "username": ""})


def save_login(user: str, password: str) -> dict:
    """Save the K12 login: the password in Windows Credential Manager, the username in config.json."""
    keyring.set_password(core.KEYRING_SERVICE, user, password)
    cfg = core.load_config()
    if cfg.get("username") != user:
        write_json(core.CONFIG_PATH, cfg := {**cfg, "username": user})
    return cfg


def password_saved(username: str) -> bool:
    try:
        return bool(keyring.get_password(core.KEYRING_SERVICE, username))
    except Exception:
        return False


# ============================================================================ Skip / Leave (control.json)

def set_skip(key: str, on: bool) -> None:
    data = core.control()
    skips = set(data.get("skip", []))
    (skips.add if on else skips.discard)(key)
    write_json(core.CONTROL_PATH, {**data, "skip": sorted(skips)})


def request_recording(title: str, nth: int) -> None:
    """Ask the auto-joiner to open this class's recording (it watches control.json)."""
    write_json(core.CONTROL_PATH, {**core.control(), "play": {
        "title": title, "nth": nth, "requested": core.now_local().isoformat(timespec="seconds")}})


# ============================================================================ log + schedule

def t12(d: dt.datetime) -> str:
    return d.strftime("%I:%M %p").lstrip("0")


def t12z(d: dt.datetime) -> str:
    """For the schedule's Time column: always two-digit hours (09:00 AM), so every time is equally wide."""
    return d.strftime("%I:%M %p")


def until(delta: dt.timedelta) -> str:
    mins = int(delta.total_seconds() // 60)
    if mins < 1:
        return "less than a minute"
    h, m = divmod(mins, 60)
    return (f"{h} h {m} min" if m else f"{h} h") if h else f"{m} min"


class LogTail:
    """Follows the auto-joiner's log: each read() returns the lines added since the last one."""

    def __init__(self) -> None:
        self.pos = self.size()

    @staticmethod
    def size() -> int:
        return core.LOG_PATH.stat().st_size if core.LOG_PATH.exists() else 0

    def read(self) -> list[str] | None:
        """The new lines, or None if the log got shorter (Clear log): read it again from the start then."""
        size = self.size()
        if size <= self.pos:
            shrunk, self.pos = size < self.pos, size
            return None if shrunk else []
        with core.LOG_PATH.open("rb") as f:
            f.seek(self.pos)
            chunk = f.read(size - self.pos).decode("utf-8", "replace")
        self.pos = size
        return [ln for ln in chunk.splitlines() if ln.strip()]


def read_log(max_bytes: int = 400_000) -> list[str]:
    if not core.LOG_PATH.exists():
        return []
    with core.LOG_PATH.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        lines = f.read().decode("utf-8", "replace").splitlines()
    return lines[1:] if size > max_bytes else lines


def clear_log() -> int:
    """Delete the log's earlier days. Today's lines stay: today's class statuses are read from them.
    Returns how many lines were removed."""
    if not core.LOG_PATH.exists():
        return 0
    today = dt.date.today().isoformat()
    with core.LOG_PATH.open("r+b") as f:  # shared with the auto-joiner, which keeps appending
        lines = f.read().decode("utf-8", "replace").splitlines(keepends=True)
        keep, keeping = [], False
        for ln in lines:
            if re.match(r"\d{4}-\d\d-\d\d ", ln):
                keeping = ln.startswith(today)
            if keeping:  # an entry's extra lines (e.g. a traceback) go with it
                keep.append(ln)
        f.seek(0)
        f.write("".join(keep).encode("utf-8"))
        f.truncate()
    return len(lines) - len(keep)


IN_CLASS = ("In class now", "Waiting for teacher")


def class_rows(cfg: dict, now: dt.datetime, log_lines: list[str], running: bool) -> tuple[list[dict], str | None]:
    """Today's classes with a status, color and possible action (skip / leave / undo) each."""
    sched = read_json(core.SCHEDULE_PATH)
    if sched.get("date") != now.date().isoformat():
        return [], None
    today = [ln for ln in log_lines if ln.startswith(now.date().isoformat())]
    lead = dt.timedelta(minutes=cfg["join_early_minutes"])
    default_len = dt.timedelta(minutes=cfg["default_class_minutes"])
    chosen = core.skipped_today()
    lengths = _class_lengths()
    learned = dict(lengths)
    rows = []
    for i, c in enumerate(sched.get("classes", [])):
        start = dt.datetime.fromisoformat(c["start"]).replace(tzinfo=None)
        hhmm, title = f"{start:%H:%M}", c["title"]
        key = core.class_key(title, start)
        if c.get("end"):  # from its class link; remembered for the days it isn't known yet
            end = dt.datetime.fromisoformat(c["end"]).replace(tzinfo=None)
            learned[key] = int((end - start).total_seconds() // 60)
            end_from = "link"
        elif key in lengths:  # the same class's length on an earlier day
            end, end_from = start + dt.timedelta(minutes=lengths[key]), "earlier"
        else:  # a guess (default_class_minutes)
            end, end_from = start + default_len, "guess"
        join_idx = [n for n, ln in enumerate(today) if f"Joined {hhmm} " in ln and title in ln]
        joined = today[join_idx[0]] if join_idx else None
        failed = any("giving up" in ln and hhmm in ln and title in ln for ln in today)
        no_class = any("No live class for" in ln and hhmm in ln and title in ln for ln in today)
        action = None
        if key in chosen:
            status, color = ("Left - you chose Leave" if joined else "Skipped today"), "grey-6"
            action = "undo" if now < end else None
        elif joined:
            status, color = f"Joined at {t12(dt.datetime.strptime(joined[11:16], '%H:%M'))}", "positive"
            if now < end:
                after = today[join_idx[-1] + 1:]  # everything since the latest join of this class
                lost = (not running
                        or any(any(m in ln for m in SESSION_ENDS) for ln in after)
                        or any(title in ln and any(m in ln for m in TAB_ENDS) for ln in after))
                marks = [ln for ln in after if title in ln and ("Waiting room:" in ln or "In class:" in ln)]
                if lost:
                    status, color = ("Not in class - auto-joiner stopped" if not running else "Rejoining..."), "warning"
                elif marks and "Waiting room:" in marks[-1]:
                    status, color = "Waiting for teacher", "info"
                else:
                    status, color = "In class now", "positive"
                action = "skip" if lost else "leave"
        elif blocked(cfg, c.get("course", ""), title):
            status, color = "Skipped (setting)", "grey-6"
        elif no_class:
            status, color = "No live class", "grey-6"
        elif failed:
            status, color = "Couldn't join - join by hand", "negative"
            action = "skip" if now < end else None
        elif now >= end:
            status, color = "Ended", "grey-6"
        elif now >= start - lead:
            status, color = ("Joining..." if running else "Due - auto-joiner stopped"), "warning"
            action = "skip"
        else:  # "Joins in" only when something will join it; otherwise just when the class starts
            status = f"Joins in {until(start - lead - now)}" if running else f"Starts in {until(start - now)}"
            color = "primary"
            action = "skip"
        if action is None and now >= end:
            action = "recording"  # ended: offer to open its recording
        nth = sum(1 for r in rows if r["title"] == title)  # e.g. the 2nd Recess of the day
        rows.append({"id": i, "time": f"{t12(start)} - {t12(end)}", "t_start": t12z(start), "t_end": t12z(end),
                     "title": title, "course": c.get("course", ""), "length": until(end - start),
                     "status": status, "color": color,
                     "key": key, "action": action, "nth": nth, "now": start <= now < end,
                     "_start": start, "_end": end,
                     "_end_known": end_from != "guess"})
    if learned != lengths:
        with suppress(OSError):
            write_json(LENGTHS_PATH, dict(sorted(learned.items())), indent=1)
    fetched = sched.get("fetched_at")
    return rows, t12(dt.datetime.fromisoformat(fetched).replace(tzinfo=None)) if fetched else None


def day_stats(rows: list[dict]) -> dict[str, int]:
    """Today's tally (classes skipped or left on purpose don't count): joined, to go, missed, over, counted."""
    counted = [r for r in rows if not r["status"].startswith(("Skipped", "Left"))]
    return {"joined": sum(r["color"] in ("positive", "info") for r in counted),
            "to_go": sum(r["color"] in ("primary", "warning") for r in counted),
            "missed": sum(r["color"] == "negative" for r in counted),
            "ended": sum(r["status"] == "Ended" for r in counted), "counted": len(counted)}


def progress(row: dict, now: dt.datetime) -> float:
    """How far through a class (0-1)."""
    total = (row["_end"] - row["_start"]).total_seconds()
    return min(max((now - row["_start"]).total_seconds() / total, 0), 1) if total > 0 else 0


LENGTHS_PATH = DATA / "class_lengths.json"  # minutes per class (title@start), learned from class links


def _class_lengths() -> dict:
    try:
        return {k: int(v) for k, v in read_json(LENGTHS_PATH).items()}
    except (TypeError, ValueError):
        return {}


def week_days(cfg: dict, now: dt.datetime, offset: int = 0) -> tuple[str, list[dict], str | None]:
    """The Week tab: (heading, days, read-at) for this week (offset 0) or next week (1), from week.json.
    Days are Monday-Friday, plus Saturday/Sunday when they have classes. Each class: times, title, length,
    and whether it is happening now / over / skipped by a setting / not a live (Engageli) class."""
    data = read_json(core.WEEK_PATH)
    monday = now.date() - dt.timedelta(days=now.weekday()) + dt.timedelta(weeks=offset)
    by_day: dict[dt.date, list[dict]] = {monday + dt.timedelta(days=i): [] for i in range(7)}
    for e in data.get("events", []):
        start, end = core.parse_iso(e.get("start")), core.parse_iso(e.get("end"))
        if not start:
            continue
        start = start.replace(tzinfo=None)
        end = end.replace(tzinfo=None) if end else start + dt.timedelta(minutes=cfg.get("default_class_minutes", 30))
        if start.date() not in by_day:
            continue
        by_day[start.date()].append({
            "t_start": t12z(start), "t_end": t12z(end), "title": e.get("title", ""), "course": e.get("course", ""),
            "length": until(end - start), "now": start <= now < end, "past": end <= now,
            "live": (e.get("platform") or "").lower() == "engageli",
            "skipped": blocked(cfg, e.get("course", ""), e.get("title", "")),
            "_start": start})
    days = []
    for day, items in by_day.items():
        if day.weekday() >= 5 and not items:
            continue  # weekends only when they have classes
        days.append({"date": day.isoformat(), "name": f"{day:%a}", "label": f"{day:%b} {day.day}",
                     "today": day == now.date(), "past": day < now.date(),
                     "items": sorted(items, key=lambda x: x["_start"])})
    last = monday + dt.timedelta(days=4)
    heading = (f"{'This' if offset == 0 else 'Next'} week · {monday:%b} {monday.day} - "
               f"{'' if last.month == monday.month else f'{last:%b} '}{last.day}, {last.year}")
    fetched = data.get("fetched_at")
    read_at = None
    if fetched:
        f = dt.datetime.fromisoformat(fetched).replace(tzinfo=None)
        read_at = t12(f) if f.date() == now.date() else f"{f:%a} {t12(f)}"
    for d in days:
        for x in d["items"]:
            x.pop("_start")
    return heading, days, read_at


def with_breaks(rows: list[dict], now: dt.datetime) -> list[dict]:
    """The schedule rows with a "Break" row in each gap between one class's end and the next one's start.
    Only where the earlier class's real end time is known (from its class link), so no made-up gaps."""
    out = []
    for i, r in enumerate(rows):
        out.append(r)
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        if not nxt or not r.get("_end_known") or nxt["_start"] - r["_end"] < dt.timedelta(minutes=1):
            continue
        start, end = r["_end"], nxt["_start"]
        if now >= end:
            status, color = "Ended", "grey-6"
        elif now >= start:
            status, color = f"Break now - {until(end - now)} left", "light-blue-8"
        else:
            status, color = "Break", "light-blue-5"
        out.append({"id": f"break{i}", "time": f"{t12(start)} - {t12(end)}", "t_start": t12z(start),
                    "t_end": t12z(end), "title": "Break",
                    "course": "", "length": until(end - start), "status": status, "color": color, "key": "", "action": None,
                    "nth": 0, "kind": "break", "now": start <= now < end, "_start": start, "_end": end})
    return out


# ============================================================================ icon (drawn in code, no files)

BLUE = (37, 99, 235, 255)       # the panel's primary color
DOTS = {"green": (22, 163, 74, 255), "red": (220, 38, 38, 255), "amber": (217, 119, 6, 255), "grey": (100, 116, 139, 255)}


def render_icon(size: int = 256, dot: str | None = None):
    """The 🎓 app icon as a PIL image: Windows' color emoji on a white disc in a blue rounded tile.
    `dot` adds a status dot (tray). Falls back to a drawn cap if the emoji font is missing."""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, size - 1, size - 1), radius=size // 5, fill=BLUE)
    m = size // 10
    d.ellipse((m, m, size - m, size - m), fill=(255, 255, 255, 255))
    font_path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "seguiemj.ttf"
    try:
        font = ImageFont.truetype(str(font_path), 109)
        cap = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
        ImageDraw.Draw(cap).text((80, 84), "🎓", font=font, embedded_color=True, anchor="mm")
        cap = cap.crop(cap.getbbox())
        scale = size * 0.62 / max(cap.size)
        cap = cap.resize((round(cap.width * scale), round(cap.height * scale)), Image.LANCZOS)
        img.alpha_composite(cap, ((size - cap.width) // 2, (size - cap.height) // 2 + size // 40))
    except OSError:  # no emoji font: draw a simple mortarboard
        s = size
        d.polygon([(s * .2, s * .42), (s * .5, s * .28), (s * .8, s * .42), (s * .5, s * .56)], fill=(40, 30, 60, 255))
        d.rectangle((s * .34, s * .48, s * .66, s * .64), fill=(70, 50, 100, 255))
        d.line((s * .5, s * .42, s * .72, s * .5, s * .72, s * .66), fill=(245, 170, 30, 255), width=max(2, s // 40))
    if dot:
        r = size * 0.36
        d = ImageDraw.Draw(img)
        d.ellipse((size - r - 1, size - r - 1, size - 1, size - 1), fill=DOTS[dot], outline=(255, 255, 255, 255),
                  width=max(1, size // 32))
    return img


def icon_ico_path() -> str:
    """The icon as an .ico in the data folder (Windows window icons must come from a file). Made at runtime."""
    path = DATA / "icon.ico"
    if not path.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        render_icon().save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return str(path)


def register_app_identity() -> None:
    """Tell Windows the display name and icon of our app id, so notifications say "K12 AutoJoin" with
    the 🎓 instead of "Python". Per-user registry key; no admin rights needed."""
    if sys.platform != "win32":
        return
    try:
        import winreg
        png = DATA / "icon.png"
        if not png.exists():
            DATA.mkdir(parents=True, exist_ok=True)
            render_icon(128).save(png)
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}") as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "K12 AutoJoin")
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(png))
            winreg.SetValueEx(key, "IconBackgroundColor", 0, winreg.REG_SZ, "FF2563EB")
    except OSError:
        pass
