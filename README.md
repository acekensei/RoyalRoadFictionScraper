# RoyalRoad Fiction Scraper

This Python tool downloads RoyalRoad fictions and saves them locally as a single EPUB (with cover and metadata), or as numbered text files with optional audio narration combined into a single audiobook. It's available as a command-line tool, a batch/queue CLI, and a desktop GUI, and can track a library of fictions to check for updates.

## Features

- Downloads all available chapters from a given RoyalRoad fiction URL.
- **EPUB mode**: assembles the whole fiction into a single EPUB with a table of contents, cover image, author, and description pulled from the fiction page.
- **Text mode**: saves each chapter as its own numbered `.txt` file, plus a combined full-novel `.txt` file. Optionally generates MP3 narration per chapter via Microsoft Edge's text-to-speech, then combines all of them into an `.m4b` audiobook with chapter markers, title/author tags and the cover embedded.
- Narration runs in the background while the next chapters download, and the audiobook is only rebuilt when its chapters changed. Long books can be split into parts of at most N hours.
- Choose the TTS voice (preview it first, or load all ~300 of Microsoft's voices), speech rate, and pitch.
- Resumable: chapters are tracked by URL in a per-fiction manifest, so re-running only fetches new or previously-failed chapters (and backfills narration if you enable TTS later).
- Automatically retries transient network errors and rate-limiting (HTTP 429/5xx) with backoff.
- Detects and skips chapters that appear to be patron-only/removed instead of saving empty content.
- **Chapter range**: download everything, or only from/to specific chapters (by number or chapter URL).
- **Batch/queue downloads**: pass multiple fiction URLs (CLI flag, a queue file, or the GUI) to download them one after another. If the app is closed mid-queue, it offers to resume next time; after a run with problems, one click retries just those fictions.
- **Library tracking**: a list of the fictions you follow, with covers, chapter counts and "N new" badges; update one or all of them, or have them checked automatically every day (Windows Task Scheduler) with a notification when new chapters arrive.
- **Notifications**: sounds and Windows notifications when chapters/books finish or something fails, and the app can minimize to the system tray while it works.
- **Patreon posts**: download posts you already have access to (e.g. advance chapters) using your own Patreon login cookie, as EPUB or text with the same audio narration/audiobook support.
- **Scheduled Patreon audiobooks**: track Patreon books, pick the days/times to check them, start narration from a chosen chapter, and have new MP3s/M4B/EPUB copied to a cloud-synced folder such as pCloud.
- Command-line interface with `argparse` for scripting/automation, and a graphical interface with progress bars, a stop button, and a folder picker.

## Requirements

- Python 3.9+
- [FFmpeg](https://ffmpeg.org/) (including `ffprobe`) - only required if you enable audio narration. It doesn't have to be on your `PATH`: if it isn't (or you just installed it and haven't restarted your terminal/the app - Windows doesn't apply `PATH` changes to already-running processes), point directly at the folder containing `ffmpeg.exe`/`ffprobe.exe` via the GUI's "FFmpeg folder" field, the CLI's `--ffmpeg-dir` flag, or an `FFMPEG_DIR` environment variable. A few common install locations (e.g. `C:\ffmpeg\bin`, Scoop/Chocolatey's folders) are also checked automatically.

Install the Python dependencies with:
```bash
pip install -r requirements.txt
```

## Usage

### Command line
```bash
python main.py https://www.royalroad.com/fiction/12345/my-awesome-story
```
Common options:
```bash
python main.py <url> [<url2> ...] --format epub|text -o OUTPUT_DIR
python main.py <url> --format text --tts --voice en-US-JennyNeural --rate +10% --pitch -5Hz
python main.py <url> --format text --tts --ffmpeg-dir "C:\ffmpeg\bin"   # if FFmpeg isn't on PATH
python main.py <url> --start-chapter 50                      # skip everything before chapter 50
python main.py <url> --start-chapter "https://www.royalroad.com/fiction/12345/.../chapter/98765/..."
python main.py <url> --start-chapter 50 --end-chapter 80     # only chapters 50-80
python main.py <url> --format text --tts --split-hours 20    # audiobook in parts of at most 20 hours
python main.py --queue-file urls.txt --format epub          # batch download from a file, one URL per line
python main.py --add-to-library <url>                        # track a fiction for later
python main.py --check-library --format epub                 # (re)download every tracked fiction
python main.py https://www.patreon.com/posts/chapter-51-123456789 --patreon-cookie <session_id> --format text --tts
python main.py https://www.patreon.com/collection/98765 --patreon-cookie <session_id> --book-name "My Story (Patreon)"
```
Run `python main.py --help` for the full list of flags. With no URL and no flags, it falls back to an interactive prompt.

To use it programmatically:
```python
from main import download_chapters, download_queue

download_chapters(
    "https://www.royalroad.com/fiction/12345/my-awesome-story",
    output_format="epub",   # or "text"
    enable_tts=False,       # text mode only; requires FFmpeg
)

download_queue(["<url1>", "<url2>"], output_format="text", enable_tts=True)
```

### Graphical interface
```bash
python gui.py
```
Settings are on tabs on the left; the right side shows what's happening (current book and chapter, counts, progress bars, and a color-coded activity log).

- **Download**: paste one or more fiction URLs (one per line), choose where to save, and pick EPUB or Text. Choose "All chapters", or "Choose a range" and fill in **From** and/or **To** - type a chapter number, or click **Pick...** (with exactly one URL in the box) to open a searchable picker of the fiction's real chapters.
- **Audio**: with the Text format, turn on narration and pick a voice, speed and pitch (**Preview** plays a sample; **More voices...** loads every voice Microsoft offers). Optionally split the audiobook into parts of at most N hours. FFmpeg is found automatically (including winget installs); set its folder only if it isn't.
- **Library**: your followed fictions as cards (cover, author, chapters downloaded, "N new" badge). **Check for new chapters** looks without downloading; **Update** downloads one; **Download all new chapters** does them all. Under **Automatic checks**, turn on "Every day at" with one or more times (e.g. `08:00, 20:00`) and press **Save**: Windows Task Scheduler then runs a hidden check even while the app is closed (the PC must be on), using your saved settings, and shows one notification listing the new chapters. Results go to `library_schedule.log` next to the app.
- **Patreon**: session cookie, book name and scheduled checks (see below).
- **Notifications**: chimes and Windows desktop notifications when a chapter finishes (with narration on: once its audio is done), something fails, or a whole book/queue is done. Failures close together are combined into one notification, and clicking a "finished" notification opens the book's folder. Use **Test sounds and notification** to check they work (if no notification appears, Windows' Do Not Disturb/Focus may be on). Turn on **Minimize to the system tray** to tuck the app next to the clock while it works: hover the icon for progress, right-click to show it, stop the download or quit.

If the app is closed (or crashes) mid-queue, a banner offers to **Resume** next time - already-downloaded chapters are skipped. After a run where something failed, a **Retry** button re-runs just those fictions (also re-checking chapters that looked patron-only). Everything you set (output folder, format, voice, notifications, light/dark theme, window size) is remembered next time.

The script creates a folder named after each fiction (in the chosen output folder, or the current directory by default). Inside it you'll find:
- `<Fiction Name>.epub`, with cover/author/description if available (EPUB mode), or
- one numbered `.txt` file per chapter, a combined `<Fiction Name>.txt`, and (if narration was enabled) one `.mp3` per chapter plus a combined `<Fiction Name>.m4b` audiobook (Text mode).

A hidden `.manifest.json` file (and, for EPUB mode, a `.chapter_cache` folder) is kept alongside the output to track progress between runs — don't delete these if you want to resume a partial download without re-fetching everything.

### Patreon posts
Patreon URLs (individual posts like `https://www.patreon.com/posts/chapter-51-123456789`, or whole collections like `https://www.patreon.com/collection/98765`) can go in the same URL box / command line as RoyalRoad fictions. Patreon needs to know who you are, so you supply your own **`session_id` cookie**:

1. Log in to patreon.com in your browser.
2. Open developer tools (F12) → **Application** (Chrome/Edge) or **Storage** (Firefox) → **Cookies** → `https://www.patreon.com`.
3. Copy the value of `session_id`.

Paste it into the GUI's "Patreon session_id" field (or the one in the Schedule window). It's saved as soon as you paste it and filled in automatically next time; both fields share it, and scheduled checks and the CLI use it too. For the CLI you can also pass `--patreon-cookie` or set the `PATREON_SESSION` environment variable. Treat it like a password - anyone with it is logged in as you. It expires eventually (or when you log out); if you get a 401/403 error, copy a fresh one.

Only posts your account can view are downloaded; others are skipped with a message. Chapters are ordered by publish date and saved into `<Creator> (Patreon)`, or into the book name you give (GUI "Book name" field / `--book-name`). Re-running skips posts already downloaded, so you can add new post URLs (or re-check a collection) as chapters come out. Image/video-only posts are skipped.

### Scheduled Patreon audiobooks (e.g. to pCloud)
Click **Schedule...** in the Patreon row to track Patreon books that are checked automatically. For each book you set:

- **Creator**: paste their page URL (or name) and click **Find**, or click **My creators...** to pick from the creators you support. Then choose one of their **collections**, or "(all posts)" plus an optional **Title contains** filter (e.g. the story's name) so announcements aren't treated as chapters.
- **Audio starts at**: click **Choose chapter...** to narrate from that chapter onwards. Earlier chapters are skipped entirely, unless you tick "Still download the text of earlier chapters".
- **Voice / rate / pitch** for the narration.
- **Export to**: a folder that syncs to the cloud - e.g. a folder on your pCloud Drive (`P:\...`) or a pCloud Sync folder - plus which files to put there: per-chapter MP3s, the combined M4B audiobook, an EPUB, and/or the combined text.
- **When to check**: tick weekdays and enter times (`07:00, 19:30`), and/or specific dates (`2026-10-05, 2026-10-12`). No days and no dates means every day at those times.

**Save & Schedule** registers a Windows Task Scheduler task per book (in the `RoyalRoadScraper` task folder), so checks run even when the app is closed - but only while you're logged in to Windows; a check missed because the PC was off or asleep runs as soon as possible afterwards. Each check logs in, downloads any new chapters you can view, narrates them, rebuilds the audiobook, and copies new/changed files into `<Export folder>\<Book name>\`. **Run Now** does a check immediately.

Scheduled checks run without a window; their output goes to `patreon_schedule.log` (**Open Log** button). Settings, including your Patreon cookie, are stored in `patreon_schedule.json` next to the app - keep that file private. Working files go to the "Working folder" (default `Patreon Downloads`). You can also run checks from a terminal: `python patreon_schedule.py --list`, `--run-book <id>`, or `--run-all`.

If you move the app or its folder, open the schedule window and click **Save & Schedule** on each book again so the tasks point at the new location.

### Standalone Windows executable
You don't need Python installed to run the GUI - build a single `.exe` once with:
```bash
pip install pyinstaller
python build_exe.py
```
This produces `dist/RoyalRoadScraper.exe`, which you can copy anywhere and double-click to run. `build_exe.py` also converts `icon.png` into a proper `.ico` for the executable's icon. FFmpeg still needs to be on the `PATH` at runtime if you want audio narration - PyInstaller only bundles Python code, not external system binaries.

## How It Works
- **Sanitizing filenames**: fiction and chapter titles are sanitized to ensure they're valid filenames.
- **Resuming/avoiding duplicates**: chapters are identified by their RoyalRoad URL (not their title) in a manifest file, so retitled chapters aren't re-downloaded as duplicates, and interrupted runs pick up where they left off.
- **Paywalled/removed chapters**: chapters whose content looks too short (a common sign of a patron-only or removed chapter) are skipped and recorded so they aren't retried every single run.
- **EPUB creation**: all downloaded chapters are assembled into a single EPUB with a table of contents, cover, and metadata; the book is rebuilt each run from the cached chapters plus any newly downloaded ones.
- **Audiobook creation**: each chapter is narrated to its own MP3, then all chapters are concatenated into one `.m4b` with embedded chapter markers (using `ffprobe` to measure each chapter's duration).
- **Library tracking**: `library.json` (or a path you choose) stores the list of fiction URLs you're tracking; checking the library re-runs the resumable download for each one, so only new chapters are fetched.

## Notes
- The script assumes that the RoyalRoad fiction's structure follows the standard format; if RoyalRoad changes its page layout, parsing may need to be updated.
- Make sure you have permission to download and use the content from RoyalRoad according to their terms of service.
