"""
K12 AutoJoin - the app (NiceGUI window + 🎓 tray icon), and the single entry point of K12AutoJoin.exe.

    gui.py                 window + tray (gui.bat does this). ✕ hides the window to the tray.
    gui.py --hidden        tray only, window hidden (used at logon); double-click the tray to show it
    gui.py --browser       the control panel in the web browser instead (no tray)
    gui.py --joiner ...    the auto-joiner itself (k12_autojoin.py); used by the .exe

The auto-joiner keeps running on its own; this app only watches and controls it.
"""
from __future__ import annotations

import os
import sys


def _install_close_to_tray() -> None:
    """Runs in the window's own process: the ✕ button hides the window (to the tray) instead of
    closing the app - as long as the tray icon is switched on in the settings."""
    try:
        import json
        import webview
        from pathlib import Path
    except ImportError:
        return
    data = Path(os.environ.get("K12_AUTOJOIN_DATA")
                or Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "K12AutoJoin")

    def tray_on() -> bool:
        try:
            return json.loads((data / "config.json").read_text(encoding="utf-8")).get("tray_icon", True)
        except (OSError, ValueError):
            return True

    original = webview.create_window

    def create_window(*args, **kwargs):
        window = original(*args, **kwargs)

        def on_closing():
            if tray_on():
                window.hide()
                return False  # cancels the close
            return None

        window.events.closing += on_closing
        return window

    webview.create_window = create_window


# ---------------------------------------------------------------------------- processes end together
# The packaged exe is one file, so every start is a small launcher plus the program, and the app's
# window runs in a process of its own. These make them end together: whichever one is ended
# (Task Manager, taskkill, Task Scheduler's End), the others follow.

def _die_with(pid: int, before_exit=None, grace: float = 0.0) -> None:
    """Exit this process as soon as process `pid` ends."""
    import threading

    def wait() -> None:
        try:
            import psutil
            psutil.Process(pid).wait()
        except Exception:  # already gone
            pass
        if grace:
            import time
            time.sleep(grace)  # let a normal shutdown finish first
        try:
            if before_exit:
                before_exit()
        finally:
            os._exit(0)

    threading.Thread(target=wait, daemon=True, name=f"die-with-{pid}").start()


def _launcher_pid() -> int | None:
    """The one-file exe's launcher (this program's parent), when running as the packaged exe."""
    if not getattr(sys, "frozen", False):
        return None
    try:
        import psutil
        parent = psutil.Process().parent()
        if parent and os.path.normcase(parent.exe()) == os.path.normcase(sys.executable):
            return parent.pid
    except Exception:
        pass
    return None


# The window process: from source it re-imports this file as __mp_main__; the packaged exe re-runs
# itself with --multiprocessing-fork and only executes the code above freeze_support() below.
if __name__ == "__mp_main__" or "--multiprocessing-fork" in sys.argv:
    _install_close_to_tray()
    _die_with(os.getppid())  # the window goes when the app goes

if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()  # the packaged .exe re-runs itself for the window process
    if "--joiner" in sys.argv:
        import k12_autojoin
        if _launcher_pid():
            _die_with(_launcher_pid(), lambda: k12_autojoin.log.warning(
                "Stopping: the auto-joiner's launcher process was ended"))
        k12_autojoin.main([a for a in sys.argv[1:] if a != "--joiner"])
        sys.exit(0)

import argparse
import asyncio
import ctypes
import datetime as dt
import json
import re
import threading
import urllib.request
from pathlib import Path

import keyring
from nicegui import app, run, ui

import backend as be
import k12_autojoin as core

HERE = be.HERE
DAYS = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}
WINDOW_TITLE = "K12 AutoJoin"

# Own taskbar identity, so Windows shows our icon instead of grouping the window under Python's.
# Module level on purpose: NiceGUI's native window runs in a child process that re-imports this file.
if sys.platform == "win32":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(be.APP_ID)
    except Exception:
        pass

APP_STATE: dict = {"loop": None, "tray": None, "native": False}


# ============================================================================ window + tray control

def show_window() -> None:
    """Bring the window back (from the tray, or when the app is opened a second time)."""
    win = app.native.main_window if APP_STATE["native"] else None
    if win is None:
        return
    win.show()
    hwnd = ctypes.windll.user32.FindWindowW(None, WINDOW_TITLE)
    if hwnd:
        if ctypes.windll.user32.IsIconic(hwnd):  # minimized: restore to how it was (maximized)
            ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        ctypes.windll.user32.SetForegroundWindow(hwnd)


def quit_app() -> None:
    """Quit from the tray: closes the window and the tray. The auto-joiner keeps running."""
    loop = APP_STATE["loop"]
    if loop:
        loop.call_soon_threadsafe(app.shutdown)
    else:
        os._exit(0)


def start_tray() -> None:
    if APP_STATE["tray"] is None and APP_STATE["native"]:
        import tray
        APP_STATE["tray"] = tray.Tray(on_open=show_window, on_quit=quit_app)
        APP_STATE["tray"].start()


def stop_tray() -> None:
    if APP_STATE["tray"] is not None:
        APP_STATE["tray"].stop()
        APP_STATE["tray"] = None


@app.get("/k12/show")
def _show_route() -> dict:
    """Called by a second launch of the app: show this window instead of opening another one."""
    show_window()
    return {"ok": True}


@app.on_startup
async def _remember_loop() -> None:
    APP_STATE["loop"] = asyncio.get_running_loop()
    if APP_STATE["native"]:
        threading.Thread(target=_watch_window_process, daemon=True, name="watch-window").start()


def _watch_window_process() -> None:
    """End the app if its window process is ended (✕ only hides the window, so that process never
    ends on its own while the app runs)."""
    import time
    import psutil
    for _ in range(120):  # NiceGUI starts the window process just after startup
        kids = [p for p in psutil.Process().children()
                if any("multiprocessing" in part for part in _cmdline(p))]
        if kids:
            _die_with(kids[0].pid, stop_tray, grace=3)
            return
        time.sleep(0.5)


def _cmdline(p) -> list[str]:
    try:
        return p.cmdline()
    except Exception:
        return []


@app.on_shutdown
def _remove_tray_icon() -> None:
    """However the app ends, take the icon out of the notification area (no 'ghost' icon left behind)."""
    stop_tray()


# ============================================================================ page

@ui.page("/")
def index() -> None:
    ui.colors(primary="#2563eb", secondary="#475569", accent="#7c3aed",
              positive="#16a34a", negative="#dc2626", warning="#d97706")
    dark = ui.dark_mode(None)
    ui.add_head_html("""<style>
      .stat-num { font-size: 2rem; font-weight: 700; line-height: 1; }
      .q-card { border-radius: 14px; }
      /* the Help dialog's README */
      .k12-help { font-size: 14px; line-height: 1.55; padding: 8px 0 24px; }
      .k12-help h1 { font-size: 1.7rem; font-weight: 700; margin: .6em 0 .4em; }
      .k12-help h2 { font-size: 1.3rem; font-weight: 700; margin: 1.4em 0 .5em; }
      .k12-help h3 { font-size: 1.05rem; font-weight: 700; margin: 1.1em 0 .4em; }
      .k12-help p, .k12-help ul, .k12-help ol { margin: .5em 0; }
      .k12-help ul, .k12-help ol { padding-left: 1.4em; }
      .k12-help table { border-collapse: collapse; margin: .6em 0; width: 100%; display: block; overflow-x: auto; }
      .k12-help th, .k12-help td { border: 1px solid rgba(128,128,128,.35); padding: 4px 8px; text-align: left;
                                   vertical-align: top; }
      .k12-help th { background: rgba(128,128,128,.10); }
      .k12-help code { background: rgba(128,128,128,.15); padding: 1px 4px; border-radius: 4px; font-size: 92%; }
      .k12-help pre { background: rgba(128,128,128,.12); padding: 10px 12px; border-radius: 8px; overflow-x: auto; }
      .k12-help pre code { background: none; padding: 0; }
      .k12-help hr { border: 0; border-top: 1px solid rgba(128,128,128,.3); margin: 1.4em 0; }
      .k12-help a { color: var(--q-primary); }
      td.k12-break { color: #039be5; }
      td.k12-now { background: #bbdefb; font-weight: 700; }
      /* Each time sits right-aligned in a box exactly as wide as the widest time ("10:00 PM"): two
         invisible copies of it share the box's one grid cell. So start and end times line up on the
         right (AM/PM under AM/PM), and the dash keeps 8px to a two-digit-hour time on both sides. */
      .k12-t { display: inline-grid; justify-items: end; font-variant-numeric: tabular-nums; }
      .k12-t > span, .k12-t::before, .k12-t::after { grid-area: 1 / 1; }
      .k12-t::before { content: "00:00 AM"; visibility: hidden; height: 0; }
      .k12-t::after { content: "00:00 PM"; visibility: hidden; height: 0; }
      .k12-dash { display: inline-block; margin: 0 8px; }
      td.k12-muted { color: #757575; }                          /* skipped by a setting (e.g. Recess) */
      /* the Week tab */
      .k12-wk-head { background: rgba(128,128,128,.08); border-bottom: 1px solid rgba(128,128,128,.2); }
      .k12-wk-today { border: 2px solid var(--q-primary) !important; }
      .k12-wk-today .k12-wk-head { background: rgba(37,99,235,.10); }
      .k12-wk-item + .k12-wk-item { border-top: 1px solid rgba(128,128,128,.15); }
      .k12-wk-item.k12-wk-now { background: #bbdefb; }
      .k12-wk-item.k12-wk-now .k12-wk-title, .k12-wk-item.k12-wk-now .k12-wk-time { font-weight: 700; }
      .k12-wk-item.k12-wk-past { opacity: .55; }
      .k12-wk-item.k12-muted { color: #757575; }
      .k12-wk-time { font-variant-numeric: tabular-nums; opacity: .8; }
      .body--dark .k12-wk-item.k12-wk-now { background: rgba(66, 165, 245, .30); }
      .body--dark td.k12-muted { color: #9e9e9e; }
      /* bold times would be wider and shift; thicken them with a stroke instead (same width) */
      td.k12-now .k12-t, td.k12-now .k12-dash { font-weight: 400; -webkit-text-stroke: 0.45px currentColor; }
      .body--dark td.k12-break { color: #81d4fa; }
      .body--dark td.k12-now { background: rgba(66, 165, 245, .30); }
      .log-box .q-scrollarea__content > div { white-space: pre-wrap; }
      /* Only the area under the header scrolls: its scrollbar starts below the header, and the header
         (and its buttons) keeps the full window width whether a tab is long enough to scroll or not.
         --k12-head is the header's height, kept up to date by the script below. */
      html, body { overflow: hidden !important; }
      .q-page-container { position: fixed; top: var(--k12-head, 58px); left: 0; right: 0; bottom: 0;
                          overflow-y: auto; padding-top: 0 !important; }
    </style>
    <script>
      (function watchHeader() {
        const h = document.querySelector('.q-header');
        if (!h) return requestAnimationFrame(watchHeader);
        const set = () => document.documentElement.style.setProperty('--k12-head', h.offsetHeight + 'px');
        new ResizeObserver(set).observe(h);
        set();
      })();
    </script>""")
    S: dict = {"status": {"running": False}, "task": None, "cfg": core.load_config(), "log_pos": 0}

    # ---------------------------------------------------------------- header
    with ui.header().classes("items-center justify-between px-6 py-2 shadow-md"):
        with ui.row().classes("items-center gap-3 no-wrap"):
            ui.icon("school", size="30px")
            with ui.column().classes("gap-0"):
                ui.label("K12 AutoJoin").classes("text-lg font-bold leading-tight")
                ui.label("Joins Class Connect sessions on time").classes("text-xs opacity-80")
        with ui.row().classes("items-center gap-2 no-wrap"):
            if os.environ.get("K12_AUTOJOIN_DATA"):  # a test run on a separate data folder
                ui.badge("TEST DATA - not the real schedule", color="orange").classes("text-sm px-3 py-1") \
                    .tooltip(str(core.DATA_DIR))
            head_badge = ui.badge("...", color="grey").classes("text-sm px-3 py-1")
            ui.button(icon="refresh", on_click=lambda: manual_refresh()) \
                .props("flat round color=white").tooltip("Refresh now")
            ui.button(icon="help_outline", on_click=lambda: open_help()) \
                .props("flat round color=white").tooltip("Help (the README)")
            ui.button(icon="contrast", on_click=lambda: dark.set_value(not dark.value)) \
                .props("flat round color=white").tooltip("Light / dark")

    # Help: the README in a large scrollable dialog (bundled in the exe; the project folder from source)
    with ui.dialog().props("maximized=false") as help_dlg, \
            ui.card().classes("p-0 gap-0").style("width: min(1100px, 94vw); max-width: none; height: 88vh"):
        with ui.row().classes("w-full items-center px-5 py-3 bg-primary text-white no-wrap"):
            ui.icon("help_outline", size="24px")
            ui.label("K12 AutoJoin - Help").classes("text-lg font-bold flex-1")
            ui.button(icon="close", on_click=help_dlg.close).props("flat round dense color=white")
        # a plain scrolling box: it keeps the text to the dialog's width (wide tables/code scroll on their own)
        with ui.element("div").classes("w-full px-6").style("flex: 1; min-height: 0; overflow-y: auto"):
            help_md = ui.markdown("", extras=["fenced-code-blocks", "tables", "header-ids", "cuddled-lists"]) \
                .classes("k12-help w-full")

    def open_help() -> None:
        if not help_md.content:
            help_md.set_content(readme_text())
        help_dlg.open()

    # ---------------------------------------------------------------- the Week tab (from week.json)
    WEEK = {"offset": 0}  # 0 = this week, 1 = next week

    def set_week(offset: int) -> None:
        WEEK["offset"] = offset
        week_view.refresh()

    @ui.refreshable
    def week_view() -> None:
        heading, days, read_at = be.week_days(S["cfg"], dt.datetime.now(), WEEK["offset"])
        with ui.row().classes("w-full items-center gap-2 no-wrap mb-3"):
            prev = ui.button(icon="chevron_left", on_click=lambda: set_week(0)).props("flat round dense")
            prev.set_enabled(WEEK["offset"] == 1)
            prev.tooltip("This week")
            ui.label(heading).classes("text-lg font-bold")
            nxt = ui.button(icon="chevron_right", on_click=lambda: set_week(1)).props("flat round dense")
            nxt.set_enabled(WEEK["offset"] == 0)
            nxt.tooltip("Next week")
            ui.space()
            ui.label(f"From K12's calendar, read {read_at}" if read_at else "Not read yet") \
                .classes("text-xs opacity-60")
            ui.button("Read now", icon="sync", on_click=lambda: tool_schedule()).props("flat dense")
        if not any(d["items"] for d in days):
            with ui.card().props("flat bordered").classes("w-full p-6 items-center"):
                ui.icon("event_busy", size="40px").classes("opacity-40")
                ui.label("No classes found for this week yet. The week is read from K12's calendar together "
                         "with today's schedule - press Read now.").classes("text-sm opacity-70 text-center")
            return
        with ui.grid(columns=len(days)).classes("w-full gap-3 items-start"):
            for d in days:
                with ui.card().props("flat bordered").classes(
                        "p-0 gap-0 overflow-hidden" + (" k12-wk-today" if d["today"] else "")):
                    with ui.row().classes("w-full items-baseline gap-2 px-3 py-2 k12-wk-head"):
                        ui.label(d["name"]).classes("text-base font-bold")
                        ui.label(d["label"]).classes("text-sm opacity-70")
                        if d["today"]:
                            ui.badge("Today", color="primary").classes("ml-auto")
                    if not d["items"]:
                        ui.label("No classes").classes("text-sm opacity-50 px-3 py-3")
                    for x in d["items"]:
                        cls = "k12-wk-item" + (" k12-wk-now" if x["now"] else "") + \
                              (" k12-wk-past" if x["past"] else "") + (" k12-muted" if x["skipped"] else "")
                        with ui.column().classes(cls + " w-full gap-0 px-3 py-2"):
                            ui.label(f"{x['t_start']} - {x['t_end']}").classes("text-xs k12-wk-time")
                            with ui.row().classes("items-baseline gap-1 no-wrap"):
                                if not x["live"]:
                                    ui.icon("link", size="14px").classes("opacity-60") \
                                        .tooltip("Not a live class (its link isn't an Engageli room)")
                                ui.label(x["title"]).classes("text-sm k12-wk-title")
                            ui.label(x["length"] + (" · skipped (setting)" if x["skipped"] else "")) \
                                .classes("text-xs opacity-60")

    with ui.tabs().classes("w-full").props("align=left inline-label active-color=primary indicator-color=primary") as tabs:
        tab_dash = ui.tab("Dashboard", icon="space_dashboard")
        tab_week = ui.tab("Week", icon="calendar_view_week")
        tab_log = ui.tab("Activity log", icon="receipt_long")
        tab_set = ui.tab("Settings", icon="tune")
        tab_tools = ui.tab("Tools", icon="construction")

    with ui.tab_panels(tabs, value=tab_dash, animated=False).classes("w-full bg-transparent"):
        # ============================================================ dashboard
        with ui.tab_panel(tab_dash).classes("p-4"):
            # shown until the K12 login is saved: the auto-joiner can't start without it
            with ui.card().props("flat bordered").classes("w-full p-4 mb-4 bg-amber-1") as cred_banner:
                with ui.row().classes("w-full items-center no-wrap gap-3"):
                    ui.icon("key", size="28px").classes("text-warning")
                    with ui.column().classes("gap-0 flex-1"):
                        ui.label("Save your child's K12 login to get started").classes("text-base font-bold")
                        ui.label("The auto-joiner can't start until the K12 username and password are saved.") \
                            .classes("text-sm opacity-80")
                    ui.button("Enter login", icon="login", on_click=lambda: open_credentials()).props("unelevated")
            cred_banner.set_visibility(False)
            with ui.grid(columns=3).classes("w-full gap-4"):
                # status
                with ui.card().props("flat bordered").classes("p-5"):
                    ui.label("AUTO-JOINER").classes("text-xs font-semibold opacity-60 tracking-wider")
                    with ui.row().classes("items-center gap-3 mt-1 no-wrap"):
                        st_icon = ui.icon("circle", size="18px")
                        st_text = ui.label("...").classes("text-2xl font-bold")
                    st_sub = ui.label("").classes("text-sm opacity-70")
                    with ui.row().classes("gap-2 mt-3"):
                        btn_start = ui.button("Start", icon="play_arrow", on_click=lambda: do_start()).props("unelevated")
                        btn_stop = ui.button("Stop", icon="stop", color="negative", on_click=lambda: do_stop()).props("outline")
                        ui.button(icon="restart_alt", on_click=lambda: do_restart()).props("flat round").tooltip("Restart")
                # next / current class
                with ui.card().props("flat bordered").classes("p-5"):
                    nx_head = ui.label("NEXT CLASS").classes("text-xs font-semibold opacity-60 tracking-wider")
                    nx_title = ui.label("-").classes("text-xl font-bold mt-1")
                    nx_time = ui.label("").classes("text-sm opacity-70")
                    with ui.row().classes("items-center gap-2 mt-3 no-wrap"):
                        ui.icon("schedule", size="20px").classes("text-primary")
                        nx_count = ui.label("").classes("text-base font-semibold text-primary")
                    with ui.column().classes("w-full gap-1 mt-3") as nx_prog_box:
                        nx_prog = ui.linear_progress(value=0, show_value=False).props("rounded size=10px color=positive")
                        with ui.row().classes("w-full justify-between"):
                            nx_prog_start = ui.label("").classes("text-xs opacity-60")
                            nx_prog_pct = ui.label("").classes("text-xs font-semibold opacity-80")
                            nx_prog_end = ui.label("").classes("text-xs opacity-60")
                    nx_prog_box.set_visibility(False)
                # today
                with ui.card().props("flat bordered").classes("p-5"):
                    ui.label("TODAY").classes("text-xs font-semibold opacity-60 tracking-wider")
                    with ui.row().classes("w-full justify-around mt-2"):
                        stats = {}
                        for key, label, color in (("joined", "joined", "text-positive"),
                                                  ("left", "to go", "text-primary"),
                                                  ("failed", "missed", "text-negative")):
                            with ui.column().classes("items-center gap-1"):
                                stats[key] = ui.label("0").classes(f"stat-num {color}")
                                ui.label(label).classes("text-xs opacity-70")
                    td_progress = ui.linear_progress(value=0, show_value=False).classes("mt-4").props("rounded size=8px")

            # schedule table
            # overflow-hidden: the table's square corners would cover the card's rounded ones
            with ui.card().props("flat bordered").classes("w-full mt-4 p-0 overflow-hidden"):
                with ui.row().classes("w-full items-center justify-between px-5 pt-4"):
                    with ui.column().classes("gap-0"):
                        with ui.row().classes("items-baseline gap-2"):
                            ui.label("Today's schedule").classes("text-lg font-bold")
                            sch_date = ui.label("").classes("text-base opacity-60")
                        sch_sub = ui.label("").classes("text-xs opacity-60")
                    ui.button("Read now", icon="sync", on_click=lambda: tool_schedule()).props("flat dense")
                table = ui.table(rows=[], row_key="id", columns=[
                    {"name": "time", "label": "Time", "field": "time", "align": "left"},
                    {"name": "title", "label": "Class", "field": "title", "align": "left"},
                    {"name": "status", "label": "Status", "field": "status", "align": "left"},
                    {"name": "actions", "label": "", "field": "action", "align": "left"},
                ]).props("flat").classes("w-full")
                # breaks: light-blue text; what's happening now (class or break): highlighted, bold
                brk = (":class=\"[props.row.kind === 'break' ? 'k12-break' : '', props.row.now ? 'k12-now' : '', "
                       "props.row.status === 'Skipped (setting)' ? 'k12-muted' : '']\"")
                # start and end in fixed-width boxes, so the dash sits in the same place on every row
                table.add_slot("body-cell-time", f"""
                    <q-td :props="props" {brk}><span class="k12-t"><span>{{{{ props.row.t_start }}}}</span></span><span
                      class="k12-dash">-</span><span class="k12-t"><span>{{{{ props.row.t_end }}}}</span></span></q-td>""")
                table.add_slot("body-cell-title", f"""
                    <q-td :props="props" {brk}>
                      <span v-if="props.row.kind === 'break'">
                        <q-icon name="toys" size="18px" class="q-mr-xs" />{{{{ props.value }}}}
                        <span class="q-ml-xs">({{{{ props.row.length }}}})</span></span>
                      <span v-else>{{{{ props.value }}}}
                        <span class="q-ml-xs" style="opacity: .6">({{{{ props.row.length }}}})</span></span>
                    </q-td>""")
                table.add_slot("body-cell-status", f"""
                    <q-td :props="props" {brk}>
                      <q-badge :color="props.row.color" :label="props.value" class="q-px-sm q-py-xs" />
                    </q-td>""")
                table.add_slot("body-cell-actions", """
                    <q-td :props="props" auto-width """ + brk + """>
                      <q-btn v-if="props.row.action === 'skip'" flat dense no-caps no-wrap size="sm" class="q-px-sm" color="grey-8"
                             icon="event_busy" label="Skip class"
                             @click="() => $parent.$emit('rowaction', {action: 'skip', key: props.row.key, title: props.row.title})" />
                      <q-btn v-if="props.row.action === 'leave'" flat dense no-caps no-wrap size="sm" class="q-px-sm" color="negative"
                             icon="logout" label="Leave now"
                             @click="() => $parent.$emit('rowaction', {action: 'leave', key: props.row.key, title: props.row.title})" />
                      <q-btn v-if="props.row.action === 'recording'" flat dense no-caps no-wrap size="sm" class="q-px-sm"
                             color="primary" icon="play_circle" label="Recording"
                             @click="() => $parent.$emit('rowaction', {action: 'recording', key: props.row.key, title: props.row.title, nth: props.row.nth})" />
                      <q-btn v-if="props.row.action === 'undo'" flat dense no-caps no-wrap size="sm" class="q-px-sm" color="primary"
                             icon="undo" :label="props.row.status.startsWith('Left') ? 'Undo leaving' : 'Undo skipping'"
                             @click="() => $parent.$emit('rowaction', {action: 'undo', key: props.row.key, title: props.row.title})" />
                    </q-td>""")
                table.add_slot("no-data", """
                    <div class="full-width row flex-center q-pa-md text-grey">
                      No schedule for today yet - it is read when the auto-joiner starts (or press Read now).
                    </div>""")
                table.on("rowaction", lambda e: row_action(e.args))

            with ui.row().classes("w-full items-center gap-2 mt-3 px-1 opacity-70 no-wrap"):
                ui.icon("notes", size="18px")
                last_line = ui.label("").classes("text-xs font-mono truncate")

        # ============================================================ week
        with ui.tab_panel(tab_week).classes("p-4"):
            week_view()

        # ============================================================ log
        with ui.tab_panel(tab_log).classes("p-4"):
            with ui.row().classes("w-full items-center gap-4"):
                today_only = ui.switch("Today only", value=True, on_change=lambda: reload_log())
                ui.space()
                ui.button("Open log file", icon="open_in_new",
                          on_click=lambda: os.startfile(core.LOG_PATH)).props("flat dense")
                ui.button("Clear log", icon="delete_sweep", color="negative",
                          on_click=lambda: clear_log()).props("flat dense")
            log_view = ui.log(max_lines=2000).classes("w-full h-[72vh] font-mono text-xs mt-2 log-box")

        # ============================================================ settings
        with ui.tab_panel(tab_set).classes("p-4"):
            cfg = S["cfg"]
            with ui.grid(columns=2).classes("w-full gap-4"):
                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("School hours").classes("text-lg font-bold")
                    ui.label("The browser is open on these days and times.").classes("text-xs opacity-60 -mt-2")
                    f_days = ui.select(DAYS, multiple=True, value=list(cfg["school_days"]), label="School days") \
                        .props("use-chips outlined dense").classes("w-full")
                    with ui.row().classes("w-full gap-3 no-wrap"):
                        f_start = time_input("Starts", cfg["school_start"])
                        f_end = time_input("Ends", cfg["school_end"])

                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("Joining").classes("text-lg font-bold")
                    with ui.row().classes("w-full gap-3 no-wrap"):
                        f_early = ui.number("Join minutes before start", value=cfg["join_early_minutes"],
                                            min=0, max=15, step=1, format="%d").props("outlined dense").classes("flex-1")
                        f_switch = ui.number("Switch from previous class (min)", value=cfg["switch_early_minutes"],
                                             min=0, max=10, step=1, format="%d").props("outlined dense").classes("flex-1")
                    f_close = ui.switch("Close the previous class when joining the next", value=cfg["close_previous_class"])
                    with ui.row().classes("gap-6"):
                        f_cam = ui.switch("Join with camera off", value=cfg["camera_off"])
                        f_mic = ui.switch("Join with microphone off", value=cfg["mic_off"])
                    f_skip = ui.input_chips("Never auto-join (e.g. Recess)", value=list(cfg["skip_classes"]),
                                            new_value_mode="add-unique").props("outlined dense").classes("w-full")

                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("Alerts").classes("text-lg font-bold")
                    ui.label("Shown by the 🎓 icon in the notification area (next to the clock).") \
                        .classes("text-xs opacity-60 -mt-2")
                    f_tray = ui.switch("Show the tray icon", value=cfg["tray_icon"])
                    f_notify = ui.switch("Windows notifications (in class, couldn't join, stopped...)",
                                         value=cfg["notifications"]).bind_enabled_from(f_tray, "value")
                    f_alarm = ui.switch("Late-join alarm when the child isn't in class",
                                        value=cfg["late_alarm"]).bind_enabled_from(f_tray, "value")
                    with ui.row().classes("w-full gap-3 items-center no-wrap"):
                        f_alarm_min = ui.number("Alarm after (min past the start)", value=cfg["late_alarm_minutes"],
                                                min=1, max=30, step=1, format="%d") \
                            .props("outlined dense").classes("flex-1").bind_enabled_from(f_alarm, "value")
                        f_alarm_sound = ui.switch("With sound", value=cfg["late_alarm_sound"]) \
                            .bind_enabled_from(f_alarm, "value")
                        ui.button(icon="volume_up", on_click=lambda: run.io_bound(play_test_sound)) \
                            .props("flat round dense").tooltip("Play the alarm sound")

                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("Schedule & checks").classes("text-lg font-bold")
                    with ui.row().classes("w-full gap-3 no-wrap"):
                        f_refresh = ui.number("Re-read schedule every (min)", value=cfg["schedule_refresh_minutes"],
                                              min=5, max=240, step=5, format="%d").props("outlined dense").classes("flex-1")
                        f_len = ui.number("Class length if unknown (min)", value=cfg["default_class_minutes"],
                                          min=10, max=180, step=5, format="%d").props("outlined dense").classes("flex-1")
                    with ui.row().classes("w-full gap-3 no-wrap"):
                        f_stuck = ui.number("Rejoin if still waiting after (min)", value=cfg["waiting_reload_minutes"],
                                            min=3, max=60, step=1, format="%d").props("outlined dense").classes("flex-1")
                        f_poll = ui.number("Fallback check interval (s)", value=cfg["poll_seconds"], min=15, max=600,
                                           step=15, format="%d").props("outlined dense").classes("flex-1")

                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("Browser & PC").classes("text-lg font-bold")
                    f_mode = ui.select({"controlled": "Its own browser window (recommended)",
                                        "normal": "My normal Chrome (for school-managed PCs)"},
                                       value=cfg.get("browser_mode", "controlled"),
                                       label="How classes are opened").props("outlined dense").classes("w-full")
                    ui.label("'My normal Chrome' opens classes in your regular Chrome (logged in to K12) and presses "
                             "the buttons through Windows' accessibility interface - for computers that close "
                             "automated browsers. Restart the auto-joiner after changing this.") \
                        .classes("text-xs opacity-60 -mt-2")
                    f_channel = ui.select({"chrome": "Google Chrome", "msedge": "Microsoft Edge",
                                           "": "Built-in Chromium"}, value=cfg["chrome_channel"],
                                          label="Browser").props("outlined dense").classes("w-full") \
                        .bind_visibility_from(f_mode, "value", lambda v: v != "normal")
                    ui.label("If the chosen browser isn't installed, the other one is used.").classes("text-xs opacity-60 -mt-2")
                    f_awake = ui.switch("Keep the PC awake during school hours", value=cfg["keep_pc_awake"])
                    f_mute = ui.switch("Silence the dashboard's bell sound", value=cfg["mute_home_page"])

            with ui.row().classes("w-full justify-end mt-4"):
                ui.button("Save settings", icon="save", on_click=lambda: save_settings()).props("unelevated")

            with ui.grid(columns=2).classes("w-full gap-4 mt-4"):
                # Both cards have the same rhythm - title, a 40px line and a text line (in either order), the
                # buttons, then the grey note - so their buttons and notes line up side by side.
                btn_w = "height: 40px; width: 10rem"  # the account buttons: as tall as the fields, equally wide
                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("K12 account").classes("text-lg font-bold")
                    with ui.row().classes("w-full gap-2 items-center no-wrap"):
                        f_user = ui.input("Username", value=cfg["username"]).props("outlined dense").classes("flex-1")
                        btn_forget = ui.button("Remove login", icon="person_remove", color="negative",
                                               on_click=lambda: remove_login()).props("outline no-wrap").style(btn_w)
                    pw_state = ui.label("").classes("text-sm")
                    with ui.row().classes("w-full gap-2 items-center no-wrap"):
                        f_pw = ui.input("New password", password=True, password_toggle_button=True) \
                            .props("outlined dense").classes("flex-1")
                        ui.button("Save", icon="key", on_click=lambda: save_password()).props("unelevated no-wrap") \
                            .style(btn_w)
                    ui.label("Stored in Windows Credential Manager, never in a file.").classes("text-xs opacity-60")

                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("Start with Windows").classes("text-lg font-bold")
                    task_label = ui.label("").classes("text-sm")
                    task_other = ui.label("").classes("text-sm text-warning break-all")  # long paths wrap
                    task_other.set_visibility(False)
                    f_autostart = ui.switch("Start automatically when I log on (switch off to pause)",
                                            on_change=lambda e: toggle_autostart(e.value)).style("height: 40px")
                    with ui.row().classes("gap-2"):
                        btn_install = ui.button("Install", icon="add_task", on_click=lambda: do_install()) \
                            .props("unelevated").style("height: 40px")
                        btn_remove = ui.button("Remove", icon="delete", color="negative",
                                               on_click=lambda: do_remove()).props("outline").style("height: 40px")
                    ui.label("Starts the auto-joiner (hidden) and the tray icon every time you log on.") \
                        .classes("text-xs opacity-60")

                with ui.card().props("flat bordered").classes("p-5 gap-3"):
                    ui.label("Shortcuts").classes("text-lg font-bold")
                    sc_label = ui.label("").classes("text-sm")
                    sc_switch = {}
                    for place, (name, _) in be.SHORTCUT_PLACES.items():
                        sc_switch[place] = ui.switch(f"{name} shortcut",
                                                     on_change=lambda e, p=place: toggle_shortcut(p, e.value)) \
                            .style("height: 40px")
                    ui.label("Opens K12 AutoJoin, with the 🎓 icon. Switch one off to remove it.") \
                        .classes("text-xs opacity-60")

        # ============================================================ tools
        with ui.tab_panel(tab_tools).classes("p-4"):
            ui.label("These use the auto-joiner's browser, so it pauses while they run and starts again afterwards.") \
                .classes("text-sm opacity-70 mb-2")
            with ui.grid(columns=3).classes("w-full gap-4"):
                for icon, title, text, handler in (
                    ("event_note", "Read today's schedule", "Reads Today's Focus and saves schedule.json.",
                     lambda: tool_schedule()),
                    ("science", "Test run", "Logs in and shows which class it would join right now. Never joins.",
                     lambda: tool_run(["--dry-run", "--ignore-hours", "--once"], "Test run")),
                    ("bug_report", "Save page for troubleshooting",
                     "Saves the dashboard (HTML + screenshot) to the dumps folder.",
                     lambda: tool_run(["--dump", "--ignore-hours"], "Troubleshooting dump", open_after=True)),
                ):
                    with ui.card().props("flat bordered").classes("p-5 gap-2"):
                        ui.icon(icon, size="28px").classes("text-primary")
                        ui.label(title).classes("text-base font-bold")
                        ui.label(text).classes("text-sm opacity-70 flex-grow")
                        ui.button("Run", icon="play_arrow", on_click=handler).props("flat")
            with ui.row().classes("gap-2 mt-4"):
                ui.button("Open data folder", icon="folder_open", on_click=lambda: os.startfile(be.DATA)).props("flat") \
                    .tooltip(str(be.DATA))
                ui.button("Open program folder", icon="folder_open", on_click=lambda: os.startfile(HERE)).props("flat")
                ui.button("Open dumps folder", icon="folder", on_click=open_dumps).props("flat")

    # ---------------------------------------------------------------- busy dialog / output dialog
    with ui.dialog().props("persistent") as busy, ui.card().classes("items-center p-8 gap-4"):
        ui.spinner(size="48px")
        busy_text = ui.label("Working...").classes("text-base")

    with ui.dialog() as out_dlg, ui.card().classes("w-[900px] max-w-[95vw]"):
        out_title = ui.label("").classes("text-lg font-bold")
        out_log = ui.log(max_lines=500).classes("w-full h-[55vh] font-mono text-xs")
        with ui.row().classes("w-full justify-end"):
            ui.button("Close", on_click=out_dlg.close).props("flat")

    # ================================================================ behaviour
    def set_busy(text: str | None) -> None:
        if text:
            busy_text.set_text(text)
            busy.open()
        else:
            busy.close()

    async def confirm(question: str, ok: str = "Continue") -> bool:
        with ui.dialog() as d, ui.card().classes("p-5 gap-3 max-w-md"):
            ui.label(question).classes("text-base")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=lambda: d.submit(False)).props("flat")
                ui.button(ok, on_click=lambda: d.submit(True)).props("unelevated")
        result = await d
        d.delete()
        return bool(result)

    def in_class_now() -> str | None:
        rows, _ = be.class_rows(S["cfg"], dt.datetime.now(), be.read_log(), True)
        return next((r["title"] for r in rows if r["status"] in be.IN_CLASS), None)

    def need_credentials() -> bool:
        """True (and asks for them) if the K12 login isn't saved yet."""
        if core.credentials_saved(S["cfg"]):
            return False
        ui.notify(be.NEED_CREDENTIALS, type="warning")
        open_credentials()
        return True

    async def do_start() -> None:
        if need_credentials():
            return
        set_busy("Starting the auto-joiner...")
        msg = await run.io_bound(be.start_joiner)
        await wait_for(lambda s: s["running"], 20)
        set_busy(None)
        ui.notify(msg, type="positive")
        await refresh()

    async def do_stop(ask: bool = True) -> None:
        cls = in_class_now()
        if ask and cls and not await confirm(f"Your child is in {cls} right now. Stopping closes the class. Stop anyway?"):
            return
        set_busy("Stopping...")
        msg = await run.io_bound(be.stop_joiner)
        set_busy(None)
        ui.notify(msg)
        await refresh()

    async def do_restart() -> None:
        cls = in_class_now()
        if cls and not await confirm(f"Your child is in {cls} right now. Restarting rejoins it after a short drop. Restart?"):
            return
        await do_stop(ask=False)
        await do_start()

    async def wait_for(pred, seconds: float) -> None:
        for _ in range(int(seconds * 2)):
            if pred(await run.io_bound(be.joiner_status)):
                return
            await asyncio.sleep(0.5)

    async def clear_log() -> None:
        if not await confirm("Clear the log? All earlier days are deleted. Today's lines stay, because "
                             "today's class statuses are read from them.", "Clear"):
            return
        removed = await run.io_bound(be.clear_log)
        reload_log()
        ui.notify(f"Log cleared ({removed} lines removed)" if removed else "Nothing to clear - the log only has today",
                  type="positive")

    async def row_action(args: dict) -> None:
        action, key, title = args["action"], args["key"], args["title"]
        if action == "recording":
            if need_credentials():
                return
            be.request_recording(title, int(args.get("nth") or 0))
            if not S["status"].get("running"):
                await run.io_bound(be.start_joiner)
                ui.notify(f"Starting the auto-joiner to open the recording of {title}...")
            else:
                ui.notify(f"Opening the recording of {title} - it appears in the browser in a few seconds")
            return
        if action == "leave":
            if not await confirm(f"Leave {title} now? It won't be joined again today (Undo leaving rejoins it).",
                                 "Leave"):
                return
            be.set_skip(key, True)
            ui.notify(f"Leaving {title} - the class tab closes within 10 seconds")
        elif action == "skip":
            be.set_skip(key, True)
            ui.notify(f"{title} won't be joined today")
        else:
            be.set_skip(key, False)
            ui.notify(f"{title} will be joined again" + ("" if S["status"].get("running") else
                                                         " once the auto-joiner is started"))
        await refresh()

    async def tool_run(args: list[str], title: str, open_after: bool = False) -> None:
        if need_credentials():
            return
        was_running = S["status"].get("running") and not S["status"].get("tool")
        if was_running:
            cls = in_class_now()
            warn = f" Your child is in {cls} right now and will be dropped from it." if cls else ""
            if not await confirm(f"The auto-joiner pauses while this runs and starts again afterwards.{warn} Continue?"):
                return
            set_busy("Pausing the auto-joiner...")
            await run.io_bound(be.stop_joiner)
        set_busy(f"{title}... (this opens a browser in the background)")
        try:
            output = await run.io_bound(be.run_tool, args)
        except Exception as e:  # timeout etc.
            output = f"Failed: {e}"
        if was_running:
            set_busy("Starting the auto-joiner again...")
            await run.io_bound(be.start_joiner)
        set_busy(None)
        out_title.set_text(title)
        out_log.clear()
        for ln in output.splitlines():
            out_log.push(ln, classes=line_class(ln))
        out_dlg.open()
        week_view.refresh()  # a schedule read also re-reads the week
        if open_after:
            open_dumps()

    async def tool_schedule() -> None:
        await tool_run(["--schedule"], "Read today's schedule")

    def save_settings() -> None:
        times = (f_start.value or "", f_end.value or "")
        if not all(re.fullmatch(r"\d{2}:\d{2}", t) for t in times):
            ui.notify("Please enter school times as HH:MM", type="warning")
            return
        new = dict(core.load_config())
        tray_was = new.get("tray_icon", True)
        mode_was = new.get("browser_mode", "controlled")
        new.update({
            "username": (f_user.value or "").strip() or new["username"],
            "school_days": sorted(int(d) for d in (f_days.value or [])),
            "school_start": times[0], "school_end": times[1],
            "join_early_minutes": int(f_early.value or 0), "switch_early_minutes": int(f_switch.value or 0),
            "close_previous_class": bool(f_close.value), "skip_classes": list(f_skip.value or []),
            "schedule_refresh_minutes": int(f_refresh.value or 60), "default_class_minutes": int(f_len.value or 30),
            "poll_seconds": int(f_poll.value or 60), "chrome_channel": f_channel.value or "",
            "waiting_reload_minutes": int(f_stuck.value or 10),
            "camera_off": bool(f_cam.value), "mic_off": bool(f_mic.value),
            "keep_pc_awake": bool(f_awake.value), "mute_home_page": bool(f_mute.value),
            "tray_icon": bool(f_tray.value), "notifications": bool(f_notify.value),
            "late_alarm": bool(f_alarm.value), "late_alarm_minutes": int(f_alarm_min.value or 2),
            "late_alarm_sound": bool(f_alarm_sound.value), "browser_mode": f_mode.value or "controlled",
        })
        core.CONFIG_PATH.write_text(json.dumps(new, indent=2), encoding="utf-8")
        S["cfg"] = new
        if new["tray_icon"] and not tray_was:
            start_tray()
        elif tray_was and not new["tray_icon"]:
            stop_tray()
        if new["browser_mode"] != mode_was:
            ui.notify("Saved. Restart the auto-joiner (↻ on the Dashboard) to switch how classes are opened.",
                      type="warning", multi_line=True)
        else:
            ui.notify("Saved. The auto-joiner applies it within a minute.", type="positive")

    def save_password() -> None:
        user = (f_user.value or "").strip()
        if not user or not f_pw.value:
            ui.notify("Enter the username and a password", type="warning")
            return
        keyring.set_password(core.KEYRING_SERVICE, user, f_pw.value)
        f_pw.set_value("")
        if user != S["cfg"]["username"]:
            save_settings()
        ui.notify(f"Password saved for {user}", type="positive")
        refresh_account()

    async def do_install() -> None:
        set_busy("Installing the logon tasks...")
        msg = await run.io_bound(be.install_tasks)
        set_busy(None)
        ui.notify(msg, type="positive" if msg.startswith("Installed") else "warning", multi_line=True)
        await refresh_task()

    async def do_remove() -> None:
        if not await confirm("Remove the logon tasks? The auto-joiner and the tray will no longer start with Windows."):
            return
        msg = await run.io_bound(be.remove_tasks)
        ui.notify(msg)
        await refresh_task()

    async def remove_login() -> None:
        user = (S["cfg"].get("username") or "").strip()
        running = S["status"].get("running")
        if not await confirm(
                f"Remove the saved K12 login{' for ' + user if user else ''}? The password is deleted from Windows "
                "Credential Manager and the username from the settings, so the auto-joiner can't start until a "
                "login is saved again." + (" It is stopped now." if running else ""), "Remove"):
            return
        if running:
            await run.io_bound(be.stop_joiner)
        await run.io_bound(be.remove_login)
        S["cfg"] = core.load_config()
        f_user.set_value("")
        refresh_account()
        await refresh()
        ui.notify("The K12 login was removed", type="warning")

    def refresh_account() -> None:
        user = (f_user.value or S["cfg"]["username"]).strip()
        ok = be.password_saved(user)
        btn_forget.set_enabled(bool(S["cfg"].get("username")) or ok)
        pw_state.set_text(f"Password saved for {user}" if ok else
                          (f"No password saved for {user}" if user else "No K12 login saved yet") +
                          " - the auto-joiner can't start until it is")
        pw_state.classes(replace="text-sm " + ("text-positive" if ok else "text-negative"))

    async def toggle_shortcut(place: str, on: bool) -> None:
        if S.get("shortcuts", {}).get(place, (None,))[0] in (None, on):
            return  # not loaded yet, or refresh_shortcuts() setting the switch itself
        msg = await run.io_bound(be.create_shortcut if on else be.remove_shortcut, place)
        ui.notify(msg, type="positive" if msg.endswith(("created", "removed")) else "warning")
        await refresh_shortcuts()

    async def refresh_shortcuts() -> None:
        states = await run.io_bound(be.shortcut_states)
        S["shortcuts"] = states
        for place, (exists, other) in states.items():
            sc_switch[place].set_value(exists)
        names = [be.SHORTCUT_PLACES[p][0] for p, (e, _) in states.items() if e]
        others = [be.SHORTCUT_PLACES[p][0] for p, (_, o) in states.items() if o]
        sc_label.set_text(("On the " + " and ".join(names) if names else "No shortcuts yet") +
                          (f" - the {' and '.join(others)} one opens another copy of the program; switch it "
                           "off and on to point it at this one" if others else ""))
        sc_label.classes(replace="text-sm " + ("text-warning" if others else "text-positive" if names else "opacity-70"))

    async def toggle_autostart(on: bool) -> None:
        current = S["task"] is not None and S["task"] != "Disabled"
        if S["task"] is None or on == current:  # also ignores refresh_task() setting the switch itself
            return
        msg = await run.io_bound(be.set_autostart, on)
        ui.notify(msg, type="positive" if on else "warning")
        await refresh_task()

    async def refresh_task() -> None:
        t, tt, other = await run.io_bound(lambda: (be.task_state(), be.task_state(be.TRAY_TASK),
                                                   be.tasks_use_other_program()))
        task_other.set_text(f"They start {other}, not this program - press Reinstall to switch them to this one"
                            if other else "")
        task_other.set_visibility(bool(other))
        S["task"] = t
        f_autostart.set_value(t is not None and t != "Disabled")  # reflect the real state
        f_autostart.set_enabled(t is not None)
        if t == "Disabled":
            task_label.set_text("Installed, but paused - it won't start with Windows")
        elif t:
            task_label.set_text(f"Installed - auto-joiner: {t}" + (f", tray: {tt}" if tt else ", tray: not installed"))
        else:
            task_label.set_text("Not installed")
        task_label.classes(replace="text-sm " + ("text-positive" if t else "opacity-70"))
        btn_install.set_text("Reinstall" if t else "Install")
        btn_remove.set_enabled(bool(t or tt))

    def line_class(ln: str) -> str | None:
        if " ERROR " in ln or "Traceback" in ln:
            return "text-red-500"
        if " WARNING " in ln:
            return "text-amber-500"
        if " Joined " in ln or " In class: " in ln:
            return "text-green-600 font-bold"
        if "Schedule (" in ln or "Next:" in ln:
            return "text-blue-500"
        return None

    def reload_log() -> None:
        log_view.clear()
        lines = be.read_log()
        if today_only.value:
            lines = [ln for ln in lines if ln.startswith(dt.date.today().isoformat())]
        for ln in lines[-1500:]:
            log_view.push(ln, classes=line_class(ln))
        S["log_pos"] = core.LOG_PATH.stat().st_size if core.LOG_PATH.exists() else 0

    def tail_log() -> None:
        if not core.LOG_PATH.exists():
            return
        size = core.LOG_PATH.stat().st_size
        if size < S["log_pos"]:
            reload_log()
            return
        if size == S["log_pos"]:
            return
        with core.LOG_PATH.open("rb") as f:
            f.seek(S["log_pos"])
            chunk = f.read().decode("utf-8", "replace")
        S["log_pos"] = size
        for ln in chunk.splitlines():
            if ln.strip():
                log_view.push(ln, classes=line_class(ln))

    async def refresh() -> None:
        now = dt.datetime.now()
        S["cfg"] = await run.io_bound(core.load_config)
        status, lines, creds = await run.io_bound(lambda: (be.joiner_status(), be.read_log(120_000),
                                                           core.credentials_saved(S["cfg"])))
        S["creds"] = creds
        cred_banner.set_visibility(not creds)
        S["status"] = status
        cfg = S["cfg"]

        # status card + header
        if status["running"] and status["tool"]:
            text, color, icon_color, sub = "Busy", "warning", "text-warning", f"Running a {status['tool']}"
        elif status["running"]:
            text, color, icon_color = "Running", "positive", "text-positive"
            sub = f"since {be.t12(status['since'])}" + ("" if core.in_school_hours(cfg, now.astimezone())
                                                          else " - browser closed outside school hours")
        else:
            text, color, icon_color = "Stopped", "negative", "text-negative"
            sub = "Classes won't be joined until it's started"
        st_text.set_text(text)
        st_sub.set_text(sub)
        st_icon.classes(replace=icon_color)
        head_badge.set_text(text)
        head_badge.props(f"color={color}")
        btn_start.set_enabled(not status["running"] and creds)
        btn_stop.set_enabled(status["running"])

        # schedule + stats
        rows, fetched = be.class_rows(cfg, now, lines, status["running"] and not status["tool"])
        table.rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in be.with_breaks(rows, now)]
        table.update()
        sch_sub.set_text(f"Read at {fetched} from Today's Focus" if fetched else "Not read yet today")
        sch_date.set_text(f"({now:%A, %B} {now.day}, {now.year})")
        counted = [r for r in rows if not r["status"].startswith(("Skipped", "Left"))]
        joined = sum(r["color"] in ("positive", "info") for r in counted)
        failed = sum(r["color"] == "negative" for r in counted)
        left = sum(r["color"] in ("primary", "warning") for r in counted)
        stats["joined"].set_text(str(joined))
        stats["left"].set_text(str(left))
        stats["failed"].set_text(str(failed))
        td_progress.set_value((joined + failed + sum(r["status"] == "Ended" for r in counted)) / len(counted)
                              if counted else 0)

        # next / current class
        current = next((r for r in rows if r["status"] in be.IN_CLASS), None)
        nxt = next((r for r in counted if r["color"] in ("primary", "warning")), None)
        show_current = bool(current) and (not nxt or nxt["_start"] - now > dt.timedelta(minutes=cfg["join_early_minutes"]))
        nx_prog_box.set_visibility(show_current)
        if show_current:
            waiting = current["status"] == "Waiting for teacher"
            nx_head.set_text("WAITING FOR THE TEACHER" if waiting else "IN CLASS NOW")
            nx_title.set_text(current["title"])
            nx_time.set_text(f"{current['course']} - {current['time']} ({current['length']})")
            nx_count.set_text("In Engageli's queue - enters when the room opens" if waiting
                              else f"Ends in {be.until(current['_end'] - now)}")
            total = (current["_end"] - current["_start"]).total_seconds()
            done = min(max((now - current["_start"]).total_seconds() / total, 0), 1) if total > 0 else 0
            nx_prog.set_value(done)
            nx_prog.props(f"color={'info' if waiting else 'positive'}")
            nx_prog_start.set_text(be.t12(current["_start"]))
            nx_prog_pct.set_text(f"{done:.0%} done")
            nx_prog_end.set_text(be.t12(current["_end"]))
        elif nxt:
            join_at = nxt["_start"] - dt.timedelta(minutes=cfg["join_early_minutes"])
            due_now = now >= join_at
            nx_title.set_text(nxt["title"])
            nx_time.set_text(f"{nxt['course']} - {nxt['time']} ({nxt['length']})")
            if due_now and not status["running"]:
                nx_head.set_text("NOT IN CLASS")
                nx_count.set_text("The auto-joiner is stopped - press Start to join")
            elif not status["running"]:  # nothing will join it: say when it starts, not when it "joins"
                nx_head.set_text("NEXT CLASS")
                nx_count.set_text(f"Starts at {be.t12(nxt['_start'])} (in {be.until(nxt['_start'] - now)}) "
                                  "- the auto-joiner is stopped")
            else:
                on_break = any(b.get("kind") == "break" and b["_start"] <= now < b["_end"]
                               for b in be.with_breaks(rows, now))
                nx_head.set_text("JOINING" if due_now else "ON A BREAK - NEXT CLASS" if on_break else "NEXT CLASS")
                nx_count.set_text("Joining now" if due_now else f"Joins at {be.t12(join_at)} (in {be.until(join_at - now)})")
        else:
            nx_head.set_text("NEXT CLASS")
            nx_title.set_text("No more classes today" if rows else "-")
            nx_time.set_text("")
            nx_count.set_text("")

        last_line.set_text(lines[-1] if lines else "No log yet")
        tail_log()

    async def manual_refresh() -> None:
        await refresh()
        await refresh_task()
        refresh_account()
        ui.notify("Status updated", position="top", timeout=1200)

    def scroll_log_to_end() -> None:
        ui.run_javascript(f'const e = document.getElementById("c{log_view.id}"); if (e) e.scrollTop = e.scrollHeight;')

    tabs.on_value_change(lambda e: ui.timer(0.2, scroll_log_to_end, once=True)
                         if e.value in (tab_log, "Activity log") else None)
    tabs.on_value_change(lambda e: week_view.refresh() if e.value in (tab_week, "Week") else None)
    ui.timer(60.0, week_view.refresh)  # moves the "now" highlight along
    today_only.on_value_change(lambda: ui.timer(0.2, scroll_log_to_end, once=True))

    # ---------------------------------------------------------------- first start: ask for the K12 login
    with ui.dialog().props("persistent") as cred_dlg, ui.card().classes("p-6 gap-3 w-[30rem]"):
        with ui.row().classes("items-center gap-2"):
            ui.icon("school", size="28px").classes("text-primary")
            ui.label("Welcome to K12 AutoJoin").classes("text-xl font-bold")
        ui.label("Enter your child's K12 login (the one used on login.k12.com). The auto-joiner uses it to "
                 "open the K12 dashboard and join classes, and can't start without it.").classes("text-sm")
        c_user = ui.input("K12 username").props("outlined dense autofocus").classes("w-full")
        c_pw = ui.input("K12 password", password=True, password_toggle_button=True) \
            .props("outlined dense").classes("w-full").on("keydown.enter", lambda: save_credentials())
        ui.label("The password is saved in Windows Credential Manager, never in a file.").classes("text-xs opacity-60")
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("Later", on_click=cred_dlg.close).props("flat")
            ui.button("Save", icon="key", on_click=lambda: save_credentials()).props("unelevated")

    def open_credentials() -> None:
        c_user.set_value(S["cfg"].get("username") or "")
        c_pw.set_value("")
        cred_dlg.open()

    def save_credentials() -> None:
        user, pw = (c_user.value or "").strip(), c_pw.value or ""
        if not user or not pw:
            ui.notify("Enter both the username and the password", type="warning")
            return
        keyring.set_password(core.KEYRING_SERVICE, user, pw)
        cfg = core.load_config()
        if cfg.get("username") != user:
            cfg["username"] = user
            core.CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        S["cfg"] = cfg
        f_user.set_value(user)
        c_pw.set_value("")
        cred_dlg.close()
        refresh_account()
        ui.notify(f"Saved the K12 login for {user} - the auto-joiner can start now", type="positive")

    refresh_account()
    reload_log()
    if not core.credentials_saved(S["cfg"]):
        ui.timer(0.5, open_credentials, once=True)
    ui.timer(0.1, refresh, once=True)
    ui.timer(0.2, refresh_task, once=True)
    ui.timer(0.3, refresh_shortcuts, once=True)
    ui.timer(3.0, refresh)
    ui.timer(30.0, refresh_task)


def readme_text() -> str:
    """The README: bundled next to the program in the exe, in the project folder when run from source."""
    base = Path(getattr(sys, "_MEIPASS", "")) if getattr(sys, "frozen", False) else HERE
    try:
        return (base / "README.md").read_text(encoding="utf-8")
    except OSError:
        return "The help file (README.md) wasn't found next to the program."


def time_input(label: str, value: str):
    with ui.input(label, value=value).props("outlined dense mask=time").classes("flex-1") as field:
        with ui.menu().props("no-parent-event") as menu:
            with ui.time().bind_value(field):
                with ui.row().classes("justify-end"):
                    ui.button("Close", on_click=menu.close).props("flat")
        with field.add_slot("append"):
            ui.icon("access_time").on("click", menu.open).classes("cursor-pointer")
    return field


def open_dumps() -> None:
    core.DUMP_DIR.mkdir(exist_ok=True)
    os.startfile(core.DUMP_DIR)


def play_test_sound() -> None:
    import tray
    tray.play_alarm()


APP_INFO = be.DATA / "app.json"  # the running app's port, so a second launch can ask it to show itself


def already_running() -> bool:
    """One app per user: True if K12 AutoJoin is already open (its window may be hidden in the tray)."""
    name = "K12AutoJoin.App"
    if os.environ.get("K12_AUTOJOIN_DATA"):  # a test run on its own data folder: separate from the real app
        import zlib
        name += f".{zlib.crc32(str(be.DATA).lower().encode()):08x}"
    APP_STATE["mutex"] = ctypes.windll.kernel32.CreateMutexW(None, False, name)
    return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS


def show_existing_app() -> None:
    # This launch came from the user (double-click), so Windows lets it bring windows to the front;
    # hand that right to the running app, which does the actual showing.
    ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
    try:
        port = json.loads(APP_INFO.read_text(encoding="utf-8"))["port"]
        urllib.request.urlopen(f"http://127.0.0.1:{port}/k12/show", timeout=5).read()
        return
    except Exception:
        pass
    hwnd = ctypes.windll.user32.FindWindowW(None, WINDOW_TITLE)
    if hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE (also shows a hidden window)
        ctypes.windll.user32.SetForegroundWindow(hwnd)


if __name__ in {"__main__", "__mp_main__"}:
    ap = argparse.ArgumentParser()
    ap.add_argument("--browser", action="store_true", help="open in the web browser instead of a window")
    ap.add_argument("--hidden", "--tray", action="store_true", help="start with the window hidden (tray only)")
    ap.add_argument("--port", type=int, default=None, help="default: a free port (8765 in the browser)")
    ap.add_argument("--no-show", action="store_true", help="don't open a browser (for testing)")
    a, _ = ap.parse_known_args()
    if a.port is None:
        from nicegui import native
        a.port = 8765 if a.browser else native.find_open_port(8765, 8865)
    if __name__ == "__main__" and not a.browser:
        if already_running():
            if not a.hidden:
                show_existing_app()
            sys.exit(0)
        core.prepare_data_dir()  # first run: moves old data into %LOCALAPPDATA%\K12AutoJoin
        be.register_app_identity()
        app_cfg = core.load_config()
        if a.hidden and not app_cfg.get("tray_icon", True):
            sys.exit(0)  # tray switched off: nothing to show at logon
        APP_STATE["native"] = True
        if _launcher_pid():
            _die_with(_launcher_pid(), stop_tray)  # its launcher was ended: end the app too
        APP_INFO.write_text(json.dumps({"port": a.port, "pid": os.getpid()}), encoding="utf-8")
        app.native.window_args["maximized"] = True
        if a.hidden and core.credentials_saved(app_cfg):  # no K12 login yet: show the window, which asks for it
            app.native.window_args["hidden"] = True
        app.native.start_args["icon"] = be.icon_ico_path()  # title bar + taskbar (drawn in code)
        if app_cfg.get("tray_icon", True):
            start_tray()
    ui.run(title=WINDOW_TITLE, favicon="🎓", native=not a.browser, port=a.port,
           window_size=(1280, 900) if not a.browser else None,
           show=not a.no_show, reload=False, dark=None, show_welcome_message=False)
