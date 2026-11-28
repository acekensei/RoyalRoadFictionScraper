import json
import os
import re

DEFAULT_LIBRARY_FILE = "library.json"

_FICTION_ID_RE = re.compile(r"/fiction/(\d+)")


def normalize_url(url):
    """Canonical form of a tracked URL: RoyalRoad fiction URLs (in any of the
    forms people paste) become the standard fiction link; anything else
    (e.g. Patreon) is kept as typed, minus surrounding whitespace."""
    url = (url or "").strip()
    import main  # lazy: main is heavy and imports this module from its CLI
    try:
        return main.normalize_fiction_url(url)
    except ValueError:
        return url


def _key(url):
    """Identity used to spot duplicates: the fiction id for RoyalRoad, so
    'royalroad.com/fiction/123' and '.../fiction/123/story-name' match."""
    normalized = normalize_url(url)
    match = _FICTION_ID_RE.search(normalized) if "royalroad.com" in normalized else None
    return f"royalroad:{match.group(1)}" if match else normalized


def load_library(path=DEFAULT_LIBRARY_FILE):
    """Return the list of tracked fiction entries: [{"url": ...}, ...]."""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("fictions"), list):
                return [entry for entry in data["fictions"] if isinstance(entry, dict)]
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            pass
    return []


def save_library(fictions, path=DEFAULT_LIBRARY_FILE):
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump({"fictions": fictions}, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


def add_to_library(url, path=DEFAULT_LIBRARY_FILE):
    """Add a fiction URL to the library. Returns False if it was already tracked."""
    url = normalize_url(url)
    if not url:
        return False
    fictions = load_library(path)
    key = _key(url)
    if any(_key(entry.get("url")) == key for entry in fictions):
        return False
    fictions.append({"url": url})
    save_library(fictions, path)
    return True


def remove_from_library(url, path=DEFAULT_LIBRARY_FILE):
    """Remove a fiction URL from the library. Returns False if it wasn't tracked."""
    fictions = load_library(path)
    key = _key(url)
    remaining = [entry for entry in fictions if _key(entry.get("url")) != key]
    if len(remaining) == len(fictions):
        return False
    save_library(remaining, path)
    return True


def get_entries(path=DEFAULT_LIBRARY_FILE):
    """Tracked entries with duplicates collapsed. Besides "url", an entry may
    hold what was learned on the last download/check: title, author, folder,
    cover, total_chapters, downloaded, new_chapters, last_checked (epoch)."""
    entries, seen = [], set()
    for entry in load_library(path):
        url = entry.get("url")
        if not url:
            continue
        key = _key(url)
        if key not in seen:
            seen.add(key)
            entries.append(entry)
    return entries


def update_entry(url, path=DEFAULT_LIBRARY_FILE, **fields):
    """Merge `fields` into the tracked entry for `url`. Returns False (and
    changes nothing) if the fiction isn't in the library."""
    fictions = load_library(path)
    key = _key(url)
    changed = False
    for entry in fictions:
        if _key(entry.get("url")) == key:
            entry.update({k: v for k, v in fields.items() if v is not None})
            changed = True
    if changed:
        save_library(fictions, path)
    return changed


def check_new_chapters(entry, log=None):
    """Compare a fiction's current chapter list with what's on disk, without
    downloading anything. Returns the fields to store with update_entry."""
    import time
    import main
    chapters = main.fetch_chapter_list(entry["url"], log=log)
    have = set()
    folder = entry.get("folder")
    if folder and os.path.isdir(folder):
        manifest = main.load_manifest(folder)
        for key, value in manifest.items():
            if key != main.META_KEY and value.get("status") in ("ok", "locked_or_empty"):
                have.add(main.chapter_number_from_href(key) or key)
    new = sum(1 for c in chapters if (main.chapter_number_from_href(c["href"]) or c["href"]) not in have)
    return {"total_chapters": len(chapters), "new_chapters": new, "last_checked": int(time.time())}


def get_library_urls(path=DEFAULT_LIBRARY_FILE):
    """Tracked URLs, with duplicates (the same fiction saved in different
    forms by older versions) collapsed to one."""
    urls, seen = [], set()
    for entry in load_library(path):
        url = entry.get("url")
        if not url:
            continue
        key = _key(url)
        if key not in seen:
            seen.add(key)
            urls.append(url)
    return urls
