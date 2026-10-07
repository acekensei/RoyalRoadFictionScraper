"""Tracked Patreon books that are checked on a schedule: new chapters are
downloaded, narrated into MP3s + an .m4b audiobook, and copied to an export
folder (e.g. a pCloud Drive / pCloud Sync folder, which uploads them).

Schedules are registered as Windows Task Scheduler tasks (one per book, under
the "RoyalRoadScraper" task folder), so they run even when the GUI is closed.
Each task runs this module with `--run-book <id>`. Scheduled runs are
windowless, so everything is logged to patreon_schedule.log.

Usage:
    python patreon_schedule.py --list
    python patreon_schedule.py --run-book <id>
    python patreon_schedule.py --run-all
"""
import os
import sys
import json
import time
import uuid
import shutil
import logging
import argparse
import subprocess
from datetime import datetime
from logging.handlers import RotatingFileHandler
from xml.sax.saxutils import escape

import main
import patreon

# Next to the .exe when frozen by PyInstaller, otherwise next to this file.
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "patreon_schedule.json")
LOG_FILE = os.path.join(APP_DIR, "patreon_schedule.log")
DEFAULT_DOWNLOAD_DIR = os.path.join(APP_DIR, "Patreon Downloads")

TASK_FOLDER = "RoyalRoadScraper"
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_TASK_DAY_NAMES = {"Mon": "Monday", "Tue": "Tuesday", "Wed": "Wednesday", "Thu": "Thursday",
                   "Fri": "Friday", "Sat": "Saturday", "Sun": "Sunday"}
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# ---------------------------------------------------------------- config

def new_book():
    return {
        "id": uuid.uuid4().hex[:8],
        "name": "",
        "campaign_id": "",
        "creator_name": "",
        "collection_id": "",
        "collection_title": "",
        "title_filter": "",
        "audio_start": None,         # {"post_id", "title", "order"} - narrate from this chapter on
        "download_earlier": False,   # also download text for chapters before audio_start
        "voice": "",
        "rate": "+0%",
        "pitch": "+0Hz",
        "export_dir": "",
        "export": {"mp3": True, "m4b": True, "epub": True, "text": False},
        "schedule": {"days": [], "times": [], "dates": []},
        "enabled": True,
        "last_run": None,
        "last_result": None,
    }


def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, json.JSONDecodeError):
        config = {}
    config.setdefault("session_cookie", "")
    config.setdefault("download_dir", DEFAULT_DOWNLOAD_DIR)
    config.setdefault("ffmpeg_dir", "")
    config.setdefault("books", [])
    for book in config["books"]:
        for key, value in new_book().items():
            book.setdefault(key, value)
    return config


def save_config(config):
    tmp_path = CONFIG_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, CONFIG_FILE)


def save_session_cookie(cookie):
    """Store the Patreon cookie shared by the main window, the schedule window
    and scheduled runs. Blank values are ignored so clearing the field (e.g.
    before pasting a new one) never loses the saved cookie."""
    cookie = (cookie or "").strip()
    if not cookie:
        return
    config = load_config()
    if config.get("session_cookie") != cookie:
        config["session_cookie"] = cookie
        save_config(config)


def find_book(config, book_id):
    return next((b for b in config["books"] if b["id"] == book_id), None)


def _record_result(book_id, result):
    """Store a run's outcome, re-reading the config first so a concurrent run
    of another book (or an edit in the GUI) isn't overwritten."""
    config = load_config()
    book = find_book(config, book_id)
    if book:
        book["last_run"] = datetime.now().isoformat(timespec="seconds")
        book["last_result"] = result
        save_config(config)


# ---------------------------------------------------------------- running a book

def list_book_posts(client, book):
    """The book's posts (oldest first) after its collection/title filters."""
    posts = client.list_posts(book["campaign_id"], collection_id=book.get("collection_id") or None)
    title_filter = (book.get("title_filter") or "").strip().lower()
    if title_filter:
        posts = [p for p in posts if title_filter in p["title"].lower()]
    return posts


def export_book(book_state, book, log):
    """Copy the book's outputs into <export_dir>/<book name>/, skipping files
    that are already there and unchanged. Returns the number of files copied."""
    export_dir = (book.get("export_dir") or "").strip()
    if not export_dir:
        return 0
    if not os.path.isdir(export_dir):
        log(f"Export folder not found: {export_dir} (is pCloud Drive running?) - skipping export.")
        return 0

    options = book.get("export", {})
    manifest = book_state["manifest"]
    safe_name = book_state["safe_name"]
    audio_from = (book.get("audio_start") or {}).get("order")

    sources = []
    if options.get("mp3"):
        for key, entry in manifest.items():
            if key == main.META_KEY or not entry.get("audio_file"):
                continue
            if audio_from is None or entry.get("order", 0) >= audio_from:
                sources.append(entry["audio_file"])
    if options.get("m4b"):
        sources.append(f"{safe_name}.m4b")
    if options.get("epub"):
        author = manifest.get(main.META_KEY, {}).get("author")
        main.build_epub_from_text(book_state["dir"], safe_name, book["name"], manifest, author=author)
        sources.append(f"{safe_name}.epub")
    if options.get("text"):
        sources.append(f"{safe_name}.txt")

    dest_dir = os.path.join(export_dir, safe_name)
    os.makedirs(dest_dir, exist_ok=True)
    copied = 0
    for filename in sources:
        src = os.path.join(book_state["dir"], filename)
        dst = os.path.join(dest_dir, filename)
        if not os.path.exists(src):
            continue
        if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src) \
                and os.path.getmtime(dst) >= os.path.getmtime(src):
            continue
        # Copy under a temporary name first so the sync client never uploads a half-written file
        partial = dst + ".partial"
        shutil.copy2(src, partial)
        os.replace(partial, dst)
        copied += 1
    if copied:
        log(f"Copied {copied} file(s) to {dest_dir}")
    return copied


def run_book(book_id, log, stop_event=None):
    """Check one tracked book for new chapters, download + narrate them, and
    export. Returns a short result string (also saved as the book's last_result)."""
    config = load_config()
    book = find_book(config, book_id)
    if not book:
        log(f"ERROR: no tracked book with id {book_id}.")
        return "not found"

    log(f"=== Checking '{book['name']}' ===")
    result = "error"
    try:
        tts = main.prepare_tts(log, book.get("voice") or None, book.get("rate") or None,
                               book.get("pitch") or None, config.get("ffmpeg_dir") or None)
        if tts is None:
            result = "FFmpeg not found"
            return result

        client = patreon.PatreonClient(config.get("session_cookie", ""), log)
        # Post listings work logged-out too, so check the cookie explicitly -
        # otherwise an expired cookie just looks like every chapter is locked.
        log(f"Logged in to Patreon as: {client.current_user_name()}")
        posts = list_book_posts(client, book)

        audio_start = book.get("audio_start")
        audio_from = audio_start.get("order") if audio_start else None
        if audio_from is not None and not book.get("download_earlier"):
            posts = [p for p in posts if p["order"] >= audio_from]

        viewable = [p for p in posts if p["can_view"]]
        if len(viewable) < len(posts):
            log(f"{len(posts) - len(viewable)} post(s) aren't viewable with your account/tier - skipping those.")
        log(f"{len(viewable)} chapter(s) in '{book['name']}'.")

        books = patreon.download_posts(
            client, [p["id"] for p in viewable], log, book_name=book["name"], output_format="text", tts=tts,
            base_output_path=config.get("download_dir") or DEFAULT_DOWNLOAD_DIR, stop_event=stop_event,
            audio_from_order=audio_from,
        )
        book_state = books.get(book["name"])
        new_count = len(book_state["new"]) if book_state else 0
        if book_state:
            export_book(book_state, book, log)
        result = f"{new_count} new chapter(s)"
        log(f"Done: {result}.")
        return result
    except patreon.PatreonError as e:
        log(f"ERROR: {e}")
        result = f"error: {e}"
        return result
    except Exception as e:
        logging.getLogger("patreon_schedule").exception("Run failed")
        log(f"ERROR: {e}")
        result = f"error: {e}"
        return result
    finally:
        _record_result(book_id, result)


# ---------------------------------------------------------------- Windows Task Scheduler

def task_name(book_id):
    return f"{TASK_FOLDER}\\Patreon_{book_id}"


def parse_times(text):
    """'7:00, 19:30' -> ['07:00', '19:30'] (raises ValueError on a bad time)."""
    times = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if part:
            times.append(datetime.strptime(part, "%H:%M").strftime("%H:%M"))
    return times


def parse_dates(text):
    """'2026-10-05, 2026-10-12' -> list of ISO dates (raises ValueError on a bad date)."""
    dates = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if part:
            dates.append(datetime.strptime(part, "%Y-%m-%d").strftime("%Y-%m-%d"))
    return dates


def _task_command():
    """(command, arguments prefix) that runs a scheduled check without a console window."""
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    command = pythonw if os.path.exists(pythonw) else sys.executable
    return command, f'"{os.path.abspath(__file__)}" '


def build_task_xml(book):
    schedule = book.get("schedule", {})
    days, times, dates = schedule.get("days", []), schedule.get("times", []), schedule.get("dates", [])
    today = datetime.now().strftime("%Y-%m-%d")

    triggers = []
    if days or not dates:  # weekly on the chosen days, or every day if neither days nor dates are set
        if days:
            day_xml = "".join(f"<{_TASK_DAY_NAMES[d]} />" for d in days)
            repeat = f"<ScheduleByWeek><DaysOfWeek>{day_xml}</DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek>"
        else:
            repeat = "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"
        for t in times:
            triggers.append(f"<CalendarTrigger><StartBoundary>{today}T{t}:00</StartBoundary>"
                            f"<Enabled>true</Enabled>{repeat}</CalendarTrigger>")
    for d in dates:
        for t in times:
            triggers.append(f"<TimeTrigger><StartBoundary>{d}T{t}:00</StartBoundary><Enabled>true</Enabled></TimeTrigger>")

    command, args_prefix = _task_command()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape(f"Check Patreon for new chapters of '{book['name']}' and make audio")}</Description></RegistrationInfo>
  <Triggers>{"".join(triggers)}</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT6H</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(command)}</Command>
    <Arguments>{escape(f"{args_prefix}--run-book {book['id']}")}</Arguments>
    <WorkingDirectory>{escape(APP_DIR)}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def _schtasks(*args):
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, creationflags=_NO_WINDOW)


def register_task(book):
    """Create/replace the book's scheduled task, or remove it if the book is
    disabled or has no times. Returns a human-readable status message."""
    if os.name != "nt":
        return "Scheduling is only supported on Windows."
    schedule = book.get("schedule", {})
    if not book.get("enabled") or not schedule.get("times"):
        unregister_task(book["id"])
        return "Not scheduled (disabled, or no times set)."

    xml_path = os.path.join(APP_DIR, f".task_{book['id']}.xml")
    with open(xml_path, "w", encoding="utf-16") as f:
        f.write(build_task_xml(book))
    try:
        result = _schtasks("/Create", "/TN", task_name(book["id"]), "/XML", xml_path, "/F")
    finally:
        os.remove(xml_path)
    if result.returncode != 0:
        return f"Failed to schedule: {(result.stderr or result.stdout).strip()}"
    next_run = next_run_time(book["id"])
    return f"Scheduled. Next check: {next_run}" if next_run else "Scheduled."


def unregister_task(book_id):
    if os.name == "nt":
        _schtasks("/Delete", "/TN", task_name(book_id), "/F")


def next_run_time(book_id):
    """The task's next run time as Windows reports it, or None if not scheduled."""
    if os.name != "nt":
        return None
    result = _schtasks("/Query", "/TN", task_name(book_id), "/FO", "CSV", "/NH")
    if result.returncode != 0 or not result.stdout.strip():
        return None
    fields = [f.strip('"') for f in result.stdout.strip().splitlines()[0].split('","')]
    return fields[1] if len(fields) > 1 else None


# ---------------------------------------------------------------- CLI / scheduled entry point

def _setup_file_logging():
    logger = logging.getLogger("patreon_schedule")
    if not logger.handlers:
        handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return logger


def cli(argv=None):
    parser = argparse.ArgumentParser(description="Run scheduled Patreon book checks.")
    parser.add_argument("--run-book", metavar="ID", help="Check one tracked book now.")
    parser.add_argument("--run-all", action="store_true", help="Check every enabled tracked book now.")
    parser.add_argument("--list", action="store_true", help="List tracked books.")
    args = parser.parse_args(argv)

    config = load_config()
    if args.list or not (args.run_book or args.run_all):
        for book in config["books"]:
            print(f"{book['id']}  {book['name']}  (last: {book.get('last_run')} - {book.get('last_result')}; "
                  f"next: {next_run_time(book['id'])})")
        return

    logger = _setup_file_logging()
    # Windowless runs (pythonw / the GUI exe) have no stdout; send stray prints
    # from the TTS/FFmpeg helpers to the log file instead of dropping them.
    if sys.stdout is None or getattr(sys, "frozen", False) or os.path.basename(sys.executable).lower() == "pythonw.exe":
        log_stream = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log_stream

    def log(message, progress=None):
        logger.info(message)
        if sys.stdout is not None and sys.stdout.isatty():
            print(message)

    book_ids = [args.run_book] if args.run_book else [b["id"] for b in config["books"] if b.get("enabled")]
    for book_id in book_ids:
        started = time.time()
        run_book(book_id, log)
        log(f"(took {time.time() - started:.0f}s)")


if __name__ == "__main__":
    cli()
