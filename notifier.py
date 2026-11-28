"""Sounds and desktop notifications for download events.

No extra dependencies: chimes are synthesized once into small WAV files and
played with the standard-library `winsound`; desktop notifications use the
Windows toast API through a hidden PowerShell process. Everything here is
best-effort - a missing sound device or blocked notification must never
interrupt a download, so every public function swallows its own errors.
"""
import math
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from xml.sax.saxutils import escape

IS_WINDOWS = os.name == "nt"

# name -> list of (frequency Hz, duration s); 0 Hz is a rest
_CHIMES = {
    "chapter": [(880, 0.16)],
    "book": [(660, 0.13), (880, 0.13), (1175, 0.30)],
    "failure": [(440, 0.16), (0, 0.05), (330, 0.30)],
}
_SAMPLE_RATE = 22050
_sound_dir = None
_sound_lock = threading.Lock()


def _render_chime(path, notes, volume=0.35):
    frames = bytearray()
    for freq, duration in notes:
        count = int(_SAMPLE_RATE * duration)
        for i in range(count):
            if freq <= 0:
                sample = 0.0
            else:
                t = i / _SAMPLE_RATE
                # Soft attack, exponential decay, plus a quiet octave for a bell-like tone
                envelope = min(1.0, i / (0.01 * _SAMPLE_RATE)) * math.exp(-4.0 * t / duration)
                sample = envelope * (math.sin(2 * math.pi * freq * t) + 0.25 * math.sin(4 * math.pi * freq * t))
            frames += struct.pack("<h", int(max(-1.0, min(1.0, sample * volume)) * 32767))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_SAMPLE_RATE)
        w.writeframes(bytes(frames))


def _sound_file(name):
    global _sound_dir
    with _sound_lock:
        if _sound_dir is None:
            _sound_dir = os.path.join(tempfile.gettempdir(), "RoyalRoadScraper_sounds")
            os.makedirs(_sound_dir, exist_ok=True)
        path = os.path.join(_sound_dir, f"{name}.wav")
        if not os.path.exists(path):
            _render_chime(path, _CHIMES[name])
        return path


def play_sound(name):
    """Play one of the chimes ('chapter', 'book', 'failure') without blocking."""
    try:
        if IS_WINDOWS:
            import winsound
            winsound.PlaySound(_sound_file(name), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        else:
            sys.stdout.write("\a")
            sys.stdout.flush()
    except Exception as e:
        print(f"Could not play sound: {e}")


# Windows only shows toasts for registered app ids; PowerShell's is always present.
_TOAST_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
_TOAST_SCRIPT = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($env:RRS_TOAST_XML)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:RRS_TOAST_APP).Show($toast)
"""


def show_toast(title, message, open_path=None):
    """Show a Windows desktop notification. If `open_path` is given, clicking
    the notification opens that folder/file. Runs in the background."""
    if not IS_WINDOWS:
        return

    def worker():
        try:
            launch = ""
            if open_path and os.path.exists(open_path):
                launch = f' activationType="protocol" launch="{escape(Path(os.path.abspath(open_path)).as_uri(), {chr(34): "&quot;"})}"'
            xml = (f"<toast{launch}><visual><binding template=\"ToastGeneric\">"
                   f"<text>{escape(title)}</text><text>{escape(message)}</text>"
                   f"</binding></visual><audio silent=\"true\"/></toast>")
            env = dict(os.environ, RRS_TOAST_XML=xml, RRS_TOAST_APP=_TOAST_APP_ID)
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _TOAST_SCRIPT],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            print(f"Could not show notification: {e}")

    threading.Thread(target=worker, daemon=True).start()


def flash_window(hwnd, count=3):
    """Flash a window's taskbar button (until it's focused) to draw attention."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        from ctypes import wintypes

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                        ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]

        FLASHW_ALL, FLASHW_TIMERNOFG = 0x3, 0xC
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, FLASHW_ALL | FLASHW_TIMERNOFG, count, 0)
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except Exception as e:
        print(f"Could not flash window: {e}")


DEFAULT_SETTINGS = {
    "sound_chapter": True,
    "sound_failure": True,
    "sound_book": True,
    "toast_chapter": False,
    "toast_failure": True,
    "toast_book": True,
}


class Notifier:
    """Turns download events into sounds/notifications according to settings,
    with throttling so a fast run doesn't machine-gun chimes or toasts."""

    CHAPTER_SOUND_MIN_GAP = 3.0   # seconds between chapter chimes
    FAILURE_TOAST_MIN_GAP = 60.0  # failures within this window are summarized in one toast

    def __init__(self, settings=None, hwnd_getter=None):
        self.settings = dict(DEFAULT_SETTINGS, **(settings or {}))
        self.hwnd_getter = hwnd_getter
        self._last_chapter_sound = 0.0
        self._last_failure_toast = 0.0
        self._pending_failures = 0
        self._lock = threading.Lock()

    def update(self, **settings):
        self.settings.update(settings)

    def _on(self, key):
        return bool(self.settings.get(key))

    def handle(self, kind, **info):
        try:
            getattr(self, f"_on_{kind}", lambda **_: None)(**info)
        except Exception as e:
            print(f"Notification for {kind} failed: {e}")

    def _book_label(self, info):
        book = info.get("book") or "Download"
        pos, total = info.get("position"), info.get("queue_total")
        return f"{book} ({pos}/{total})" if pos and total and total > 1 else book

    def _chapter_finished(self, info, what):
        now = time.monotonic()
        if self._on("sound_chapter") and now - self._last_chapter_sound >= self.CHAPTER_SOUND_MIN_GAP:
            self._last_chapter_sound = now
            play_sound("chapter")
        if self._on("toast_chapter"):
            show_toast(f"Chapter {info.get('number')}/{info.get('total')} {what}",
                       f"{info.get('chapter')}\n{self._book_label(info)}")

    def _on_chapter_saved(self, **info):
        # With narration on, a chapter counts as finished once its audio is done.
        if not info.get("narration_pending"):
            self._chapter_finished(info, "saved")

    def _on_chapter_narrated(self, **info):
        self._chapter_finished(info, "narrated")

    def _failure(self, title, message):
        if self._on("sound_failure"):
            play_sound("failure")
        if not self._on("toast_failure"):
            return
        with self._lock:
            now = time.monotonic()
            if now - self._last_failure_toast < self.FAILURE_TOAST_MIN_GAP:
                self._pending_failures += 1
                return
            extra = self._pending_failures
            self._pending_failures = 0
            self._last_failure_toast = now
        if extra:
            message += f"\n(+{extra} more problem(s) since the last notification - see the log)"
        show_toast(title, message)

    def _on_chapter_failed(self, **info):
        self._failure(f"Chapter failed: {info.get('chapter')}",
                      f"{self._book_label(info)}\n{info.get('reason')}")

    def _on_audio_failed(self, **info):
        self._failure(f"Audio failed: {info.get('chapter')}",
                      f"{self._book_label(info)} - the text is saved.\n{info.get('reason')}")

    def _on_book_failed(self, **info):
        self._failure("Book couldn't be downloaded", f"{info.get('book') or info.get('url')}\n{info.get('reason')}")

    def _on_book_done(self, **info):
        if info.get("stopped_by_user"):
            return
        parts = [f"{info.get('saved', 0)} new chapter(s)"]
        if info.get("audio_made"):
            parts.append(f"{info['audio_made']} narrated")
        problems = info.get("failed", 0) + info.get("audio_failed", 0)
        if problems:
            parts.append(f"{problems} problem(s)")
        finished = info.get("finished", True)
        title = ("Finished: " if finished else "Stopped early: ") + self._book_label(info)
        if finished:
            if self._on("sound_book"):
                play_sound("book")
        elif self._on("sound_failure"):
            play_sound("failure")
        if self._on("toast_book") or (not finished and self._on("toast_failure")):
            show_toast(title, ", ".join(parts) + ". Click to open the folder.", open_path=info.get("folder"))
        if self.hwnd_getter:
            flash_window(self.hwnd_getter())

    def _on_queue_done(self, **info):
        total = info.get("queue_total", 0)
        if total <= 1 or info.get("stopped_by_user"):
            return
        failed = info.get("failed") or []
        if self._on("toast_book"):
            show_toast("Queue finished",
                       f"{total - len(failed)} of {total} fiction(s) finished"
                       + (f", {len(failed)} had problems - see the log." if failed else "."))

    def test(self):
        """Play each sound and show a sample notification, for the settings tab."""
        def run():
            for name in ("chapter", "book", "failure"):
                play_sound(name)
                time.sleep(1.1)
        threading.Thread(target=run, daemon=True).start()
        show_toast("Test notification", "Notifications are working. You'll get these when books finish or something fails.")
