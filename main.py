import os
import re
import json
import html
import time
import random
import shutil
import threading
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup
from ebooklib import epub

# RoyalRoad sits behind Cloudflare, which rejects plain `requests` calls based on
# their TLS fingerprint (HTTP 403 "Just a moment..."). curl_cffi presents a real
# Chrome fingerprint, the same approach patreon.py uses. Plain requests remains
# a fallback for environments where curl_cffi isn't installed.
try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

base_url = "https://www.royalroad.com"
OUTPUT_FORMAT = "text"  # Options: "epub", "text"

REQUEST_TIMEOUT = 15  # seconds, per request
MAX_RETRIES = 4
RETRY_BACKOFF_BASE = 2  # seconds; grows exponentially per attempt
MIN_CHAPTER_CONTENT_LENGTH = 50  # heuristic: shorter than this looks paywalled/removed

MANIFEST_FILENAME = ".manifest.json"
CACHE_DIRNAME = ".chapter_cache"
META_KEY = "__meta__"  # reserved manifest key for book-level metadata (not a chapter)

LOCKED_RECHECK_DAYS = 3  # re-check chapters marked inaccessible after this long
MAX_CONSECUTIVE_FAILURES = 3  # give up on a fiction after this many chapter fetches fail in a row
BOOK_NAME_MAX_LENGTH = 120
CHAPTER_NAME_MAX_LENGTH = 80

_WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}

# fiction = input("Enter RoyalRoad URL: ")

def sanitize_filename(name, max_length=BOOK_NAME_MAX_LENGTH, fallback="Untitled"):
    """Make `name` safe as a single Windows/macOS/Linux file or folder name:
    no path separators or reserved characters, no trailing dots/spaces, not a
    reserved device name (CON, NUL, ...), and capped in length so deep paths
    stay under Windows' 260-character limit."""
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '', str(name or ""))
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    if len(name) > max_length:
        name = name[:max_length].rstrip(". ")
    if not name:
        name = fallback
    if name.split(".")[0].upper() in _WINDOWS_RESERVED_NAMES:
        name = "_" + name
    return name


def _legacy_sanitize_filename(name):
    """The old sanitizer, kept only so existing download folders are still found."""
    return re.sub(r'[:*?"<>|]', '', name)


def load_manifest(output_directory):
    manifest_path = os.path.join(output_directory, MANIFEST_FILENAME)
    if not os.path.exists(manifest_path):
        return {}
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        pass
    # Unreadable (e.g. truncated by a crash in an older version). Keep a copy
    # instead of silently overwriting it, then start fresh.
    try:
        os.replace(manifest_path, manifest_path + f".corrupt-{int(time.time())}")
    except OSError:
        pass
    return {}


def _atomic_write_text(path, text):
    """Write to a temp file then swap it in, so a crash or power cut mid-write
    can never leave a half-written file behind."""
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(5):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError:
            # Windows: antivirus/indexer may briefly hold the target open.
            if attempt == 4:
                raise
            time.sleep(0.2 * (attempt + 1))


# Guards every manifest change + save: chapters are downloaded on one thread
# while narration runs on another, and both update the same manifest.
MANIFEST_LOCK = threading.RLock()


def save_manifest(output_directory, manifest):
    manifest_path = os.path.join(output_directory, MANIFEST_FILENAME)
    with MANIFEST_LOCK:
        _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False))


def _sleep(seconds, stop_event=None):
    """Sleep that wakes up immediately when the user presses Stop.
    Returns True if it was interrupted by the stop event."""
    if stop_event is None:
        time.sleep(seconds)
        return False
    return stop_event.wait(seconds)


_thread_local = threading.local()

# Exceptions meaning the request itself failed (DNS, timeout, connection reset...).
_NETWORK_ERRORS = (requests.RequestException,)
if cffi_requests is not None:
    try:
        from curl_cffi.requests.errors import RequestsError as _CffiRequestsError
        _NETWORK_ERRORS += (_CffiRequestsError,)
    except ImportError:
        pass
    try:
        from curl_cffi import CurlError as _CurlError
        _NETWORK_ERRORS += (_CurlError,)
    except ImportError:
        pass


def _get_session():
    """One HTTP session per thread (curl sessions aren't thread-safe; the GUI
    fetches from background threads), reused so cookies and connections persist
    across chapter requests."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        if cffi_requests is not None:
            session = cffi_requests.Session(impersonate="chrome")
        else:
            session = requests.Session()
        _thread_local.session = session
    return session


def _http_get(url, headers, timeout):
    if cffi_requests is not None:
        # curl_cffi sends Chrome's own matching headers; a hardcoded User-Agent
        # that disagrees with the TLS fingerprint would look suspicious.
        extra = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent"}
        return _get_session().get(url, headers=extra or None, timeout=timeout)
    return _get_session().get(url, headers=headers, timeout=timeout)


STOPPED_ERROR = "Stopped by user"


def fetch_with_retry(url, headers, log, max_retries=MAX_RETRIES, timeout=REQUEST_TIMEOUT, stop_event=None):
    """GET a URL with a timeout, retrying on network errors and transient HTTP statuses.

    Returns (response, error_message). response is None if every attempt failed
    (or the stop event fired - error is then STOPPED_ERROR); otherwise it's the
    last response received (which may still be a non-200, non-retryable status
    like 404 that the caller should handle).
    """
    last_error = None
    for attempt in range(1, max_retries + 1):
        if stop_event is not None and stop_event.is_set():
            return None, STOPPED_ERROR
        try:
            response = _http_get(url, headers, timeout)
        except _NETWORK_ERRORS as e:
            last_error = str(e) or e.__class__.__name__
            if attempt < max_retries:
                delay = RETRY_BACKOFF_BASE ** attempt
                log(f"  Network error ({last_error}). Retrying in {delay}s... (attempt {attempt}/{max_retries})")
                if _sleep(delay, stop_event):
                    return None, STOPPED_ERROR
                continue
            return None, last_error

        if response.status_code == 200:
            return response, None

        if response.status_code in (429, 500, 502, 503, 504):
            last_error = f"HTTP {response.status_code}"
            if attempt < max_retries:
                retry_after = response.headers.get("Retry-After")
                delay = None
                if retry_after:
                    try:
                        delay = min(float(retry_after), 120)
                    except ValueError:
                        delay = None
                if delay is None:
                    delay = RETRY_BACKOFF_BASE ** attempt
                log(f"  Got {last_error}. Retrying in {delay:.0f}s... (attempt {attempt}/{max_retries})")
                if _sleep(delay, stop_event):
                    return None, STOPPED_ERROR
                continue
            return None, last_error

        # Non-retryable status (e.g. 404) - hand it back to the caller as-is
        return response, None

    return None, last_error


def describe_http_failure(response):
    """A human-readable explanation for a non-200 fiction-page response."""
    if response.status_code == 404:
        return "Fiction not found (HTTP 404). It may have been removed, or the URL is wrong."
    if response.status_code in (403, 503):
        server = (response.headers.get("server") or "").lower()
        if "cloudflare" in server or "Just a moment" in response.text[:2000]:
            hint = ("Install curl_cffi ('pip install -r requirements.txt') and try again."
                    if cffi_requests is None else
                    "Wait a few minutes and try again; if it persists, run 'pip install -U curl_cffi'.")
            return ("RoyalRoad's Cloudflare protection rejected the request (HTTP "
                    f"{response.status_code}). {hint}")
    return f"Error accessing URL: HTTP {response.status_code}"


FICTION_PATH_RE = re.compile(r"^/fiction/(\d+)(?:/([^/?#]+))?")


def normalize_fiction_url(url):
    """Turn whatever the user pasted into a canonical RoyalRoad fiction URL.

    Accepts a missing scheme ("royalroad.com/fiction/123"), no "www", stray
    whitespace/quotes/<>, query strings, a bare fiction id, and chapter URLs
    (mapped to their fiction). Raises ValueError with a readable message if it
    isn't a RoyalRoad fiction URL at all."""
    original = (url or "").strip()
    text = original.strip("<>\"'").strip()
    if not text:
        raise ValueError("No URL given. Paste a RoyalRoad fiction URL first.")
    if text.isdigit():
        return f"{base_url}/fiction/{text}"
    if "://" not in text:
        text = "https://" + text.lstrip("/")

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if host not in ("royalroad.com", "www.royalroad.com"):
        raise ValueError(f"'{original}' isn't a RoyalRoad URL (expected royalroad.com/fiction/...).")

    match = FICTION_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError(f"'{original}' isn't a fiction page. Use a link like "
                         "https://www.royalroad.com/fiction/12345/story-name")

    fiction_id, slug = match.groups()
    if slug and slug != "chapter":
        return f"{base_url}/fiction/{fiction_id}/{slug}"
    return f"{base_url}/fiction/{fiction_id}"


def _extract_chapter_tags(soup):
    """Return the ordered list of chapter <a> tags from a fiction page's chapter
    table, or None if the table itself couldn't be found."""
    table_of_content = soup.find("table", id="chapters")
    if not table_of_content:
        return None

    tags = []
    for td in table_of_content.find_all("td"):
        a_tag = td.find("a")
        if a_tag and not a_tag.find('time'):
            tags.append(a_tag)
    return tags


_BLOCK_TAGS = ["p", "div", "blockquote", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "hr", "pre", "table"]
_CHAPTER_NUM_RE = re.compile(r"/chapter/(\d+)")


def chapter_number_from_href(href):
    """RoyalRoad's numeric chapter id from a chapter link, which (unlike the
    slug parts of the link) never changes when an author renames things."""
    match = _CHAPTER_NUM_RE.search(href or "")
    return match.group(1) if match else None


def extract_paragraphs(content_div):
    """Return the chapter's paragraphs as <p> tags (keeping inline formatting
    like bold/italics where possible).

    Most chapters wrap every paragraph in <p>, but some authors' text sits in
    <div>s or is separated only by <br>. If <p> tags don't account for nearly
    all of the text, the content is re-split on block elements and line breaks
    instead, so no text is silently dropped."""
    for junk in content_div.find_all(["script", "style", "noscript"]):
        junk.decompose()

    # Only innermost <p>s, so nested ones aren't counted twice.
    p_tags = [p for p in content_div.find_all("p")
              if not p.find("p") and (p.get_text(strip=True) or p.find("img"))]
    p_text_len = sum(len(p.get_text(strip=True)) for p in p_tags)
    total_text_len = len(content_div.get_text(strip=True))
    if p_tags and p_text_len >= 0.9 * total_text_len:
        return p_tags

    # Fallback: turn line breaks/block boundaries into newlines and split on them.
    soup = BeautifulSoup("", "html.parser")
    for br in content_div.find_all("br"):
        br.replace_with("\n")
    for block in content_div.find_all(_BLOCK_TAGS):
        block.insert_before("\n")
        block.insert_after("\n")

    paragraphs = []
    for line in content_div.get_text().split("\n"):
        line = line.strip()
        if line:
            p = soup.new_tag("p")
            p.string = line
            paragraphs.append(p)
    return paragraphs


def fetch_chapter_list(fiction_url, headers=None, log=None):
    """Fetch just a fiction's chapter list (title + URL), without downloading any
    chapter content. Used to let a caller (e.g. the GUI) offer a chapter picker
    before starting a real download. Raises RuntimeError on failure."""
    if headers is None:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
        }
    if log is None:
        log = lambda *args, **kwargs: None

    try:
        fiction_url = normalize_fiction_url(fiction_url)
    except ValueError as e:
        raise RuntimeError(str(e))

    response, error = fetch_with_retry(fiction_url, headers, log)
    if response is None:
        raise RuntimeError(f"Connection error: {error}")
    if response.status_code != 200:
        raise RuntimeError(describe_http_failure(response))

    soup = BeautifulSoup(response.content, "html.parser")
    chapter_tags = _extract_chapter_tags(soup)
    if chapter_tags is None:
        raise RuntimeError("Could not find the chapter list on that page. Check that the URL is a fiction's main page.")
    if not chapter_tags:
        raise RuntimeError("This fiction has no chapters listed.")

    return [
        {"index": i, "title": a_tag.get_text().strip(), "href": a_tag.get("href")}
        for i, a_tag in enumerate(chapter_tags)
    ]


def extract_fiction_metadata(soup):
    """Best-effort extraction of cover image URL, description and author from
    the fiction page. Falls back to None for anything it can't find, since
    RoyalRoad's markup isn't guaranteed to stay stable."""
    def meta_content(attrs):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            return tag["content"].strip()
        return None

    cover_url = meta_content({"property": "og:image"})
    description = meta_content({"property": "og:description"}) or meta_content({"name": "description"})

    author = None
    author_span = soup.find("span", attrs={"property": "name"})
    if author_span:
        author = author_span.get_text().strip()
    if not author:
        author_tag = soup.find("h4", class_="font-white")
        if author_tag:
            text = author_tag.get_text().strip()
            author = text[3:].strip() if text.lower().startswith("by ") else text

    return {"cover_url": cover_url, "description": description, "author": author}


def build_combined_epub(output_directory, cache_dir, safe_book_name, book_name, manifest,
                         author=None, description=None, cover_path=None):
    """(Re)assemble the single fiction-wide EPUB from every cached 'ok' chapter."""
    ok_entries = [
        (entry["order"], entry["file"], entry["title"])
        for key, entry in manifest.items()
        if key != META_KEY and entry.get("status") == "ok" and entry.get("file")
    ]
    ok_entries.sort(key=lambda item: item[0])

    if not ok_entries:
        return None

    book = epub.EpubBook()
    book.set_identifier(safe_book_name)
    book.set_title(book_name)
    book.set_language("en")

    if author:
        book.add_author(author)
    if description:
        book.add_metadata("DC", "description", description)

    spine = []
    if cover_path and os.path.exists(cover_path):
        with open(cover_path, "rb") as f:
            book.set_cover(os.path.basename(cover_path), f.read())
        spine.append("cover")

    spine.append("nav")
    toc = []
    for order, cache_filename, title in ok_entries:
        cache_path = os.path.join(cache_dir, cache_filename)
        if not os.path.exists(cache_path):
            continue
        with open(cache_path, "r", encoding="utf-8") as f:
            content_html = f.read()

        chapter_item = epub.EpubHtml(title=title, file_name=f"chap_{order + 1:04d}.xhtml", lang="en")
        chapter_item.content = f"<h1>{html.escape(title)}</h1>{content_html}"
        book.add_item(chapter_item)
        spine.append(chapter_item)
        toc.append(chapter_item)

    book.toc = toc
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = spine

    epub_path = os.path.join(output_directory, f"{safe_book_name}.epub")
    epub.write_epub(epub_path, book, {})
    return epub_path


BOOK_STYLES = ("whole", "chapters", "both")  # one combined book / one file per chapter / both
CHAPTERS_DIRNAME = "Chapters"


def _chapter_stem(order, title):
    """'0031 - 30. Lost in Deep Water 1-8' - sorts in reading order everywhere."""
    clean = sanitize_filename(str(title).replace("/", "-").replace("\\", "-"),
                              max_length=CHAPTER_NAME_MAX_LENGTH, fallback="Chapter")
    return f"{order + 1:04d} - {clean}"


def build_chapter_epubs(output_directory, cache_dir, safe_book_name, book_name, manifest, log,
                        author=None, cover_path=None):
    """One small EPUB per chapter in <book>/Chapters, for reading chapter by
    chapter (e.g. synced to a phone). Each is tagged as part of a series
    (calibre:series / series_index) so readers group and order them. Only
    chapters without one yet are built. Returns how many were made."""
    out_dir = os.path.join(output_directory, CHAPTERS_DIRNAME)
    os.makedirs(out_dir, exist_ok=True)
    with MANIFEST_LOCK:
        entries = sorted(((k, dict(e)) for k, e in manifest.items()
                          if k != META_KEY and e.get("status") == "ok" and e.get("file", "").endswith(".html")),
                         key=lambda item: item[1]["order"])
    cover_bytes = None
    if cover_path and os.path.exists(cover_path):
        with open(cover_path, "rb") as f:
            cover_bytes = f.read()

    made = 0
    for key, entry in entries:
        name = _chapter_stem(entry["order"], entry["title"]) + ".epub"
        path = os.path.join(out_dir, name)
        if entry.get("chapter_epub") == name and os.path.exists(path):
            continue
        cache_path = os.path.join(cache_dir, entry["file"])
        if not os.path.exists(cache_path):
            continue
        with open(cache_path, "r", encoding="utf-8") as f:
            content_html = f.read()

        number = entry["order"] + 1
        book = epub.EpubBook()
        book.set_identifier(f"{safe_book_name}-chapter-{number:04d}")
        book.set_title(f"{book_name} - {entry['title']}")
        book.set_language("en")
        if author:
            book.add_author(author)
        book.add_metadata(None, "meta", "", {"name": "calibre:series", "content": book_name})
        book.add_metadata(None, "meta", "", {"name": "calibre:series_index", "content": str(number)})
        spine = []
        if cover_bytes:
            book.set_cover(os.path.basename(cover_path), cover_bytes)
            spine.append("cover")
        chapter_item = epub.EpubHtml(title=entry["title"], file_name="chapter.xhtml", lang="en")
        chapter_item.content = f"<h1>{html.escape(entry['title'])}</h1>{content_html}"
        book.add_item(chapter_item)
        spine.append(chapter_item)
        book.toc = [chapter_item]
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.spine = spine
        epub.write_epub(path, book, {})

        with MANIFEST_LOCK:
            if key in manifest:
                manifest[key]["chapter_epub"] = name
        made += 1
    if made:
        with MANIFEST_LOCK:
            save_manifest(output_directory, manifest)
        log(f"Saved {made} chapter EPUB(s) in {out_dir}", None)
    return made


def tag_chapter_mp3s(output_directory, book_name, manifest, log, author=None, cover_path=None, stop_event=None):
    """Give every chapter MP3 the book's cover art and tags (chapter title,
    book as album, author as artist, chapter number as track), so each
    chapter shows the cover and sorts correctly on a phone. Only MP3s whose
    tags are missing or out of date are touched (in parallel; audio is copied,
    not re-encoded). Returns how many were tagged."""
    import secondary
    from concurrent.futures import ThreadPoolExecutor

    cover_sig = str(os.path.getsize(cover_path)) if cover_path and os.path.exists(cover_path) else "none"
    with MANIFEST_LOCK:
        todo = []
        for key, entry in manifest.items():
            if key == META_KEY or entry.get("status") != "ok" or not entry.get("audio_file"):
                continue
            mp3 = os.path.join(output_directory, entry["audio_file"])
            signature = f"{cover_sig}|{entry.get('title')}|{book_name}|{author}|{entry.get('order')}"
            if os.path.exists(mp3) and entry.get("mp3_tags") != signature:
                todo.append((key, mp3, entry.get("title"), str(entry.get("order", 0) + 1), signature))
    if not todo:
        return 0

    log(f"Adding the cover and tags to {len(todo)} chapter MP3(s)...", None)

    def tag(item):
        key, mp3, title, track, signature = item
        if stop_event is not None and stop_event.is_set():
            return key, None
        ok = secondary.tag_mp3(mp3, title=title, album=book_name, artist=author, track=track, cover_path=cover_path)
        return key, signature if ok else None

    with ThreadPoolExecutor(max_workers=max(1, min(8, (os.cpu_count() or 2) - 1))) as pool:
        results = list(pool.map(tag, todo))
    tagged = 0
    with MANIFEST_LOCK:
        for key, signature in results:
            if signature and key in manifest:
                manifest[key]["mp3_tags"] = signature
                tagged += 1
        save_manifest(output_directory, manifest)
    if tagged < len(todo) and not (stop_event is not None and stop_event.is_set()):
        log(f"  {len(todo) - tagged} chapter MP3(s) couldn't be tagged: {secondary.last_error}", None)
    return tagged


def _copy_if_changed(source, destination):
    """Copy unless an identical-looking file is already there. Returns True if copied."""
    if os.path.exists(destination):
        src, dst = os.stat(source), os.stat(destination)
        if src.st_size == dst.st_size and src.st_mtime <= dst.st_mtime + 2:
            return False
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    temp = destination + ".copying"
    shutil.copy2(source, temp)
    os.replace(temp, destination)
    return True


def export_book(output_directory, export_dir, safe_book_name, manifest, output_format, book_style, log,
                audio_only=False):
    """Copy the finished files (no progress/cache files) into
    <export_dir>/<book name>/ - e.g. a Filen/Dropbox/OneDrive sync folder.
    Whole-book files go in the book folder, chapter files in its Chapters
    subfolder. With audio_only, only the .m4b audiobook (whole book) and the
    chapter .mp3s are copied - no .txt/.epub. Only new or changed files are
    copied, so a sync app only uploads what's new. Returns the number copied."""
    if not export_dir:
        return 0
    if audio_only and output_format != "text":
        log("Note: 'copy audio only' is on, but EPUB downloads have no audio - nothing copied. "
            "Use the Text (+ audio) format to make audio.", None)
        return 0
    destination = os.path.join(export_dir, safe_book_name)
    files = []  # (source, destination)
    if book_style in ("whole", "both"):
        whole = [f"{safe_book_name}.epub"] if output_format == "epub" else [f"{safe_book_name}.txt"]
        if audio_only:
            whole = []
        if output_format == "text":
            pattern = re.compile(re.escape(safe_book_name) + r"( - Part \d+)?\.m4b$")
            whole += [n for n in os.listdir(output_directory) if pattern.fullmatch(n)]
        files += [(os.path.join(output_directory, n), os.path.join(destination, n)) for n in whole]
    if book_style in ("chapters", "both"):
        with MANIFEST_LOCK:
            entries = [dict(e) for k, e in manifest.items() if k != META_KEY and e.get("status") == "ok"]
        for entry in entries:
            if output_format == "epub":
                names = [(os.path.join(CHAPTERS_DIRNAME, entry["chapter_epub"]), entry["chapter_epub"])] \
                    if entry.get("chapter_epub") else []
            else:
                names = [] if audio_only else [(entry["file"], entry["file"])]
                if entry.get("audio_file"):
                    names.append((entry["audio_file"], entry["audio_file"]))
            files += [(os.path.join(output_directory, src), os.path.join(destination, CHAPTERS_DIRNAME, dst))
                      for src, dst in names]

    copied = 0
    for source, target in files:
        if os.path.exists(source):
            try:
                copied += _copy_if_changed(source, target)
            except OSError as e:
                log(f"Warning: couldn't copy {os.path.basename(source)} to {destination}: {e}", None)
    if copied:
        log(f"Copied {copied} new/updated file(s) to {destination}", None)
    return copied


def build_combined_text(output_directory, safe_book_name, book_name, manifest):
    """(Re)assemble a single full-novel .txt file from every downloaded chapter."""
    ok_entries = [
        (entry["order"], entry["file"], entry["title"])
        for key, entry in manifest.items()
        if key != META_KEY and entry.get("status") == "ok" and entry.get("file")
    ]
    ok_entries.sort(key=lambda item: item[0])

    if not ok_entries:
        return None

    combined_path = os.path.join(output_directory, f"{safe_book_name}.txt")
    with open(combined_path, "w", encoding="utf-8") as out_f:
        out_f.write(f"{book_name}\n\n")
        for _, filename, _title in ok_entries:
            chapter_path = os.path.join(output_directory, filename)
            if not os.path.exists(chapter_path):
                continue
            with open(chapter_path, "r", encoding="utf-8") as in_f:
                out_f.write(in_f.read())
            out_f.write("\n\n\n")
    return combined_path


def build_epub_from_text(output_directory, safe_book_name, book_name, manifest, author=None):
    """Build an EPUB from text-mode chapter files (title line, then paragraphs
    separated by blank lines), for when chapters were downloaded as text for narration."""
    ok_entries = sorted(
        (entry["order"], entry["file"], entry["title"])
        for key, entry in manifest.items()
        if key != META_KEY and entry.get("status") == "ok" and entry.get("file", "").endswith(".txt")
    )
    if not ok_entries:
        return None

    book = epub.EpubBook()
    book.set_identifier(safe_book_name)
    book.set_title(book_name)
    book.set_language("en")
    if author:
        book.add_author(author)

    toc = []
    for number, (_order, filename, title) in enumerate(ok_entries, start=1):
        chapter_path = os.path.join(output_directory, filename)
        if not os.path.exists(chapter_path):
            continue
        with open(chapter_path, "r", encoding="utf-8") as f:
            paragraphs = f.read().split("\n\n")[1:]  # first block is the title line
        body = "".join(f"<p>{html.escape(p.strip())}</p>" for p in paragraphs if p.strip())
        chapter_item = epub.EpubHtml(title=title, file_name=f"chap_{number:04d}.xhtml", lang="en")
        chapter_item.content = f"<h1>{html.escape(title)}</h1>{body}"
        book.add_item(chapter_item)
        toc.append(chapter_item)

    book.toc = toc
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav"] + toc

    epub_path = os.path.join(output_directory, f"{safe_book_name}.epub")
    epub.write_epub(epub_path, book, {})
    return epub_path


def _fetch_and_cache_cover(cover_url, output_directory, headers, log, meta_entry):
    """Download the fiction's cover image once and cache it in the output dir."""
    cached_name = meta_entry.get("cover_file")
    if cached_name:
        cached_path = os.path.join(output_directory, cached_name)
        if os.path.exists(cached_path):
            return cached_path

    response, error = fetch_with_retry(cover_url, headers, log, max_retries=2)
    if response is None or response.status_code != 200:
        log(f"Warning: could not download cover image ({error or response.status_code}).")
        return None

    ext = os.path.splitext(cover_url.split("?")[0])[1]
    if not ext or len(ext) > 5:
        ext = ".jpg"
    cover_filename = f"cover{ext}"
    cover_path = os.path.join(output_directory, cover_filename)
    with open(cover_path, "wb") as f:
        f.write(response.content)
    meta_entry["cover_file"] = cover_filename
    return cover_path


def resolve_start_index(chapter_rows, start_from, base_url):
    """Resolve `start_from` (a 1-based chapter number, or a chapter URL/path) to
    a 0-based index into chapter_rows. Returns (index, matched); matched is
    False when a URL was given but none of the chapters matched it (index
    falls back to 0, i.e. a full download, in that case)."""
    if not start_from and start_from != 0:
        return 0, True

    text = str(start_from).strip()
    if text.isdigit():
        index = max(0, int(text) - 1)
        return (min(index, len(chapter_rows) - 1) if chapter_rows else 0), True

    normalized = text
    if normalized.startswith(base_url):
        normalized = normalized[len(base_url):]

    for i, a_tag in enumerate(chapter_rows):
        href = a_tag.get("href")
        if href and (href == normalized or text.endswith(href)):
            return i, True

    return 0, False


def prepare_tts(log, tts_voice=None, tts_rate=None, tts_pitch=None, ffmpeg_dir=None):
    """Check FFmpeg is usable and fill in narration defaults. Returns
    (voice, rate, pitch), or None (after logging why) if FFmpeg is missing.
    secondary is imported lazily so scrape-only runs don't need edge-tts."""
    import secondary
    if ffmpeg_dir:
        secondary.set_ffmpeg_dir(ffmpeg_dir)
    if not secondary.check_ffmpeg_availability():
        log(
            "WARNING: FFmpeg (and ffprobe) not found, so audio narration is skipped - the text is still "
            "downloaded. To get audio, install FFmpeg (e.g. 'winget install Gyan.FFmpeg') or point at the "
            "folder containing ffmpeg.exe via the GUI's 'FFmpeg folder' field (or --ffmpeg-dir), then run "
            "it again: already-downloaded chapters get their audio added without re-downloading."
        )
        return None
    return tts_voice or secondary.DEFAULT_VOICE, tts_rate or "+0%", tts_pitch or "+0Hz"


def prepare_book_directory(book_name, base_output_path=None):
    """Return (safe_book_name, output_directory), creating the directory."""
    base = base_output_path or ""
    safe_book_name = sanitize_filename(book_name)

    # Folders made by older versions used a looser sanitizer; keep using one if
    # it already exists (and is a single, plain folder) so nothing re-downloads.
    legacy_name = _legacy_sanitize_filename(book_name)
    if (legacy_name != safe_book_name and legacy_name and not re.search(r"[/\\]", legacy_name)
            and legacy_name == legacy_name.rstrip(". ")
            and os.path.isdir(os.path.join(base, legacy_name))):
        safe_book_name = legacy_name

    output_directory = os.path.join(base, safe_book_name) if base else safe_book_name
    os.makedirs(output_directory, exist_ok=True)
    return safe_book_name, output_directory


def chapter_file_exists(output_directory, cache_dir, output_format, entry):
    """True if a manifest entry is 'ok' and its text/cache file is still on disk."""
    if not entry or entry.get("status") != "ok" or not entry.get("file"):
        return False
    check_dir = cache_dir if output_format == "epub" else output_directory
    return os.path.exists(os.path.join(check_dir, entry["file"]))


def save_chapter(output_directory, cache_dir, output_format, manifest, chapter_id, order,
                 file_prefix, chapter_title_raw, p_tags, log, progress=None):
    """Write one chapter's paragraphs as a .txt file (text mode) or an HTML
    fragment in the cache (epub mode), and record it in the manifest."""
    chapter_title = sanitize_filename(
        chapter_title_raw.replace("/", "-").replace("\\", "-"),
        max_length=CHAPTER_NAME_MAX_LENGTH, fallback="Chapter",
    ).replace(" ", "_")

    if output_format == "text":
        plain_text = "\n\n".join(p.get_text() for p in p_tags).strip()
        filename = f"{file_prefix}_{chapter_title}.txt"
        with open(os.path.join(output_directory, filename), "w", encoding="utf-8") as f:
            f.write(f"{chapter_title_raw}\n\n")
            f.write(plain_text)
        log(f"Saved '{chapter_title_raw}'", progress)
    else:  # epub - cache the chapter, the full book is assembled afterwards
        filename = f"{file_prefix}_{chapter_title}.html"
        with open(os.path.join(cache_dir, filename), "w", encoding="utf-8") as f:
            f.write("".join(str(p) for p in p_tags))
        log(f"Cached '{chapter_title_raw}' for EPUB assembly", progress)

    with MANIFEST_LOCK:
        manifest[chapter_id] = {"status": "ok", "file": filename, "title": chapter_title_raw, "order": order}
        save_manifest(output_directory, manifest)


def chapter_needs_audio(output_directory, manifest, chapter_id):
    """True if a downloaded text chapter has no narration on disk yet."""
    with MANIFEST_LOCK:
        entry = manifest.get(chapter_id)
        if not entry or entry.get("status") != "ok" or not entry.get("file", "").endswith(".txt"):
            return False
        audio_filename = entry.get("audio_file")
    return not (audio_filename and os.path.exists(os.path.join(output_directory, audio_filename)))


AUDIO_STOPPED = "stopped"


def ensure_chapter_audio(output_directory, manifest, chapter_id, tts_voice, tts_rate, tts_pitch, log, progress=None,
                         stop_event=None):
    """Generate narration for a downloaded chapter if it doesn't have any yet -
    independent of whether the text was just downloaded or already existed from
    an earlier run, so enabling TTS later still backfills older chapters.

    Returns "made", "skipped" (nothing to do), AUDIO_STOPPED (Stop was pressed
    mid-way - not a failure), or the failure reason."""
    if not chapter_needs_audio(output_directory, manifest, chapter_id):
        return "skipped"
    with MANIFEST_LOCK:
        entry = dict(manifest[chapter_id])

    log(f"  narrating '{entry.get('title', '')}'...", progress)
    try:
        import secondary
        txt_path = os.path.join(output_directory, entry["file"])
        mp3_path = secondary.convert_text_file_to_audio(txt_path, voice=tts_voice, rate=tts_rate, pitch=tts_pitch,
                                                        stop_event=stop_event)
        if not mp3_path and stop_event is not None and stop_event.is_set():
            log(f"  narration of '{entry.get('title', '')}' stopped - it'll be redone next run", progress)
            return AUDIO_STOPPED
        if mp3_path:
            duration_ms = secondary._probe_duration_ms(mp3_path)
            with MANIFEST_LOCK:
                current = manifest.get(chapter_id, entry)
                current["audio_file"] = os.path.basename(mp3_path)
                current.pop("mp3_tags", None)  # new audio has no cover/tags yet
                if duration_ms:
                    current["audio_ms"] = duration_ms
                manifest[chapter_id] = current
                save_manifest(output_directory, manifest)
            log(f"  audio saved for '{entry.get('title', '')}'", progress)
            return "made"
        reason = getattr(secondary, "last_error", None) or "unknown error"
        log(f"  Audio generation failed: {reason} The text is saved; audio will be retried on the next run.", progress)
        return reason
    except Exception as e:
        log(f"  Audio failed: {e}", progress)
        return str(e) or e.__class__.__name__


def _split_into_parts(durations_ms, split_hours):
    """Group chapter indexes into consecutive parts of at most `split_hours`
    each (a single chapter longer than that still gets its own part)."""
    if not split_hours or split_hours <= 0:
        return [list(range(len(durations_ms)))]
    limit = split_hours * 3600 * 1000
    parts, current, current_ms = [], [], 0
    for i, ms in enumerate(durations_ms):
        if current and current_ms + ms > limit:
            parts.append(current)
            current, current_ms = [], 0
        current.append(i)
        current_ms += ms
    if current:
        parts.append(current)
    return parts


AUDIOBOOK_CACHE_DIRNAME = ".audiobook_cache"


def _ensure_aac_cache(output_directory, manifest, chapters, log, stop_event=None):
    """Make sure each chapter has an up-to-date AAC copy in .audiobook_cache
    (re-made only when its MP3 changed), converting missing ones in parallel.
    Returns {manifest key: (aac path, duration ms)}; chapters whose conversion
    failed (or was skipped because Stop was pressed) are left out."""
    import secondary
    from concurrent.futures import ThreadPoolExecutor

    cache_dir = os.path.join(output_directory, AUDIOBOOK_CACHE_DIRNAME)
    os.makedirs(cache_dir, exist_ok=True)
    ready, todo = {}, []
    for key, entry in chapters:
        mp3 = os.path.join(output_directory, entry["audio_file"])
        stat = os.stat(mp3)
        source_sig = f"{stat.st_size}-{int(stat.st_mtime)}"
        aac = os.path.join(cache_dir, os.path.splitext(entry["audio_file"])[0] + ".m4a")
        if entry.get("aac_sig") == source_sig and entry.get("aac_ms") and os.path.exists(aac):
            ready[key] = (aac, entry["aac_ms"])
        else:
            todo.append((key, mp3, aac, source_sig))

    if todo:
        workers = max(1, min(8, (os.cpu_count() or 2) - 1))
        log(f"Preparing {len(todo)} chapter(s) for the audiobook ({workers} at a time; only needed once per chapter)...", None)

        def convert(item):
            key, mp3, aac, source_sig = item
            if stop_event is not None and stop_event.is_set():
                return key, None, None, None  # stopping: finish the rest next time
            if not secondary.encode_chapter_aac(mp3, aac):
                return key, None, None, secondary.last_error
            return key, aac, secondary._probe_duration_ms(aac), source_sig

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(convert, todo))
        with MANIFEST_LOCK:
            for key, aac, ms, sig_or_error in results:
                if aac and ms:
                    ready[key] = (aac, ms)
                    if key in manifest:
                        manifest[key]["aac_sig"] = sig_or_error
                        manifest[key]["aac_ms"] = ms
                elif sig_or_error is not None:  # None = skipped because of Stop
                    log(f"  Couldn't prepare a chapter for the audiobook: {sig_or_error}", None)
            save_manifest(output_directory, manifest)
    return ready


def _prune_aac_cache(output_directory, chapters):
    """Delete cached AAC copies that no longer belong to any chapter."""
    cache_dir = os.path.join(output_directory, AUDIOBOOK_CACHE_DIRNAME)
    if not os.path.isdir(cache_dir):
        return
    keep = {os.path.splitext(entry["audio_file"])[0] + ".m4a" for _key, entry in chapters}
    for name in os.listdir(cache_dir):
        if name not in keep:
            try:
                os.remove(os.path.join(cache_dir, name))
            except OSError:
                pass


def build_audiobooks(output_directory, safe_book_name, book_name, manifest, log, cover_path=None,
                     split_hours=0, audio_from_order=None, done_progress=None, stop_event=None):
    """(Re)build the .m4b audiobook(s) from the chapters' MP3s: embedded title,
    author and cover, chapter markers, optionally split into parts of at most
    `split_hours`. A part whose chapters haven't changed since it was last
    built is left alone instead of being re-encoded."""
    import hashlib
    import secondary

    with MANIFEST_LOCK:
        meta = manifest.setdefault(META_KEY, {})
        entries = sorted(
            ((key, dict(entry)) for key, entry in manifest.items()
             if key != META_KEY and entry.get("status") == "ok" and entry.get("audio_file")
             and (audio_from_order is None or entry.get("order", 0) >= audio_from_order)),
            key=lambda item: item[1].get("order", 0),
        )
    chapters = [(key, e) for key, e in entries if os.path.exists(os.path.join(output_directory, e["audio_file"]))]
    if not chapters:
        return []

    # Durations are needed for chapter markers and splitting; cache them in the
    # manifest so long books aren't re-probed on every run.
    durations = []
    for key, e in chapters:
        ms = e.get("audio_ms")
        if not ms:
            ms = secondary._probe_duration_ms(os.path.join(output_directory, e["audio_file"]))
            with MANIFEST_LOCK:
                if key in manifest and ms:
                    manifest[key]["audio_ms"] = ms
        durations.append(ms or 0)

    parts = _split_into_parts(durations, split_hours)
    author = meta.get("author")
    built, wanted_names = [], set()
    signatures = dict(meta.get("audiobook_signatures", {}))

    # Work out which parts actually need (re)building first.
    plans = []
    for part_number, indexes in enumerate(parts, start=1):
        name = f"{safe_book_name}.m4b" if len(parts) == 1 else f"{safe_book_name} - Part {part_number}.m4b"
        wanted_names.add(name)
        path = os.path.join(output_directory, name)
        files = [os.path.join(output_directory, chapters[i][1]["audio_file"]) for i in indexes]
        titles = [chapters[i][1]["title"] for i in indexes]
        part_title = book_name if len(parts) == 1 else f"{book_name} - Part {part_number}"

        fingerprint = json.dumps([[os.path.basename(f), os.path.getsize(f), int(os.path.getmtime(f))] for f in files]
                                 + [titles, part_title, author, bool(cover_path and os.path.exists(cover_path))])
        signature = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()
        if signatures.get(name) == signature and os.path.exists(path):
            log(f"Audiobook already up to date: {name}", None)
            built.append(path)
            continue
        plans.append((name, path, indexes, files, titles, part_title, signature))

    # Chapters are converted to AAC once and cached, so building a part is a
    # quick copy instead of re-encoding every chapter of the book each time.
    cached = {}
    if plans:
        needed = [chapters[i] for plan in plans for i in plan[2]]
        cached = _ensure_aac_cache(output_directory, manifest, needed, log, stop_event=stop_event)
        if stop_event is not None and stop_event.is_set():
            # Don't fall back to a slow full re-encode while stopping; the
            # chapters prepared so far are kept and the rest happen next run.
            log("Stopped - the audiobook will be updated on the next run.", None)
            return built

    for name, path, indexes, files, titles, part_title, signature in plans:
        keys = [chapters[i][0] for i in indexes]
        if all(key in cached for key in keys):
            build_files = [cached[key][0] for key in keys]
            build_durations = [cached[key][1] for key in keys]
            copy_audio = True
        else:  # a chapter couldn't be cached - fall back to encoding from the MP3s
            build_files, build_durations, copy_audio = files, [durations[i] for i in indexes], False

        hours = sum(build_durations) / 3_600_000
        log(f"Assembling audiobook {name} ({len(build_files)} chapters, {hours:.1f} h)...", None)
        if secondary.build_audiobook(build_files, titles, path, title=part_title, author=author, cover_path=cover_path,
                                     album=book_name, durations_ms=build_durations, copy_audio=copy_audio):
            signatures[name] = signature
            built.append(path)
            log(f"Saved audiobook: {path}", done_progress)
        else:
            log(f"Failed to assemble audiobook {name}: {getattr(secondary, 'last_error', None) or 'see log'}", None)

    if audio_from_order is None:  # with a partial audiobook, other chapters' caches are still useful
        _prune_aac_cache(output_directory, chapters)

    # Remove outputs from a previous split setting (e.g. a single .m4b that's now in parts).
    stale_pattern = re.compile(re.escape(safe_book_name) + r"( - Part \d+)?\.m4b$")
    for existing in os.listdir(output_directory):
        if stale_pattern.fullmatch(existing) and existing not in wanted_names:
            try:
                os.remove(os.path.join(output_directory, existing))
                signatures.pop(existing, None)
                log(f"Removed outdated audiobook file: {existing}", None)
            except OSError:
                pass

    with MANIFEST_LOCK:
        manifest.setdefault(META_KEY, {})["audiobook_signatures"] = signatures
        save_manifest(output_directory, manifest)
    return built


def finalize_book(output_directory, cache_dir, safe_book_name, book_name, manifest, output_format,
                  enable_tts, log, stopped_early=False, cover_path=None, audio_from_order=None,
                  audiobook_split_hours=0, stop_event=None, book_style="whole"):
    """Assemble the finished files. book_style "whole": the combined EPUB, or
    the combined .txt plus (with TTS) the .m4b audiobook(s); "chapters": one
    EPUB per chapter (EPUB format - text chapters and their MP3s already are
    separate files) and no combined book; "both": everything.
    `audio_from_order` leaves chapters before that order out of the audiobook."""
    meta_entry = manifest.get(META_KEY, {})
    done_progress = 1.0 if not stopped_early else None
    whole = book_style in ("whole", "both")
    chapters = book_style in ("chapters", "both")
    if cover_path is None:
        cover_file = meta_entry.get("cover_file")
        candidate = os.path.join(output_directory, cover_file) if cover_file else None
        cover_path = candidate if candidate and os.path.exists(candidate) else None

    if output_format == "epub":
        if chapters:
            build_chapter_epubs(output_directory, cache_dir, safe_book_name, book_name, manifest, log,
                                author=meta_entry.get("author"), cover_path=cover_path)
        if whole:
            epub_path = build_combined_epub(
                output_directory, cache_dir, safe_book_name, book_name, manifest,
                author=meta_entry.get("author"), description=meta_entry.get("description"), cover_path=cover_path,
            )
            if epub_path:
                log(f"Saved combined EPUB: {epub_path}", done_progress)
            else:
                log("No chapters available to build an EPUB.", done_progress)
        return

    if chapters and not (stop_event is not None and stop_event.is_set()):
        # Each chapter MP3 is a file of its own here, so it gets the cover and tags.
        tag_chapter_mp3s(output_directory, book_name, manifest, log, author=meta_entry.get("author"),
                         cover_path=cover_path, stop_event=stop_event)

    if not whole:
        return  # chapter .txt/.mp3 files are already separate; no combined text or audiobook

    text_path = build_combined_text(output_directory, safe_book_name, book_name, manifest)
    if text_path:
        log(f"Saved combined text file: {text_path}", None)

    if not enable_tts:
        return
    if stop_event is not None and stop_event.is_set():
        log("Stopped - the audiobook will be updated on the next run.", None)
        return

    build_audiobooks(output_directory, safe_book_name, book_name, manifest, log, cover_path=cover_path,
                     split_hours=audiobook_split_hours, audio_from_order=audio_from_order,
                     done_progress=done_progress, stop_event=stop_event)


NARRATION_WORKERS = 2          # chapters narrated at the same time
RATE_LIMIT_RETRY_DELAY = 30    # seconds to wait before retrying a rate-limited chapter


def _is_rate_limited(reason):
    text = str(reason or "").lower()
    return "429" in text or "rate-limit" in text or "rate limit" in text


class _BackgroundNarrator:
    """Narrates chapters on worker threads while the main loop keeps
    downloading, so a book doesn't wait for audio before fetching the next
    chapter. Up to NARRATION_WORKERS chapters are narrated at once; if
    Microsoft starts rate-limiting, it drops to one at a time for the rest of
    the book and retries the affected chapter once after a pause."""

    def __init__(self, output_directory, manifest, tts, log, emit, counts, book_name, total, stop_event,
                 workers=NARRATION_WORKERS):
        import queue
        self.output_directory, self.manifest, self.tts = output_directory, manifest, tts
        self.log, self.emit, self.counts = log, emit, counts
        self.book_name, self.total, self.stop_event = book_name, total, stop_event
        self.queue = queue.Queue()
        self.pending = 0
        self.queued_chapters = 0    # distinct chapters submitted (for "Making audio: X of Y")
        self.finished_chapters = 0  # chapters done with, whatever the outcome
        self._lock = threading.Lock()
        # Adaptive limit on concurrent chapters (lowered on rate limiting).
        self._slots = threading.Condition()
        self._limit = max(1, workers)
        self._active = 0
        self.threads = [threading.Thread(target=self._run, daemon=True) for _ in range(max(1, workers))]
        for thread in self.threads:
            thread.start()

    def submit(self, chapter_id, title, number, retried=False):
        with self._lock:
            self.pending += 1
            if not retried:
                self.queued_chapters += 1
        self.queue.put((chapter_id, title, number, retried))

    def _acquire_slot(self):
        with self._slots:
            while self._active >= self._limit:
                self._slots.wait(timeout=0.5)
            self._active += 1

    def _release_slot(self):
        with self._slots:
            self._active -= 1
            self._slots.notify_all()

    def _narrate(self, chapter_id, title, number, retried):
        self._acquire_slot()
        try:
            result = ensure_chapter_audio(self.output_directory, self.manifest, chapter_id, *self.tts, self.log,
                                          stop_event=self.stop_event)
        finally:
            self._release_slot()

        if result == "made":
            with self._lock:
                self.counts["audio_made"] += 1
            self.emit("chapter_narrated", book=self.book_name, chapter=title, number=number, total=self.total)
        elif result not in ("skipped", AUDIO_STOPPED):  # stopping isn't a failure
            if _is_rate_limited(result) and not retried:
                with self._slots:
                    lowered = self._limit > 1
                    self._limit = 1
                self.log(f"  Microsoft is rate-limiting narration{' - switching to one chapter at a time' if lowered else ''}; "
                         f"retrying '{title}' in {RATE_LIMIT_RETRY_DELAY}s...")
                if not _sleep(RATE_LIMIT_RETRY_DELAY, self.stop_event):
                    self.submit(chapter_id, title, number, retried=True)
                    return True  # re-queued, not finished yet
                return False
            with self._lock:
                self.counts["audio_failed"] += 1
            self.emit("audio_failed", book=self.book_name, chapter=title, number=number,
                      total=self.total, reason=result)
        return False

    def _report_progress(self):
        with self._lock:
            done, queued = self.finished_chapters, self.queued_chapters
        self.emit("audio_progress", book=self.book_name, done=done, queued=queued)

    def _run(self):
        while True:
            item = self.queue.get()
            if item is None:
                return
            chapter_id, title, number, retried = item
            requeued = False
            try:
                if self.stop_event and self.stop_event.is_set():
                    continue  # stopping: leave the rest for the next run
                requeued = self._narrate(chapter_id, title, number, retried)
            except Exception as e:
                self.log(f"  Audio failed for '{title}': {e}")
            finally:
                with self._lock:
                    self.pending -= 1
                    if not requeued:
                        self.finished_chapters += 1
                if not (self.stop_event and self.stop_event.is_set()):
                    self._report_progress()

    def finish(self):
        """Wait for every submitted chapter (including rate-limit retries), or until Stop."""
        if self.pending and not (self.stop_event and self.stop_event.is_set()):
            self.log(f"All chapters downloaded - making audio for the remaining {self.pending} chapter(s)...")
            with self._lock:
                done, queued = self.finished_chapters, self.queued_chapters
            # Tells the app the download part is over, so it can show audio progress instead.
            self.emit("audio_phase", book=self.book_name, done=done, queued=queued)
        # A retry can be re-queued while we wait, so only send the stop
        # markers once nothing is pending any more.
        while self.pending > 0 and not (self.stop_event and self.stop_event.is_set()):
            time.sleep(0.3)
        for _ in self.threads:
            self.queue.put(None)
        for thread in self.threads:
            while thread.is_alive():
                thread.join(timeout=0.5)


def download_chapters(fiction, output_format="epub", enable_tts=False, status_callback=None,
                       base_output_path=None, stop_event=None,
                       tts_voice=None, tts_rate=None, tts_pitch=None, start_from=None, ffmpeg_dir=None,
                       retry_locked=False, event_callback=None, end_at=None, audiobook_split_hours=0,
                       book_style="whole", export_dir=None, export_audio_only=False):
    """Download one fiction. Returns True if it finished (every requested
    chapter was processed), False if it failed, was stopped, or was cut short.

    `start_from` / `end_at` (chapter number or chapter URL) limit the range.
    `event_callback(kind, **info)`, if given, receives structured progress
    events for notifications: "book_started", "chapter_saved",
    "chapter_narrated", "chapter_failed", "audio_failed" and "book_done"."""
    def log(message, progress=None):
        if status_callback:
            status_callback(message, progress)
        else:
            print(message)

    def emit(kind, **info):
        if event_callback:
            try:
                event_callback(kind, **info)
            except Exception as e:  # a notification problem must never break a download
                print(f"Event callback failed for {kind}: {e}")

    if enable_tts and output_format == "text":
        tts_settings = prepare_tts(log, tts_voice, tts_rate, tts_pitch, ffmpeg_dir)
        if tts_settings is None:
            enable_tts = False  # still download the text; audio can be backfilled later
        else:
            tts_voice, tts_rate, tts_pitch = tts_settings
    narrate = enable_tts and output_format == "text"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    }

    try:
        fiction = normalize_fiction_url(fiction)
    except ValueError as e:
        log(f"Error: {e}")
        return

    response, error = fetch_with_retry(fiction, headers, log, stop_event=stop_event)
    if response is None:
        log("Download stopped by user." if error == STOPPED_ERROR else f"Connection error: {error}")
        return
    if response.status_code != 200:
        log(f"Error: {describe_http_failure(response)}")
        return

    soup = BeautifulSoup(response.content, "html.parser")

    chapter_rows = _extract_chapter_tags(soup)
    if chapter_rows is None:
        log("Error: Could not find chapter table. Check if the URL is correct.")
        return

    book_name_tag = soup.find("h1", class_="font-white")
    book_name = book_name_tag.text.strip() if book_name_tag else "Unknown_Fiction"

    safe_book_name, output_directory = prepare_book_directory(book_name, base_output_path)

    manifest = load_manifest(output_directory)

    # Book-level metadata (author/description/cover) - fetched once and cached.
    # The cover is kept for every format: EPUBs and audiobooks embed it and the
    # library shows it.
    meta_entry = manifest.get(META_KEY, {})
    fiction_meta = extract_fiction_metadata(soup)
    if fiction_meta.get("author"):
        meta_entry["author"] = fiction_meta["author"]
    if fiction_meta.get("description"):
        meta_entry["description"] = fiction_meta["description"]
    meta_entry["url"] = fiction
    meta_entry["title"] = book_name

    cover_path = None
    if fiction_meta.get("cover_url"):
        cover_path = _fetch_and_cache_cover(fiction_meta["cover_url"], output_directory, headers, log, meta_entry)

    with MANIFEST_LOCK:
        manifest[META_KEY] = meta_entry
        save_manifest(output_directory, manifest)

    cache_dir = os.path.join(output_directory, CACHE_DIRNAME)
    if output_format == "epub":
        os.makedirs(cache_dir, exist_ok=True)

    total_chapters = len(chapter_rows)
    if total_chapters == 0:
        log("No chapters found on this page. The fiction may be empty or the page structure has changed.")
        return

    log(f"Found {total_chapters} chapters for: {book_name}")

    start_index = 0
    if start_from is not None and start_from != "":
        start_index, matched = resolve_start_index(chapter_rows, start_from, base_url)
        if not matched:
            log(f"Warning: could not find a chapter matching '{start_from}' - downloading the full fiction instead.")
            start_index = 0
        elif start_index > 0:
            log(f"Starting from chapter {start_index + 1} of {total_chapters} (skipping {start_index} earlier chapter(s)).")

    end_index = total_chapters - 1
    if end_at is not None and end_at != "":
        resolved, matched = resolve_start_index(chapter_rows, end_at, base_url)
        if not matched:
            log(f"Warning: could not find a chapter matching '{end_at}' to stop at - going to the latest chapter.")
        elif resolved < start_index:
            log(f"Warning: the end chapter ({resolved + 1}) is before the start chapter ({start_index + 1}) - "
                "going to the latest chapter instead.")
        else:
            end_index = resolved
            if end_index < total_chapters - 1:
                log(f"Stopping after chapter {end_index + 1}.")

    stopped_early = False
    consecutive_failures = 0
    counts = {"saved": 0, "failed": 0, "audio_made": 0, "audio_failed": 0}
    emit("book_started", book=book_name, total=total_chapters, start=start_index + 1, end=end_index + 1,
         folder=output_directory)

    narrator = None
    if narrate:
        narrator = _BackgroundNarrator(output_directory, manifest, (tts_voice, tts_rate, tts_pitch), log, emit,
                                       counts, book_name, total_chapters, stop_event)

    # Map RoyalRoad's numeric chapter ids to existing manifest keys, so a chapter
    # whose link changed (author renamed the fiction/chapter slug) is still
    # recognised as already downloaded instead of being fetched again.
    key_by_number = {}
    with MANIFEST_LOCK:
        for key in manifest:
            number = chapter_number_from_href(key) if key != META_KEY else None
            if number:
                key_by_number[number] = key

    try:
        for index, a_tag in enumerate(chapter_rows):
            # Check stop signal
            if stop_event and stop_event.is_set():
                log("Download stopped by user.", index / total_chapters)
                stopped_early = True
                break

            if index < start_index:
                continue
            if index > end_index:
                break

            current_progress = (index + 1) / total_chapters

            chapter_title_raw = a_tag.get_text().strip()

            href_value = a_tag.get("href")
            if not href_value:
                continue
            chapter_id = href_value

            old_key = key_by_number.get(chapter_number_from_href(href_value))
            with MANIFEST_LOCK:
                if old_key and old_key != chapter_id and old_key in manifest and chapter_id not in manifest:
                    manifest[chapter_id] = manifest.pop(old_key)
                    save_manifest(output_directory, manifest)
                existing_entry = manifest.get(chapter_id)

            if existing_entry and existing_entry.get("status") == "locked_or_empty":
                age_days = (time.time() - existing_entry.get("checked_at", 0)) / 86400
                if not retry_locked and age_days < LOCKED_RECHECK_DAYS:
                    log(f"Skipping '{chapter_title_raw}' (found inaccessible {age_days:.0f} day(s) ago - "
                        f"patron-only/removed? Re-checked automatically after {LOCKED_RECHECK_DAYS} days)", current_progress)
                    continue
                log(f"Re-checking '{chapter_title_raw}' (previously inaccessible)...", current_progress)

            # A missing cached/output file falls through and gets re-downloaded
            if chapter_file_exists(output_directory, cache_dir, output_format, existing_entry):
                log(f"Skipping '{chapter_title_raw}' (Already downloaded)", current_progress)
            else:
                full_chapter_link = base_url + href_value

                # Polite random delay between chapter requests (Stop interrupts it)
                if _sleep(random.uniform(1.0, 2.5), stop_event):
                    continue  # the stop check at the top of the loop handles it

                response, error = fetch_with_retry(full_chapter_link, headers, log, stop_event=stop_event)
                failure = None
                if response is None:
                    if error == STOPPED_ERROR:
                        continue
                    failure = error
                elif response.status_code == 404:
                    log(f"Warning: '{chapter_title_raw}' no longer exists (HTTP 404). Skipping.", current_progress)
                    consecutive_failures = 0
                    continue
                elif response.status_code != 200:
                    failure = describe_http_failure(response)
                else:
                    chapter_soup = BeautifulSoup(response.content, "html.parser")
                    chapter_content_div = chapter_soup.find("div", class_="chapter-content")
                    if not chapter_content_div:
                        failure = "could not find the chapter text on the page (page structure changed or chapter unavailable)"

                if failure:
                    consecutive_failures += 1
                    counts["failed"] += 1
                    log(f"Error fetching '{chapter_title_raw}': {failure}. Will retry on next run.", current_progress)
                    emit("chapter_failed", book=book_name, chapter=chapter_title_raw, number=index + 1,
                         total=total_chapters, reason=failure)
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        log(f"Error: {consecutive_failures} chapters in a row failed - stopping this fiction instead of "
                            "hammering the site. Chapters downloaded so far are kept; run it again later to continue.")
                        stopped_early = True
                        break
                    continue
                consecutive_failures = 0

                p_tags = extract_paragraphs(chapter_content_div)
                plain_text = "\n\n".join(p.get_text() for p in p_tags).strip()
                has_images = any(p.find("img") for p in p_tags)

                if len(plain_text) < MIN_CHAPTER_CONTENT_LENGTH and not has_images:
                    log(f"Warning: '{chapter_title_raw}' has little/no content (likely patron-only or removed). Skipping.", current_progress)
                    with MANIFEST_LOCK:
                        manifest[chapter_id] = {"status": "locked_or_empty", "title": chapter_title_raw, "order": index,
                                                "checked_at": int(time.time())}
                        save_manifest(output_directory, manifest)
                    continue

                save_chapter(output_directory, cache_dir, output_format, manifest, chapter_id, index,
                             f"{index + 1:04d}", chapter_title_raw, p_tags, log, current_progress)
                counts["saved"] += 1
                emit("chapter_saved", book=book_name, chapter=chapter_title_raw, number=index + 1,
                     total=total_chapters, narration_pending=bool(narrator))

            # New and older chapters without audio are narrated in the background.
            if narrator and chapter_needs_audio(output_directory, manifest, chapter_id):
                narrator.submit(chapter_id, chapter_title_raw, index + 1)
    finally:
        if narrator:
            narrator.finish()

    stopped_by_user = bool(stop_event and stop_event.is_set())
    if stopped_by_user:
        stopped_early = True

    finalize_book(output_directory, cache_dir, safe_book_name, book_name, manifest, output_format,
                  narrate, log, stopped_early=stopped_early, cover_path=cover_path,
                  audiobook_split_hours=audiobook_split_hours, stop_event=stop_event, book_style=book_style)
    if export_dir:
        try:
            export_book(output_directory, export_dir, safe_book_name, manifest, output_format, book_style, log,
                        audio_only=export_audio_only)
        except OSError as e:
            log(f"Warning: couldn't copy files to {export_dir}: {e}")

    with MANIFEST_LOCK:
        downloaded = sum(1 for k, e in manifest.items() if k != META_KEY and e.get("status") == "ok")
        cover_file = manifest.get(META_KEY, {}).get("cover_file")
    if not stopped_early:
        log("All chapters processed.", 1.0)
    emit("book_done", book=book_name, folder=output_directory, finished=not stopped_early,
         stopped_by_user=stopped_by_user, total_chapters=total_chapters, downloaded=downloaded,
         cover=os.path.join(output_directory, cover_file) if cover_file else None,
         author=meta_entry.get("author"), **counts)
    return not stopped_early


class GrowingQueue:
    """A list of URLs that can be added to while download_queue works through
    it. Once download_queue has run out of items it closes the queue under the
    lock, so add() can never slip an item in after the loop decided it was done
    - add() returns False then, and the caller starts a new round instead."""

    def __init__(self, items=()):
        self.items = list(items)
        self.lock = threading.Lock()
        self.closed = False

    def add(self, item):
        with self.lock:
            if self.closed:
                return False
            self.items.append(item)
            return True

    def close(self):
        with self.lock:
            self.closed = True
            return list(self.items)

    def __len__(self):
        return len(self.items)

    def __getitem__(self, index):
        return self.items[index]

    def __iter__(self):
        return iter(list(self.items))


def _iterate_growing(items):
    """Like enumerate(items), but also yields items appended while iterating.
    For a GrowingQueue, the check-and-close at the end happens under its lock."""
    index = 0
    while True:
        if isinstance(items, GrowingQueue):
            with items.lock:
                if index >= len(items.items):
                    items.closed = True
                    return
                item = items.items[index]
        else:
            if index >= len(items):
                return
            item = items[index]
        yield index, item
        index += 1


def download_queue(urls, output_format="epub", enable_tts=False, status_callback=None,
                    base_output_path=None, stop_event=None,
                    tts_voice=None, tts_rate=None, tts_pitch=None, start_from=None, ffmpeg_dir=None,
                    retry_locked=False, event_callback=None, end_at=None, audiobook_split_hours=0,
                       book_style="whole", export_dir=None, export_audio_only=False,
                       range_first_only=False):
    """Download a list of fictions sequentially, prefixing log lines with queue position.

    Events (see download_chapters) are passed through with `position`/`queue_total`
    added, plus "book_failed" for a fiction that couldn't be processed at all and
    a final "queue_done".

    `start_from` (a chapter number or chapter URL) only makes sense for a single
    fiction; if it doesn't match a given fiction's chapters, that fiction is
    simply downloaded in full (see resolve_start_index).

    An unexpected error in one fiction (disk full, permissions, ...) is logged
    and the queue moves on to the next one instead of aborting everything.

    `urls` may grow while this runs (the app adds books to a running queue
    through a GrowingQueue); they're picked up in order. With
    `range_first_only`, start_from/end_at apply to the first fiction only and
    added fictions download in full.
    """
    failed = []
    for i, url in _iterate_growing(urls):
        total = len(urls)
        if stop_event and stop_event.is_set():
            break

        def queue_log(message, progress=None, i=i, total=total):
            prefix = f"[{i + 1}/{total}] " if total > 1 else ""
            if status_callback:
                status_callback(f"{prefix}{message}", progress)
            else:
                print(f"{prefix}{message}")

        # Bind the loop values as keyword-only args with names that can't collide with
        # event fields: events carry their own "total" (chapters), and a parameter
        # named "total" used to swallow it ("Book 1 of 63 · None chapters").
        def queue_event(kind, *, _position=i + 1, _queue_total=total, _url=url, **info):
            if event_callback:
                event_callback(kind, position=_position, queue_total=_queue_total, url=_url, **info)

        book_seen = []

        def tracking_event(kind, **info):
            if kind == "book_started":
                book_seen.append(info.get("book"))
            queue_event(kind, **info)

        queue_log(f"Starting: {url}")
        error_text = None
        try:
            ok = download_chapters(
                url,
                output_format=output_format,
                enable_tts=enable_tts,
                status_callback=queue_log,
                base_output_path=base_output_path,
                stop_event=stop_event,
                tts_voice=tts_voice,
                tts_rate=tts_rate,
                tts_pitch=tts_pitch,
                start_from=start_from if (i == 0 or not range_first_only) else None,
                ffmpeg_dir=ffmpeg_dir,
                retry_locked=retry_locked,
                event_callback=tracking_event if event_callback else None,
                end_at=end_at if (i == 0 or not range_first_only) else None,
                audiobook_split_hours=audiobook_split_hours,
                book_style=book_style,
                export_dir=export_dir,
                export_audio_only=export_audio_only,
            )
        except Exception as e:
            ok = False
            hint = ""
            if isinstance(e, OSError):
                hint = " (check that the output folder exists, is writable and the disk isn't full)"
            error_text = f"{e.__class__.__name__}: {e}"
            queue_log(f"Error: unexpected problem with this fiction: {error_text}{hint}. "
                      "Moving on to the next one.")
        if not ok and not (stop_event and stop_event.is_set()):
            failed.append(url)
            if not book_seen or error_text:
                # Never got as far as the chapter loop (bad URL, blocked, crash...).
                try:
                    queue_event("book_failed", book=book_seen[0] if book_seen else None,
                                reason=error_text or "couldn't load the fiction page - see the log")
                except Exception as e:
                    print(f"Event callback failed for book_failed: {e}")

    total = len(urls)
    if total > 1 and failed:
        message = f"{len(failed)} of {total} fiction(s) didn't finish - see the errors above:\n  " + "\n  ".join(failed)
        if status_callback:
            status_callback(message, None)
        else:
            print(message)
    if event_callback:
        try:
            event_callback("queue_done", queue_total=total, failed=list(failed),
                           stopped_by_user=bool(stop_event and stop_event.is_set()))
        except Exception as e:
            print(f"Event callback failed for queue_done: {e}")
    return failed


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Download RoyalRoad fiction(s) and Patreon posts as a single EPUB or as numbered text files (with optional TTS narration)."
    )
    parser.add_argument("urls", nargs="*", help="One or more RoyalRoad fiction URLs and/or Patreon post/collection URLs to download.")
    parser.add_argument("--format", choices=["epub", "text"], default=OUTPUT_FORMAT,
                         help="Output format (default: %(default)s).")
    parser.add_argument("--output-dir", "-o", default=None, help="Base output directory (default: current directory).")
    parser.add_argument("--tts", action="store_true", help="Generate audio narration (text format only, requires FFmpeg).")
    parser.add_argument("--voice", default=None, help="edge-tts voice to use for narration, e.g. en-US-JennyNeural.")
    parser.add_argument("--rate", default=None, help="Speech rate adjustment, e.g. +10%% or -20%%.")
    parser.add_argument("--pitch", default=None, help="Speech pitch adjustment, e.g. +5Hz or -10Hz.")
    parser.add_argument("--ffmpeg-dir", default=None,
                         help="Folder containing ffmpeg/ffprobe, if they aren't on your PATH.")
    parser.add_argument("--end-chapter", default=None, metavar="N_OR_URL",
                         help="Stop after this chapter (1-based number or chapter URL). Default: the latest chapter.")
    parser.add_argument("--book-files", choices=["whole", "chapters", "both"], default="whole",
                         help="whole: one combined book (default); chapters: one file per chapter "
                              "(a small EPUB each, or the chapter .txt/.mp3); both.")
    parser.add_argument("--copy-to", default=None, metavar="FOLDER",
                         help="Also copy the finished files into FOLDER/<book name>/ (e.g. a Filen or Dropbox "
                              "sync folder). Only new/changed files are copied.")
    parser.add_argument("--copy-audio-only", action="store_true",
                         help="With --copy-to: copy only the audio (.m4b audiobook / chapter .mp3s), no text or EPUB.")
    parser.add_argument("--split-hours", type=float, default=0,
                         help="Split the audiobook into parts of at most this many hours (default: one file).")
    parser.add_argument("--start-chapter", default=None, metavar="N_OR_URL",
                         help="Start from this chapter instead of a full download: a 1-based chapter "
                              "number, or a specific chapter URL (only meaningful for a single fiction).")
    parser.add_argument("--retry-locked", action="store_true",
                         help="Re-check chapters previously found inaccessible (patron-only/removed) right away, "
                              f"instead of waiting the automatic {LOCKED_RECHECK_DAYS} days.")
    parser.add_argument("--queue-file", default=None, help="Path to a text file with one fiction URL per line.")
    parser.add_argument("--add-to-library", metavar="URL", help="Add a fiction URL to the tracking library and exit.")
    parser.add_argument("--library-file", default=None, help="Path to the library JSON file (default: library.json).")
    parser.add_argument("--check-library", action="store_true", help="Download/update every fiction tracked in the library.")
    parser.add_argument("--patreon-cookie", default=None,
                         help="Your Patreon session_id cookie (or full Cookie header), needed for Patreon post/"
                              "collection URLs. Can also be set via the PATREON_SESSION environment variable; "
                              "defaults to the cookie saved by the GUI.")
    parser.add_argument("--book-name", default=None,
                         help="Put all Patreon posts into one book with this name (default: one book per creator).")

    args = parser.parse_args()

    import library

    library_path = args.library_file or library.DEFAULT_LIBRARY_FILE

    if args.add_to_library:
        added = library.add_to_library(args.add_to_library, library_path)
        print("Added to library." if added else "Already in library.")
        raise SystemExit(0)

    urls = list(args.urls)
    if args.queue_file:
        with open(args.queue_file, "r", encoding="utf-8") as f:
            urls.extend(line.strip() for line in f if line.strip())
    if args.check_library:
        urls.extend(library.get_library_urls(library_path))

    if not urls:
        urls = [input("Enter RoyalRoad URL: ")]

    import patreon
    import patreon_schedule

    patreon_urls = [url for url in urls if patreon.is_patreon_url(url)]
    royalroad_urls = [url for url in urls if not patreon.is_patreon_url(url)]

    if royalroad_urls:
        download_queue(
            royalroad_urls,
            output_format=args.format,
            enable_tts=args.tts,
            base_output_path=args.output_dir,
            tts_voice=args.voice,
            tts_rate=args.rate,
            tts_pitch=args.pitch,
            start_from=args.start_chapter,
            end_at=args.end_chapter,
            audiobook_split_hours=args.split_hours,
            book_style=args.book_files,
            export_dir=args.copy_to,
            export_audio_only=args.copy_audio_only,
            ffmpeg_dir=args.ffmpeg_dir,
            retry_locked=args.retry_locked,
        )

    if patreon_urls:
        patreon.download_patreon(
            patreon_urls,
            args.patreon_cookie or os.environ.get("PATREON_SESSION")
            or patreon_schedule.load_config().get("session_cookie", ""),
            book_name=args.book_name,
            output_format=args.format,
            enable_tts=args.tts,
            base_output_path=args.output_dir,
            tts_voice=args.voice,
            tts_rate=args.rate,
            tts_pitch=args.pitch,
            ffmpeg_dir=args.ffmpeg_dir,
        )
