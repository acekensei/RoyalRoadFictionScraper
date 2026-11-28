"""Download Patreon posts you already have access to, using your own logged-in
session cookie, and turn them into the same text/EPUB/audiobook output as
RoyalRoad fictions.

Patreon sits behind Cloudflare, which rejects plain `requests` calls based on
their TLS fingerprint, so this uses curl_cffi to look like a real Chrome browser.
Posts are read through Patreon's JSON API (the same one its website uses),
which only returns a post's content if your account can view it.
"""
import os
import html
import json
import re
import time
import random
from datetime import datetime

from bs4 import BeautifulSoup

import main

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

API_BASE = "https://www.patreon.com/api"
POST_FIELDS = "title,content,content_json_string,published_at,current_user_can_view,url"
POST_ID_RE = re.compile(r"/posts/(?:[^/?#]*-)?(\d+)")
COLLECTION_ID_RE = re.compile(r"/collection/(\d+)")
BOOK_KEY_PREFIX = "patreon:"


class PatreonError(RuntimeError):
    pass


def is_patreon_url(url):
    return "patreon.com/" in url.lower()


def normalize_cookie(raw):
    """Accept either a bare session_id value or a full Cookie header copied from
    the browser, and return a Cookie header value."""
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[len("cookie:"):].strip()
    if "=" not in raw:
        return f"session_id={raw}"
    return raw


class PatreonClient:
    def __init__(self, session_cookie, log):
        if cffi_requests is None:
            raise PatreonError("Patreon support needs curl_cffi. Run 'pip install -r requirements.txt'.")
        if not session_cookie or not session_cookie.strip():
            raise PatreonError("A Patreon session cookie is required to download Patreon posts.")
        self.log = log
        self.session = cffi_requests.Session(impersonate="chrome")
        self.session.headers.update({"Cookie": normalize_cookie(session_cookie)})

    def get_json(self, path, params=None):
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        params = dict(params or {})
        if not path.startswith("http"):
            params.setdefault("json-api-version", "1.0")

        last_error = None
        for attempt in range(1, main.MAX_RETRIES + 1):
            try:
                response = self.session.get(url, params=params, timeout=main.REQUEST_TIMEOUT)
            except Exception as e:
                last_error = str(e)
            else:
                if response.status_code == 200:
                    return response.json()
                if response.status_code == 401:
                    raise PatreonError("Patreon rejected the session cookie (HTTP 401) - it's probably expired. "
                                       "Copy a fresh session_id from your browser.")
                if response.status_code == 403:
                    raise PatreonError("Patreon refused the request (HTTP 403) - the cookie may be expired, "
                                       "or Cloudflare blocked the request.")
                if response.status_code == 404:
                    raise PatreonError("Not found (HTTP 404) - check the URL.")
                last_error = f"HTTP {response.status_code}"
                if response.status_code not in (429, 500, 502, 503, 504):
                    raise PatreonError(last_error)

            if attempt < main.MAX_RETRIES:
                delay = main.RETRY_BACKOFF_BASE ** attempt
                self.log(f"  Patreon request failed ({last_error}). Retrying in {delay}s... (attempt {attempt}/{main.MAX_RETRIES})")
                time.sleep(delay)
        raise PatreonError(f"Patreon request failed: {last_error}")

    def current_user_name(self):
        data = self.get_json("/current_user", {"fields[user]": "full_name"})
        return data["data"]["attributes"].get("full_name") or "(unknown)"

    def fetch_post(self, post_id):
        data = self.get_json(f"/posts/{post_id}", {
            "fields[post]": POST_FIELDS,
            "include": "campaign",
            "fields[campaign]": "name",
        })
        attrs = data["data"]["attributes"]
        campaign_name = None
        for item in data.get("included", []):
            if item.get("type") == "campaign":
                campaign_name = item.get("attributes", {}).get("name")
        return {
            "id": str(post_id),
            "title": (attrs.get("title") or f"Post {post_id}").strip(),
            "content": attrs.get("content") or _json_content_to_html(attrs.get("content_json_string")),
            "published_at": attrs.get("published_at"),
            "can_view": attrs.get("current_user_can_view", False),
            "campaign_name": campaign_name,
        }

    def collection_post_ids(self, collection_id):
        """Post IDs in a collection, in the collection's own order."""
        data = self.get_json(f"/collection/{collection_id}", {"include": "campaign"})
        attrs = data["data"].get("attributes", {})
        if attrs.get("post_ids"):
            return [str(pid) for pid in attrs["post_ids"]]

        campaign = data["data"].get("relationships", {}).get("campaign", {}).get("data") or {}
        if not campaign.get("id"):
            raise PatreonError(f"Could not work out which creator collection {collection_id} belongs to.")

        post_ids = []
        next_url = None
        params = {
            "filter[campaign_id]": campaign["id"],
            "filter[collection_id]": collection_id,
            "filter[is_draft]": "false",
            "sort": "collection_order",
            "fields[post]": "title",
            "page[count]": "50",
        }
        while True:
            page = self.get_json(next_url) if next_url else self.get_json("/posts", params)
            post_ids.extend(str(item["id"]) for item in page.get("data", []))
            next_url = (page.get("links") or {}).get("next")
            if not next_url:
                return post_ids

    def find_campaign(self, creator):
        """Look up a creator by page URL (patreon.com/name, /c/name, /cw/name) or
        vanity name. Returns (campaign_id, name). Creator pages themselves are
        behind a Cloudflare challenge, but the API's vanity filter isn't."""
        creator = creator.strip().rstrip("/")
        match = re.search(r"patreon\.com/(?:c/|cw/)?([^/?#]+)", creator)
        vanity = match.group(1) if match else creator
        data = self.get_json("/campaigns", {"filter[vanity]": vanity, "fields[campaign]": "name"})
        if not data.get("data"):
            raise PatreonError(f"No Patreon creator found for '{creator}'.")
        campaign = data["data"][0]
        return campaign["id"], campaign["attributes"].get("name") or vanity

    def memberships(self):
        """Creators the logged-in account belongs to, as [(campaign_id, name)]."""
        data = self.get_json("/current_user", {
            "include": "memberships.campaign",
            "fields[user]": "full_name",
            "fields[member]": "patron_status",
            "fields[campaign]": "name",
        })
        campaigns = [
            (item["id"], item.get("attributes", {}).get("name") or item["id"])
            for item in data.get("included", []) if item.get("type") == "campaign"
        ]
        return sorted(campaigns, key=lambda c: c[1].lower())

    def campaign_collections(self, campaign_id):
        """A creator's collections, as [{"id", "title", "num_posts"}]."""
        data = self.get_json("/collection", {
            "filter[campaign_id]": campaign_id,
            "fields[collection]": "title,num_posts",
        })
        return [
            {"id": item["id"], "title": item["attributes"].get("title") or item["id"],
             "num_posts": item["attributes"].get("num_posts")}
            for item in data.get("data", [])
        ]

    def list_posts(self, campaign_id, collection_id=None, newer_than=None):
        """A creator's posts (optionally only one collection's) as
        [{"id", "title", "order", "can_view"}], oldest first, without content.
        `newer_than` (a publish timestamp) stops paging once older posts are reached."""
        params = {
            "filter[campaign_id]": campaign_id,
            "filter[contains_exclusive_posts]": "true",
            "filter[is_draft]": "false",
            "sort": "-published_at",
            "fields[post]": "title,published_at,current_user_can_view",
            "page[count]": "50",
        }
        if collection_id:
            params["filter[collection_id]"] = collection_id

        posts = []
        next_url = None
        while True:
            page = self.get_json(next_url) if next_url else self.get_json("/posts", params)
            for item in page.get("data", []):
                attrs = item.get("attributes", {})
                order, _ = _published_order(attrs.get("published_at"))
                if newer_than is not None and order < newer_than:
                    return posts[::-1]
                posts.append({
                    "id": str(item["id"]),
                    "title": (attrs.get("title") or f"Post {item['id']}").strip(),
                    "order": order,
                    "can_view": attrs.get("current_user_can_view", False),
                })
            next_url = (page.get("links") or {}).get("next")
            if not next_url:
                return posts[::-1]


def resolve_post_ids(client, urls, log):
    """Turn post and collection URLs into an ordered, de-duplicated list of post IDs."""
    post_ids = []
    for url in urls:
        collection_match = COLLECTION_ID_RE.search(url)
        post_match = POST_ID_RE.search(url)
        if collection_match:
            ids = client.collection_post_ids(collection_match.group(1))
            log(f"Collection {collection_match.group(1)}: {len(ids)} post(s)")
            post_ids.extend(ids)
        elif post_match:
            post_ids.append(post_match.group(1))
        else:
            log(f"Warning: '{url}' isn't a Patreon post or collection URL - skipping.")

    seen = set()
    return [pid for pid in post_ids if not (pid in seen or seen.add(pid))]


_MARK_TAGS = {"bold": "strong", "italic": "em", "underline": "u", "strike": "s"}


def _json_content_to_html(content_json):
    """Posts written in Patreon's newer editor have no HTML `content`, only a
    ProseMirror-style JSON document in `content_json_string`. Convert it to
    HTML with every block of text as a <p>, which is what the rest of the
    pipeline reads (headings become bold paragraphs; list items and quotes
    keep their inner paragraphs)."""
    if not content_json:
        return ""
    try:
        doc = json.loads(content_json)
    except (TypeError, ValueError):
        return ""

    def inline(node):
        if node.get("type") == "hardBreak":
            return "<br/>"
        if node.get("type") != "text":
            return "".join(inline(child) for child in node.get("content", []))
        text = html.escape(node.get("text", ""))
        for mark in node.get("marks", []):
            tag = _MARK_TAGS.get(mark.get("type"))
            if tag:
                text = f"<{tag}>{text}</{tag}>"
        return text

    def block(node):
        node_type = node.get("type")
        children = node.get("content", [])
        if node_type == "paragraph":
            return f"<p>{''.join(inline(c) for c in children)}</p>"
        if node_type == "heading":
            return f"<p><strong>{''.join(inline(c) for c in children)}</strong></p>"
        if node_type == "text":
            return f"<p>{inline(node)}</p>"
        return "".join(block(c) for c in children)  # doc, lists, list items, blockquotes, ...

    return block(doc)


def _content_paragraphs(content_html):
    """Non-empty <p> tags from a post's HTML body. Posts without <p> markup get
    their text split on line breaks into paragraphs instead."""
    soup = BeautifulSoup(content_html, "html.parser")
    p_tags = [p for p in soup.find_all("p") if p.get_text().strip()]
    if p_tags:
        return p_tags

    paragraphs = []
    for line in soup.get_text("\n").splitlines():
        if line.strip():
            p = soup.new_tag("p")
            p.string = line.strip()
            paragraphs.append(p)
    return paragraphs


def _published_order(published_at):
    """(order, file_prefix) from a post's publish time, so chapters sort by
    release date and keep a stable position across runs."""
    try:
        published = datetime.fromisoformat(published_at)
    except (TypeError, ValueError):
        return 0, "0000-00-00"
    return int(published.timestamp()), published.strftime("%Y-%m-%d")




def download_posts(client, post_ids, log, book_name=None, output_format="epub", tts=None,
                   base_output_path=None, stop_event=None, audio_from_order=None):
    """Download the given posts as chapters and (with `tts` = (voice, rate, pitch),
    text format only) narrate them, then build the combined outputs.

    All posts go into one book named `book_name`; without one, posts are
    grouped into a book per creator named "<Creator> (Patreon)". Chapters are
    ordered by publish date, and posts already downloaded are skipped.
    Chapters published before `audio_from_order` (a publish timestamp) get no
    narration and are left out of the audiobook.

    Returns {book name: {"dir", "safe_name", "cache_dir", "manifest", "new": [chapter ids]}}.
    """
    tts_on = tts is not None and output_format == "text"
    books = {}

    def get_book(name):
        if name not in books:
            safe_name, output_directory = main.prepare_book_directory(name, base_output_path)
            cache_dir = os.path.join(output_directory, main.CACHE_DIRNAME)
            if output_format == "epub":
                os.makedirs(cache_dir, exist_ok=True)
            books[name] = {
                "safe_name": safe_name,
                "dir": output_directory,
                "cache_dir": cache_dir,
                "manifest": main.load_manifest(output_directory),
                "new": [],
            }
        return books[name]

    total = len(post_ids)
    stopped_early = False

    for index, post_id in enumerate(post_ids):
        if stop_event and stop_event.is_set():
            log("Download stopped by user.", index / total)
            stopped_early = True
            break

        progress = (index + 1) / total
        chapter_id = f"{BOOK_KEY_PREFIX}{post_id}"

        # With a fixed book name we can skip already-downloaded posts without an API call
        book = get_book(book_name) if book_name else None
        if book and main.chapter_file_exists(book["dir"], book["cache_dir"], output_format, book["manifest"].get(chapter_id)):
            log(f"Skipping '{book['manifest'][chapter_id]['title']}' (Already downloaded)", progress)
        else:
            time.sleep(random.uniform(0.5, 1.5))
            try:
                post = client.fetch_post(post_id)
            except PatreonError as e:
                log(f"Error fetching post {post_id}: {e} Will retry on next run.", progress)
                continue

            if not post["can_view"] or not post["content"]:
                log(f"Skipping '{post['title']}' - your account can't view it (wrong tier, or cookie expired?).", progress)
                continue

            book = get_book(book_name or f"{post['campaign_name'] or 'Unknown Creator'} (Patreon)")
            manifest = book["manifest"]
            if post["campaign_name"]:
                manifest.setdefault(main.META_KEY, {}).setdefault("author", post["campaign_name"])

            if main.chapter_file_exists(book["dir"], book["cache_dir"], output_format, manifest.get(chapter_id)):
                log(f"Skipping '{post['title']}' (Already downloaded)", progress)
            else:
                p_tags = _content_paragraphs(post["content"])
                plain_text = "\n\n".join(p.get_text() for p in p_tags).strip()
                if len(plain_text) < main.MIN_CHAPTER_CONTENT_LENGTH:
                    log(f"Warning: '{post['title']}' has little/no text (image/video post?). Skipping.", progress)
                    continue

                order, file_prefix = _published_order(post["published_at"])
                main.save_chapter(book["dir"], book["cache_dir"], output_format, manifest, chapter_id, order,
                                  file_prefix, post["title"], p_tags, log, progress)
                book["new"].append(chapter_id)

        entry = book["manifest"].get(chapter_id, {})
        if tts_on and (audio_from_order is None or entry.get("order", 0) >= audio_from_order):
            main.ensure_chapter_audio(book["dir"], book["manifest"], chapter_id, *tts, log, progress)

    for name, book in books.items():
        main.finalize_book(book["dir"], book["cache_dir"], book["safe_name"], name, book["manifest"],
                           output_format, tts_on, log, stopped_early=stopped_early,
                           audio_from_order=audio_from_order)
    return books


def download_patreon(urls, session_cookie, book_name=None, output_format="epub", enable_tts=False,
                     status_callback=None, base_output_path=None, stop_event=None,
                     tts_voice=None, tts_rate=None, tts_pitch=None, ffmpeg_dir=None):
    """Download Patreon posts given as post and/or collection URLs (see download_posts)."""
    def log(message, progress=None):
        if status_callback:
            status_callback(message, progress)
        else:
            print(message)

    tts = None
    if enable_tts and output_format == "text":
        tts = main.prepare_tts(log, tts_voice, tts_rate, tts_pitch, ffmpeg_dir)
        # tts stays None if FFmpeg is missing: posts are still downloaded, just without audio.

    try:
        client = PatreonClient(session_cookie, log)
        log(f"Logged in to Patreon as: {client.current_user_name()}")
        post_ids = resolve_post_ids(client, urls, log)
    except PatreonError as e:
        log(f"ERROR: {e}")
        return

    if not post_ids:
        log("No Patreon posts to download.")
        return

    log(f"Found {len(post_ids)} Patreon post(s).")
    download_posts(client, post_ids, log, book_name=book_name, output_format=output_format, tts=tts,
                   base_output_path=base_output_path, stop_event=stop_event)

    if not (stop_event and stop_event.is_set()):
        log("All Patreon posts processed.", 1.0)
