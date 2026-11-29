# RoyalRoad Fiction Scraper

This Python tool downloads RoyalRoad fictions and saves them locally as a single EPUB (with cover and metadata), or as numbered text files with optional audio narration combined into an audiobook. It's available as a command-line tool, a batch/queue CLI, and a desktop GUI (also as a standalone Windows `.exe`), can track a library of fictions and check them for new chapters automatically, and notifies you when downloads finish or fail.

## Features

- Downloads all available chapters from a given RoyalRoad fiction URL. Any form of link works - with or without `https://`/`www`, a chapter link, or just the fiction's number - and works with RoyalRoad's Cloudflare protection.
- **EPUB mode**: assembles the whole fiction into a single EPUB with a table of contents, cover image, author, and description pulled from the fiction page.
- **Text mode**: saves each chapter as its own numbered `.txt` file, plus a combined full-novel `.txt` file. Optionally generates MP3 narration per chapter via Microsoft Edge's text-to-speech, then combines all of them into an `.m4b` audiobook with chapter markers, title/author tags and the cover embedded.
- **Fast audio**: two chapters are narrated at once, in the background while the next chapters download. Each chapter is converted for the audiobook only once, so adding a new chapter to a long audiobook takes seconds rather than a full re-encode (measured on an 8.5-hour book: ~15 minutes before, 26 seconds now), and nothing is rebuilt when nothing changed. Long books can be split into parts of at most N hours.
- Choose the TTS voice (preview it first, or load all ~300 of Microsoft's voices), speech rate, and pitch.
- Resumable: each fiction's progress is tracked in a manifest, so re-running only fetches new or previously-failed chapters (and backfills narration if you enable TTS later). A chapter is recognised by RoyalRoad's chapter number, so renamed chapters or story links aren't downloaded twice.
- Automatically retries network errors, rate-limiting (HTTP 429/5xx) and Cloudflare challenges with backoff, and stops a fiction (keeping what it has) if several chapters in a row fail instead of hammering the site.
- Keeps chapter text even when an author doesn't use normal paragraphs (line breaks or `<div>`s), and keeps image-only chapters.
- Detects chapters that appear to be patron-only/removed instead of saving empty content, and re-checks them automatically after 3 days (or on demand).
- **Whole book or chapter by chapter**: get one combined book, one file per chapter (a small EPUB each - tagged as a series so reading apps group and order them - or each chapter's `.txt`/`.mp3`), or both. Chapter by chapter, new chapters simply arrive as new files.
- **Copy finished files to one folder** - e.g. a Filen, Dropbox or OneDrive sync folder - to read on your phone. Only the readable files are copied, into `<folder>\<book name>\`, and only when new or changed, so the sync app only uploads what's new.
- **Chapter range**: download everything, or only from/to specific chapters (by number or chapter URL).
- **Batch/queue downloads**: pass multiple fiction URLs (CLI flag, a queue file, or the GUI) to download them one after another. If the app is closed mid-queue, it offers to resume next time; after a run with problems, one click retries just those fictions.
- **Library tracking**: a list of the fictions you follow, with covers, chapter counts and "N new" badges; update one or all of them, or have them checked automatically every day (Windows Task Scheduler) with a notification when new chapters arrive.
- **Notifications**: sounds and Windows notifications when chapters/books finish or something fails, and the app can minimize to the system tray while it works.
- **Patreon posts**: download posts you already have access to (e.g. advance chapters) using your own Patreon login cookie, as EPUB or text with the same audio narration/audiobook support.
- **Scheduled Patreon audiobooks**: track Patreon books, pick the days/times to check them, start narration from a chosen chapter, and have new MP3s/M4B/EPUB copied to a cloud-synced folder such as pCloud.
- Command-line interface with `argparse` for scripting/automation, and a tabbed desktop GUI with a live status panel, color-coded log, light/dark theme, and settings that are remembered between launches.
- Safe file and folder names on Windows (no stray slashes, reserved names or over-long paths), and progress files that survive crashes.

## Requirements

- Python 3.9+ (Windows for scheduling, notifications and the tray icon; the downloader itself is cross-platform)
- [FFmpeg](https://ffmpeg.org/) (including `ffprobe`) - only required if you enable audio narration. The easiest install on Windows is `winget install Gyan.FFmpeg`. It's found automatically on your `PATH`, in winget's install folder (even after upgrades move it), and in common locations (`C:\ffmpeg\bin`, Scoop/Chocolatey). Otherwise point at the folder containing `ffmpeg.exe`/`ffprobe.exe` via the GUI's "FFmpeg folder" field, the CLI's `--ffmpeg-dir` flag, or an `FFMPEG_DIR` environment variable. If FFmpeg is missing, the text is still downloaded and narration is skipped with a warning.

Install the Python dependencies with:
```bash
pip install -r requirements.txt
```
This includes `curl_cffi` (needed to get past RoyalRoad's and Patreon's Cloudflare protection), `edge-tts` (narration) and `pystray` (tray icon).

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
python main.py <url> --book-files chapters --copy-to "C:\Users\me\Filen\Books"  # one EPUB per chapter, copied to a sync folder
python main.py --queue-file urls.txt --format epub          # batch download from a file, one URL per line
python main.py --add-to-library <url>                        # track a fiction for later
python main.py --check-library --format epub                 # (re)download every tracked fiction
python main.py <url> --retry-locked                          # re-check chapters that looked patron-only/removed now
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

- **Download**: paste one or more fiction URLs (one per line), choose where to save, and pick EPUB or Text. Choose "All chapters", or "Choose a range" and fill in **From** and/or **To** - type a chapter number, or click **Pick...** (with exactly one URL in the box) to open a searchable picker of the fiction's real chapters. Under **Book files**, choose **Whole book**, **Chapter by chapter** or **Both**, and optionally set **Also copy finished files to** - e.g. the folder your Filen desktop app syncs - to get the books onto your phone automatically (scheduled library checks use it too).
- **Audio**: with the Text format, turn on narration and pick a voice, speed and pitch (**Preview** plays a sample; **More voices...** loads every voice Microsoft offers). Optionally split the audiobook into parts of at most N hours. FFmpeg is found automatically (including winget installs); set its folder only if it isn't.
- **Library**: your followed fictions as cards (cover, author, chapters downloaded, "N new" badge). **Check for new chapters** looks without downloading; **Update** downloads one; **Download all new chapters** does them all. Under **Automatic checks**, turn on "Every day at" with one or more times (e.g. `08:00, 20:00`) and press **Save**: Windows Task Scheduler then runs a hidden check even while the app is closed (the PC must be on), using your saved settings, and shows one notification listing the new chapters. Results go to `library_schedule.log` next to the app.
- **Patreon**: session cookie, book name and scheduled checks (see below).
- **Notifications**: chimes and Windows desktop notifications when a chapter finishes (with narration on: once its audio is done), something fails, or a whole book/queue is done. Failures close together are combined into one notification, and clicking a "finished" notification opens the book's folder. Use **Test sounds and notification** to check they work (if no notification appears, Windows' Do Not Disturb/Focus may be on). Turn on **Minimize to the system tray** to tuck the app next to the clock while it works: hover the icon for progress, right-click to show it, stop the download or quit.

While a download is running, the start button becomes **Add to queue**: paste more links and click it, or use **Load all into queue** / **Download all new chapters** / a book's **Update** on the Library tab, and those books are downloaded after the current ones with no further clicks (duplicates are ignored, and a chapter range only applies to the first book).

If the app is closed (or crashes) mid-queue, a banner offers to **Resume** next time - already-downloaded chapters are skipped. After a run where something failed, a **Retry** button re-runs just those fictions (also re-checking chapters that looked patron-only). Everything you set (output folder, format, voice, notifications, light/dark theme, window size) is remembered next time.

The app creates a folder named after each fiction (in the chosen output folder, or the app's own folder by default). Inside it you'll find:
- `<Fiction Name>.epub`, with cover/author/description if available (EPUB mode), or
- one numbered `.txt` file per chapter, a combined `<Fiction Name>.txt`, and (if narration was enabled) one `.mp3` per chapter plus `<Fiction Name>.m4b` - or `<Fiction Name> - Part 1.m4b`, `Part 2`, ... when splitting is on (Text mode).
- `cover.jpg`, the fiction's cover (also embedded in the EPUB/audiobook and shown in the library).
- With **Chapter by chapter** in EPUB format, a `Chapters` folder with one EPUB per chapter (`0031 - 30. Chapter Title.epub`). With Text format the chapter `.txt`/`.mp3` files above already are the per-chapter files; the combined `.txt` and `.m4b` are only made for **Whole book**/**Both**.

Hidden files keep track of progress between runs - don't delete them if you want to resume without re-fetching everything: `.manifest.json` (which chapters are done), `.chapter_cache` (EPUB mode) and `.audiobook_cache` (each chapter ready for the audiobook; deleting it just makes the next audiobook build slower).

The app keeps its own files next to `gui.py` / the `.exe`: `.gui_settings.json` (your settings), `library.json` (your library, unless you chose another file), `library_schedule.log` and `patreon_schedule.json`/`.log`.

### Patreon posts
Patreon URLs (individual posts like `https://www.patreon.com/posts/chapter-51-123456789`, or whole collections like `https://www.patreon.com/collection/98765`) can go in the same URL box / command line as RoyalRoad fictions. Patreon needs to know who you are, so you supply your own **`session_id` cookie**:

1. Log in to patreon.com in your browser.
2. Open developer tools (F12) → **Application** (Chrome/Edge) or **Storage** (Firefox) → **Cookies** → `https://www.patreon.com`.
3. Copy the value of `session_id`.

Paste it into the "Patreon session_id cookie" field on the GUI's Patreon tab (or the one in the schedule window). It's saved as soon as you paste it and filled in automatically next time; both fields share it, and scheduled checks and the CLI use it too. For the CLI you can also pass `--patreon-cookie` or set the `PATREON_SESSION` environment variable. Treat it like a password - anyone with it is logged in as you. It expires eventually (or when you log out); if you get a 401/403 error, copy a fresh one.

Only posts your account can view are downloaded; others are skipped with a message. Chapters are ordered by publish date and saved into `<Creator> (Patreon)`, or into the book name you give (GUI "Book name" field / `--book-name`). Re-running skips posts already downloaded, so you can add new post URLs (or re-check a collection) as chapters come out. Image/video-only posts are skipped.

### Scheduled Patreon audiobooks (e.g. to pCloud)
Click **Scheduled Patreon checks...** on the Patreon tab to track Patreon books that are checked automatically. For each book you set:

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
This produces `dist/RoyalRoadScraper.exe`, which you can copy anywhere and double-click to run. `build_exe.py` also converts `icon.png` into a proper `.ico` for the executable's icon. FFmpeg isn't bundled (PyInstaller only bundles Python code), so install it separately if you want narration - the app finds it automatically (see Requirements).

The `.exe` keeps its settings and library next to itself, so move those files along with it. If you move it after turning on automatic library checks or scheduled Patreon checks, press **Save** (Library tab) / **Save & Schedule** (each Patreon book) again so Windows runs the new location. The `.exe` contains its own copy of the Python packages - after `pip install -U ...` (see Troubleshooting), rebuild it to pick up the update.

## How It Works
- **Fetching**: pages are requested through `curl_cffi`, which presents a real Chrome browser's connection fingerprint - RoyalRoad's Cloudflare protection blocks plain Python requests with HTTP 403. There's a short random pause between chapters to stay polite.
- **Sanitizing filenames**: fiction and chapter titles are turned into valid Windows file/folder names (separators and reserved characters removed, length capped); existing download folders from older versions keep being used.
- **Resuming/avoiding duplicates**: chapters are identified by RoyalRoad's chapter number (not their title or link) in a manifest file that's written atomically, so renamed chapters aren't re-downloaded, interrupted runs pick up where they left off, and a crash can't corrupt it.
- **Paywalled/removed chapters**: chapters whose content looks too short (a common sign of a patron-only or removed chapter) are skipped and recorded, then re-checked after 3 days.
- **EPUB creation**: all downloaded chapters are assembled into a single EPUB with a table of contents, cover, and metadata; the book is rebuilt each run from the cached chapters plus any newly downloaded ones.
- **Narration**: each chapter is split into pieces (sized so short chapters still run in parallel) that Microsoft's Edge text-to-speech narrates three at a time, two chapters at once; if Microsoft starts rate-limiting, it drops to one chapter at a time and retries. The pieces are joined into one MP3 per chapter; if joining fails, complete leftover pieces are reused next time instead of narrating again.
- **Audiobook creation**: each chapter's MP3 is converted once to AAC (64 kbps, FFmpeg's fast encoder - the narration itself is 48 kbps) and cached; the `.m4b` is then stitched together without re-encoding, with chapter markers, title/author tags and the cover. A fingerprint of each part's chapters is stored, so unchanged parts aren't rebuilt. Each build writes to a temporary file first, so a failure never destroys the previous audiobook.
- **Library tracking**: `library.json` (or a path you choose) stores the fictions you track plus what was learned on the last download/check (title, cover, chapter counts). Checking re-runs the resumable download for each one, so only new chapters are fetched. Automatic checks are a Windows scheduled task (`RoyalRoadScraper\Library_Check`) that runs the app with `--check-library-scheduled`; a marker file stops it and the app from downloading at the same time.

## Troubleshooting
- **"Blocked by RoyalRoad's Cloudflare protection (HTTP 403)"**: wait a few minutes and try again. If it keeps happening, Cloudflare has probably changed something - run `pip install -U curl_cffi` (and rebuild the `.exe`).
- **Narration fails with HTTP 403 from Microsoft**: `edge-tts` is out of date - run `pip install -U edge-tts` (and rebuild the `.exe`), and check your PC's clock is correct.
- **"FFmpeg not found"**: install it (`winget install Gyan.FFmpeg`) and restart the app, or set the FFmpeg folder on the Audio tab. Downloads still work without it.
- **No desktop notifications**: Windows' Do Not Disturb / Focus is probably on. Use **Test sounds and notification** on the Notifications tab to check.
- **Automatic library checks don't seem to run**: they only run while you're logged in to Windows, and `library_schedule.log` next to the app shows what each check did. If you moved the app, press **Save** under Automatic checks again.
- **Something failed in a long run**: use **Retry** (it appears after a run with problems), or simply run the same fiction again - finished chapters are skipped.

## Notes
- The script assumes that the RoyalRoad fiction's structure follows the standard format; if RoyalRoad changes its page layout, parsing may need to be updated.
- Make sure you have permission to download and use the content from RoyalRoad according to their terms of service.
