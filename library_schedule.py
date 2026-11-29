"""Automatic library checks: a Windows scheduled task launches the app in a
hidden mode (--check-library-scheduled) that downloads new chapters for every
tracked fiction with the GUI's saved settings, then shows one summary
notification. Results are logged to library_schedule.log next to the app."""
import logging
import os
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from xml.sax.saxutils import escape

import app_settings
import library
import patreon_schedule

TASK_NAME = f"{patreon_schedule.TASK_FOLDER}\\Library_Check"
LOG_FILE = os.path.join(app_settings.APP_DIR, "library_schedule.log")
CLI_FLAG = "--check-library-scheduled"


def record_book_done(info, path):
    """Store what a finished download learned about a fiction in the library
    (no-op for fictions that aren't tracked)."""
    url = info.get("url")
    if not url:
        return
    library.update_entry(
        url, path,
        title=info.get("book"), author=info.get("author"), folder=info.get("folder"),
        cover=info.get("cover"), total_chapters=info.get("total_chapters"),
        downloaded=info.get("downloaded"), last_checked=int(time.time()),
        new_chapters=max(0, (info.get("total_chapters") or 0) - (info.get("downloaded") or 0))
        if info.get("finished") else None,
    )


# ---------------------------------------------------------------- task registration

def _task_command():
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    command = pythonw if os.path.exists(pythonw) else sys.executable
    gui_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gui.py")
    return command, f'"{gui_script}" '


def build_task_xml(times):
    today = datetime.now().strftime("%Y-%m-%d")
    triggers = "".join(
        f"<CalendarTrigger><StartBoundary>{today}T{t}:00</StartBoundary><Enabled>true</Enabled>"
        f"<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>"
        for t in times
    )
    command, args_prefix = _task_command()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Check the RoyalRoad Scraper library for new chapters</Description></RegistrationInfo>
  <Triggers>{triggers}</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT12H</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(command)}</Command>
    <Arguments>{escape(args_prefix + CLI_FLAG)}</Arguments>
    <WorkingDirectory>{escape(app_settings.APP_DIR)}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def apply_schedule(enabled, times_text):
    """Create/replace or remove the scheduled task. Returns (ok, message)."""
    if os.name != "nt":
        return False, "Scheduling is only supported on Windows."
    try:
        times = patreon_schedule.parse_times(times_text or "")
    except ValueError:
        return False, "Times must look like 07:00 or 07:00, 19:30 (24-hour clock)."
    app_settings.save_settings({"library_schedule": {"enabled": bool(enabled), "times": times}})
    if not enabled or not times:
        patreon_schedule._schtasks("/Delete", "/TN", TASK_NAME, "/F")
        return True, "Automatic checks are off."

    xml_path = os.path.join(app_settings.APP_DIR, ".task_library.xml")
    with open(xml_path, "w", encoding="utf-16") as f:
        f.write(build_task_xml(times))
    try:
        result = patreon_schedule._schtasks("/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F")
    finally:
        os.remove(xml_path)
    if result.returncode != 0:
        return False, f"Couldn't schedule: {(result.stderr or result.stdout).strip()}"
    upcoming = next_run_time()
    return True, f"Scheduled daily at {', '.join(times)}." + (f" Next check: {upcoming}" if upcoming else "")


def next_run_time():
    if os.name != "nt":
        return None
    result = patreon_schedule._schtasks("/Query", "/TN", TASK_NAME, "/FO", "CSV", "/NH")
    if result.returncode != 0 or not result.stdout.strip():
        return None
    fields = [f.strip('"') for f in result.stdout.strip().splitlines()[0].split('","')]
    return fields[1] if len(fields) > 1 else None


# ---------------------------------------------------------------- the scheduled run

def run_scheduled_check(log=None):
    """Download new chapters for every tracked fiction using the saved GUI
    settings. Returns a short summary string."""
    import main
    import notifier

    settings = app_settings.load_settings()
    if log is None:
        log = print
    busy = app_settings.other_download_running()
    if busy:
        log(f"Skipped: {busy} is already running.")
        return "skipped (busy)"

    path = app_settings.library_path(settings)
    urls = library.get_library_urls(path)
    if not urls:
        log("Library is empty - nothing to check.")
        return "empty library"

    output_format = settings.get("format", "epub")
    tts = bool(settings.get("tts")) and output_format == "text"
    notify = notifier.Notifier(settings.get("notifications"))
    new_by_book, problems = {}, []

    def on_event(kind, **info):
        if kind == "book_done":
            record_book_done(info, path)
            if info.get("saved"):
                new_by_book[info.get("book")] = info["saved"]
        elif kind in ("chapter_failed", "audio_failed", "book_failed"):
            problems.append(info.get("book") or info.get("url"))
            notify.handle(kind, **info)  # failure sound/toast per the user's settings

    app_settings.mark_busy("a scheduled library check")
    try:
        log(f"Checking {len(urls)} fiction(s)...")
        main.download_queue(
            urls,
            output_format=output_format,
            enable_tts=tts,
            status_callback=lambda message, progress=None: log(message),
            base_output_path=settings.get("output_dir") or None,
            tts_voice=settings.get("voice") if tts else None,
            tts_rate=settings.get("rate") if tts else None,
            tts_pitch=settings.get("pitch") if tts else None,
            ffmpeg_dir=settings.get("ffmpeg_dir") if tts else None,
            audiobook_split_hours=float(settings.get("split_hours") or 0),
            book_style=settings.get("book_style") or "whole",
            export_dir=settings.get("export_dir") or None,
            export_audio_only=settings.get("export_what", "all") == "audio",
            event_callback=on_event,
        )
    finally:
        app_settings.clear_busy()

    if new_by_book:
        lines = [f"{book}: {count} new chapter(s)" for book, count in new_by_book.items()]
        summary = "; ".join(lines)
        if notify.settings.get("toast_book"):
            notifier.show_toast("New chapters downloaded", "\n".join(lines[:4]) +
                                (f"\n+{len(lines) - 4} more" if len(lines) > 4 else ""))
            time.sleep(5)  # let the background toast process start before this process exits
        if notify.settings.get("sound_book"):
            notifier.play_sound("book")
            time.sleep(1)
    else:
        summary = "no new chapters"
    if problems:
        summary += f" ({len(problems)} problem(s) - see the log)"
    log(f"Done: {summary}")
    return summary


def cli():
    """Entry point for the scheduled task (no window, logs to a file)."""
    logger = logging.getLogger("library_schedule")
    if not logger.handlers:
        handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    if sys.stdout is None or getattr(sys, "frozen", False) or os.path.basename(sys.executable).lower() == "pythonw.exe":
        stream = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = stream
    started = time.time()
    try:
        run_scheduled_check(logger.info)
    except Exception as e:
        logger.exception(f"Scheduled check crashed: {e}")
    logger.info(f"(took {time.time() - started:.0f}s)")
