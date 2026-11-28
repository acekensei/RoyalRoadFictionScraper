"""Settings shared by the GUI and background (scheduled) runs, plus a small
"busy" marker so the GUI and a scheduled library check never download into
the same folders at the same time."""
import json
import os
import sys
import threading

# Next to the .exe when frozen by PyInstaller (a --onefile build's __file__ lives
# in a temp folder that's wiped every launch), otherwise next to this file.
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, ".gui_settings.json")
BUSY_FILE = os.path.join(APP_DIR, ".download_running")
DEFAULT_LIBRARY_PATH = os.path.join(APP_DIR, "library.json")

_lock = threading.Lock()


def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def save_settings(updates):
    """Merge `updates` into the saved settings (a None value removes the key)."""
    with _lock:
        settings = load_settings()
        for key, value in updates.items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
        tmp = SETTINGS_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2, ensure_ascii=False)
            os.replace(tmp, SETTINGS_FILE)
        except OSError:
            pass


def library_path(settings=None):
    settings = load_settings() if settings is None else settings
    return settings.get("library_path") or DEFAULT_LIBRARY_PATH


def _pid_alive(pid):
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return exit_code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def other_download_running():
    """Description of a download running in *another* process (the GUI or a
    scheduled check), or None."""
    try:
        with open(BUSY_FILE, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    pid = info.get("pid")
    if not isinstance(pid, int) or pid == os.getpid() or not _pid_alive(pid):
        return None
    return info.get("what") or "another download"


def mark_busy(what):
    try:
        with open(BUSY_FILE, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "what": what}, f)
    except OSError:
        pass


def clear_busy():
    try:
        with open(BUSY_FILE, "r", encoding="utf-8") as f:
            if json.load(f).get("pid") != os.getpid():
                return
        os.remove(BUSY_FILE)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass
