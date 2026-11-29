import customtkinter as ctk
import tkinter
import threading
import time
import re
import os
import sys
import json
import main
import library
import patreon as main_patreon
import patreon_schedule
import notifier
import app_settings
import library_schedule
from schedule_gui import PatreonScheduleWindow
from tkinter import filedialog

try:
    import secondary
    AVAILABLE_VOICES = secondary.AVAILABLE_VOICES
    TTS_AVAILABLE = True
except ImportError:
    AVAILABLE_VOICES = ["en-US-ChristopherNeural"]
    TTS_AVAILABLE = False

try:
    import pystray
    TRAY_AVAILABLE = os.name == "nt"
except ImportError:
    pystray = None
    TRAY_AVAILABLE = False

# Theme (appearance mode is applied from the saved settings when the window opens)
ctk.set_default_color_theme("blue")

QUEUE_PREFIX_RE = re.compile(r"^\[(\d+)/(\d+)\]\s*")
CHAPTER_OPTION_RE = re.compile(r"^(\d+):")
APP_DIR = app_settings.APP_DIR
SETTINGS_FILE = app_settings.SETTINGS_FILE
DEFAULT_LIBRARY_PATH = app_settings.DEFAULT_LIBRARY_PATH
load_gui_settings = app_settings.load_settings
save_gui_settings = app_settings.save_settings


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

    def __init__(self, master, chapters, on_select, title="Choose Starting Chapter"):
        super().__init__(master)
        self.title(title)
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
    STYLE_LABELS = {"whole": "Whole book", "chapters": "Chapter by chapter", "both": "Both"}
    EXPORT_LABELS = {"audio": "Audio only", "all": "Everything"}
    RANGE_LABELS = {"full": "All chapters", "start": "Choose a range"}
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
        self._picked = {}          # "start"/"end" -> (chapter dict, fiction url) chosen in the picker
        self._problem_urls = []    # fictions that had problems in the last run (for "Retry")
        self._running = False
        self._tray_icon = None
        self.notifier = notifier.Notifier(settings.get("notifications"), hwnd_getter=self._hwnd)

        self._build_header(settings)
        self._build_settings_panel(settings)
        self._build_activity_panel()

        self.toggle_tts_option()
        self.toggle_range_option()
        self._init_patreon_cookie(settings)
        self._init_ffmpeg(settings)
        self._reset_status()
        self.refresh_library_view()
        self._update_schedule_status()
        self._offer_resume()
        self.bind("<Unmap>", self._on_unmap)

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
                             anchor="w", justify="left", wraplength=self._hint_wrap)
        label.grid(row=row, column=column, columnspan=columnspan, sticky="w", padx=4, pady=(0, 2))
        self._hint_labels.append(label)
        return label

    def _rewrap_hints(self, event):
        """Re-wrap hint text to the settings panel's current width (a fixed
        wraplength gets clipped when the window is narrower)."""
        wrap = max(220, int((event.width - 70) / self.tabs._get_widget_scaling()))
        if abs(wrap - self._hint_wrap) < 8:
            return
        self._hint_wrap = wrap
        for label in self._hint_labels:
            try:
                label.configure(wraplength=wrap)
            except Exception:
                pass

    def _build_settings_panel(self, settings):
        self._hint_labels, self._hint_wrap = [], 380
        self.tabs = ctk.CTkTabview(self, corner_radius=12)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=(24, 10), pady=(4, 24))
        # CTkTabview disallows bind(); bind the underlying Tk frame's resize event instead.
        tkinter.Misc.bind(self.tabs, "<Configure>", self._rewrap_hints, "+")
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
        range_row.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(range_row, text="From", width=42, anchor="w").grid(row=0, column=0, sticky="w")
        self.chapter_var = ctk.StringVar(value="")
        self.chapter_entry = ctk.CTkEntry(range_row, placeholder_text="First chapter: number or link (blank = 1)",
                                          textvariable=self.chapter_var, state="disabled")
        self.chapter_entry.grid(row=0, column=1, sticky="ew")
        self.fetch_chapters_button = ctk.CTkButton(range_row, text="Pick...", width=80,
                                                   command=lambda: self.fetch_chapters_for_dropdown("start"))
        self.fetch_chapters_button.grid(row=0, column=2, padx=(8, 0))
        ctk.CTkLabel(range_row, text="To", width=42, anchor="w").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.end_var = ctk.StringVar(value="")
        self.end_entry = ctk.CTkEntry(range_row, placeholder_text="Last chapter: number or link (blank = latest)",
                                      textvariable=self.end_var, state="disabled")
        self.end_entry.grid(row=1, column=1, sticky="ew", pady=(6, 0))
        self.fetch_end_button = ctk.CTkButton(range_row, text="Pick...", width=80,
                                              command=lambda: self.fetch_chapters_for_dropdown("end"))
        self.fetch_end_button.grid(row=1, column=2, padx=(8, 0), pady=(6, 0))
        self._hint(tab, "Already-downloaded chapters are always skipped, so a full download "
                        "of a book you have only fetches what's new.", 12)

        self._field_label(tab, "Book files", 13)
        saved_style = settings.get("book_style") if settings.get("book_style") in self.STYLE_LABELS else "whole"
        self.style_var = ctk.StringVar(value=saved_style)
        self.style_seg_var = ctk.StringVar(value=self.STYLE_LABELS[saved_style])
        ctk.CTkSegmentedButton(
            tab, values=list(self.STYLE_LABELS.values()), variable=self.style_seg_var,
            command=lambda label: self._set_from_label(self.style_var, self.STYLE_LABELS, label, self._save_settings),
        ).grid(row=14, column=0, columnspan=3, sticky="w", padx=4)
        self._hint(tab, "Whole book: one EPUB (or one .m4b audiobook). Chapter by chapter: every chapter is its "
                        "own file (a small EPUB each, or each chapter's .txt and .mp3) - new chapters arrive as new "
                        "files, nothing is rebuilt.", 15)

        self._field_label(tab, "Also copy finished files to", 16)
        export_row = ctk.CTkFrame(tab, fg_color="transparent")
        export_row.grid(row=17, column=0, columnspan=3, sticky="ew", padx=4)
        export_row.grid_columnconfigure(0, weight=1)
        self.export_entry = ctk.CTkEntry(export_row, placeholder_text="Optional - e.g. your Filen sync folder")
        self.export_entry.grid(row=0, column=0, sticky="ew")
        if settings.get("export_dir"):
            self.export_entry.insert(0, settings["export_dir"])
        self.export_entry.bind("<FocusOut>", lambda _e: self._save_settings())
        ctk.CTkButton(export_row, text="Browse", width=80, command=self.browse_export_folder).grid(
            row=0, column=1, padx=(8, 0))
        saved_what = settings.get("export_what") if settings.get("export_what") in self.EXPORT_LABELS else "all"
        self.export_what_var = ctk.StringVar(value=saved_what)
        self.export_what_seg_var = ctk.StringVar(value=self.EXPORT_LABELS[saved_what])
        what_row = ctk.CTkFrame(tab, fg_color="transparent")
        what_row.grid(row=19, column=0, columnspan=3, sticky="w", padx=4, pady=(6, 0))
        ctk.CTkLabel(what_row, text="Copy").grid(row=0, column=0, padx=(0, 8))
        ctk.CTkSegmentedButton(
            what_row, values=list(self.EXPORT_LABELS.values()), variable=self.export_what_seg_var,
            command=lambda label: self._set_from_label(self.export_what_var, self.EXPORT_LABELS, label,
                                                       self._save_settings),
        ).grid(row=0, column=1)
        self._hint(tab, "Audio only: just the .m4b audiobook (Whole book) or the chapter .mp3s (Chapter by "
                        "chapter). Everything: also the text/EPUB files.", 20)
        self._hint(tab, "After each book, its finished files (no hidden progress files) are copied into "
                        "<this folder>\\<book name>, chapter files in a Chapters subfolder. Only new or changed "
                        "files are copied, so Filen/Dropbox/OneDrive only upload what's new.", 18)

    def _build_audio_tab(self, tab, settings):
        self.tts_var = ctk.BooleanVar(value=bool(settings.get("tts")))
        self.tts_switch = ctk.CTkSwitch(tab, text="Narrate chapters into audio", variable=self.tts_var,
                                        command=self.toggle_tts_option, font=self.section_font)
        self.tts_switch.grid(row=0, column=0, columnspan=3, sticky="w", padx=4, pady=(10, 2))
        self.tts_hint = self._hint(tab, "", 1)

        self._field_label(tab, "Voice", 2)
        saved_voice = settings.get("voice")
        voices = list(AVAILABLE_VOICES)
        if saved_voice and saved_voice not in voices:
            voices.append(saved_voice)  # picked from the full list earlier
        self.voice_var = ctk.StringVar(value=saved_voice or AVAILABLE_VOICES[0])
        voice_row = ctk.CTkFrame(tab, fg_color="transparent")
        voice_row.grid(row=3, column=0, columnspan=3, sticky="ew", padx=4)
        voice_row.grid_columnconfigure(0, weight=1)
        self.voice_combo = ctk.CTkComboBox(voice_row, values=voices, variable=self.voice_var, state="readonly",
                                           command=lambda _v: self._save_settings())
        self.voice_combo.grid(row=0, column=0, sticky="ew")
        self.preview_button = ctk.CTkButton(voice_row, text="▶ Preview", width=96, command=self.preview_voice)
        self.preview_button.grid(row=0, column=1, padx=(8, 0))
        self.more_voices_button = ctk.CTkButton(voice_row, text="More voices...", width=110, fg_color="transparent",
                                                border_width=1, text_color=("gray10", "gray90"),
                                                command=self.load_all_voices)
        self.more_voices_button.grid(row=0, column=2, padx=(8, 0))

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

        self._field_label(tab, "Audiobook", 9)
        split_row = ctk.CTkFrame(tab, fg_color="transparent")
        split_row.grid(row=10, column=0, columnspan=3, sticky="ew", padx=4)
        ctk.CTkLabel(split_row, text="Split into parts of at most").grid(row=0, column=0, sticky="w")
        self.split_var = ctk.StringVar(value=str(settings.get("split_hours", 0) or 0))
        self.split_entry = ctk.CTkEntry(split_row, textvariable=self.split_var, width=60)
        self.split_entry.grid(row=0, column=1, padx=6)
        self.split_entry.bind("<FocusOut>", lambda _e: self._save_settings())
        ctk.CTkLabel(split_row, text="hours  (0 = one file)").grid(row=0, column=2, sticky="w")
        self._hint(tab, "Title, author, cover art and chapter markers are added automatically. "
                        "Parts whose chapters haven't changed aren't rebuilt, so updates are quick.", 11)

    def _build_library_tab(self, tab, settings):
        self._hint(tab, "Fictions you follow. Check them for new chapters, update one, or grab "
                        "everything new in one click.", 0)

        toolbar = ctk.CTkFrame(tab, fg_color="transparent")
        toolbar.grid(row=1, column=0, columnspan=3, sticky="ew", padx=4, pady=(6, 8))
        toolbar.grid_columnconfigure((0, 1), weight=1)
        self.quick_check_button = ctk.CTkButton(toolbar, text="Check for new chapters", fg_color="transparent",
                                                border_width=1, text_color=("gray10", "gray90"),
                                                command=self.quick_check_library)
        self.quick_check_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.check_library_button = ctk.CTkButton(toolbar, text="Download all new chapters",
                                                  command=self.check_library_for_updates)
        self.check_library_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))

        self.library_list = ctk.CTkFrame(tab, fg_color="transparent")
        self.library_list.grid(row=2, column=0, columnspan=3, sticky="ew", padx=4)
        self.library_list.grid_columnconfigure(0, weight=1)
        self._cover_images = {}

        buttons = ctk.CTkFrame(tab, fg_color="transparent")
        buttons.grid(row=3, column=0, columnspan=3, sticky="ew", padx=4, pady=(8, 0))
        buttons.grid_columnconfigure((0, 1), weight=1)
        self.add_library_button = ctk.CTkButton(buttons, text="+ Add queued links", fg_color="transparent",
                                                border_width=1, text_color=("gray10", "gray90"),
                                                command=self.add_urls_to_library)
        self.add_library_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.load_library_button = ctk.CTkButton(buttons, text="Load all into queue", fg_color="transparent",
                                                 border_width=1, text_color=("gray10", "gray90"),
                                                 command=self.load_library_into_queue)
        self.load_library_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))

        self._field_label(tab, "Automatic checks", 4, pady=(18, 4))
        schedule = settings.get("library_schedule") or {}
        sched_row = ctk.CTkFrame(tab, fg_color="transparent")
        sched_row.grid(row=5, column=0, columnspan=3, sticky="ew", padx=4)
        sched_row.grid_columnconfigure(1, weight=1)
        self.schedule_enabled_var = ctk.BooleanVar(value=bool(schedule.get("enabled")))
        ctk.CTkSwitch(sched_row, text="Every day at", variable=self.schedule_enabled_var).grid(row=0, column=0, sticky="w")
        self.schedule_times_var = ctk.StringVar(value=", ".join(schedule.get("times") or ["08:00"]))
        ctk.CTkEntry(sched_row, textvariable=self.schedule_times_var, placeholder_text="08:00, 20:00").grid(
            row=0, column=1, sticky="ew", padx=8)
        ctk.CTkButton(sched_row, text="Save", width=70, command=self.save_library_schedule).grid(row=0, column=2)
        self.schedule_status = self._hint(tab, "", 6)
        self._hint(tab, "Runs in the background even when this window is closed (your PC must be on), "
                        "using the settings from the other tabs. You get one notification when new "
                        "chapters arrive.", 7)

        self.retry_locked_var = ctk.BooleanVar(value=False)
        self.retry_locked_check = ctk.CTkCheckBox(tab, variable=self.retry_locked_var,
                                                  text="Re-check skipped (patron-only/removed) chapters now")
        self.retry_locked_check.grid(row=8, column=0, columnspan=3, sticky="w", padx=4, pady=(18, 2))
        self._hint(tab, f"Otherwise they're re-checked automatically after {main.LOCKED_RECHECK_DAYS} days.", 9)

        self._field_label(tab, "Library file", 10)
        lib_row = ctk.CTkFrame(tab, fg_color="transparent")
        lib_row.grid(row=11, column=0, columnspan=3, sticky="ew", padx=4)
        lib_row.grid_columnconfigure(0, weight=1)
        self.library_path_entry = ctk.CTkEntry(lib_row, placeholder_text="library.json")
        self.library_path_entry.insert(0, settings.get("library_path") or DEFAULT_LIBRARY_PATH)
        self.library_path_entry.grid(row=0, column=0, sticky="ew")
        self.library_path_entry.bind("<FocusOut>", lambda _e: (self._save_settings(), self.refresh_library_view()))
        ctk.CTkButton(lib_row, text="Browse", width=80, command=self.browse_library_file).grid(row=0, column=1, padx=(8, 0))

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

        self._field_label(tab, "Window", row + 2, pady=(20, 4))
        self.tray_var = ctk.BooleanVar(value=bool(load_gui_settings().get("minimize_to_tray", TRAY_AVAILABLE)))
        tray_check = ctk.CTkCheckBox(tab, text="Minimize to the system tray (next to the clock)",
                                     variable=self.tray_var, command=self._save_settings)
        tray_check.grid(row=row + 3, column=0, columnspan=3, sticky="w", padx=4, pady=3)
        if not TRAY_AVAILABLE:
            tray_check.configure(state="disabled")
            self.tray_var.set(False)
        self._hint(tab, "While minimized, hover the tray icon to see progress; right-click it to show the "
                        "window, stop the download or quit." if TRAY_AVAILABLE else
                        "Needs the 'pystray' package (pip install -r requirements.txt).", row + 4)

    def _build_activity_panel(self):
        panel = ctk.CTkFrame(self, corner_radius=12)
        panel.grid(row=1, column=1, sticky="nsew", padx=(10, 24), pady=(4, 24))
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(6, weight=1)

        # Row 0 holds the (optional) resume banner above the status title.
        top = ctk.CTkFrame(panel, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 0))
        top.grid_columnconfigure(0, weight=1)
        # Shown when the previous session's queue didn't finish (see _offer_resume).
        self.resume_banner = ctk.CTkFrame(top, corner_radius=8, fg_color=("#fff4d6", "#3b3320"))
        self.resume_banner.grid_columnconfigure(0, weight=1)
        self.resume_label = ctk.CTkLabel(self.resume_banner, text="", anchor="w", justify="left", wraplength=360)
        self.resume_label.grid(row=0, column=0, sticky="ew", padx=12, pady=8)
        ctk.CTkButton(self.resume_banner, text="Resume", width=80, command=self.resume_pending_run).grid(
            row=0, column=1, padx=(0, 6))
        ctk.CTkButton(self.resume_banner, text="Dismiss", width=70, fg_color="transparent", border_width=1,
                      text_color=("gray10", "gray90"), command=self.dismiss_pending_run).grid(row=0, column=2, padx=(0, 10))

        self.status_title = ctk.CTkLabel(top, text="Ready", font=self.status_font, anchor="w")
        self.status_title.grid(row=1, column=0, sticky="ew")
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
        self.retry_button = ctk.CTkButton(actions, text="", height=34, fg_color=("#b26a00", "#8a5a12"),
                                          hover_color=("#8f5500", "#6e480e"), command=self.retry_problems)
        # gridded (row 1) only after a run that had problems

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
            "split_hours": self._split_hours(),
            "book_style": self.style_var.get(),
            "export_dir": self.export_entry.get().strip() or None,
            "export_what": self.export_what_var.get(),
            "minimize_to_tray": bool(self.tray_var.get()),
        })

    def _split_hours(self):
        try:
            return max(0.0, float(self.split_var.get().strip() or 0))
        except ValueError:
            return 0.0

    def _on_close(self):
        if self._running:
            from tkinter import messagebox
            self._show_from_tray()
            if not messagebox.askyesno(
                    "Download running",
                    "A download is still running.\n\nQuit anyway? Everything downloaded so far is kept, "
                    "and you can resume the rest next time you open the app.", parent=self):
                return
            self.stop_event.set()
        try:
            self._save_settings()
            if self.state() == "normal":
                save_gui_settings({"geometry": self.geometry()})
        finally:
            self._stop_tray()
            app_settings.clear_busy()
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

    def browse_export_folder(self):
        folder = filedialog.askdirectory(title="Choose a folder to copy finished books into (e.g. your Filen sync folder)")
        if folder:
            self.export_entry.delete(0, "end")
            self.export_entry.insert(0, folder)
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

    # ---------- library ----------

    def add_urls_to_library(self):
        urls = self.get_queued_urls()
        if not urls:
            self.log("Error: Paste at least one fiction link on the Download tab first.")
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
        self.log(f"Added {added}/{len(urls)} URL(s) to the library.")
        self.refresh_library_view()

    def load_library_into_queue(self):
        urls = library.get_library_urls(self.get_library_path())
        if not urls:
            self.log("The library is empty - add some links first.")
            return
        if self._running and not self.stop_event.is_set():
            # A download is running: add the library to it so it continues by itself.
            self.add_to_running_queue(urls)
            return
        self.set_queued_urls(urls)
        self.tabs.set("Download")
        self.log(f"Loaded {len(urls)} URL(s) from the library into the queue - press Start download.")

    def check_library_for_updates(self):
        urls = library.get_library_urls(self.get_library_path())
        if not urls:
            self.log("The library is empty - add some links first.")
            return
        self._start_with(urls, f"Downloading new chapters for {len(urls)} tracked fiction(s)...")

    def _start_with(self, urls, message=None, retry_locked=False):
        """Queue exactly these URLs (whole fictions) and start."""
        if self._running:
            if message:
                self.log(message)
            self.add_to_running_queue(urls)
            return
        self.set_queued_urls(urls)
        self.range_var.set("full")
        self.toggle_range_option()
        if message:
            self.log(message)
        self.start_download_thread(force_retry_locked=retry_locked)

    @staticmethod
    def _ago(epoch):
        if not epoch:
            return "never checked"
        seconds = max(0, time.time() - epoch)
        for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
            if seconds >= size:
                return f"checked {int(seconds // size)}{unit} ago"
        return "checked just now"

    def _cover_image(self, path):
        if not path or not os.path.exists(path):
            return None
        if path not in self._cover_images:
            try:
                from PIL import Image
                image = Image.open(path)
                image.thumbnail((96, 144))
                self._cover_images[path] = ctk.CTkImage(light_image=image, dark_image=image, size=(44, 64))
            except Exception:
                self._cover_images[path] = None
        return self._cover_images[path]

    def refresh_library_view(self):
        for widget in self.library_list.winfo_children():
            widget.destroy()
        entries = library.get_entries(self.get_library_path())
        if not entries:
            ctk.CTkLabel(self.library_list, text="Your library is empty.\nPaste links on the Download tab, then "
                                                  "click '+ Add queued links'.",
                         font=self.hint_font, text_color=self.muted, justify="left").grid(row=0, column=0, sticky="w", pady=8)
            return
        for row, entry in enumerate(entries):
            self._library_card(entry).grid(row=row, column=0, sticky="ew", pady=3)

    def _library_card(self, entry):
        card = ctk.CTkFrame(self.library_list, corner_radius=8, border_width=1,
                            border_color=("gray80", "gray28"), fg_color=("gray95", "gray20"))
        card.grid_columnconfigure(1, weight=1)

        image = self._cover_image(entry.get("cover"))
        cover = ctk.CTkLabel(card, text="" if image else "📖", image=image, width=44, height=64,
                             fg_color=("gray85", "gray30") if not image else "transparent", corner_radius=4,
                             font=ctk.CTkFont(size=20))
        cover.grid(row=0, column=0, rowspan=3, padx=(8, 10), pady=8)

        title = entry.get("title") or entry["url"].rstrip("/").rsplit("/", 1)[-1].replace("-", " ").title()
        title_row = ctk.CTkFrame(card, fg_color="transparent")
        title_row.grid(row=0, column=1, sticky="sw", pady=(8, 0))
        ctk.CTkLabel(title_row, text=title if len(title) <= 34 else title[:32] + "…",
                     font=ctk.CTkFont(size=13, weight="bold"), anchor="w").grid(row=0, column=0, sticky="w")
        new = entry.get("new_chapters") or 0
        if new:
            ctk.CTkLabel(title_row, text=f" {new} new ", font=ctk.CTkFont(size=11, weight="bold"), corner_radius=6,
                         fg_color=("#2e7d32", "#2f7d4f"), text_color="white", height=20).grid(row=0, column=1, padx=(8, 0))

        if entry.get("author"):
            ctk.CTkLabel(card, text=f"by {entry['author']}", font=self.hint_font, text_color=self.muted,
                         anchor="w").grid(row=1, column=1, sticky="w")
        parts = []
        if entry.get("total_chapters"):
            parts.append(f"{entry.get('downloaded', 0)}/{entry['total_chapters']} chapters")
        parts.append(self._ago(entry.get("last_checked")))
        ctk.CTkLabel(card, text="  ·  ".join(parts), font=self.hint_font, text_color=self.muted,
                     anchor="w").grid(row=2, column=1, sticky="nw", pady=(0, 8))

        actions = ctk.CTkFrame(card, fg_color="transparent")
        actions.grid(row=0, column=2, rowspan=3, padx=8)
        ctk.CTkButton(actions, text="Update", width=64, height=26,
                      command=lambda: self._start_with([entry["url"]], f"Updating {title}...")).grid(row=0, column=0)
        folder = entry.get("folder")
        ctk.CTkButton(actions, text="Folder", width=58, height=26, fg_color="transparent", border_width=1,
                      text_color=("gray10", "gray90"), state="normal" if folder and os.path.isdir(folder) else "disabled",
                      command=lambda: os.startfile(folder)).grid(row=0, column=1, padx=4)
        ctk.CTkButton(actions, text="✕", width=28, height=26, fg_color="transparent", border_width=1,
                      text_color=("gray10", "gray90"), hover_color=("#f3c2c5", "#5a2a2e"),
                      command=lambda: self._remove_from_library(entry["url"], title)).grid(row=0, column=2)
        return card

    def _remove_from_library(self, url, title):
        from tkinter import messagebox
        if messagebox.askyesno("Remove from library", f"Stop tracking '{title}'?\n\nDownloaded files are kept.",
                               parent=self):
            library.remove_from_library(url, self.get_library_path())
            self.refresh_library_view()

    def quick_check_library(self):
        entries = library.get_entries(self.get_library_path())
        if not entries:
            self.log("The library is empty - add some links first.")
            return
        self.quick_check_button.configure(state="disabled", text="Checking...")
        path = self.get_library_path()

        def work():
            total_new = 0
            for entry in entries:
                try:
                    fields = library.check_new_chapters(entry)
                    library.update_entry(entry["url"], path, **fields)
                    total_new += fields["new_chapters"]
                except Exception as e:
                    error = str(e)
                    self.after(0, lambda e=error, u=entry["url"]: self.log(f"Error checking {u}: {e}"))
                self.after(0, self.refresh_library_view)
            self.after(0, lambda: (self.quick_check_button.configure(state="normal", text="Check for new chapters"),
                                   self.log(f"Library check done: {total_new} new chapter(s) available." if total_new
                                            else "Library check done: everything is up to date.")))
        threading.Thread(target=work, daemon=True).start()

    def save_library_schedule(self):
        ok, message = library_schedule.apply_schedule(self.schedule_enabled_var.get(), self.schedule_times_var.get())
        self.schedule_status.configure(text=("✓ " if ok else "") + message,
                                       text_color=self.muted if ok else ("#c62828", "#ff6b6b"))
        self.log(("" if ok else "Error: ") + f"Automatic checks: {message}")

    def _update_schedule_status(self):
        schedule = load_gui_settings().get("library_schedule") or {}
        if schedule.get("enabled") and schedule.get("times"):
            upcoming = library_schedule.next_run_time()
            text = f"✓ Daily at {', '.join(schedule['times'])}." + (f" Next check: {upcoming}" if upcoming else
                                                                    " (not registered - press Save)")
        else:
            text = "Off."
        self.schedule_status.configure(text=text)

    # ---------- audio options ----------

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
        for widget in (self.rate_entry, self.pitch_entry, self.split_entry, self.preview_button,
                       self.more_voices_button):
            widget.configure(state=entry_state)

        if not TTS_AVAILABLE:
            hint = "Narration isn't available: the edge-tts package is missing."
        elif not is_text:
            hint = "Narration works with the Text format - switch to 'Text (+ audio)' on the Download tab."
        elif tts_on:
            hint = ("Chapters are narrated in the background while the next ones download, then joined "
                    "into an .m4b audiobook.")
        else:
            hint = "Turn on to also create MP3s and an .m4b audiobook."
        self.tts_hint.configure(text=hint)
        self._save_settings()

    def preview_voice(self):
        voice, rate, pitch = self.voice_var.get(), self.rate_var.get().strip(), self.pitch_var.get().strip()
        self.preview_button.configure(state="disabled", text="Loading...")

        def work():
            wav = secondary.preview_voice(voice, rate or "+0%", pitch or "+0Hz")
            def done():
                self.preview_button.configure(state="normal", text="▶ Preview")
                if wav:
                    import winsound
                    winsound.PlaySound(wav, winsound.SND_FILENAME | winsound.SND_ASYNC)
                else:
                    self.log(f"Error: voice preview failed: {secondary.last_error}")
            self.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def load_all_voices(self):
        self.more_voices_button.configure(state="disabled", text="Loading...")

        def work():
            try:
                voices = secondary.list_all_voices()
                error = None
            except Exception as e:
                voices, error = [], str(e)
            def done():
                self.more_voices_button.configure(state="normal", text="More voices...")
                if error or not voices:
                    self.log(f"Error: couldn't load the voice list: {error or 'empty list'}")
                    return
                # English first, then everything else.
                english = [v for v in voices if v.startswith("en-")]
                self.voice_combo.configure(values=english + [v for v in voices if not v.startswith("en-")])
                self.log(f"Loaded {len(voices)} voices ({len(english)} English) - open the Voice list to choose. "
                         "Use Preview to hear one.")
            self.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    # ---------- chapter range ----------

    def toggle_range_option(self):
        is_range = self.range_var.get() == "start"
        self.range_seg_var.set(self.RANGE_LABELS[self.range_var.get()])
        for entry in (self.chapter_entry, self.end_entry):
            entry.configure(state="normal" if is_range else "disabled")
        # The "Pick..." buttons stay clickable either way; picking switches to a range.

    def _range_widgets(self, target):
        if target == "end":
            return self.end_var, self.fetch_end_button, "Choose Last Chapter"
        return self.chapter_var, self.fetch_chapters_button, "Choose First Chapter"

    def fetch_chapters_for_dropdown(self, target="start"):
        if getattr(self, "_fetching_chapters", False):
            return
        urls = [u for u in self.get_queued_urls() if not main_patreon.is_patreon_url(u)]
        if not urls:
            self.log("Error: Paste a RoyalRoad fiction URL into the Download box first, then click 'Pick...'.")
            return
        if len(urls) > 1:
            self.log("Error: picking chapters works on one fiction at a time - leave just one RoyalRoad link in the Download box.")
            return

        try:
            url = main.normalize_fiction_url(urls[0])
        except ValueError as e:
            self.log(f"Error: {e}")
            return

        _var, button, title = self._range_widgets(target)
        # Reuse an earlier fetch of the same fiction instead of hitting the site again.
        if self._fetched_chapters and self._fetched_chapters_url == url:
            ChapterPickerDialog(self, self._fetched_chapters, lambda c: self._on_chapter_picked(c, target), title=title)
            return

        self._fetching_chapters = True
        button.configure(state="disabled", text="Loading...")
        self.log(f"Fetching chapter list for {url}...")
        threading.Thread(target=self._fetch_chapters_worker, args=(url, target), daemon=True).start()

    def _fetch_chapters_worker(self, url, target):
        log = lambda message, *_args, **_kwargs: self.after(0, lambda: self.log(message))
        try:
            chapters = main.fetch_chapter_list(url, log=log)
        except Exception as e:
            error = str(e) or e.__class__.__name__
            self.after(0, lambda: self._on_chapters_fetch_failed(error, target))
            return
        self.after(0, lambda: self._on_chapters_fetched(url, chapters, target))

    def _on_chapters_fetched(self, url, chapters, target):
        self._fetching_chapters = False
        self._fetched_chapters = chapters
        self._fetched_chapters_url = url
        _var, button, title = self._range_widgets(target)
        button.configure(state="normal", text="Pick...")
        self.log(f"Fetched {len(chapters)} chapters - pick one from the list.")
        ChapterPickerDialog(self, chapters, lambda c: self._on_chapter_picked(c, target), title=title)

    def _on_chapters_fetch_failed(self, error, target):
        self._fetching_chapters = False
        self._range_widgets(target)[1].configure(state="normal", text="Pick...")
        self.log(f"Error fetching chapter list: {error}")

    def _on_chapter_picked(self, chapter, target):
        self._picked[target] = (chapter, self._fetched_chapters_url)
        self.range_var.set("start")
        self.toggle_range_option()
        self._range_widgets(target)[0].set(self._chapter_display(chapter))

    @staticmethod
    def _chapter_display(chapter):
        return f"{chapter['index'] + 1}: {chapter['title']}"

    def get_range_value(self, target, urls=None):
        """The start/end value to download with. A chapter picked from the list
        is passed as its link (so it can't silently map to the wrong chapter of
        a different fiction); otherwise whatever was typed - a chapter number
        or chapter URL - is used as-is. Returns None when it's unusable."""
        var = self._range_widgets(target)[0]
        raw = var.get().strip()
        picked, picked_url = self._picked.get(target, (None, None))
        if picked and raw == self._chapter_display(picked):
            if urls is not None:
                try:
                    normalized = {main.normalize_fiction_url(u) for u in urls if not main_patreon.is_patreon_url(u)}
                except ValueError:
                    normalized = set()
                if picked_url not in normalized:
                    self.log("Note: a picked chapter belongs to a fiction that's no longer in the queue - "
                             "click 'Pick...' again for the new link.")
                    return None
            return picked.get("href") or str(picked["index"] + 1)
        match = CHAPTER_OPTION_RE.match(raw)
        return match.group(1) if match else raw

    def get_start_from_value(self, urls=None):
        return self.get_range_value("start", urls) or ""

    @staticmethod
    def _classify(message):
        lower = message.lower()
        body = lower.lstrip("[]0123456789/ ")
        if "error" in lower or "failed" in lower or "critical" in lower or "blocked" in lower:
            return "error"
        if "warning" in lower or body.startswith(("note:", "skipped:", "stopping", "stopped")):
            return "warning"
        if body.startswith(("skipping", "re-checking", "narrating", "audiobook already up to date")):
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
        """Download events (from the worker thread) -> library, notifications, status panel."""
        if kind == "book_done" and getattr(self, "_run_library_path", None):
            try:
                library_schedule.record_book_done(info, self._run_library_path)
            except Exception as e:
                print(f"Couldn't update the library entry: {e}")
        self.notifier.handle(kind, **info)
        self.after(0, lambda: self._apply_event(kind, info))

    def _note_problem(self, info):
        url = info.get("url")
        if url and url not in self._problem_urls:
            self._problem_urls.append(url)

    def _apply_event(self, kind, info):
        queue = ""
        if (info.get("queue_total") or 0) > 1:
            queue = f"Book {info.get('position')} of {info['queue_total']}  ·  "
        if kind in ("audio_phase", "audio_progress"):
            if kind == "audio_phase":
                self._audio_phase = True
            if getattr(self, "_audio_phase", False) and info.get("queued"):
                done, queued = info.get("done", 0), info["queued"]
                self.status_detail.configure(text=f"{queue}Making audio: {done} of {queued} chapters done")
                self.progress_bar.set(done / queued)
        if kind == "book_started":
            self._audio_phase = False
            self.status_title.configure(text=info.get("book") or "Downloading")
            self.status_detail.configure(text=f"{queue}{info.get('total')} chapters")
            self._last_folder = info.get("folder")
            self.open_folder_button.configure(state="normal")
        elif kind == "chapter_saved":
            self._counts["saved"] += 1
            self.status_detail.configure(
                text=f"{queue}Chapter {info.get('number')} of {info.get('total')}: {info.get('chapter')}")
        elif kind == "chapter_narrated":
            self._counts["audio"] += 1
        elif kind in ("chapter_failed", "audio_failed", "book_failed"):
            self._counts["problems"] += 1
            self._note_problem(info)
            if kind == "book_failed":
                self._pending_done(info.get("url"))
        elif kind == "book_done":
            self._audio_phase = False
            if info.get("finished"):
                self.status_detail.configure(text=f"{queue}Finished")
                self._pending_done(info.get("url"))
            elif not info.get("stopped_by_user"):
                self._note_problem(info)
                self._pending_done(info.get("url"))  # cut short (e.g. blocked) - Retry offers it again
            self.refresh_library_view()
        elif kind == "queue_done":
            failed = info.get("failed") or []
            if info.get("stopped_by_user"):
                self.status_title.configure(text="Stopped")
            elif failed:
                self.status_title.configure(text=f"Finished with problems ({len(failed)} book(s))")
            else:
                self.status_title.configure(text="All done")
        self._refresh_counters()
        self._update_tray_title()

    # ---------- resume an interrupted run ----------

    def _offer_resume(self):
        pending = load_gui_settings().get("pending_run") or {}
        urls = pending.get("urls") or []
        if not urls:
            self.resume_banner.grid_remove()
            return
        when = time.strftime("%d %b %H:%M", time.localtime(pending.get("saved_at", time.time())))
        self.resume_label.configure(text=f"Your last download ({when}) didn't finish - {len(urls)} "
                                         f"fiction(s) left. Already-downloaded chapters will be skipped.")
        self.resume_banner.grid(row=0, column=0, sticky="ew", pady=(0, 10))

    def _hide_resume_banner(self):
        self.resume_banner.grid_remove()

    def resume_pending_run(self):
        pending = load_gui_settings().get("pending_run") or {}
        urls = pending.get("urls") or []
        self._hide_resume_banner()
        if not urls:
            return
        self.set_queued_urls(urls)
        if pending.get("start_from") or pending.get("end_at"):
            self.range_var.set("start")
            self.chapter_var.set(pending.get("start_from") or "")
            self.end_var.set(pending.get("end_at") or "")
        else:
            self.range_var.set("full")
        self.toggle_range_option()
        self.log(f"Resuming the unfinished download ({len(urls)} fiction(s) left)...")
        self.start_download_thread()

    def dismiss_pending_run(self):
        save_gui_settings({"pending_run": None})
        self._hide_resume_banner()

    def _pending_done(self, url):
        """A queued fiction finished (or failed for good) - drop it from the resume list."""
        pending = load_gui_settings().get("pending_run") or {}
        urls = pending.get("urls") or []
        if url in urls:
            first = urls[0] == url
            urls.remove(url)
            if first:  # the chapter range only applied to the first fiction
                pending.pop("start_from", None)
                pending.pop("end_at", None)
            pending["urls"] = urls
            save_gui_settings({"pending_run": pending if urls else None})

    # ---------- retry ----------

    def retry_problems(self):
        urls = list(self._problem_urls)
        if urls:
            self._start_with(urls, f"Retrying {len(urls)} fiction(s) that had problems "
                                   "(including skipped/patron-only chapters)...", retry_locked=True)

    # ---------- system tray ----------

    def _on_unmap(self, event):
        if event.widget is self and self.state() == "iconic" and self.tray_var.get() and TRAY_AVAILABLE:
            self.after(10, self._minimize_to_tray)

    def _minimize_to_tray(self):
        if self._tray_icon is not None:
            return
        try:
            from PIL import Image
            icon_path = resource_path("icon.png")
            image = Image.open(icon_path) if os.path.exists(icon_path) else Image.new("RGB", (64, 64), "#1f6aa5")
            menu = pystray.Menu(
                pystray.MenuItem("Show window", lambda: self.after(0, self._show_from_tray), default=True),
                pystray.MenuItem("Stop download", lambda: self.after(0, self.stop_download),
                                 enabled=lambda _item: self._running),
                pystray.MenuItem("Quit", lambda: self.after(0, self._on_close)),
            )
            self._tray_icon = pystray.Icon("RoyalRoadScraper", image, "RoyalRoad Scraper", menu)
            self._update_tray_title()
            self._tray_icon.run_detached()
            self.withdraw()
        except Exception as e:
            self._tray_icon = None
            self.log(f"Couldn't minimize to the tray: {e}")

    def _show_from_tray(self):
        self._stop_tray()
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _stop_tray(self):
        icon, self._tray_icon = self._tray_icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass

    def _update_tray_title(self):
        if self._tray_icon is None:
            return
        title = self.status_title.cget("text")
        detail = self.status_detail.cget("text")
        text = f"RoyalRoad Scraper - {title}" + (f"\n{detail}" if detail else "")
        try:
            self._tray_icon.title = text[:127]  # Windows tooltip limit
        except Exception:
            pass

    # ---------- running ----------

    def start_download_thread(self, force_retry_locked=False):
        if self._running:  # the button reads "Add to queue" while a download runs
            self.add_to_running_queue(self.get_queued_urls())
            return
        other = app_settings.other_download_running()
        if other:
            self.log(f"Error: {other} is running in the background right now - try again when it's done "
                     "(it'll show a notification).")
            return

        urls = self.get_queued_urls()
        path = self.path_entry.get().strip() or None

        if not urls:
            self.log("Error: Paste at least one fiction link on the Download tab.")
            self.tabs.set("Download")
            return

        patreon_cookie = self.patreon_cookie_var.get().strip()
        if any(main_patreon.is_patreon_url(url) for url in urls) and not patreon_cookie:
            self.log("Error: Patreon links need your Patreon session_id cookie (Patreon tab; see the README for how to find it).")
            self.tabs.set("Patreon")
            return

        start_from = end_at = None
        if self.range_var.get() == "start":
            start_from = self.get_range_value("start", urls)
            end_at = self.get_range_value("end", urls)
            if start_from is None or end_at is None:
                return
            if not start_from and not end_at:
                self.log("Error: Enter a first and/or last chapter (or use 'Pick...'), or choose 'All chapters'.")
                return
            if len(urls) > 1:
                self.log("Note: the chapter range only applies to the fiction it matches; other queued fictions download in full.")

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
            retry_locked=force_retry_locked or bool(self.retry_locked_var.get()),
            book_name=self.book_name_var.get().strip() or None,
            end_at=end_at or None,
            split_hours=self._split_hours(),
            book_style=self.style_var.get(),
            export_dir=self.export_entry.get().strip() or None,
            export_audio_only=self.export_what_var.get() == "audio",
        )
        self._save_settings()
        self._run_library_path = self.get_library_path()
        save_gui_settings({"pending_run": {"urls": urls, "start_from": start_from or None,
                                           "end_at": end_at or None, "saved_at": int(time.time())}})
        app_settings.mark_busy("a download in the app")
        self._hide_resume_banner()

        self._running = True
        self._problem_urls = []
        self.retry_button.grid_remove()
        # Books can be added while this runs (see add_to_running_queue).
        royalroad = [u for u in urls if not main_patreon.is_patreon_url(u)]
        patreon = [u for u in urls if main_patreon.is_patreon_url(u)]
        self._queue_lock = threading.Lock()
        self._rr_queue = main.GrowingQueue(royalroad)
        self._patreon_queue = main.GrowingQueue(patreon)
        self._queued_keys = {library._key(u) for u in urls}
        self._run_patreon_cookie = patreon_cookie
        self._accepting = True
        self.start_button.configure(state="normal", text="Add to queue")
        self.stop_button.configure(state="normal")
        self.progress_bar.set(0)
        self.overall_progress_bar.set(0)
        self._reset_status()
        self.status_title.configure(text="Starting...")
        self.status_detail.configure(text=f"{len(urls)} link(s) queued")
        self.stop_event.clear()

        threading.Thread(target=self.run_download, args=(urls, start_from, patreon_cookie, options),
                         daemon=True).start()

    def stop_download(self):
        if not self._running:
            return
        self.log("Stopping... (cancelling downloads and narration - this takes a few seconds; "
                 "anything unfinished is picked up next run)")
        self.stop_event.set()
        self.stop_button.configure(state="disabled")
        self.start_button.configure(state="disabled", text="Stopping...")
        self.status_title.configure(text="Stopping...")
        self._update_tray_title()

    def run_download(self, urls, start_from, patreon_cookie, options):
        """Work through the RoyalRoad queue, then Patreon, in rounds: books
        added while a round runs join it; books added after a round has
        finished (its queue is closed) start a new round."""
        common = options["common"]
        completed = False
        first_round = True
        try:
            self.update_status_from_thread(f"Starting download for {len(urls)} URL(s)...", None, len(urls))
            while not self.stop_event.is_set():
                with self._queue_lock:
                    rr_queue, patreon_queue = self._rr_queue, self._patreon_queue
                worked = False

                if len(rr_queue):
                    worked = True
                    main.download_queue(
                        rr_queue,
                        status_callback=lambda msg, progress=None: self.update_status_from_thread(msg, progress, 1),
                        start_from=start_from if first_round else None,
                        end_at=options["end_at"] if first_round else None,
                        range_first_only=True,
                        retry_locked=options["retry_locked"],
                        audiobook_split_hours=options["split_hours"],
                        book_style=options["book_style"],
                        export_dir=options["export_dir"],
                        export_audio_only=options["export_audio_only"],
                        event_callback=self._on_event,
                        **common,
                    )
                rr_queue.close()

                patreon_urls = patreon_queue.close()
                if patreon_urls and not self.stop_event.is_set():
                    worked = True
                    main_patreon.download_patreon(
                        patreon_urls,
                        self._run_patreon_cookie,
                        book_name=options["book_name"],
                        status_callback=lambda msg, progress=None: self.update_status_from_thread(msg, progress, 1),
                        **common,
                    )
                    if not self.stop_event.is_set():
                        self._on_event("book_done", book="Patreon posts", finished=True, folder=None)
                        self._on_event("queue_done", queue_total=1, failed=[], stopped_by_user=False)

                first_round = False
                with self._queue_lock:
                    # Anything added after these queues closed went into fresh ones.
                    more = (self._rr_queue is not rr_queue and len(self._rr_queue)) or \
                           (self._patreon_queue is not patreon_queue and len(self._patreon_queue))
                    if not more:
                        self._accepting = False
                        break
                if not worked:
                    break

            completed = not self.stop_event.is_set()
            self.update_status_from_thread("DONE: Process completed (or stopped).", 1.0, len(urls))
        except Exception as e:
            self.update_status_from_thread(f"CRITICAL ERROR: {e}", None, len(urls))
            self._on_event("book_failed", book=None, reason=str(e))
        finally:
            with self._queue_lock:
                self._accepting = False
            if completed:
                save_gui_settings({"pending_run": None})
            self.after(0, self.reset_ui)

    def add_to_running_queue(self, urls):
        """Add books to the download that's running now - they're downloaded
        after the ones already in line, with no further clicks."""
        if not self._running or self.stop_event.is_set():
            self.log("Nothing is running - press Start download.")
            return
        new, skipped, invalid = [], 0, 0
        for url in urls:
            url = url.strip()
            if not url:
                continue
            if not main_patreon.is_patreon_url(url):
                try:
                    url = main.normalize_fiction_url(url)
                except ValueError as e:
                    self.log(f"Skipped: {e}")
                    invalid += 1
                    continue
            key = library._key(url)
            if key in self._queued_keys:
                skipped += 1
                continue
            self._queued_keys.add(key)
            new.append(url)
        if any(main_patreon.is_patreon_url(u) for u in new) and not self._run_patreon_cookie:
            self.log("Error: Patreon links need your Patreon session_id cookie - not added.")
            new = [u for u in new if not main_patreon.is_patreon_url(u)]

        with self._queue_lock:
            if not self._accepting:
                self.log("The download is just finishing - press Start download to run these.")
                return
            for url in new:
                is_patreon = main_patreon.is_patreon_url(url)
                queue = self._patreon_queue if is_patreon else self._rr_queue
                if not queue.add(url):  # that round already finished: start a fresh one
                    fresh = main.GrowingQueue([url])
                    if is_patreon:
                        self._patreon_queue = fresh
                    else:
                        self._rr_queue = fresh
            in_line = len(self._rr_queue) + len(self._patreon_queue)

        if new:
            pending = load_gui_settings().get("pending_run") or {}
            pending["urls"] = list(dict.fromkeys((pending.get("urls") or []) + new))
            save_gui_settings({"pending_run": pending})
            self.log(f"Added {len(new)} book(s) to the queue - they'll download after the current one(s)."
                     + (f" ({skipped} already queued.)" if skipped else ""))
        elif skipped:
            self.log("Those books are already in the queue.")
        elif not invalid:
            self.log("Paste links in the Download box (or use the Library tab) to add books to the queue.")

    def update_status_from_thread(self, message, progress=None, total=1):
        self.after(0, lambda: self._update_ui(message, progress, total))

    def _update_ui(self, message, progress, total):
        self.log(message)
        body = QUEUE_PREFIX_RE.sub("", message)
        if body.startswith(("Preparing ", "Assembling audiobook")):
            self.status_detail.configure(text="Building the audiobook...")
            self._update_tray_title()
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
        self._running = False
        app_settings.clear_busy()
        self.start_button.configure(state="normal", text="Start download")
        self.stop_button.configure(state="disabled")
        if self.status_title.cget("text") in ("Starting...", "Stopping..."):
            self.status_title.configure(text="Stopped" if self.stop_event.is_set() else "Ready")
        if self._problem_urls and not self.stop_event.is_set():
            count = len(self._problem_urls)
            self.retry_button.configure(text=f"↻ Retry {count} fiction{'s' if count != 1 else ''} with problems")
            self.retry_button.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        if self.stop_event.is_set():
            self._offer_resume()
        self.refresh_library_view()
        self._update_tray_title()

if __name__ == "__main__":
    # Scheduled Patreon checks launch the packaged .exe with --run-book <id>
    if "--run-book" in sys.argv or "--run-all" in sys.argv:
        import patreon_schedule
        patreon_schedule.cli(sys.argv[1:])
        sys.exit(0)
    # Scheduled library checks launch it with --check-library-scheduled (no window)
    if library_schedule.CLI_FLAG in sys.argv:
        library_schedule.cli()
        sys.exit(0)

    app = App()
    app.mainloop()
