import customtkinter as ctk
import threading
import re
import os
import sys
import json
import main
import library
import patreon as main_patreon
import patreon_schedule
import notifier
from schedule_gui import PatreonScheduleWindow
from tkinter import filedialog

try:
    import secondary
    AVAILABLE_VOICES = secondary.AVAILABLE_VOICES
    TTS_AVAILABLE = True
except ImportError:
    AVAILABLE_VOICES = ["en-US-ChristopherNeural"]
    TTS_AVAILABLE = False

# Theme (appearance mode is applied from the saved settings when the window opens)
ctk.set_default_color_theme("blue")

QUEUE_PREFIX_RE = re.compile(r"^\[(\d+)/(\d+)\]\s*")
CHAPTER_OPTION_RE = re.compile(r"^(\d+):")
# Next to the .exe when frozen by PyInstaller (a --onefile build's __file__ lives
# in a temp folder that's wiped every launch), otherwise next to this file.
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, ".gui_settings.json")
DEFAULT_LIBRARY_PATH = os.path.join(APP_DIR, library.DEFAULT_LIBRARY_FILE)


def load_gui_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_gui_settings(updates):
    """Merge `updates` into the saved settings (a None value removes the key)."""
    settings = load_gui_settings()
    for key, value in updates.items():
        if value is None:
            settings.pop(key, None)
        else:
            settings[key] = value
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except OSError:
        pass


def resource_path(relative_path):
    """Resolve a bundled resource's path, whether running from source or as a
    PyInstaller-frozen executable (which unpacks data files under sys._MEIPASS)."""
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


class ChapterPickerDialog(ctk.CTkToplevel):
    """A searchable, scrollable chapter picker. CTkComboBox's dropdown is a plain
    tkinter.Menu under the hood with no scrollbar/mouse-wheel support at all, so
    it's unusable once a fiction has more than a screenful of chapters - this
    dialog uses a CTkScrollableFrame instead, which supports both."""

    def __init__(self, master, chapters, on_select):
        super().__init__(master)
        self.title("Choose Starting Chapter")
        self.geometry("480x560")
        self.transient(master)
        self.grab_set()

        self.chapters = chapters
        self.on_select = on_select

        self._search_after_id = None
        self._matches = []
        self._shown = 0

        self.search_var = ctk.StringVar()
        self.search_entry = ctk.CTkEntry(
            self, placeholder_text="Search by title, or type a chapter number...", textvariable=self.search_var,
        )
        self.search_entry.pack(fill="x", padx=10, pady=(10, 5))
        # Debounced: rebuilding the list on every keystroke lags on long fictions.
        self.search_var.trace_add("write", lambda *_args: self._schedule_refresh())
        self.search_entry.bind("<Return>", lambda _e: self._select_first_match())

        self.count_label = ctk.CTkLabel(self, text="", anchor="w")
        self.count_label.pack(fill="x", padx=12)

        self.list_frame = ctk.CTkScrollableFrame(self)
        self.list_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self.cancel_button = ctk.CTkButton(self, text="Cancel", command=self.destroy)
        self.cancel_button.pack(pady=(0, 10))
        self.bind("<Escape>", lambda _e: self.destroy())

        self._refresh_list()
        self.search_entry.focus_set()

    def _schedule_refresh(self):
        if self._search_after_id is not None:
            self.after_cancel(self._search_after_id)
        self._search_after_id = self.after(200, self._refresh_list)

    def _refresh_list(self):
        """Show the matches in pages of PAGE_SIZE buttons - creating thousands of
        widgets at once freezes the window on fictions with 1000+ chapters."""
        self._search_after_id = None
        query = self.search_var.get().strip().lower()
        for widget in self.list_frame.winfo_children():
            widget.destroy()

        if query.isdigit():
            # A number jumps to that chapter (and the ones after it).
            start = max(0, int(query) - 1)
            self._matches = self.chapters[start:]
        elif query:
            self._matches = [c for c in self.chapters if query in self._display(c).lower()]
        else:
            self._matches = list(self.chapters)

        self._shown = 0
        self._more_button = None
        self._show_more()

    PAGE_SIZE = 150

    @staticmethod
    def _display(chapter):
        return f"{chapter['index'] + 1}: {chapter['title']}"

    def _show_more(self):
        if self._more_button is not None:
            self._more_button.destroy()
            self._more_button = None

        page = self._matches[self._shown:self._shown + self.PAGE_SIZE]
        for chapter in page:
            button = ctk.CTkButton(
                self.list_frame, text=self._display(chapter), anchor="w",
                fg_color="transparent", hover_color=("gray80", "gray30"),
                text_color=("gray10", "gray90"),
                command=lambda c=chapter: self._select(c),
            )
            button.pack(fill="x", pady=1)
        self._shown += len(page)

        total = len(self._matches)
        if not total:
            self.count_label.configure(text="No chapters match.")
        elif self._shown < total:
            self.count_label.configure(text=f"Showing {self._shown} of {total} - search or type a number to narrow it down.")
            self._more_button = ctk.CTkButton(self.list_frame, text=f"Show {min(self.PAGE_SIZE, total - self._shown)} more...",
                                              command=self._show_more)
            self._more_button.pack(fill="x", pady=(6, 2))
        else:
            self.count_label.configure(text=f"{total} chapter(s)")

    def _select_first_match(self):
        if self._search_after_id is not None:
            self.after_cancel(self._search_after_id)
            self._refresh_list()
        if self._matches:
            self._select(self._matches[0])

    def _select(self, chapter):
        self.on_select(chapter)
        self.destroy()


class App(ctk.CTk):
    FORMAT_LABELS = {"epub": "EPUB", "text": "Text (+ audio)"}
    RANGE_LABELS = {"full": "All chapters", "start": "Start from chapter"}
    APPEARANCE_LABELS = {"dark": "Dark", "light": "Light", "system": "System"}
    MAX_LOG_LINES = 5000

    def __init__(self):
        settings = load_gui_settings()
        ctk.set_appearance_mode(settings.get("appearance", "dark"))
        super().__init__()

        self.title("RoyalRoad Scraper")
        self._load_icon()

        self.geometry(settings.get("geometry") or "1120x720")
        self.minsize(900, 600)
        self.grid_columnconfigure(0, weight=5, uniform="cols")
        self.grid_columnconfigure(1, weight=6, uniform="cols")
        self.grid_rowconfigure(1, weight=1)

        self.title_font = ctk.CTkFont(size=22, weight="bold")
        self.section_font = ctk.CTkFont(size=14, weight="bold")
        self.status_font = ctk.CTkFont(size=18, weight="bold")
        self.hint_font = ctk.CTkFont(size=12)
        self.muted = ("gray40", "gray65")

        self.stop_event = threading.Event()
        self._fetched_chapters = []
        self._fetched_chapters_url = None
        self.notifier = notifier.Notifier(settings.get("notifications"), hwnd_getter=self._hwnd)

        self._build_header(settings)
        self._build_settings_panel(settings)
        self._build_activity_panel()

        self.toggle_tts_option()
        self.toggle_range_option()
        self._init_patreon_cookie(settings)
        self._init_ffmpeg(settings)
        self._reset_status()

        if not TTS_AVAILABLE:
            self.log("Note: edge-tts is not installed, so audio narration is unavailable. "
                     "Run 'pip install -r requirements.txt' to enable it.")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- layout ----------

    def _load_icon(self):
        # The bundled icon.png is actually stored as JPEG data (mislabeled
        # extension), which tkinter's PhotoImage can't read, so Pillow is used
        # when available with a plain-Tk fallback otherwise.
        try:
            icon_path = resource_path("icon.png")
            if os.path.exists(icon_path):
                try:
                    from PIL import Image, ImageTk
                    self._icon_image = ImageTk.PhotoImage(Image.open(icon_path))
                except ImportError:
                    from tkinter import PhotoImage
                    self._icon_image = PhotoImage(file=icon_path)
                self.iconphoto(False, self._icon_image)
        except Exception as e:
            print(f"Warning: Could not load icon: {e}")

    def _build_header(self, settings):
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=24, pady=(18, 6))
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(header, text="RoyalRoad Scraper", font=self.title_font).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(header, text="Download fictions as EPUB, text or narrated audiobooks",
                     font=self.hint_font, text_color=self.muted).grid(row=1, column=0, sticky="w")

        self.appearance_var = ctk.StringVar(value=self.APPEARANCE_LABELS.get(settings.get("appearance", "dark"), "Dark"))
        ctk.CTkSegmentedButton(
            header, values=list(self.APPEARANCE_LABELS.values()), variable=self.appearance_var,
            command=self._on_appearance_changed,
        ).grid(row=0, column=1, rowspan=2, sticky="e")

    def _field_label(self, parent, text, row, column=0, pady=(12, 4)):
        label = ctk.CTkLabel(parent, text=text, font=self.section_font, anchor="w")
        label.grid(row=row, column=column, columnspan=3, sticky="w", padx=4, pady=pady)
        return label

    def _hint(self, parent, text, row, column=0, columnspan=3):
        label = ctk.CTkLabel(parent, text=text, font=self.hint_font, text_color=self.muted,
                             anchor="w", justify="left", wraplength=440)
        label.grid(row=row, column=column, columnspan=columnspan, sticky="w", padx=4, pady=(0, 2))
        return label

    def _build_settings_panel(self, settings):
        self.tabs = ctk.CTkTabview(self, corner_radius=12)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=(24, 10), pady=(4, 24))
        pages = {}
        for name in ("Download", "Audio", "Library", "Patreon", "Notifications"):
            # Scrollable, so nothing gets cut off on small or high-DPI screens. Uses the
            # tab view's own (light, dark) color rather than "transparent": children of a
            # transparent scrollable frame keep their creation-time background when the
            # light/dark mode is switched at runtime.
            page = ctk.CTkScrollableFrame(self.tabs.add(name), fg_color=self.tabs.cget("fg_color"))
            page.pack(fill="both", expand=True)
            page.grid_columnconfigure(0, weight=1)
            pages[name] = page
        self._build_download_tab(pages["Download"], settings)
        self._build_audio_tab(pages["Audio"], settings)
        self._build_library_tab(pages["Library"], settings)
        self._build_patreon_tab(pages["Patreon"])
        self._build_notifications_tab(pages["Notifications"])

    def _build_download_tab(self, tab, settings):
        self._field_label(tab, "Fictions to download", 0, pady=(6, 4))
        self.url_textbox = ctk.CTkTextbox(tab, height=110, wrap="none", border_width=1)
        self.url_textbox.grid(row=1, column=0, columnspan=3, sticky="ew", padx=4)
        self._hint(tab, "One link per line: RoyalRoad fiction pages, or Patreon posts/collections.", 2)

        self._field_label(tab, "Save to", 3)
        path_row = ctk.CTkFrame(tab, fg_color="transparent")
        path_row.grid(row=4, column=0, columnspan=3, sticky="ew", padx=4)
        path_row.grid_columnconfigure(0, weight=1)
        self.path_entry = ctk.CTkEntry(path_row, placeholder_text="Folder where each book gets its own subfolder")
        self.path_entry.grid(row=0, column=0, sticky="ew")
        if settings.get("output_dir"):
            self.path_entry.insert(0, settings["output_dir"])
        self.path_entry.bind("<FocusOut>", lambda _e: self._save_settings())
        ctk.CTkButton(path_row, text="Browse", width=80, command=self.browse_folder).grid(row=0, column=1, padx=(8, 0))
        self._hint(tab, "Each fiction is saved in its own folder inside this one. "
                        "Leave empty to use the app's folder.", 5)

        self._field_label(tab, "Format", 6)
        self.format_var = ctk.StringVar(value=settings.get("format", "epub"))
        self.format_seg_var = ctk.StringVar(value=self.FORMAT_LABELS[self.format_var.get()])
        ctk.CTkSegmentedButton(
            tab, values=list(self.FORMAT_LABELS.values()), variable=self.format_seg_var,
            command=lambda label: self._set_from_label(self.format_var, self.FORMAT_LABELS, label, self.toggle_tts_option),
        ).grid(row=7, column=0, columnspan=3, sticky="w", padx=4)
        self._hint(tab, "EPUB makes one e-book file. Text saves each chapter as a .txt and can narrate "
                        "them into an audiobook (see the Audio tab).", 8)

        self._field_label(tab, "Chapters", 9)
        self.range_var = ctk.StringVar(value="full")
        self.range_seg_var = ctk.StringVar(value=self.RANGE_LABELS["full"])
        ctk.CTkSegmentedButton(
            tab, values=list(self.RANGE_LABELS.values()), variable=self.range_seg_var,
            command=lambda label: self._set_from_label(self.range_var, self.RANGE_LABELS, label, self.toggle_range_option),
        ).grid(row=10, column=0, columnspan=3, sticky="w", padx=4)

        range_row = ctk.CTkFrame(tab, fg_color="transparent")
        range_row.grid(row=11, column=0, columnspan=3, sticky="ew", padx=4, pady=(8, 0))
        range_row.grid_columnconfigure(0, weight=1)
        self.chapter_var = ctk.StringVar(value="")
        self.chapter_entry = ctk.CTkEntry(range_row, placeholder_text="Chapter number or chapter link",
                                          textvariable=self.chapter_var, state="disabled")
        self.chapter_entry.grid(row=0, column=0, sticky="ew")
        self.fetch_chapters_button = ctk.CTkButton(range_row, text="Pick chapter...", width=120,
                                                   command=self.fetch_chapters_for_dropdown)
        self.fetch_chapters_button.grid(row=0, column=1, padx=(8, 0))
        self._hint(tab, "Already-downloaded chapters are always skipped, so a full download "
                        "of a book you have only fetches what's new.", 12)

    def _build_audio_tab(self, tab, settings):
        tab.grid_columnconfigure(1, weight=1)
        self.tts_var = ctk.BooleanVar(value=bool(settings.get("tts")))
        self.tts_switch = ctk.CTkSwitch(tab, text="Narrate chapters into audio", variable=self.tts_var,
                                        command=self.toggle_tts_option, font=self.section_font)
        self.tts_switch.grid(row=0, column=0, columnspan=3, sticky="w", padx=4, pady=(10, 2))
        self.tts_hint = self._hint(tab, "", 1)

        self._field_label(tab, "Voice", 2)
        saved_voice = settings.get("voice")
        self.voice_var = ctk.StringVar(value=saved_voice if saved_voice in AVAILABLE_VOICES else AVAILABLE_VOICES[0])
        self.voice_combo = ctk.CTkComboBox(tab, values=AVAILABLE_VOICES, variable=self.voice_var, state="readonly",
                                           command=lambda _v: self._save_settings())
        self.voice_combo.grid(row=3, column=0, columnspan=3, sticky="ew", padx=4)

        speed_row = ctk.CTkFrame(tab, fg_color="transparent")
        speed_row.grid(row=4, column=0, columnspan=3, sticky="ew", padx=4, pady=(12, 0))
        ctk.CTkLabel(speed_row, text="Speed", font=self.section_font).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(speed_row, text="Pitch", font=self.section_font).grid(row=0, column=1, sticky="w", padx=(16, 0))
        self.rate_var = ctk.StringVar(value=settings.get("rate", "+0%"))
        self.rate_entry = ctk.CTkEntry(speed_row, textvariable=self.rate_var, width=110)
        self.rate_entry.grid(row=1, column=0, sticky="w")
        self.pitch_var = ctk.StringVar(value=settings.get("pitch", "+0Hz"))
        self.pitch_entry = ctk.CTkEntry(speed_row, textvariable=self.pitch_var, width=110)
        self.pitch_entry.grid(row=1, column=1, sticky="w", padx=(16, 0))
        for entry in (self.rate_entry, self.pitch_entry):
            entry.bind("<FocusOut>", lambda _e: self._save_settings())
        self._hint(tab, "Speed like +10% or -15%; pitch like +5Hz or -10Hz.", 5)

        self._field_label(tab, "FFmpeg folder", 6)
        ffmpeg_row = ctk.CTkFrame(tab, fg_color="transparent")
        ffmpeg_row.grid(row=7, column=0, columnspan=3, sticky="ew", padx=4)
        ffmpeg_row.grid_columnconfigure(0, weight=1)
        self.ffmpeg_dir_var = ctk.StringVar(value="")
        self.ffmpeg_dir_entry = ctk.CTkEntry(ffmpeg_row, textvariable=self.ffmpeg_dir_var,
                                             placeholder_text="Found automatically when installed")
        self.ffmpeg_dir_entry.grid(row=0, column=0, sticky="ew")
        self.ffmpeg_dir_entry.bind("<FocusOut>", lambda _e: self.apply_ffmpeg_dir())
        ctk.CTkButton(ffmpeg_row, text="Browse", width=80, command=self.browse_ffmpeg_dir).grid(row=0, column=1, padx=(8, 0))
        self.ffmpeg_status = self._hint(tab, "", 8)

    def _build_library_tab(self, tab, settings):
        self._hint(tab, "Keep a list of fictions you follow, then grab every new chapter in one click.", 0)
        self._field_label(tab, "Library file", 1)
        lib_row = ctk.CTkFrame(tab, fg_color="transparent")
        lib_row.grid(row=2, column=0, columnspan=3, sticky="ew", padx=4)
        lib_row.grid_columnconfigure(0, weight=1)
        self.library_path_entry = ctk.CTkEntry(lib_row, placeholder_text="library.json")
        self.library_path_entry.insert(0, settings.get("library_path") or DEFAULT_LIBRARY_PATH)
        self.library_path_entry.grid(row=0, column=0, sticky="ew")
        self.library_path_entry.bind("<FocusOut>", lambda _e: self._save_settings())
        ctk.CTkButton(lib_row, text="Browse", width=80, command=self.browse_library_file).grid(row=0, column=1, padx=(8, 0))

        self.check_library_button = ctk.CTkButton(tab, text="Check library for new chapters", height=38,
                                                  command=self.check_library_for_updates)
        self.check_library_button.grid(row=3, column=0, columnspan=3, sticky="ew", padx=4, pady=(16, 8))

        buttons = ctk.CTkFrame(tab, fg_color="transparent")
        buttons.grid(row=4, column=0, columnspan=3, sticky="ew", padx=4)
        buttons.grid_columnconfigure((0, 1), weight=1)
        self.add_library_button = ctk.CTkButton(buttons, text="Add queued links to library", fg_color="transparent",
                                                border_width=1, text_color=("gray10", "gray90"),
                                                command=self.add_urls_to_library)
        self.add_library_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.load_library_button = ctk.CTkButton(buttons, text="Load library into queue", fg_color="transparent",
                                                 border_width=1, text_color=("gray10", "gray90"),
                                                 command=self.load_library_into_queue)
        self.load_library_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))

        self.retry_locked_var = ctk.BooleanVar(value=False)
        self.retry_locked_check = ctk.CTkCheckBox(tab, variable=self.retry_locked_var,
                                                  text="Re-check skipped (patron-only/removed) chapters now")
        self.retry_locked_check.grid(row=5, column=0, columnspan=3, sticky="w", padx=4, pady=(18, 2))
        self._hint(tab, f"Otherwise they're re-checked automatically after {main.LOCKED_RECHECK_DAYS} days.", 6)

    def _build_patreon_tab(self, tab):
        self._hint(tab, "Only needed for patreon.com links. Uses your own login, so you can only "
                        "download posts your account can already see.", 0)
        self._field_label(tab, "Patreon session_id cookie", 1)
        self.patreon_cookie_var = ctk.StringVar(value="")
        self.patreon_cookie_entry = ctk.CTkEntry(tab, textvariable=self.patreon_cookie_var, show="•",
                                                 placeholder_text="Paste your session_id (see the README)")
        self.patreon_cookie_entry.grid(row=2, column=0, columnspan=3, sticky="ew", padx=4)

        self._field_label(tab, "Book name", 3)
        self.book_name_var = ctk.StringVar(value="")
        self.book_name_entry = ctk.CTkEntry(tab, textvariable=self.book_name_var,
                                            placeholder_text="Default: '<Creator> (Patreon)'")
        self.book_name_entry.grid(row=4, column=0, columnspan=3, sticky="ew", padx=4)

        self.schedule_button = ctk.CTkButton(tab, text="Scheduled Patreon checks...", height=36,
                                             command=self.open_patreon_schedule)
        self.schedule_button.grid(row=5, column=0, columnspan=3, sticky="w", padx=4, pady=(18, 0))

    def _build_notifications_tab(self, tab):
        self.notify_vars = {}

        def group(title, row, items):
            self._field_label(tab, title, row)
            for offset, (key, text) in enumerate(items, start=1):
                var = ctk.BooleanVar(value=self.notifier.settings.get(key, False))
                var.trace_add("write", lambda *_a: self._on_notify_setting_changed())
                self.notify_vars[key] = var
                ctk.CTkCheckBox(tab, text=text, variable=var).grid(row=row + offset, column=0, columnspan=3,
                                                                    sticky="w", padx=4, pady=3)
            return row + len(items) + 1

        row = group("Play a sound when", 0, [
            ("sound_chapter", "a chapter finishes"),
            ("sound_failure", "a chapter, audio or book fails"),
            ("sound_book", "a whole book finishes"),
        ])
        row = group("Show a desktop notification when", row, [
            ("toast_chapter", "a chapter finishes (lots of notifications!)"),
            ("toast_failure", "something fails"),
            ("toast_book", "a book or the whole queue finishes"),
        ])
        self._hint(tab, "Failures arriving close together are combined into one notification. "
                        "Clicking a 'book finished' notification opens its folder.", row)
        ctk.CTkButton(tab, text="Test sounds and notification", width=220,
                      command=self.notifier.test).grid(row=row + 1, column=0, sticky="w", padx=4, pady=(14, 0))

    def _build_activity_panel(self):
        panel = ctk.CTkFrame(self, corner_radius=12)
        panel.grid(row=1, column=1, sticky="nsew", padx=(10, 24), pady=(4, 24))
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(6, weight=1)

        self.status_title = ctk.CTkLabel(panel, text="Ready", font=self.status_font, anchor="w")
        self.status_title.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 0))
        self.status_detail = ctk.CTkLabel(panel, text="", font=self.hint_font, text_color=self.muted, anchor="w")
        self.status_detail.grid(row=1, column=0, sticky="ew", padx=18)

        bars = ctk.CTkFrame(panel, fg_color="transparent")
        bars.grid(row=2, column=0, sticky="ew", padx=18, pady=(10, 0))
        bars.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(bars, text="Book", font=self.hint_font, width=50, anchor="w").grid(row=0, column=0, sticky="w")
        self.progress_bar = ctk.CTkProgressBar(bars, height=10)
        self.progress_bar.grid(row=0, column=1, sticky="ew", pady=4)
        ctk.CTkLabel(bars, text="Queue", font=self.hint_font, width=50, anchor="w").grid(row=1, column=0, sticky="w")
        self.overall_progress_bar = ctk.CTkProgressBar(bars, height=10)
        self.overall_progress_bar.grid(row=1, column=1, sticky="ew", pady=4)
        self.progress_bar.set(0)
        self.overall_progress_bar.set(0)

        counters = ctk.CTkFrame(panel, fg_color="transparent")
        counters.grid(row=3, column=0, sticky="ew", padx=18, pady=(4, 0))
        self.counters_label = ctk.CTkLabel(counters, text="", font=self.hint_font, anchor="w")
        self.counters_label.grid(row=0, column=0, sticky="w")
        self.problems_label = ctk.CTkLabel(counters, text="", font=self.hint_font, anchor="w",
                                           text_color=("#c62828", "#ff6b6b"))
        self.problems_label.grid(row=0, column=1, sticky="w")

        actions = ctk.CTkFrame(panel, fg_color="transparent")
        actions.grid(row=4, column=0, sticky="ew", padx=18, pady=(12, 6))
        actions.grid_columnconfigure(0, weight=3)
        actions.grid_columnconfigure(1, weight=1)
        self.start_button = ctk.CTkButton(actions, text="Start download", height=42,
                                          font=ctk.CTkFont(size=15, weight="bold"),
                                          command=self.start_download_thread)
        self.start_button.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.stop_button = ctk.CTkButton(actions, text="Stop", height=42, state="disabled",
                                         fg_color=("#d33f49", "#b3333c"), hover_color=("#b3333c", "#8f2830"),
                                         command=self.stop_download)
        self.stop_button.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        log_header = ctk.CTkFrame(panel, fg_color="transparent")
        log_header.grid(row=5, column=0, sticky="ew", padx=18, pady=(10, 4))
        log_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(log_header, text="Activity", font=self.section_font).grid(row=0, column=0, sticky="w")
        self.open_folder_button = ctk.CTkButton(log_header, text="Open folder", width=100, state="disabled",
                                                fg_color="transparent", border_width=1,
                                                text_color=("gray10", "gray90"), command=self.open_output_folder)
        self.open_folder_button.grid(row=0, column=1, padx=(0, 6))
        ctk.CTkButton(log_header, text="Clear", width=70, fg_color="transparent", border_width=1,
                      text_color=("gray10", "gray90"), command=self.clear_log).grid(row=0, column=2)

        self.log_textbox = ctk.CTkTextbox(panel, state="disabled", wrap="word",
                                          font=ctk.CTkFont(family="Consolas", size=12))
        self.log_textbox.grid(row=6, column=0, sticky="nsew", padx=18, pady=(0, 18))
        # (light-mode color, dark-mode color) per log line kind
        self._log_tag_colors = {"error": ("#c62828", "#ff6b6b"), "warning": ("#b26a00", "#f0b44c"),
                                "success": ("#2e7d32", "#5fd38d"), "muted": ("gray45", "gray60")}
        self._apply_log_colors()

    # ---------- settings ----------

    def _hwnd(self):
        try:
            import ctypes
            return ctypes.windll.user32.GetParent(self.winfo_id())
        except Exception:
            return None

    @staticmethod
    def _set_from_label(var, labels, label, callback):
        for value, text in labels.items():
            if text == label:
                var.set(value)
        callback()

    def _on_appearance_changed(self, label):
        mode = {v: k for k, v in self.APPEARANCE_LABELS.items()}[label]
        ctk.set_appearance_mode(mode)
        self._apply_log_colors()
        self._save_settings()

    def _apply_log_colors(self):
        dark = ctk.get_appearance_mode() == "Dark"
        for tag, (light_color, dark_color) in self._log_tag_colors.items():
            self.log_textbox.tag_config(tag, foreground=dark_color if dark else light_color)

    def _on_notify_setting_changed(self):
        self.notifier.update(**{key: var.get() for key, var in self.notify_vars.items()})
        self._save_settings()

    def _save_settings(self):
        appearance = {v: k for k, v in self.APPEARANCE_LABELS.items()}.get(self.appearance_var.get(), "dark")
        save_gui_settings({
            "output_dir": self.path_entry.get().strip() or None,
            "format": self.format_var.get(),
            "tts": bool(self.tts_var.get()),
            "voice": self.voice_var.get(),
            "rate": self.rate_var.get().strip() or "+0%",
            "pitch": self.pitch_var.get().strip() or "+0Hz",
            "library_path": self.library_path_entry.get().strip() or None,
            "appearance": appearance,
            "notifications": {key: var.get() for key, var in self.notify_vars.items()},
        })

    def _on_close(self):
        try:
            self._save_settings()
            if self.state() == "normal":
                save_gui_settings({"geometry": self.geometry()})
        finally:
            self.destroy()

    def _init_patreon_cookie(self, settings):
        # One saved Patreon cookie, shared with the schedule window and scheduled
        # runs. Older versions kept it in the GUI settings - move it over.
        if settings.get("patreon_cookie"):
            patreon_schedule.save_session_cookie(settings["patreon_cookie"])
            save_gui_settings({"patreon_cookie": None})
        self.patreon_cookie_var.set(patreon_schedule.load_config().get("session_cookie", ""))
        self.patreon_cookie_var.trace_add("write", lambda *_args: self._on_cookie_changed())

    def _init_ffmpeg(self, settings):
        saved_ffmpeg_dir = settings.get("ffmpeg_dir", "")
        if TTS_AVAILABLE:
            def has_ffmpeg(directory):
                return bool(directory) and all(
                    os.path.exists(os.path.join(directory, tool + (".exe" if os.name == "nt" else "")))
                    for tool in ("ffmpeg", "ffprobe"))
            if not has_ffmpeg(saved_ffmpeg_dir):
                # Missing or stale (e.g. a winget upgrade moved it) - look for one.
                secondary.set_ffmpeg_dir(None)
                detected = secondary.find_ffmpeg_dir()
                if detected:
                    if saved_ffmpeg_dir:
                        self.log(f"Saved FFmpeg folder no longer exists - using {detected} instead.")
                    saved_ffmpeg_dir = detected
                    save_gui_settings({"ffmpeg_dir": detected})
        if saved_ffmpeg_dir:
            self.ffmpeg_dir_var.set(saved_ffmpeg_dir)
            if TTS_AVAILABLE:
                secondary.set_ffmpeg_dir(saved_ffmpeg_dir)
        self._update_ffmpeg_status()

    def _update_ffmpeg_status(self):
        if not TTS_AVAILABLE:
            text = "Narration needs the edge-tts package (pip install -r requirements.txt)."
        elif secondary.check_ffmpeg_availability():
            text = "✓ FFmpeg found - narration and audiobooks are ready."
        else:
            text = "FFmpeg not found. Install it (winget install Gyan.FFmpeg) or browse to its 'bin' folder."
        self.ffmpeg_status.configure(text=text)

    def _on_cookie_changed(self):
        cookie = self.patreon_cookie_var.get().strip()
        patreon_schedule.save_session_cookie(cookie)
        window = getattr(self, "_schedule_window", None)
        if cookie and window and window.winfo_exists() and window.cookie_var.get().strip() != cookie:
            window.cookie_var.set(cookie)

    def open_patreon_schedule(self):
        if getattr(self, "_schedule_window", None) and self._schedule_window.winfo_exists():
            self._schedule_window.focus()
            return
        self._schedule_window = PatreonScheduleWindow(
            self, ChapterPickerDialog, AVAILABLE_VOICES,
            ffmpeg_dir=self.ffmpeg_dir_var.get().strip(), cookie=self.patreon_cookie_var.get().strip(),
        )

    def browse_folder(self):
        folder = filedialog.askdirectory(title="Choose where to save books (each gets its own subfolder)")
        if folder:
            self.path_entry.delete(0, "end")
            self.path_entry.insert(0, folder)
            self._save_settings()

    def browse_ffmpeg_dir(self):
        folder = filedialog.askdirectory(title="Select the folder containing ffmpeg.exe and ffprobe.exe")
        if folder:
            self.ffmpeg_dir_var.set(folder)
            self.apply_ffmpeg_dir()

    def apply_ffmpeg_dir(self):
        directory = self.ffmpeg_dir_var.get().strip()
        save_gui_settings({"ffmpeg_dir": directory})
        if not TTS_AVAILABLE:
            return
        secondary.set_ffmpeg_dir(directory or None)
        if directory:
            if secondary.check_ffmpeg_availability():
                self.log(f"FFmpeg found using folder: {directory}")
            else:
                self.log(f"Warning: could not find ffmpeg.exe/ffprobe.exe in: {directory}")
        self._update_ffmpeg_status()

    def browse_library_file(self):
        path = filedialog.asksaveasfilename(
            title="Choose (or create) a library file", defaultextension=".json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if path:
            self.library_path_entry.delete(0, "end")
            self.library_path_entry.insert(0, path)
            self._save_settings()

    def get_library_path(self):
        path = self.library_path_entry.get().strip()
        return path if path else DEFAULT_LIBRARY_PATH

    def get_queued_urls(self):
        raw = self.url_textbox.get("1.0", "end")
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def set_queued_urls(self, urls):
        self.url_textbox.delete("1.0", "end")
        self.url_textbox.insert("1.0", "\n".join(urls))

    def add_urls_to_library(self):
        urls = self.get_queued_urls()
        if not urls:
            self.log("Error: Enter at least one URL to add to the library.")
            return
        path = self.get_library_path()
        added = 0
        for url in urls:
            if not main_patreon.is_patreon_url(url):
                try:
                    main.normalize_fiction_url(url)
                except ValueError as e:
                    self.log(f"Skipped: {e}")
                    continue
            try:
                if library.add_to_library(url, path):
                    added += 1
                else:
                    self.log(f"Already in library: {url}")
            except OSError as e:
                self.log(f"Error: couldn't write the library file ({path}): {e}")
                return
        self.log(f"Added {added}/{len(urls)} URL(s) to library ({path}).")

    def load_library_into_queue(self):
        path = self.get_library_path()
        urls = library.get_library_urls(path)
        if not urls:
            self.log(f"Library ({path}) is empty or does not exist yet.")
            return
        self.set_queued_urls(urls)
        self.log(f"Loaded {len(urls)} URL(s) from library ({path}) into the queue.")

    def check_library_for_updates(self):
        path = self.get_library_path()
        urls = library.get_library_urls(path)
        if not urls:
            self.log(f"Library ({path}) is empty or does not exist yet.")
            return
        self.set_queued_urls(urls)
        self.range_var.set("full")
        self.toggle_range_option()
        self.tabs.set("Download")
        self.log(f"Checking {len(urls)} tracked fiction(s) for updates...")
        self.start_download_thread()

    def toggle_tts_option(self):
        is_text = self.format_var.get() == "text"
        self.format_seg_var.set(self.FORMAT_LABELS[self.format_var.get()])
        # The switch keeps its value while EPUB is selected, so flipping back to
        # Text restores what the user had chosen.
        self.tts_switch.configure(state="normal" if is_text and TTS_AVAILABLE else "disabled")

        tts_on = is_text and TTS_AVAILABLE and self.tts_var.get()
        state = "readonly" if tts_on else "disabled"
        entry_state = "normal" if tts_on else "disabled"
        self.voice_combo.configure(state=state)
        self.rate_entry.configure(state=entry_state)
        self.pitch_entry.configure(state=entry_state)

        if not TTS_AVAILABLE:
            hint = "Narration isn't available: the edge-tts package is missing."
        elif not is_text:
            hint = "Narration works with the Text format - switch to 'Text (+ audio)' on the Download tab."
        elif tts_on:
            hint = "Each chapter gets an MP3, and the whole book becomes one .m4b audiobook with chapter markers."
        else:
            hint = "Turn on to also create MP3s and an .m4b audiobook."
        self.tts_hint.configure(text=hint)
        self._save_settings()

    def toggle_range_option(self):
        is_start = self.range_var.get() == "start"
        self.range_seg_var.set(self.RANGE_LABELS[self.range_var.get()])
        self.chapter_entry.configure(state="normal" if is_start else "disabled")
        # "Pick chapter..." stays clickable either way; picking one switches to "Start from".

    def fetch_chapters_for_dropdown(self):
        if getattr(self, "_fetching_chapters", False):
            return
        urls = [u for u in self.get_queued_urls() if not main_patreon.is_patreon_url(u)]
        if not urls:
            self.log("Error: Paste a RoyalRoad fiction URL into the Download box first, then click 'Pick chapter...'.")
            return
        if len(urls) > 1:
            self.log("Error: 'Pick chapter...' works on one fiction at a time - leave just one RoyalRoad link in the Download box.")
            return

        try:
            url = main.normalize_fiction_url(urls[0])
        except ValueError as e:
            self.log(f"Error: {e}")
            return

        # Reuse an earlier fetch of the same fiction instead of hitting the site again.
        if self._fetched_chapters and self._fetched_chapters_url == url:
            ChapterPickerDialog(self, self._fetched_chapters, self._on_chapter_picked)
            return

        self._fetching_chapters = True
        self.fetch_chapters_button.configure(state="disabled", text="Loading...")
        self.log(f"Fetching chapter list for {url}...")

        thread = threading.Thread(target=self._fetch_chapters_worker, args=(url,))
        thread.daemon = True
        thread.start()

    def _fetch_chapters_worker(self, url):
        log = lambda message, *_args, **_kwargs: self.after(0, lambda: self.log(message))
        try:
            chapters = main.fetch_chapter_list(url, log=log)
        except Exception as e:
            error = str(e) or e.__class__.__name__
            self.after(0, lambda: self._on_chapters_fetch_failed(error))
            return
        self.after(0, lambda: self._on_chapters_fetched(url, chapters))

    def _on_chapters_fetched(self, url, chapters):
        self._fetching_chapters = False
        self._fetched_chapters = chapters
        self._fetched_chapters_url = url
        self.fetch_chapters_button.configure(state="normal", text="Pick chapter...")
        self.log(f"Fetched {len(chapters)} chapters - pick one from the list.")
        ChapterPickerDialog(self, chapters, self._on_chapter_picked)

    def _on_chapters_fetch_failed(self, error):
        self._fetching_chapters = False
        self.fetch_chapters_button.configure(state="normal", text="Pick chapter...")
        self.log(f"Error fetching chapter list: {error}")

    def _on_chapter_picked(self, chapter):
        self._picked_chapter = chapter
        self._picked_chapter_url = self._fetched_chapters_url
        self.range_var.set("start")
        self.toggle_range_option()
        self.chapter_var.set(self._chapter_display(chapter))

    @staticmethod
    def _chapter_display(chapter):
        return f"{chapter['index'] + 1}: {chapter['title']}"

    def get_start_from_value(self, urls=None):
        """The value to use for start_from. A chapter picked from the list is
        passed as its link (so it can't silently map to the wrong chapter of a
        different fiction); otherwise whatever was typed - a chapter number or
        chapter URL - is used as-is."""
        raw = self.chapter_var.get().strip()
        picked = getattr(self, "_picked_chapter", None)
        if picked and raw == self._chapter_display(picked):
            if urls is not None:
                try:
                    normalized = {main.normalize_fiction_url(u) for u in urls if not main_patreon.is_patreon_url(u)}
                except ValueError:
                    normalized = set()
                if self._picked_chapter_url not in normalized:
                    self.log("Note: the picked chapter belongs to a fiction that's no longer in the queue - "
                             "click 'Pick chapter...' again for the new link.")
                    return ""
            return picked.get("href") or str(picked["index"] + 1)
        match = CHAPTER_OPTION_RE.match(raw)
        return match.group(1) if match else raw

    @staticmethod
    def _classify(message):
        lower = message.lower()
        body = lower.lstrip("[]0123456789/ ")
        if "error" in lower or "failed" in lower or "critical" in lower or "blocked" in lower:
            return "error"
        if "warning" in lower or body.startswith(("note:", "skipped:", "stopping", "stopped")):
            return "warning"
        if body.startswith(("skipping", "re-checking", "generating audio")):
            return "muted"
        if any(word in lower for word in ("saved", "finished", "all chapters processed", "successfully", "done:", "fetched")):
            return "success"
        return None

    def log(self, message):
        tag = self._classify(message)
        self.log_textbox.configure(state="normal")
        self.log_textbox.insert("end", message + "\n", tag or ())
        # Keep long runs responsive: drop the oldest lines past the limit.
        line_count = int(self.log_textbox.index("end-1c").split(".")[0])
        if line_count > self.MAX_LOG_LINES:
            self.log_textbox.delete("1.0", f"{line_count - self.MAX_LOG_LINES}.0")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")

    def clear_log(self):
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        self.log_textbox.configure(state="disabled")

    def open_output_folder(self):
        folder = getattr(self, "_last_folder", None) or self.path_entry.get().strip() or APP_DIR
        if os.path.isdir(folder):
            os.startfile(folder)
        else:
            self.log(f"Folder doesn't exist yet: {folder}")

    # ---------- status panel ----------

    def _reset_status(self):
        self.status_title.configure(text="Ready")
        self.status_detail.configure(text="Paste fiction links on the Download tab, then press Start download.")
        self.counters_label.configure(text="")
        self.problems_label.configure(text="")
        self._counts = {"saved": 0, "audio": 0, "problems": 0}

    def _refresh_counters(self):
        c = self._counts
        parts = [f"{c['saved']} chapter(s) saved"]
        if c["audio"]:
            parts.append(f"{c['audio']} narrated")
        self.counters_label.configure(text="  ·  ".join(parts))
        self.problems_label.configure(text=f"  ·  {c['problems']} problem(s) - see the log" if c["problems"] else "")

    def _on_event(self, kind, **info):
        """Download events (from the worker thread) -> status panel + notifications."""
        self.notifier.handle(kind, **info)
        self.after(0, lambda: self._apply_event(kind, info))

    def _apply_event(self, kind, info):
        queue = ""
        if (info.get("queue_total") or 0) > 1:
            queue = f"Book {info.get('position')} of {info['queue_total']}  ·  "
        if kind == "book_started":
            self.status_title.configure(text=info.get("book") or "Downloading")
            self.status_detail.configure(text=f"{queue}{info.get('total')} chapters")
            self._last_folder = info.get("folder")
            self.open_folder_button.configure(state="normal")
        elif kind == "chapter_saved":
            self._counts["saved"] += 1
            if info.get("with_audio"):
                self._counts["audio"] += 1
            self.status_detail.configure(
                text=f"{queue}Chapter {info.get('number')} of {info.get('total')}: {info.get('chapter')}")
        elif kind in ("chapter_failed", "audio_failed", "book_failed"):
            self._counts["problems"] += 1
        elif kind == "book_done":
            if info.get("finished"):
                self.status_detail.configure(text=f"{queue}Finished")
        elif kind == "queue_done":
            failed = info.get("failed") or []
            if info.get("stopped_by_user"):
                self.status_title.configure(text="Stopped")
            elif failed:
                self.status_title.configure(text=f"Finished with problems ({len(failed)} book(s))")
            else:
                self.status_title.configure(text="All done")
        self._refresh_counters()

    # ---------- running ----------

    def start_download_thread(self):
        urls = self.get_queued_urls()
        path = self.path_entry.get().strip()
        if not path:
            path = None  # Use default

        if not urls:
            self.log("Error: Paste at least one fiction link on the Download tab.")
            self.tabs.set("Download")
            return

        patreon_cookie = self.patreon_cookie_var.get().strip()
        if any(main_patreon.is_patreon_url(url) for url in urls) and not patreon_cookie:
            self.log("Error: Patreon links need your Patreon session_id cookie (Patreon tab; see the README for how to find it).")
            self.tabs.set("Patreon")
            return

        start_from = None
        if self.range_var.get() == "start":
            start_from = self.get_start_from_value(urls)
            if not start_from:
                self.log("Error: Pick a chapter to start from (or type its number), or choose 'All chapters'.")
                return
            if len(urls) > 1:
                self.log("Note: 'Start from' only applies to the fiction it matches; other queued fictions will download in full.")

        # Read every widget value here, on the UI thread - Tkinter isn't thread-safe.
        tts_on = bool(self.tts_var.get()) and self.format_var.get() == "text" and TTS_AVAILABLE
        options = dict(
            common=dict(
                output_format=self.format_var.get(),
                enable_tts=tts_on,
                base_output_path=path,
                stop_event=self.stop_event,
                tts_voice=self.voice_var.get() if tts_on else None,
                tts_rate=self.rate_var.get() if tts_on else None,
                tts_pitch=self.pitch_var.get() if tts_on else None,
                ffmpeg_dir=(self.ffmpeg_dir_var.get().strip() or None) if tts_on else None,
            ),
            retry_locked=bool(self.retry_locked_var.get()),
            book_name=self.book_name_var.get().strip() or None,
        )
        self._save_settings()

        self.start_button.configure(state="disabled", text="Downloading...")
        self.stop_button.configure(state="normal")
        self.progress_bar.set(0)
        self.overall_progress_bar.set(0)
        self._reset_status()
        self.status_title.configure(text="Starting...")
        self.status_detail.configure(text=f"{len(urls)} link(s) queued")
        self.stop_event.clear()

        thread = threading.Thread(target=self.run_download, args=(urls, start_from, patreon_cookie, options))
        thread.daemon = True
        thread.start()

    def stop_download(self):
        self.log("Stopping... (finishing the current step - audio generation can take a moment)")
        self.stop_event.set()
        self.stop_button.configure(state="disabled")
        self.status_title.configure(text="Stopping...")

    def run_download(self, urls, start_from, patreon_cookie, options):
        common = options["common"]
        try:
            self.update_status_from_thread(f"Starting download for {len(urls)} URL(s)...", None, len(urls))
            patreon_urls = [url for url in urls if main_patreon.is_patreon_url(url)]
            royalroad_urls = [url for url in urls if not main_patreon.is_patreon_url(url)]

            if royalroad_urls:
                main.download_queue(
                    royalroad_urls,
                    status_callback=lambda msg, progress=None, total=len(royalroad_urls): self.update_status_from_thread(msg, progress, total),
                    start_from=start_from,
                    retry_locked=options["retry_locked"],
                    event_callback=self._on_event,
                    **common,
                )

            if patreon_urls and not self.stop_event.is_set():
                main_patreon.download_patreon(
                    patreon_urls,
                    patreon_cookie,
                    book_name=options["book_name"],
                    status_callback=lambda msg, progress=None: self.update_status_from_thread(msg, progress, 1),
                    **common,
                )
                if not self.stop_event.is_set():
                    self._on_event("book_done", book="Patreon posts", finished=True, folder=None)
                    self._on_event("queue_done", queue_total=1, failed=[], stopped_by_user=False)

            self.update_status_from_thread("DONE: Process completed (or stopped).", 1.0, len(urls))
        except Exception as e:
            self.update_status_from_thread(f"CRITICAL ERROR: {e}", None, len(urls))
            self._on_event("book_failed", book=None, reason=str(e))
        finally:
            self.after(0, self.reset_ui)

    def update_status_from_thread(self, message, progress=None, total=1):
        self.after(0, lambda: self._update_ui(message, progress, total))

    def _update_ui(self, message, progress, total):
        self.log(message)
        if progress is None:
            return

        match = QUEUE_PREFIX_RE.match(message)
        if match:
            index = int(match.group(1))  # 1-based position of current fiction in the queue
            queue_total = int(match.group(2))
            self.progress_bar.set(progress)
            self.overall_progress_bar.set(((index - 1) + progress) / queue_total)
        else:
            self.progress_bar.set(progress)
            self.overall_progress_bar.set(progress)

    def reset_ui(self):
        self.start_button.configure(state="normal", text="Start download")
        self.stop_button.configure(state="disabled")
        if self.status_title.cget("text") in ("Starting...", "Stopping..."):
            self.status_title.configure(text="Stopped" if self.stop_event.is_set() else "Ready")

if __name__ == "__main__":
    # Scheduled Patreon checks launch the packaged .exe with --run-book <id>
    if "--run-book" in sys.argv or "--run-all" in sys.argv:
        import patreon_schedule
        patreon_schedule.cli(sys.argv[1:])
        sys.exit(0)

    app = App()
    app.mainloop()
