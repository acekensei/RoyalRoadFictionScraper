"""The "Patreon Schedule" window: pick Patreon books to track, when to check
them, which chapter to start narration from, and where to export the audio
(e.g. a pCloud folder). See patreon_schedule.py for what a run does."""
import os
import threading
import customtkinter as ctk
from tkinter import filedialog

import patreon
import patreon_schedule as ps

ALL_POSTS = "(all posts)"


class PatreonScheduleWindow(ctk.CTkToplevel):
    def __init__(self, master, picker_cls, voices, ffmpeg_dir="", cookie=""):
        super().__init__(master)
        self.title("Patreon Schedule")
        self.geometry("980x760")
        self.transient(master)

        self.app = master
        self.picker_cls = picker_cls
        self.voices = voices
        self.config_data = ps.load_config()
        if ffmpeg_dir:
            self.config_data["ffmpeg_dir"] = ffmpeg_dir
        if cookie:  # the main window's field is always the latest
            self.config_data["session_cookie"] = cookie
        self.current = None           # the book dict being edited
        self._collections = []        # [{"id", "title", ...}] for the current creator
        self._memberships = []        # [(campaign_id, name)]

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # --- global settings
        top = ctk.CTkFrame(self)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=10)
        ctk.CTkLabel(top, text="Patreon session_id:").pack(side="left", padx=(10, 5))
        self.cookie_var = ctk.StringVar(value=self.config_data.get("session_cookie", ""))
        self.cookie_var.trace_add("write", lambda *_args: self._on_cookie_changed())
        ctk.CTkEntry(top, textvariable=self.cookie_var, show="*", width=160).pack(side="left", padx=5, pady=10)
        ctk.CTkLabel(top, text="Working folder:").pack(side="left", padx=(15, 5))
        self.download_dir_var = ctk.StringVar(value=self.config_data.get("download_dir", ps.DEFAULT_DOWNLOAD_DIR))
        ctk.CTkEntry(top, textvariable=self.download_dir_var).pack(side="left", fill="x", expand=True, padx=5)
        ctk.CTkButton(top, text="...", width=30, command=lambda: self._browse_into(self.download_dir_var)).pack(side="left", padx=(0, 10))

        # --- book list
        left = ctk.CTkFrame(self, width=220)
        left.grid(row=1, column=0, sticky="nsw", padx=(10, 5), pady=(0, 10))
        left.grid_rowconfigure(0, weight=1)
        self.book_list = ctk.CTkScrollableFrame(left, width=200, label_text="Tracked books")
        self.book_list.grid(row=0, column=0, columnspan=2, sticky="nsew", padx=5, pady=5)
        ctk.CTkButton(left, text="+ New", width=90, command=self.new_book).grid(row=1, column=0, padx=5, pady=5)
        ctk.CTkButton(left, text="Delete", width=90, fg_color="red", hover_color="darkred",
                      command=self.delete_book).grid(row=1, column=1, padx=5, pady=5)

        # --- editor
        self.editor = ctk.CTkScrollableFrame(self)
        self.editor.grid(row=1, column=1, sticky="nsew", padx=(5, 10), pady=(0, 10))
        self.editor.grid_columnconfigure(1, weight=1)
        self._build_editor()

        self._refresh_book_list()
        if self.config_data["books"]:
            self.select_book(self.config_data["books"][0])
        else:
            self.new_book()

    # ------------------------------------------------------------ layout

    def _row(self, row, label, widget, **grid):
        ctk.CTkLabel(self.editor, text=label).grid(row=row, column=0, sticky="w", padx=10, pady=5)
        widget.grid(row=row, column=1, sticky="ew", padx=10, pady=5, **grid)
        return widget

    def _build_editor(self):
        e = self.editor
        self.name_var = ctk.StringVar()
        self._row(0, "Book name:", ctk.CTkEntry(e, textvariable=self.name_var,
                                                placeholder_text="Folder / audiobook name"))

        creator_frame = ctk.CTkFrame(e, fg_color="transparent")
        self.creator_var = ctk.StringVar()
        ctk.CTkEntry(creator_frame, textvariable=self.creator_var,
                     placeholder_text="Creator page URL or name").pack(side="left", fill="x", expand=True)
        ctk.CTkButton(creator_frame, text="Find", width=60, command=self.find_creator).pack(side="left", padx=5)
        ctk.CTkButton(creator_frame, text="My creators...", width=100, command=self.load_memberships).pack(side="left")
        self._row(1, "Creator:", creator_frame)

        self.membership_var = ctk.StringVar(value="")
        self.membership_combo = ctk.CTkComboBox(e, values=[], variable=self.membership_var, state="readonly",
                                                command=self._on_membership_picked)
        self._row(2, "", self.membership_combo)
        self.membership_combo.grid_remove()

        self.creator_status = ctk.CTkLabel(e, text="", anchor="w")
        self._row(3, "", self.creator_status)

        self.collection_var = ctk.StringVar(value=ALL_POSTS)
        self.collection_combo = ctk.CTkComboBox(e, values=[ALL_POSTS], variable=self.collection_var, state="readonly")
        self._row(4, "Collection:", self.collection_combo)

        self.filter_var = ctk.StringVar()
        self._row(5, "Title contains:", ctk.CTkEntry(e, textvariable=self.filter_var,
                                                     placeholder_text="optional, e.g. the story's name"))

        start_frame = ctk.CTkFrame(e, fg_color="transparent")
        self.start_label = ctk.CTkLabel(start_frame, text="From the first chapter", anchor="w")
        self.start_label.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(start_frame, text="Choose chapter...", width=120, command=self.choose_start_chapter).pack(side="left", padx=5)
        ctk.CTkButton(start_frame, text="Clear", width=60, command=self.clear_start_chapter).pack(side="left")
        self._row(6, "Audio starts at:", start_frame)

        self.download_earlier_var = ctk.BooleanVar(value=False)
        self._row(7, "", ctk.CTkCheckBox(e, text="Still download the text of earlier chapters (for reading)",
                                         variable=self.download_earlier_var))

        voice_frame = ctk.CTkFrame(e, fg_color="transparent")
        self.voice_var = ctk.StringVar(value=self.app_voices()[0])
        ctk.CTkComboBox(voice_frame, values=self.app_voices(), variable=self.voice_var, width=200,
                        state="readonly").pack(side="left")
        ctk.CTkLabel(voice_frame, text="Rate:").pack(side="left", padx=(10, 5))
        self.rate_var = ctk.StringVar(value="+0%")
        ctk.CTkEntry(voice_frame, textvariable=self.rate_var, width=60).pack(side="left")
        ctk.CTkLabel(voice_frame, text="Pitch:").pack(side="left", padx=(10, 5))
        self.pitch_var = ctk.StringVar(value="+0Hz")
        ctk.CTkEntry(voice_frame, textvariable=self.pitch_var, width=60).pack(side="left")
        self._row(8, "Voice:", voice_frame)

        export_frame = ctk.CTkFrame(e, fg_color="transparent")
        self.export_dir_var = ctk.StringVar()
        ctk.CTkEntry(export_frame, textvariable=self.export_dir_var,
                     placeholder_text=r"e.g. P:\Audiobooks (pCloud Drive)").pack(side="left", fill="x", expand=True)
        ctk.CTkButton(export_frame, text="Browse", width=70,
                      command=lambda: self._browse_into(self.export_dir_var)).pack(side="left", padx=5)
        self._row(9, "Export to:", export_frame)

        export_opts = ctk.CTkFrame(e, fg_color="transparent")
        self.export_vars = {}
        for key, label in (("mp3", "Chapter MP3s"), ("m4b", "M4B audiobook"), ("epub", "EPUB"), ("text", "Text")):
            self.export_vars[key] = ctk.BooleanVar(value=True)
            ctk.CTkCheckBox(export_opts, text=label, variable=self.export_vars[key], width=20).pack(side="left", padx=(0, 12))
        self._row(10, "Export:", export_opts)

        days_frame = ctk.CTkFrame(e, fg_color="transparent")
        self.day_vars = {}
        for day in ps.WEEKDAYS:
            self.day_vars[day] = ctk.BooleanVar(value=False)
            ctk.CTkCheckBox(days_frame, text=day, variable=self.day_vars[day], width=20).pack(side="left", padx=(0, 8))
        self._row(11, "Check on days:", days_frame)

        self.times_var = ctk.StringVar()
        self._row(12, "At times (24h):", ctk.CTkEntry(e, textvariable=self.times_var,
                                                      placeholder_text="e.g. 07:00, 19:30"))
        self.dates_var = ctk.StringVar()
        self._row(13, "Also on dates:", ctk.CTkEntry(e, textvariable=self.dates_var,
                                                     placeholder_text="optional one-off dates, e.g. 2026-10-05, 2026-10-12"))
        ctk.CTkLabel(e, text="No days and no dates = every day at the given times. Missed checks (PC off/asleep) "
                             "run as soon as possible afterwards.", anchor="w", text_color="gray",
                     wraplength=600, justify="left").grid(row=14, column=1, sticky="w", padx=10)

        self.enabled_var = ctk.BooleanVar(value=True)
        self._row(15, "", ctk.CTkSwitch(e, text="Schedule enabled", variable=self.enabled_var))

        buttons = ctk.CTkFrame(e, fg_color="transparent")
        ctk.CTkButton(buttons, text="Save & Schedule", command=self.save_current).pack(side="left", padx=(0, 10))
        self.run_button = ctk.CTkButton(buttons, text="Run Now", command=self.run_now)
        self.run_button.pack(side="left", padx=(0, 10))
        ctk.CTkButton(buttons, text="Open Log", width=80, command=self.open_log).pack(side="left")
        self._row(16, "", buttons)

        self.status_label = ctk.CTkLabel(e, text="", anchor="w", justify="left", wraplength=600)
        self._row(17, "Status:", self.status_label)

    def app_voices(self):
        return self.voices

    # ------------------------------------------------------------ helpers

    def _browse_into(self, var):
        folder = filedialog.askdirectory(parent=self)
        if folder:
            var.set(folder)

    def _on_cookie_changed(self):
        """Save the cookie as soon as it's entered, not only on Save & Schedule,
        and keep the main window's field in step."""
        cookie = self.cookie_var.get().strip()
        if not cookie:
            return
        ps.save_session_cookie(cookie)
        self.config_data["session_cookie"] = cookie
        if self.app.patreon_cookie_var.get().strip() != cookie:
            self.app.patreon_cookie_var.set(cookie)

    def _client(self):
        """Create on the UI thread (it reads the cookie field), then hand to a worker."""
        return patreon.PatreonClient(self.cookie_var.get(), lambda *a, **k: None)

    def _in_background(self, work, on_done, on_error=None):
        """Run `work()` off the UI thread, then `on_done(result)` back on it."""
        def runner():
            try:
                result = work()
            except Exception as e:
                self.after(0, lambda: (on_error or self._show_error)(e))
                return
            self.after(0, lambda: on_done(result))
        threading.Thread(target=runner, daemon=True).start()

    def _show_error(self, error):
        self.creator_status.configure(text=f"Error: {error}")

    # ------------------------------------------------------------ book list

    def _refresh_book_list(self):
        for widget in self.book_list.winfo_children():
            widget.destroy()
        for book in self.config_data["books"]:
            label = book["name"] or "(unnamed)"
            if not book.get("enabled"):
                label += " (off)"
            ctk.CTkButton(self.book_list, text=label, anchor="w",
                          fg_color=("gray75", "gray25") if book is self.current else "transparent",
                          command=lambda b=book: self.select_book(b)).pack(fill="x", pady=1)

    def new_book(self):
        self.select_book(ps.new_book())

    def delete_book(self):
        if not self.current:
            return
        ps.unregister_task(self.current["id"])
        self.config_data["books"] = [b for b in self.config_data["books"] if b["id"] != self.current["id"]]
        self._save_config()
        self.current = None
        if self.config_data["books"]:
            self.select_book(self.config_data["books"][0])
        else:
            self.new_book()

    def select_book(self, book):
        self.current = book
        self.name_var.set(book["name"])
        self.creator_var.set(book.get("creator_name", ""))
        self._collections = []
        title = book.get("collection_title") or ALL_POSTS
        self.collection_combo.configure(values=[ALL_POSTS] + ([title] if title != ALL_POSTS else []))
        self.collection_var.set(title)
        if book.get("collection_id"):
            self._collections = [{"id": book["collection_id"], "title": title}]
        self.creator_status.configure(text=f"Creator: {book['creator_name']}" if book.get("campaign_id") else "")
        self.filter_var.set(book.get("title_filter", ""))
        self._set_start_label()
        self.download_earlier_var.set(book.get("download_earlier", False))
        self.voice_var.set(book.get("voice") or self.app_voices()[0])
        self.rate_var.set(book.get("rate") or "+0%")
        self.pitch_var.set(book.get("pitch") or "+0Hz")
        self.export_dir_var.set(book.get("export_dir", ""))
        for key, var in self.export_vars.items():
            var.set(book.get("export", {}).get(key, False))
        schedule = book.get("schedule", {})
        for day, var in self.day_vars.items():
            var.set(day in schedule.get("days", []))
        self.times_var.set(", ".join(schedule.get("times", [])))
        self.dates_var.set(", ".join(schedule.get("dates", [])))
        self.enabled_var.set(book.get("enabled", True))
        self._show_status()
        self._refresh_book_list()

    def _set_start_label(self):
        start = self.current.get("audio_start")
        self.start_label.configure(text=start["title"] if start else "From the first chapter")

    def _show_status(self):
        book = self.current
        if not any(b is book for b in self.config_data["books"]):
            self.status_label.configure(text="Not saved yet.")
            return
        lines = []
        if book.get("last_run"):
            lines.append(f"Last check: {book['last_run']} - {book.get('last_result')}")
        next_run = ps.next_run_time(book["id"])
        lines.append(f"Next check: {next_run}" if next_run else "Not scheduled.")
        self.status_label.configure(text="\n".join(lines))

    # ------------------------------------------------------------ creator / collection / chapter

    def find_creator(self):
        query = self.creator_var.get().strip()
        if not query:
            self.creator_status.configure(text="Enter a creator page URL or name first.")
            return
        try:
            client = self._client()
        except patreon.PatreonError as e:
            return self._show_error(e)
        self.creator_status.configure(text="Looking up creator...")

        def work():
            campaign_id, name = client.find_campaign(query)
            return campaign_id, name, client.campaign_collections(campaign_id)
        self._in_background(work, lambda r: self._set_creator(*r))

    def load_memberships(self):
        try:
            client = self._client()
        except patreon.PatreonError as e:
            return self._show_error(e)
        self.creator_status.configure(text="Loading the creators you support...")
        self._in_background(client.memberships, self._on_memberships)

    def _on_memberships(self, memberships):
        self._memberships = memberships
        if not memberships:
            self.creator_status.configure(text="No memberships found - type the creator's page URL and click Find.")
            return
        self.membership_combo.configure(values=[name for _, name in memberships])
        self.membership_combo.grid()
        self.creator_status.configure(text="Pick a creator from the list above.")

    def _on_membership_picked(self, name):
        campaign_id = next((cid for cid, n in self._memberships if n == name), None)
        if not campaign_id:
            return
        try:
            client = self._client()
        except patreon.PatreonError as e:
            return self._show_error(e)
        self.creator_status.configure(text="Loading collections...")
        self._in_background(lambda: client.campaign_collections(campaign_id),
                            lambda cols: self._set_creator(campaign_id, name, cols))

    def _set_creator(self, campaign_id, name, collections):
        if self.current.get("campaign_id") != campaign_id:
            self.current["audio_start"] = None  # chapters belong to the old creator
            self._set_start_label()
        self.current["campaign_id"] = campaign_id
        self.current["creator_name"] = name
        self.creator_var.set(name)
        self._collections = collections
        self.collection_combo.configure(values=[ALL_POSTS] + [c["title"] for c in collections])
        if self.collection_var.get() not in [c["title"] for c in collections]:
            self.collection_var.set(ALL_POSTS)
        if not self.name_var.get().strip():
            self.name_var.set(f"{name} (Patreon)")
        self.creator_status.configure(text=f"Creator: {name} - {len(collections)} collection(s)")

    def _selected_collection(self):
        title = self.collection_var.get()
        return next((c for c in self._collections if c["title"] == title), None)

    def choose_start_chapter(self):
        if not self.current.get("campaign_id"):
            self.creator_status.configure(text="Find the creator first.")
            return
        try:
            self._apply_form_to_book(self.current)
            client = self._client()
        except (ValueError, patreon.PatreonError) as e:
            return self._show_error(e)
        book = dict(self.current)
        self.creator_status.configure(text="Fetching chapter list...")
        self._in_background(lambda: ps.list_book_posts(client, book), self._on_posts_fetched)

    def _on_posts_fetched(self, posts):
        self.creator_status.configure(text=f"{len(posts)} chapter(s) found - pick where audio should start.")
        chapters = [dict(p, index=i) for i, p in enumerate(posts)]

        def picked(chapter):
            self.current["audio_start"] = {"post_id": chapter["id"], "title": chapter["title"], "order": chapter["order"]}
            self._set_start_label()
        self.picker_cls(self, chapters, picked)

    def clear_start_chapter(self):
        self.current["audio_start"] = None
        self._set_start_label()

    # ------------------------------------------------------------ save / run

    def _apply_form_to_book(self, book):
        """Copy the editor's fields into `book`. Raises ValueError on bad input."""
        book["name"] = self.name_var.get().strip()
        collection = self._selected_collection()
        book["collection_id"] = collection["id"] if collection else ""
        book["collection_title"] = collection["title"] if collection else ""
        book["title_filter"] = self.filter_var.get().strip()
        book["download_earlier"] = self.download_earlier_var.get()
        book["voice"] = self.voice_var.get()
        book["rate"] = self.rate_var.get().strip() or "+0%"
        book["pitch"] = self.pitch_var.get().strip() or "+0Hz"
        book["export_dir"] = self.export_dir_var.get().strip()
        book["export"] = {key: var.get() for key, var in self.export_vars.items()}
        book["enabled"] = self.enabled_var.get()
        book["schedule"] = {
            "days": [day for day, var in self.day_vars.items() if var.get()],
            "times": ps.parse_times(self.times_var.get()),
            "dates": ps.parse_dates(self.dates_var.get()),
        }

    def _save_config(self):
        self.config_data["session_cookie"] = self.cookie_var.get().strip() or self.config_data.get("session_cookie", "")
        self.config_data["download_dir"] = self.download_dir_var.get().strip() or ps.DEFAULT_DOWNLOAD_DIR
        # Keep last_run/last_result written by scheduled runs since this window opened
        on_disk = {b["id"]: b for b in ps.load_config()["books"]}
        for book in self.config_data["books"]:
            if book["id"] in on_disk:
                book["last_run"] = on_disk[book["id"]].get("last_run")
                book["last_result"] = on_disk[book["id"]].get("last_result")
        ps.save_config(self.config_data)

    def save_current(self):
        book = self.current
        try:
            self._apply_form_to_book(book)
        except ValueError as e:
            self.status_label.configure(text=f"Invalid time/date: {e} (use HH:MM and YYYY-MM-DD)")
            return
        problems = []
        if not book["name"]:
            problems.append("give the book a name")
        if not book.get("campaign_id"):
            problems.append("find the creator")
        if not self.cookie_var.get().strip():
            problems.append("enter your Patreon session_id")
        if problems:
            self.status_label.configure(text="Can't save yet: " + ", ".join(problems) + ".")
            return

        if not any(b is book for b in self.config_data["books"]):
            self.config_data["books"].append(book)
        self._save_config()
        message = ps.register_task(book)
        self._refresh_book_list()
        self._show_status()
        self.status_label.configure(text=self.status_label.cget("text") + f"\n{message}")

    def run_now(self):
        self.save_current()
        if not any(b is self.current for b in self.config_data["books"]):
            return
        book_id, name = self.current["id"], self.current["name"]
        self.run_button.configure(state="disabled", text="Running...")
        log = lambda msg, progress=None: self.app.update_status_from_thread(f"[{name}] {msg}", progress, 1)

        def done(_result):
            self.run_button.configure(state="normal", text="Run Now")
            fresh = ps.find_book(ps.load_config(), book_id)
            if fresh and self.current and self.current["id"] == book_id:
                self.current["last_run"], self.current["last_result"] = fresh["last_run"], fresh["last_result"]
                self._show_status()
        self._in_background(lambda: ps.run_book(book_id, log), done,
                            lambda e: (done(None), self.status_label.configure(text=f"Run failed: {e}")))
        self.status_label.configure(text="Running - progress is shown in the main window's log.")

    def open_log(self):
        if os.path.exists(ps.LOG_FILE):
            os.startfile(ps.LOG_FILE)
        else:
            self.status_label.configure(text="No scheduled runs logged yet.")
