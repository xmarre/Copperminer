import os
import threading
import asyncio
import requests
import imdb_gallery
import instagram_api
import archived_moe
import fourchan_links
import avpgalaxy
import avpgalaxy_browser
import importlib.util
from request_pacing import PacedSession, PacingCancelled, retry_after_seconds
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, urlunparse, quote, unquote, parse_qs, urlencode
import posixpath as ppath
import urllib.request
import urllib.error
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, IntVar
try:
    # ttkbootstrap 2.x moved shipped widgets below ttkbootstrap.widgets.
    from ttkbootstrap.widgets import ToolTip
except ImportError:
    # Keep compatibility with the 1.x import path.
    from ttkbootstrap.tooltip import ToolTip
import webbrowser
from tkinter.scrolledtext import ScrolledText
import ttkbootstrap as tb
from ttkbootstrap.constants import *
import re

try:
    from PIL import Image, ImageTk, ImageFile
except Exception:  # Pillow is optional at import time; thumbnails degrade to text.
    Image = None
    ImageTk = None
    ImageFile = None
import json
import time
import hashlib
import subprocess
import sys
import glob
import queue
import base64
import io
import tempfile

SETTINGS_FILE = "settings.json"


def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(settings):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)

def persistent_instagram_mode(mode):
    # Remember explicit browser-capture selection, not cookie import sources.
    return "Browser capture" if mode == "Browser capture" else "Public"


def compute_child_hash(subcats, albums):
    """Return a stable hash for the discovered subcats/albums list."""
    h = hashlib.sha1()
    for name, url in sorted(subcats):
        h.update(name.encode("utf-8", errors="ignore"))
        h.update(url.encode("utf-8", errors="ignore"))
    for alb in sorted(albums, key=lambda a: a["url"]):
        h.update(alb["name"].encode("utf-8", errors="ignore"))
        h.update(alb["url"].encode("utf-8", errors="ignore"))
    return h.hexdigest()


def compute_hash_from_list(items):
    """Return a SHA1 hash for the given list of strings."""
    h = hashlib.sha1()
    for it in sorted(items):
        h.update(it.encode("utf-8", errors="ignore"))
    return h.hexdigest()


def get_git_version():
    """Return the current git version (tag or commit hash)."""
    repo_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    try:
        version = subprocess.check_output(
            ["git", "describe", "--tags", "--always"],
            cwd=repo_dir,
            text=True,
        ).strip()
        return version
    except Exception:
        try:
            with open(os.path.join(repo_dir, "VERSION"), encoding="utf-8") as f:
                version = f.read().strip()
            if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
                return f"v{version}"
        except OSError:
            pass
        return "(unknown)"


def ensure_https_remote(repo_dir):
    """Ensure the git remote uses HTTPS rather than SSH."""
    try:
        subprocess.run(
            [
                "git",
                "remote",
                "set-url",
                "origin",
                "https://github.com/xmarre/Copperminer.git",
            ],
            cwd=repo_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
    except Exception:
        # If this fails we still attempt the update normally
        pass


# --- Filtering helpers -------------------------------------------------------

UI_IMAGE_FILENAMES = {
    "rate_empty.png",
    "rate_full.png",
    "rate_highlight.png",
    "folder.gif",
    "thumbs.db",
    "spacer.gif",
}

# Media extensions accepted by the scraper. Kept local to the filtering helpers so
# they can safely be used before the downloader constants are defined further down.
MEDIA_FILE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff", ".tif", ".gif",
    ".webm", ".mp4",
}

# Coppermine and similar galleries often store actual media below /albums/ or
# /userdata/, even if a later path component is named "Images" or "icons".
MEDIA_CONTAINER_SEGMENTS = {
    "albums", "album", "alben", "userdata",
}

# Theme/UI asset directories that should only be treated as chrome when the URL
# is not clearly pointing into a media container.
UI_PATH_SEGMENTS = {
    "themes", "theme", "images", "image", "icons", "icon", "buttons",
    "advertising", "ads",
}

UI_NAME_MARKERS = (
    "button", "icon", "logo", "spacer", "pixel", "star", "rating", "rate_",
    "folder", "blank", "sprite", "bullet", "arrow", "header", "footer",
    "banner", "background",
)


def is_ui_image(url: str, name: str) -> bool:
    """Return True if *name* or *url* looks like a UI/icon asset.

    The old implementation used substring checks such as ``/images/``. That is
    too aggressive for real gallery media paths like ``/albums/Images/.../001.jpg``
    and incorrectly discards valid numbered album photos. This version reasons
    about decoded path segments and only treats generic ``images``/``icons``
    directories as UI chrome when the URL is not inside a known media container.
    """
    parsed = urlparse(url or "")
    raw_path = unquote(parsed.path or "")
    path_l = raw_path.lower()

    name = (name or os.path.basename(raw_path)).lower()
    if name in UI_IMAGE_FILENAMES:
        return True

    ext = os.path.splitext(name)[1].lower()
    path_segments = [seg for seg in path_l.split("/") if seg]

    in_media_container = any(seg in MEDIA_CONTAINER_SEGMENTS for seg in path_segments)

    # Explicit chrome directories always win over broad media-container matches.
    # A Coppermine install commonly lives under /gallery/, so a theme asset such
    # as /gallery/themes/.../images/header.jpg must never be allowed merely
    # because "gallery" appears earlier in the path.
    if "adview.php" in path_l:
        return True
    if any(seg in {"themes", "theme", "advertising", "ads"} for seg in path_segments):
        return True

    # Strong allow-rule for real media living under album/userdata style paths.
    # This avoids false positives like /albums/Images/Photoshoots/.../001.jpg.
    if in_media_container and ext in MEDIA_FILE_EXTENSIONS:
        return False

    if any(marker in path_l for marker in ("/button_", "/star", "/rating")):
        return True

    if any(seg in UI_PATH_SEGMENTS for seg in path_segments) and not in_media_container:
        # Non-media files in these folders are almost certainly UI assets.
        if ext and ext not in MEDIA_FILE_EXTENSIONS:
            return True
        # Media files in generic UI folders are still often icons/sprites/etc.
        if any(marker in name for marker in UI_NAME_MARKERS):
            return True

    return False


def coppermine_url_variants(u: str) -> list[str]:
    """Generate likely Coppermine variants for a thumbnail/normal URL.

    Many Coppermine installs store derivatives as ``thumb_<name>`` or
    ``normal_<name>`` alongside the original. Some use a ``/thumbs/`` path
    segment. This helper expands a URL into a best-effort list with the most
    likely original first.
    """
    try:
        pu = urlparse(u)
        base = ppath.dirname(pu.path)
        name = ppath.basename(pu.path)
        variants = [u]

        # Strip common Coppermine prefixes.
        for pref in ("normal_", "thumb_"):
            if name.startswith(pref):
                orig_name = name[len(pref):]
                orig_path = ppath.join(base, orig_name)
                variants.insert(
                    0,
                    urlunparse((pu.scheme, pu.netloc, orig_path, "", pu.query, "")),
                )
                break

        # Drop a /thumbs/ path segment if present.
        if "/thumbs/" in pu.path:
            parts = [p for p in pu.path.split("/") if p and p != "thumbs"]
            alt_path = "/" + "/".join(parts)
            variants.insert(
                0,
                urlunparse((pu.scheme, pu.netloc, alt_path, "", pu.query, "")),
            )

        # Unique, stable order
        out, seen = [], set()
        for v in variants:
            if v not in seen:
                out.append(v)
                seen.add(v)
        return out
    except Exception:
        return [u]


def is_probably_thumbnail(url: str) -> bool:
    """Return True if the remote resource is very small (<4KB)."""
    try:
        r = session.head(url, timeout=5, allow_redirects=True)
        length = int(r.headers.get("content-length", 0))
        if 0 < length < 4096:
            return True
    except Exception:
        pass
    return False


# --- Universal gallery adapter ----------------------------------------------

DEFAULT_RULES = {
    "theplace2": {
        "domains": ["theplace2.ru", "theplace2.com"],
        "root_album_selector": "a[href^='/photos/']:not([href$='.html'])",
        "pagination_selector": ".pagination a[href]",
        "thumb_selector": "a[href^='pic-']",
        "detail_image_selector": ".big-photo-wrapper a[href]",
    },
    "theplace-2com": {
        "domains": ["theplace-2.com"],
        "root_album_selector": "a[href^='/photos/'][href*='-pictures-'][href$='.htm']",
        # Works for both mobile and desktop navigation
        "pagination_selector": "nav[aria-label*='pagination'] a.page-link[href]",
        # Each thumbnail link points to a pic-XXXXXX.html detail page
        "thumb_selector": ".pic-card a.link[href*='pic-']",
        "detail_image_selector": ".big-photo-wrapper a[href]",
    },
    "livejournal": {
        "domains": ["livejournal.com"],
        # Albums use /photo/album/<id>
        "root_album_selector": "a[href*='/photo/album/']",
        "pagination_selector": "a[href*='page=']",
        # Each thumbnail links to a /photo/item/<id> detail page
        "thumb_selector": "a[href*='/photo/item/']",
        # Detail pages show the image directly inside an <img>
        "detail_image_selector": "img[src]",
    },
}

# --------------------------------------------------------------------------- #
#  Small utility: get text for an <a> element even if it has no inner text.
#  Many LiveJournal album links rely on title or aria-label instead.
# --------------------------------------------------------------------------- #
def _link_text(a):
    return (
        a.get_text(strip=True)
        or a.get("title", "").strip()
        or a.get("aria-label", "").strip()
        or a.get("alt", "").strip()
    )

# Recursively search a nested structure for the first occurrence of *key* -------
def _find_key(node, key):
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for v in node.values():
            result = _find_key(v, key)
            if result is not None:
                return result
    elif isinstance(node, list):
        for v in node:
            result = _find_key(v, key)
            if result is not None:
                return result
    return None


def select_universal_rules(url: str):
    """Return scraping rules for *url* if the domain is supported."""
    domain = urlparse(url).netloc.lower()
    for rules in DEFAULT_RULES.values():
        for d in rules.get("domains", []):
            if d in domain:
                return rules
    return None


def select_adapter_for_url(url: str) -> str:
    """Return the adapter key for a supported gallery URL."""
    url = url.strip()
    if instagram_api.matches(url):
        return "instagram"
    if imdb_gallery.is_imdb_url(url):
        return "imdb"
    if is_yandex_query_url(url):
        return "yandex"
    if url.lower().startswith("4chan") or archived_moe.parse_thread_url(url):
        return "4chan"
    domain = urlparse(url).netloc.lower()
    if (
        "4chan.org" in domain
        or "4channel.org" in domain
        or "4cdn.org" in domain
    ):
        return "4chan"
    if avpgalaxy.is_gallery_url(url):
        return "avpgalaxy"
    if select_universal_rules(url):
        return "universal"
    return "coppermine"


def universal_get_album_pages(album_url, rules, page_cache, log=lambda msg: None, quick_scan=False):
    """Return all pagination URLs for a gallery using *rules*.

    Some galleries only show a subset of page links (e.g. ``?page=1``, ``?page=2``)
    around the current page.  To avoid missing pages we collect every pagination
    link found and also try to determine the maximum ``page`` number so we can
    generate the full list of page URLs.
    """
    html, _ = fetch_html_cached(album_url, page_cache, log=log, quick_scan=quick_scan)
    soup = BeautifulSoup(html, "html.parser")

    pages = set([album_url])
    selector = rules.get("pagination_selector")
    if selector:
        for a in soup.select(selector):
            purl = urljoin(album_url, a.get("href", ""))
            if purl:
                pages.add(purl)

        # Attempt to find the highest page number and create URLs up to that
        max_page = 1
        for a in soup.select(selector):
            href = a.get("href", "")
            if "page=" in href:
                try:
                    n = int(href.split("page=")[-1])
                    if n > max_page:
                        max_page = n
                except Exception:
                    continue
        for i in range(1, max_page + 1):
            pages.add(f"{album_url}?page={i}")

    return sorted(pages), soup


def universal_get_album_image_count(album_url, rules, page_cache=None):
    if page_cache is None:
        page_cache = {}
    pages, soup = universal_get_album_pages(album_url, rules, page_cache, quick_scan=False)
    count = 0
    thumb_sel = rules.get("thumb_selector")
    for idx, page in enumerate(pages):
        if idx == 0:
            current_soup = soup
        else:
            html, _ = fetch_html_cached(page, page_cache, log=lambda m: None, quick_scan=False)
            current_soup = BeautifulSoup(html, "html.parser")
        if thumb_sel:
            count += len(current_soup.select(thumb_sel))
    return count


def universal_discover_tree(root_url, rules, log=lambda msg: None, page_cache=None, quick_scan=True, cached_nodes=None):
    if page_cache is None:
        page_cache = {}
    html, _ = fetch_html_cached(root_url, page_cache, log=log, quick_scan=quick_scan)
    if isinstance(html, bytes):
        if html.startswith(b"\x1f\x8b"):
            try:
                import gzip
                html = gzip.decompress(html).decode("utf-8", "replace")
                log("[DEBUG] Decompressed gzipped body")
            except Exception as exc:
                log(f"WARNING: failed to decompress body: {exc}")
                html = html.decode("utf-8", "replace")
        else:
            html = html.decode("utf-8", "replace")
    if "livejournal.com" in root_url:
        log(f"[DEBUG] LiveJournal HTML length: {len(html)} chars")
        snippet = re.sub(r"\s+", " ", html[:800])
        log(f"[DEBUG] First 800 chars: {snippet}")
        low = snippet.lower()
        if len(html) < 2000 or any(x in low for x in ("enable javascript", "access denied")):
            log("[DEBUG] Warning: HTML looks like a challenge or error page")
    soup = BeautifulSoup(html, "html.parser")
    title_tag = soup.find("h1") or soup.find("title")
    gallery_title = title_tag.text.strip() if title_tag else root_url
    node = {
        "type": "category",
        "name": gallery_title,
        "url": root_url,
        "children": [],
        "specials": [],
        "albums": [],
    }
    albums = []

    # ------------------------------------------------------------------- #
    # 1) Generic discovery driven by CSS    (works for LiveJournal, etc.)
    # ------------------------------------------------------------------- #
    root_sel = rules.get("root_album_selector")
    if root_sel:
        for a in soup.select(root_sel):
            href = a.get("href", "")
            if not href:
                continue
            alb_url = urljoin(root_url, href)
            if any(x["url"] == alb_url for x in albums):
                continue
            albums.append({
                "type": "album",
                "name": _link_text(a) or os.path.basename(href.rstrip("/")),
                "url": alb_url,
                "image_count": "?",
            })

    # ------------------------------------------------------------------- #
    # 1-bis) LiveJournal fallback – parse the JSON in <script id="__NEXT_DATA__">
    # ------------------------------------------------------------------- #
    if not albums and "livejournal.com" in urlparse(root_url).netloc:
        data_tag = soup.find("script", id="__NEXT_DATA__")
        raw_json = None
        if data_tag:
            raw_json = (data_tag.string or data_tag.text or "").strip()
        if not raw_json:
            for scr in soup.find_all("script"):
                if not scr.string:
                    continue
                txt = scr.string
                m = re.search(r"__INITIAL_STATE__\s*=\s*({.*?});", txt, re.DOTALL)
                if m:
                    raw_json = m.group(1)
                    break
        if raw_json:
            try:
                state = json.loads(raw_json)
                candidate = (
                    _find_key(state, "albums")
                    or _find_key(state, "photoalbums")
                    or _find_key(state, "albumsList")
                    or []
                )
                if isinstance(candidate, dict):
                    iterable = candidate.values()
                else:
                    iterable = candidate
                count_before = len(albums)
                for alb in iterable:
                    if not isinstance(alb, dict):
                        continue
                    sec = str(alb.get("security", "")).lower()
                    if sec not in ("", "0", "public"):
                        continue
                    a_id = alb.get("id") or alb.get("albumId") or alb.get("aid")
                    if not a_id:
                        continue
                    title = (
                        alb.get("title")
                        or alb.get("name")
                        or f"Album {a_id}"
                    )
                    count = (
                        alb.get("itemsCount")
                        or alb.get("count")
                        or "?"
                    )
                    a_url = urljoin(root_url, f"/photo/album/{a_id}/")
                    if any(x["url"] == a_url for x in albums):
                        continue
                    albums.append(
                        {
                            "type": "album",
                            "name": title,
                            "url": a_url,
                            "image_count": count,
                        }
                    )
                if len(albums) > count_before:
                    log(
                        f"Found {len(albums) - count_before} LiveJournal albums via embedded JSON."
                    )
            except Exception as exc:
                log(
                    f"WARNING: LJ JSON parse failed ({len(raw_json)} bytes): {exc}"
                )

    # ------------------------------------------------------------------- #
    # 1-ter) LAST RESORT LJ fallback: regex-scan raw HTML for album IDs
    # ------------------------------------------------------------------- #
    if not albums and "livejournal.com" in urlparse(root_url).netloc:
        album_ids = set(re.findall(r"/photo/album/(\d+)", html))
        album_ids.update(re.findall(r'"albumId"\s*:\s*(\d+)', html))
        if album_ids:
            log(f"[DEBUG] Regex fallback found {len(album_ids)} candidate album IDs.")
            for aid in sorted(album_ids, key=int):
                a_url = urljoin(root_url, f"/photo/album/{aid}/")
                if any(x["url"] == a_url for x in albums):
                    continue
                name = None
                m = re.search(rf'(?:albumId"\s*:\s*{aid}[^{{}}]*?"title"\s*:\s*"([^"]+)")', html)
                if m:
                    name = m.group(1).strip()
                else:
                    m2 = re.search(rf'([A-Za-z0-9 _\-]{{3,80}})/photo/album/{aid}', html)
                    if m2:
                        cand = m2.group(1).rsplit('"', 1)[-1].strip()
                        if 3 < len(cand) < 80:
                            name = cand
                if not name:
                    name = f"Album {aid}"
                albums.append({
                    "type": "album",
                    "name": name,
                    "url": a_url,
                    "image_count": "?",
                })
            log(f"Added {len(album_ids)} LiveJournal albums via regex fallback.")

    # ------------------------------------------------------------------- #
    # 2) *ThePlace*-specific legacy code (kept unchanged, runs afterwards)
    # ------------------------------------------------------------------- #

    # (1) If on /photos, get all A-Z letter pages
    letter_links = []
    box_photo_letters = soup.find("div", class_="box_photo_letters")
    if box_photo_letters:
        for a in box_photo_letters.select("a.letter-item[href]"):
            l_url = urljoin(root_url, a['href'])
            letter_links.append(l_url)

    # (2) On main /photos also get the "Popular celebrities" directly
    for card in soup.select(".model-card__body a.model-card__body__title[href]"):
        alb_url = urljoin(root_url, card['href'])
        name = card.text.strip()

        count_str = None
        card_parent = card.find_parent(class_="model-card__body")
        if card_parent:
            img_count_div = card_parent.select_one(".model-card__body__data span")
            if img_count_div:
                count_str = img_count_div.next_sibling or img_count_div.text
        img_count = None
        if count_str:
            try:
                img_count = int("".join(filter(str.isdigit, count_str)))
            except Exception:
                img_count = None

        albums.append({
            "type": "album",
            "name": name,
            "url": alb_url,
            "image_count": img_count or "?",
        })

    # (3) For each letter page, fetch and add all celeb albums
    for letter_url in letter_links:
        l_html, _ = fetch_html_cached(letter_url, page_cache, log=log, quick_scan=quick_scan)
        l_soup = BeautifulSoup(l_html, "html.parser")
        for card in l_soup.select(".model-card__body a.model-card__body__title[href]"):
            alb_url = urljoin(letter_url, card['href'])
            name = card.text.strip()

            count_str = None
            card_parent = card.find_parent(class_="model-card__body")
            if card_parent:
                img_count_div = card_parent.select_one(".model-card__body__data span")
                if img_count_div:
                    count_str = img_count_div.next_sibling or img_count_div.text
            img_count = None
            if count_str:
                try:
                    img_count = int("".join(filter(str.isdigit, count_str)))
                except Exception:
                    img_count = None

            if any(x["url"] == alb_url for x in albums):
                continue
            albums.append({
                "type": "album",
                "name": name,
                "url": alb_url,
                "image_count": img_count or "?",
            })

    child_hash = compute_child_hash([], albums)
    if root_url in page_cache:
        page_cache[root_url]["child_hash"] = child_hash
    node["albums"] = albums
    node["child_hash"] = child_hash
    return node


def universal_get_all_candidate_images_from_album(album_url, rules, log=lambda msg: None, page_cache=None, quick_scan=True):
    if page_cache is None:
        page_cache = {}
    pages, soup = universal_get_album_pages(album_url, rules, page_cache, log=log, quick_scan=quick_scan)
    image_entries = []
    seen = set()
    thumb_sel = rules.get("thumb_selector")
    for idx, page in enumerate(pages):
        if idx == 0:
            current_soup = soup
        else:
            html, _ = fetch_html_cached(page, page_cache, log=log, quick_scan=quick_scan)
            current_soup = BeautifulSoup(html, "html.parser")
        for a in current_soup.select(thumb_sel or ""):
            detail_url = urljoin(page, a.get("href", ""))
            # Load the detail page to get the real image (not just the thumb)
            det_html, _ = fetch_html_cached(detail_url, page_cache, log=log, quick_scan=quick_scan)
            det_soup = BeautifulSoup(det_html, "html.parser")
            # Find the <a class="fancybox" href="..."> or the largest <img>
            full_img = None
            fancy = det_soup.select_one("a.fancybox[href]")
            if fancy:
                full_img = urljoin(detail_url, fancy["href"])
            if not full_img:
                img = det_soup.select_one("img")
                if img and "src" in img.attrs:
                    full_img = urljoin(detail_url, img["src"])
            if not full_img and rules.get("detail_image_selector"):
                tag = det_soup.select_one(rules["detail_image_selector"])
                if tag:
                    if tag.name == "img" and tag.get("src"):
                        full_img = urljoin(detail_url, tag["src"])
                    elif tag.get("href"):
                        full_img = urljoin(detail_url, tag["href"])
            # Use filename as entry name
            if full_img and full_img not in seen:
                seen.add(full_img)
                image_entries.append((os.path.basename(full_img), [full_img], detail_url))
    filtered_entries = []
    for name, candidates, referer in image_entries:
        main_url = candidates[0]
        main_url_clean = main_url.split("#", 1)[0]
        fname = os.path.basename(main_url_clean.split("?")[0])
        if is_ui_image(main_url_clean, fname):
            log(f"Skipping UI/icon image: {fname}")
            continue
        if is_probably_thumbnail(main_url_clean):
            log(f"Skipping small image (likely icon): {main_url_clean}")
            continue
        filtered_entries.append((name, candidates, referer))

    entry_urls = []
    for _, candidates, _ in filtered_entries:
        for u in candidates:
            entry_urls.append(u.split("#", 1)[0])  # ignore per-URL referer in hash
    img_hash = compute_hash_from_list(entry_urls)
    if album_url in page_cache:
        page_cache[album_url]["images"] = filtered_entries
        page_cache[album_url]["image_hash"] = img_hash
        page_cache[album_url]["images_v"] = IMAGE_EXTRACTOR_VERSION
    return filtered_entries

# -- 4chan helpers ------------------------------------------------------------

FOURCHAN_URL_RE = re.compile(
    r"(?:https?://)?(?:boards|a|i)\.4(?:chan|channel|cdn)\.org/([^/]+)/?(?:thread/(\d+))?",
    re.IGNORECASE,
)


def normalize_fourchan_url(url: str) -> str:
    """Return a canonical '4chan:board[/thread]' form for *url*."""
    url = url.strip()
    if not url:
        return "4chan"
    archived = archived_moe.parse_thread_url(url)
    if archived:
        return archived_moe.canonical_thread_url(*archived)
    if url.lower().startswith("4chan"):
        return url.rstrip("/")
    m = FOURCHAN_URL_RE.search(url)
    if m:
        board = m.group(1)
        thread = m.group(2)
        return f"4chan:{board}/{thread}" if thread else f"4chan:{board}"
    return "4chan"


def fourchan_list_boards(log=lambda msg: None):
    """Return a list of boards from the 4chan API."""
    try:
        data = fetch_json_simple("https://a.4cdn.org/boards.json")
        return data.get("boards", [])
    except Exception as e:
        log(f"Error fetching boards: {e}")
        return []


def fourchan_list_threads(board, log=lambda msg: None):
    """Return threads for *board* using the catalog API."""
    board = board.strip().strip("/")
    try:
        data = fetch_json_simple(f"https://a.4cdn.org/{board}/catalog.json")
    except Exception as e:
        log(f"Error fetching catalog for /{board}/: {e}")
        return []
    threads = []
    for page in data:
        for th in page.get("threads", []):
            subject = th.get("sub") or ""
            teaser = th.get("com", "")
            teaser = re.sub(r"<.*?>", "", teaser)[:80] if teaser else ""
            title = subject or teaser or f"Thread {th['no']}"
            threads.append({
                "thread_id": th["no"],
                "subject": title,
                "image_count": th.get("images", 0),
            })
    return threads


class FourchanThreadMissingError(RuntimeError):
    """The live 4chan API returned 404/410 for a specific thread."""


def fetch_fourchan_thread(board, thread_id):
    """Get and validate one live-thread snapshot, preserving HTTP errors."""
    url = f"https://a.4cdn.org/{board}/thread/{thread_id}.json"
    try:
        data = fetch_json_simple(url)
    except requests.HTTPError as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) in {404, 410}:
            raise FourchanThreadMissingError(
                f"Live thread /{board}/{thread_id} is no longer available"
            ) from exc
        raise
    posts = data.get("posts") if isinstance(data, dict) else None
    if (
        not isinstance(posts, list) or not posts or
        not isinstance(posts[0], dict) or
        str(posts[0].get("no")) != str(thread_id)
    ):
        raise ValueError(f"Unexpected live-thread API response for /{board}/{thread_id}")
    return data


def fourchan_thread_images(board, thread_id, log=lambda msg: None, thread_data=None):
    """Return original-media entries from one validated live 4chan snapshot."""
    board = board.strip().strip("/")
    data = thread_data if thread_data is not None else fetch_fourchan_thread(board, thread_id)
    entries = []
    for post in data["posts"]:
        if isinstance(post, dict) and "tim" in post and "ext" in post:
            fname = f"{post.get('filename', str(post['tim']))}{post['ext']}"
            url = f"https://i.4cdn.org/{board}/{post['tim']}{post['ext']}"
            entries.append((fname, [url], None))
    return fourchan_links.with_linked_files(data["posts"], entries)


def fourchan_thread_identity(url):
    """Recognize a single 4chan thread or supported third-party archive URL."""
    archived = archived_moe.parse_thread_url(url)
    if archived:
        return archived
    canonical = normalize_fourchan_url(url)
    match = re.fullmatch(r"4chan:([a-z0-9]+)/([0-9]+)", canonical, re.I)
    return (match.group(1).lower(), match.group(2)) if match else None


def archived_moe_thread_images(
    board, thread_id, log=lambda msg: None, archive_data=None,
    preferred_host="archived.moe", return_data=False,
):
    """Load FoolFuuka metadata, trying the /b/ alternate archive if necessary.

    Never convert API access denial or missing metadata into a zero-image
    result. The validated snapshot can be carried through to download to
    avoid re-requesting the archive API.
    """
    if archive_data is None:
        sources = archived_moe.thread_api_candidates(
            board, thread_id, preferred=preferred_host
        )
        denied = None
        last_failure = None
        data = None
        for api_url in sources:
            log(f"Checking archive metadata: {api_url}")
            try:
                response = _discovery_request(
                    "get", api_url, timeout=25, log=log
                )
                try:
                    response.raise_for_status()
                    candidate = archived_moe.resolve_relative_media_links(
                        response.json(), board, thread_id,
                        urlparse(api_url).hostname,
                    )
                    # A 200 challenge page or another thread is not recovery.
                    archived_moe.extract_thread(candidate, board, thread_id)
                    data = candidate
                finally:
                    response.close()
                log(f"Archived metadata available from {urlparse(api_url).hostname}.")
                break
            except requests.HTTPError as exc:
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if code in {403, 429} and denied is None:
                    denied = (api_url, code)
                last_failure = exc
                log(f"Archive metadata unavailable: HTTP {code} ({api_url})")
            except (requests.RequestException, ValueError) as exc:
                last_failure = exc
                log(f"Archive metadata unavailable at {api_url}: {exc}")
        if data is None:
            if denied:
                raise archived_moe.ArchiveAccessBlockedError(*denied)
            if isinstance(last_failure, requests.HTTPError):
                raise RuntimeError(
                    f"No archived metadata for /{board}/{thread_id} at "
                    "the configured archive endpoints."
                ) from last_failure
            if last_failure is not None:
                raise RuntimeError(
                    f"Archive metadata unavailable for /{board}/{thread_id}: "
                    f"{last_failure}"
                ) from last_failure
            raise RuntimeError(f"Archive metadata unavailable for /{board}/{thread_id}")
    else:
        log(f"Using saved archive JSON for /{board}/{thread_id}.")
        data = archive_data
    subject, entries, unavailable = archived_moe.extract_thread(
        data, board, thread_id
    )
    archive_thread = data[str(thread_id)]
    replies = archive_thread.get("posts") or {}
    posts = [archive_thread["op"]] + (
        list(replies.values()) if isinstance(replies, dict) else list(replies)
    )
    entries = fourchan_links.with_linked_files(posts, entries)
    if unavailable:
        log(
            f"Archived /{board}/{thread_id}: {unavailable} attachment(s) "
            "have no original-media location in the archive metadata."
        )
    if return_data:
        return subject, entries, data
    return subject, entries


def fourchan_output_directory(output_root, album_url, album_path):
    """Reuse the one existing live-thread folder matching an archived thread ID."""
    proposed = os.path.join(output_root, *[sanitize_name(p) for p in album_path])
    archived = archived_moe.parse_thread_url(album_url)
    if not archived:
        return proposed
    board, thread_id = archived
    parent = os.path.join(output_root, "4chan", sanitize_name(board))
    if not os.path.isdir(parent):
        return proposed
    # sanitize_name() strips parentheses from the album path created by
    # existing Copperminer versions; also support hand-named '(id)' folders.
    suffixes = (f" {thread_id}", f" ({thread_id})")
    matches = [
        name for name in os.listdir(parent)
        if name.endswith(suffixes) and os.path.isdir(os.path.join(parent, name))
    ]
    # Avoid merging two user-maintained directories if the mapping is ambiguous.
    if len(matches) == 1:
        return os.path.join(parent, matches[0])
    return proposed


def fourchan_discover_tree(root_url, log=lambda msg: None, quick_scan=True, archive_data=None):
    """Return a tree of boards and threads for 4chan."""
    canonical = normalize_fourchan_url(root_url)
    if canonical.lower() in {"4chan", "4chan:"}:
        boards = fourchan_list_boards(log=log)
        root = {
            "type": "category",
            "name": "4chan",
            "url": "4chan",
            "children": [],
            "specials": [],
            "albums": [],
        }
        for b in boards:
            root["children"].append({
                "type": "category",
                "name": f"/{b['board']}/ - {b['title']}",
                "url": f"4chan:{b['board']}",
                "children": [],
                "specials": [],
                "albums": [],
            })
        return root

    after_colon = canonical.split(":", 1)[-1]
    if "/" in after_colon:
        board, thread_id = after_colon.split("/", 1)
        board, thread_id = board.strip(), thread_id.strip()
        is_archive = archived_moe.parse_thread_url(canonical) is not None
        archive_snapshot = None
        if is_archive or archive_data is not None:
            subject, info, archive_snapshot = archived_moe_thread_images(
                board, thread_id, log=log, archive_data=archive_data,
                preferred_host=(urlparse(root_url).hostname or "archived.moe").lower(),
                return_data=True,
            )
            is_archive = True
        else:
            try:
                thread = fetch_fourchan_thread(board, thread_id)
            except FourchanThreadMissingError:
                log(
                    f"Live thread /{board}/{thread_id} has expired (HTTP 404/410); "
                    "trying third-party archive metadata."
                )
                subject, info, archive_snapshot = archived_moe_thread_images(
                    board, thread_id, log=log, return_data=True,
                )
                is_archive = True
            else:
                info = fourchan_thread_images(
                    board, thread_id, log=log, thread_data=thread
                )
                op = thread["posts"][0]
                subject = (
                    op.get("sub")
                    or re.sub(r"<.*?>", "", op.get("com", ""))[:80]
                    or f"Thread {thread_id}"
                )
        safe_subj = sanitize_folder_name(subject.strip()) or thread_id
        node = {
            "type": "category",
            "name": f"/{board}/",
            "url": f"4chan:{board}",
            "children": [],
            "specials": [],
            "albums": [
                {
                    "type": "album",
                    "name": f"{subject} ({thread_id})",
                    "url": (
                        archived_moe.canonical_thread_url(board, thread_id)
                        if is_archive else canonical
                    ),
                    "image_count": len(info),
                    "path": ["4chan", board, f"{safe_subj} ({thread_id})"],
                }
            ],
        }
        if archive_snapshot is not None:
            node["_archive_data"] = archive_snapshot
        return node

    board = after_colon.strip()
    threads = fourchan_list_threads(board, log=log)
    node = {
        "type": "category",
        "name": f"/{board}/",
        "url": canonical,
        "children": [],
        "specials": [],
        "albums": [],
    }
    for th in threads:
        safe_subj = sanitize_folder_name(th['subject'].strip()) or th['thread_id']
        node["albums"].append(
            {
                "type": "album",
                "name": f"{th['subject']} ({th['thread_id']})",
                "url": f"4chan:{board}/{th['thread_id']}",
                "image_count": th.get("image_count", 0),
                "path": ["4chan", board, f"{safe_subj} ({th['thread_id']})"],
            }
        )
    return node


# --- Yandex Images adapter ----------------------------------------------------

YANDEX_RESULT_PREFIX = "yandex-result:"
YANDEX_QUERY_PREFIX = "yandex:"
YANDEX_HTML_PREFIX = "yandex-html:"
YANDEX_RESULT_LIMIT = 300
YANDEX_SEARCH_HOSTS = ("yandex.com", "yandex.ru")
YANDEX_CAPTCHA_BODY_MARKERS = (
    "showcaptcha", "smartcaptcha", "checkcaptcha", "captcha__",
    "captcha-form", "advanced-captcha",
    "access to our service has been temporarily restricted",
)
YANDEX_CHALLENGE_TITLE_MARKERS = (
    "are you not a robot", "not a robot", "captcha", "blocked",
    "access to our service has been temporarily restricted",
)
GENERIC_DOWNLOAD_BASENAMES = {
    "orig", "original", "image", "img", "file", "download", "download.php", "proxy",
}


class YandexBlockedError(RuntimeError):
    """Raised when Yandex returns a CAPTCHA/block page instead of image results."""

    def __init__(self, message, search_url="", captcha_url="", diagnostics=""):
        super().__init__(message)
        self.search_url = search_url
        self.captcha_url = captcha_url
        self.diagnostics = diagnostics


def is_yandex_images_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    host = parsed.netloc.lower()
    return ("yandex." in host or host.endswith("ya.ru")) and "/images" in parsed.path.lower()


def is_yandex_query_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return (
        low.startswith(YANDEX_QUERY_PREFIX)
        or low.startswith(YANDEX_HTML_PREFIX)
        or is_yandex_images_url(url)
    )


def yandex_query_source_url(url: str) -> str:
    """Return the image URL, text query, or local HTML path behind a Yandex input."""
    raw = (url or "").strip()
    low = raw.lower()
    if low.startswith(YANDEX_HTML_PREFIX):
        return raw[len(YANDEX_HTML_PREFIX):].strip().strip('"')
    if low.startswith(YANDEX_QUERY_PREFIX):
        return raw.split(":", 1)[1].strip()
    if is_yandex_images_url(raw):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        for key in ("url", "img_url", "cbir_image_url"):
            vals = qs.get(key)
            if vals and vals[0]:
                return vals[0]
        for key in ("text", "q", "query"):
            vals = qs.get(key)
            if vals and vals[0]:
                return vals[0]
    return raw


def yandex_query_mode(url: str) -> str:
    """Classify a Yandex discovery input as HTML import, reverse-image search, or text search."""
    raw = (url or "").strip()
    low = raw.lower()
    if low.startswith(YANDEX_HTML_PREFIX):
        return "html"
    if is_yandex_images_url(raw):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        if any(qs.get(key, [""])[0] for key in ("url", "img_url", "cbir_image_url")):
            return "reverse"
        if any(qs.get(key, [""])[0] for key in ("text", "q", "query")):
            return "text"
        return "existing"
    query = yandex_query_source_url(raw)
    if _is_http_url(query):
        return "reverse"
    return "text"


def _yandex_search_params(url: str) -> dict:
    query = yandex_query_source_url(url)
    if _is_http_url(query):
        return {
            "rpt": "imageview",
            "url": query,
            "img_url": query,
            "text": query,
        }
    return {"text": query}


def _replace_url_host(url: str, host: str) -> str:
    parsed = urlparse(url)
    return urlunparse((parsed.scheme or "https", host, parsed.path, parsed.params, parsed.query, parsed.fragment))


def yandex_search_urls(url: str) -> list[str]:
    """Build ordered Yandex Images search URLs for retry/fallback hosts."""
    raw = (url or "").strip()
    if is_yandex_images_url(raw):
        urls = [raw]
        for host in YANDEX_SEARCH_HOSTS:
            variant = _replace_url_host(raw, host)
            if variant not in urls:
                urls.append(variant)
        return urls

    params = _yandex_search_params(raw)
    query = urlencode(params)
    return [f"https://{host}/images/search?{query}" for host in YANDEX_SEARCH_HOSTS]


def yandex_search_url(url: str) -> str:
    """Build the primary Yandex Images search URL for either text or reverse-image search."""
    urls = yandex_search_urls(url)
    return urls[0] if urls else (url or "")


def yandex_reverse_search_url(url: str) -> str:
    """Backward-compatible wrapper for callers that build a Yandex Images URL."""
    return yandex_search_url(url)


def yandex_encode_result(result: dict) -> str:
    payload = dict(result)
    payload.pop("album_url", None)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return YANDEX_RESULT_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii")


def yandex_decode_result(album_url: str) -> dict:
    if not album_url.startswith(YANDEX_RESULT_PREFIX):
        raise ValueError("not a Yandex result album URL")
    raw = album_url[len(YANDEX_RESULT_PREFIX):].encode("ascii")
    return json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))


def _first_present(mapping: dict, keys):
    for key in keys:
        if key in mapping and mapping[key] not in (None, "", []):
            return mapping[key]
    return None


def _to_int(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        m = re.search(r"\d+", value.replace(" ", ""))
        if m:
            try:
                return int(m.group(0))
            except Exception:
                return None
    return None


def _format_bytes(num):
    n = _to_int(num)
    if not n or n <= 0:
        return "?"
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.2f} MB"
    return f"{n / 1024:.1f} KB"


def _normalize_yandex_url(value, base_url: str = "") -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value:
        return ""
    if value.startswith("//"):
        return "https:" + value
    if base_url:
        parsed = urlparse(value)
        if not parsed.scheme and not parsed.netloc:
            return urljoin(base_url, value)
    return value


def _is_http_url(value) -> bool:
    value = _normalize_yandex_url(value)
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def _url_looks_media_like(url: str) -> bool:
    url = _normalize_yandex_url(url)
    if not _is_http_url(url):
        return False
    parsed = urlparse(url)
    path = parsed.path.lower()
    ext = os.path.splitext(path)[1]
    if ext in IMAGE_EXTS or ext in MEDIA_EXTS or ext in {".tif", ".tiff"}:
        return True
    host = parsed.netloc.lower()
    # Yandex stores many original image blobs under extension-less /orig endpoints.
    if "avatars.mds.yandex.net" in host or "yandex.net" in host:
        return True
    return False


def _json_walk(node):
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _json_walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _json_walk(value)


def _collect_urls(value, base_url: str = ""):
    urls = []
    if isinstance(value, str):
        value = _normalize_yandex_url(value, base_url)
        if _is_http_url(value):
            urls.append(value)
    elif isinstance(value, dict):
        for key in (
            "url", "href", "src", "img_href", "img_url", "imgUrl", "origUrl",
            "originUrl", "original", "thumb", "thumbnail", "preview", "previewUrl",
        ):
            found = _normalize_yandex_url(value.get(key), base_url)
            if _is_http_url(found):
                urls.append(found)
        for nested in value.values():
            if isinstance(nested, (dict, list, tuple)):
                urls.extend(_collect_urls(nested, base_url=base_url))
    elif isinstance(value, (list, tuple)):
        for item in value:
            urls.extend(_collect_urls(item, base_url=base_url))
    return urls


def _dedupe_keep_order(values):
    seen = set()
    out = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _parse_dimensions_from_any(value):
    if not isinstance(value, str):
        return None, None
    m = re.search(r"(\d{2,5})\s*[×xX]\s*(\d{2,5})", value)
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


def _extract_yandex_result_from_payload(payload: dict, tag=None, search_url: str = ""):
    """Convert one Yandex data-bem/data-state payload into a result dict."""
    if not isinstance(payload, dict):
        return None

    # Many tags carry {"serp-item": {...}} rather than the item itself.
    if isinstance(payload.get("serp-item"), dict):
        payload = payload["serp-item"]
    elif isinstance(payload.get("images-touch-serp-item"), dict):
        payload = payload["images-touch-serp-item"]

    direct_keys = (
        "origUrl", "originUrl", "original", "img_href", "img_url", "imgUrl",
        "imageUrl", "image_url", "dupsUrl", "preview", "thumb", "thumbnail",
    )
    if not any(k in payload for k in direct_keys) and tag is None:
        return None

    title = _first_present(payload, ("title", "text", "alt", "snippet", "snippetTitle", "rawText"))
    domain = _first_present(payload, ("domain", "site", "host", "serverName"))
    source_page = _first_present(payload, ("url", "pageUrl", "hostPageUrl", "link", "serpUrl"))

    width = _to_int(_first_present(payload, ("width", "w", "origWidth", "rawWidth", "imageWidth")))
    height = _to_int(_first_present(payload, ("height", "h", "origHeight", "rawHeight", "imageHeight")))
    size_bytes = _to_int(_first_present(payload, ("fileSizeInBytes", "fileSize", "sizeBytes", "bytes")))

    candidates = []
    preview_candidates = []
    for key in (
        "origUrl", "originUrl", "original", "img_href", "img_url", "imgUrl", "imageUrl", "image_url",
    ):
        value = _normalize_yandex_url(payload.get(key), search_url)
        if _is_http_url(value):
            candidates.append(value)

    for key in ("preview", "dups", "dupsList", "sizes", "otherSizes", "thumb", "thumbnail", "previewUrl", "img_src", "src"):
        value = payload.get(key)
        urls = _collect_urls(value, base_url=search_url)
        if key in ("preview", "thumb", "thumbnail", "previewUrl", "img_src", "src"):
            preview_candidates.extend(urls)
        else:
            candidates.extend(urls)

    # Parse nested dicts for dimensions and extra media candidates, but avoid using
    # arbitrary source pages as first-choice image URLs unless they look media-like.
    for node in _json_walk(payload):
        if not isinstance(node, dict):
            continue
        if width is None:
            width = _to_int(_first_present(node, ("width", "w", "origWidth", "rawWidth", "imageWidth")))
        if height is None:
            height = _to_int(_first_present(node, ("height", "h", "origHeight", "rawHeight", "imageHeight")))
        if size_bytes is None:
            size_bytes = _to_int(_first_present(node, ("fileSizeInBytes", "fileSize", "sizeBytes", "bytes")))
        for key in ("origUrl", "originUrl", "img_href", "img_url", "imgUrl", "imageUrl", "image_url"):
            value = _normalize_yandex_url(node.get(key), search_url)
            if _is_http_url(value):
                candidates.append(value)
        for key in ("thumb", "thumbnail", "previewUrl", "img_src", "src"):
            value = _normalize_yandex_url(node.get(key), search_url)
            if _is_http_url(value):
                preview_candidates.append(value)

    if tag is not None:
        for attr in ("href", "src"):
            value = tag.get(attr)
            if value:
                resolved = urljoin(search_url, value)
                if _url_looks_media_like(resolved):
                    candidates.append(resolved)
                elif source_page is None and _is_http_url(resolved):
                    source_page = resolved
        img = tag.find("img")
        if img:
            for attr in ("src", "data-src", "data-lazy-src"):
                value = img.get(attr)
                if value:
                    preview_candidates.append(urljoin(search_url, value))
            if not title:
                title = img.get("alt")
        text = tag.get_text(" ", strip=True)
        if not width or not height:
            w2, h2 = _parse_dimensions_from_any(text)
            width = width or w2
            height = height or h2

    # If source_page itself is an image endpoint, include it as a candidate; otherwise keep it only for opening/referrer.
    if isinstance(source_page, str):
        source_page = urljoin(search_url, source_page)
        if _url_looks_media_like(source_page):
            candidates.append(source_page)

    candidates = _dedupe_keep_order([u for u in candidates if _is_http_url(u)])
    preview_candidates = _dedupe_keep_order([u for u in preview_candidates if _is_http_url(u)])
    candidates_media_first = [u for u in candidates if _url_looks_media_like(u)]
    candidates_other = [u for u in candidates if u not in candidates_media_first]
    candidates = candidates_media_first + candidates_other

    thumbnail_url = preview_candidates[0] if preview_candidates else (candidates[0] if candidates else None)
    if not candidates and thumbnail_url:
        candidates = [thumbnail_url]

    if not candidates and not thumbnail_url:
        return None

    if isinstance(title, (dict, list)):
        title = None
    title = str(title).strip() if title else "Yandex image result"
    if isinstance(domain, (dict, list)):
        domain = None
    domain = str(domain).strip() if domain else (urlparse(source_page).netloc if source_page else "")

    return {
        "title": title,
        "domain": domain,
        "source_page_url": source_page if _is_http_url(source_page) else None,
        "image_url": candidates[0] if candidates else thumbnail_url,
        "thumbnail_url": thumbnail_url,
        "candidate_urls": _dedupe_keep_order(candidates + preview_candidates),
        "width": width,
        "height": height,
        "pixels": (width or 0) * (height or 0),
        "size_bytes": size_bytes,
        "search_url": search_url,
    }


def _yandex_result_key(result: dict):
    primary = result.get("image_url") or result.get("thumbnail_url") or ""
    if primary:
        return primary.split("?", 1)[0]
    return result.get("source_page_url") or result.get("title") or ""


def _yandex_json_objects_near_markers(text: str, markers, max_objects: int = 250):
    """Yield valid JSON objects found around marker strings in inline Yandex state."""
    if not text:
        return
    yielded = set()
    positions = []
    for marker in markers:
        start = 0
        while True:
            pos = text.find(marker, start)
            if pos < 0:
                break
            positions.append(pos)
            start = pos + len(marker)
            if len(positions) >= max_objects * 3:
                break
        if len(positions) >= max_objects * 3:
            break

    for pos in sorted(set(positions)):
        starts = []
        cursor = pos
        # Try the nearest few containing object starts. The nearest object is often
        # the result item itself; the next outer object can contain useful nested state.
        for _ in range(4):
            start = text.rfind("{", 0, cursor + 1)
            if start < 0:
                break
            starts.append(start)
            cursor = start - 1

        for start in starts:
            if start in yielded:
                continue
            depth = 0
            in_string = False
            escape = False
            end = None
            for idx in range(start, min(len(text), start + 350000)):
                ch = text[idx]
                if in_string:
                    if escape:
                        escape = False
                    elif ch == "\\":
                        escape = True
                    elif ch == '"':
                        in_string = False
                    continue
                if ch == '"':
                    in_string = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = idx + 1
                        break
            if end is None:
                continue
            raw = text[start:end]
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            yielded.add(start)
            if isinstance(obj, dict):
                yield obj
            if len(yielded) >= max_objects:
                return


def _yandex_page_title(html: str) -> str:
    try:
        soup = BeautifulSoup(html or "", "html.parser")
        return soup.title.get_text(" ", strip=True) if soup.title else ""
    except Exception:
        return ""


def _yandex_is_challenge(html: str, response=None) -> bool:
    final_url = (getattr(response, "url", "") or "").lower() if response is not None else ""
    title = _yandex_page_title(html).lower()
    low = (html or "").lower()
    if "showcaptcha" in final_url or "smartcaptcha" in final_url:
        return True
    if any(marker in title for marker in YANDEX_CHALLENGE_TITLE_MARKERS):
        return True
    # Body checks stay limited to structural CAPTCHA markers. Normal SERPs can
    # contain generic query/result text such as "captcha", "robot", or "blocked".
    return any(marker in low for marker in YANDEX_CAPTCHA_BODY_MARKERS)


def _yandex_has_serp_markers(html: str) -> bool:
    low = (html or "").lower()
    return any(
        marker in low
        for marker in (
            "serp-item",
            "images-touch-serp-item",
            "img_href",
            "origurl",
            "originurl",
            "serp-list",
            "cbir",
            "imagescontentimage",
        )
    )


def _yandex_page_diagnostics(html: str, response=None) -> str:
    parts = []
    if response is not None:
        parts.append(f"status={getattr(response, 'status_code', '?')}")
        final_url = getattr(response, "url", "") or ""
        if final_url:
            parts.append(f"final_url={final_url[:180]}")
    if html is not None:
        parts.append(f"bytes={len(html.encode('utf-8', errors='ignore'))}")
        title = _yandex_page_title(html)
        if title:
            parts.append(f"title={title[:120]}")
        if _yandex_is_challenge(html, response=response):
            parts.append("possible_challenge_or_block=1")
        marker_counts = []
        low = (html or "").lower()
        for marker in ("serp-item", "img_href", "origUrl", "preview", "serp-list", "cbir"):
            count = low.count(marker.lower())
            if count:
                marker_counts.append(f"{marker}:{count}")
        if marker_counts:
            parts.append("markers=" + ",".join(marker_counts))
    return "; ".join(parts)


def _yandex_browser_cookies(log=lambda msg: None):
    """Best-effort import of local browser cookies for Yandex challenge sessions."""
    try:
        import browser_cookie3  # Optional dependency; see requirements.txt.
    except Exception as exc:
        log(f"Yandex browser-cookie retry unavailable: browser_cookie3 is not installed/importable ({exc}).")
        return None

    jar = requests.cookies.RequestsCookieJar()
    loaded = []
    domains = (".yandex.com", "yandex.com", ".yandex.ru", "yandex.ru", ".ya.ru", "ya.ru")
    loaders = (
        ("Chrome", getattr(browser_cookie3, "chrome", None)),
        ("Edge", getattr(browser_cookie3, "edge", None)),
        ("Firefox", getattr(browser_cookie3, "firefox", None)),
        ("Brave", getattr(browser_cookie3, "brave", None)),
        ("Chromium", getattr(browser_cookie3, "chromium", None)),
        ("Opera", getattr(browser_cookie3, "opera", None)),
    )
    for browser_name, loader in loaders:
        if loader is None:
            continue
        before = len(jar)
        for domain in domains:
            try:
                cookie_jar = loader(domain_name=domain)
            except Exception:
                continue
            try:
                for cookie in cookie_jar:
                    jar.set_cookie(cookie)
            except Exception:
                continue
        if len(jar) > before:
            loaded.append(browser_name)

    if loaded:
        log(f"Yandex browser-cookie retry loaded {len(jar)} cookie(s) from: {', '.join(sorted(set(loaded)))}.")
        return jar
    log("Yandex browser-cookie retry found no usable Yandex cookies in local browsers.")
    return None


def _yandex_headers_for(search_url: str) -> dict:
    parsed = urlparse(search_url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://yandex.com"
    return {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": origin + "/images/",
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-User": "?1",
    }


def _yandex_fetch_search_html(search_urls, log=lambda msg: None, reuse_browser_cookies=False):
    """Fetch a Yandex result page, retrying alternate hosts and optional browser cookies."""
    blocked = []
    non_serp = []
    cookie_modes = [(None, "plain session")]

    for mode_idx, (cookies, label) in enumerate(cookie_modes):
        for search_url in search_urls:
            headers = _yandex_headers_for(search_url)
            try:
                resp = session.get(search_url, headers=headers, cookies=cookies, timeout=25, allow_redirects=True)
                resp.raise_for_status()
            except Exception as exc:
                log(f"Yandex request failed via {label}: {search_url} ({exc})")
                continue

            if _yandex_is_challenge(resp.text, response=resp):
                diag = _yandex_page_diagnostics(resp.text, response=resp)
                blocked.append((search_url, getattr(resp, "url", "") or search_url, diag))
                log(f"Yandex returned challenge/block page via {label}: {diag}")
                continue
            if not _yandex_has_serp_markers(resp.text):
                diag = _yandex_page_diagnostics(resp.text, response=resp)
                non_serp.append((search_url, diag))
                log(f"Yandex returned a non-SERP page via {label}: {diag}")
                continue

            if mode_idx > 0:
                log(f"Yandex request succeeded with {label}: {search_url}")
            return resp, search_url

        # Only attempt browser cookies after the plain session is blocked/empty.
        if mode_idx == 0 and reuse_browser_cookies:
            browser_cookies = _yandex_browser_cookies(log=log)
            if browser_cookies:
                cookie_modes.append((browser_cookies, "browser cookies"))
        elif mode_idx == 0:
            log("Yandex browser-cookie retry skipped; browser cookie reuse is not enabled.")

    if blocked:
        primary_search, captcha_url, diagnostics = blocked[-1]
        raise YandexBlockedError(
            "Yandex returned a CAPTCHA/block page instead of image results. "
            "Open the Yandex request URL in your browser, solve the challenge if shown, then retry. "
            "If requests are still blocked, save the browser result page as HTML and import it with the Yandex HTML button.",
            search_url=primary_search,
            captcha_url=captcha_url,
            diagnostics=diagnostics,
        )
    if non_serp:
        _, diagnostics = non_serp[-1]
        raise RuntimeError("Yandex returned no usable image result page. Diagnostics: " + diagnostics)
    raise RuntimeError("Yandex request failed for every candidate URL.")


def yandex_extract_results(html: str, search_url: str, log=lambda msg: None):
    soup = BeautifulSoup(html, "html.parser")
    results = []
    seen = set()

    def add_result(result):
        if not result:
            return
        key = _yandex_result_key(result)
        related_keys = [key]
        related_keys.extend((result.get("candidate_urls") or []))
        if result.get("thumbnail_url"):
            related_keys.append(result["thumbnail_url"])
        norm_related = [k.split("?", 1)[0] for k in related_keys if k]
        if not key or any(k in seen for k in norm_related):
            return
        seen.update(norm_related)
        result["result_order"] = len(results) + 1
        result["index"] = result["result_order"]
        results.append(result)

    # Primary desktop Yandex path: result cards with embedded data-bem JSON.
    for tag in soup.find_all(attrs={"data-bem": True}):
        raw = tag.get("data-bem") or ""
        if not any(marker in raw for marker in ("serp-item", "img_href", "origUrl", "preview")):
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        if isinstance(payload, dict) and ("serp-item" in payload or "images-touch-serp-item" in payload):
            add_result(_extract_yandex_result_from_payload(payload, tag=tag, search_url=search_url))
            continue
        for node in _json_walk(payload):
            if isinstance(node, dict):
                add_result(_extract_yandex_result_from_payload(node, tag=tag, search_url=search_url))
                if len(results) >= YANDEX_RESULT_LIMIT:
                    break
        if len(results) >= YANDEX_RESULT_LIMIT:
            break

    # Secondary path: other inline state holders used by some Yandex layouts.
    if len(results) < 5:
        for attr in ("data-state", "data-props", "data-initial-state"):
            for tag in soup.find_all(attrs={attr: True}):
                raw = tag.get(attr) or ""
                if not any(marker in raw for marker in ("serp-item", "img_href", "origUrl", "preview", "thumbnail")):
                    continue
                try:
                    payload = json.loads(raw)
                except Exception:
                    continue
                for node in _json_walk(payload):
                    if isinstance(node, dict):
                        add_result(_extract_yandex_result_from_payload(node, tag=tag, search_url=search_url))
                        if len(results) >= YANDEX_RESULT_LIMIT:
                            break
                if len(results) >= YANDEX_RESULT_LIMIT:
                    break

    # Some Yandex responses keep result state in inline scripts rather than data-*
    # attributes. Parse valid JSON objects near result markers without evaluating JS.
    if len(results) < 5:
        markers = ("serp-item", "images-touch-serp-item", "img_href", "origUrl", "originUrl", "preview")
        for script in soup.find_all("script"):
            text = script.string or script.get_text(" ", strip=False) or ""
            if not any(marker in text for marker in markers):
                continue
            for payload in _yandex_json_objects_near_markers(text, markers):
                for node in _json_walk(payload):
                    if isinstance(node, dict):
                        add_result(_extract_yandex_result_from_payload(node, tag=None, search_url=search_url))
                        if len(results) >= YANDEX_RESULT_LIMIT:
                            break
                if len(results) >= YANDEX_RESULT_LIMIT:
                    break
            if len(results) >= YANDEX_RESULT_LIMIT:
                break

    # Last-resort HTML fallback for cards where only an anchor/img pair is available.
    if len(results) < 5:
        for tag in soup.select(".serp-item, .serp-item__link, .CbirSites-Item, .ImagesContentImage, a[href]"):
            add_result(_extract_yandex_result_from_payload({}, tag=tag, search_url=search_url))
            if len(results) >= YANDEX_RESULT_LIMIT:
                break

    # Prefer larger-known-resolution results while preserving all extracted entries.
    results.sort(key=lambda r: (r.get("pixels") or 0, r.get("size_bytes") or 0), reverse=True)
    for idx, result in enumerate(results, 1):
        result["index"] = idx
    log(f"Yandex parser extracted {len(results)} image result(s).")
    return results[:YANDEX_RESULT_LIMIT]


def yandex_discover_tree(root_url, log=lambda msg: None, quick_scan=True, reuse_browser_cookies=False):
    query_url = yandex_query_source_url(root_url)
    mode = yandex_query_mode(root_url)

    response = None
    search_url = yandex_search_url(root_url)
    if mode == "html":
        html_path = query_url
        log(f"Yandex HTML import: {html_path}")
        try:
            with open(html_path, "r", encoding="utf-8", errors="ignore") as f:
                html = f.read()
        except Exception as exc:
            raise RuntimeError(f"Failed to read Yandex HTML file: {exc}")
        # Use Yandex as the parser base URL so relative / protocol-relative assets
        # in browser-saved HTML resolve the same way as a live Yandex page.
        search_url = "https://yandex.com/images/search?imported_html=1"
    else:
        search_urls = yandex_search_urls(root_url)
        if mode == "text":
            log(f"Yandex image text search: {query_url}")
        elif mode == "reverse":
            log(f"Yandex reverse image search: {query_url}")
        else:
            log(f"Yandex Images search URL: {search_url}")
        for idx, candidate in enumerate(search_urls, 1):
            suffix = "" if idx == 1 else " (fallback)"
            log(f"Yandex request URL{suffix}: {candidate}")
        response, search_url = _yandex_fetch_search_html(
            search_urls,
            log=log,
            reuse_browser_cookies=reuse_browser_cookies,
        )
        html = response.text

    if _yandex_is_challenge(html, response=response):
        diagnostics = _yandex_page_diagnostics(html, response=response)
        if mode == "html":
            raise RuntimeError(
                "Imported Yandex HTML is a CAPTCHA/block page, not a saved image result page. "
                "Open a Yandex Images result page in your browser after solving the challenge, "
                "save that result page as HTML, then import the saved file. Diagnostics: " + diagnostics
            )
        raise YandexBlockedError(
            "Yandex returned a CAPTCHA/block page instead of image results.",
            search_url=search_url,
            captcha_url=getattr(response, "url", "") if response is not None else search_url,
            diagnostics=diagnostics,
        )
    if mode == "html" and not _yandex_has_serp_markers(html):
        diagnostics = _yandex_page_diagnostics(html, response=response)
        raise RuntimeError(
            "Imported Yandex HTML does not look like a saved Yandex Images result page. "
            "Open a Yandex Images result page in your browser, save that page as HTML, "
            "then import the saved file. Diagnostics: " + diagnostics
        )

    results = yandex_extract_results(html, search_url, log=log)
    if not results:
        diag = _yandex_page_diagnostics(html, response=response)
        log("Yandex empty-result diagnostics: " + diag)
        # Do not silently treat a no-result parser path as success when the page
        # clearly was not a usable image SERP. This is how CAPTCHA pages used to
        # become a fake successful discovery with zero albums.
        if mode != "html" and (response is not None) and not _yandex_has_serp_markers(html):
            raise RuntimeError(
                "Yandex returned no parseable image results. Diagnostics: " + diag
            )

    query_label = os.path.basename(urlparse(query_url).path) or query_url
    query_label = sanitize_folder_name(unquote(query_label))[:80] or "query"
    root = {
        "type": "category",
        "name": f"Yandex Images - {query_label}",
        "url": root_url,
        "children": [],
        "specials": [],
        "albums": [],
        "adapter": "yandex",
        "yandex_results": [],
    }

    for idx, result in enumerate(results, 1):
        result = dict(result)
        result["index"] = idx
        result["search_url"] = search_url
        width, height = result.get("width"), result.get("height")
        dim = f"{width}x{height}" if width and height else "unknown"
        domain = result.get("domain") or urlparse(result.get("source_page_url") or result.get("image_url") or "").netloc
        domain_safe = sanitize_folder_name(domain or "source")[:60] or "source"
        title = result.get("title") or "Yandex image result"
        album_name = f"{idx:03d} - {dim} - {domain or 'unknown'}"
        if title and title != "Yandex image result":
            album_name += f" - {title[:90]}"
        album_url = yandex_encode_result(result)
        result["album_url"] = album_url
        root["yandex_results"].append(result)
        root["albums"].append({
            "type": "album",
            "name": album_name,
            "url": album_url,
            "image_count": 1,
            "path": ["Yandex", query_label, f"{idx:03d}_{dim}_{domain_safe}"],
            "adapter": "yandex",
            "preview_url": result.get("thumbnail_url"),
            "width": width,
            "height": height,
            "size_bytes": result.get("size_bytes"),
        })
    return root


def yandex_result_image_entries(album_url, log=lambda msg: None):
    result = yandex_decode_result(album_url)
    candidates = _dedupe_keep_order(result.get("candidate_urls") or [])
    if result.get("image_url"):
        candidates = _dedupe_keep_order([result["image_url"]] + candidates)
    if result.get("thumbnail_url"):
        candidates = _dedupe_keep_order(candidates + [result["thumbnail_url"]])
    referer = result.get("source_page_url") or result.get("search_url") or "https://yandex.com/images/"
    encoded = [f"{u}#__ref__={quote(referer or '', safe='')}" for u in candidates if _is_http_url(u)]
    width, height = result.get("width"), result.get("height")
    dim = f"{width}x{height}" if width and height else "unknown"
    domain = sanitize_folder_name(result.get("domain") or urlparse(referer).netloc or "source")[:60]
    name = f"yandex_{int(result.get('index') or 0):03d}_{dim}_{domain}"
    return [(name, encoded, referer, name)]


PAGE_CACHE_FRESH_SECONDS = 300
# Slow down Coppermine *before* the first failure, including image transfers.
# Host-wide reservation ensures category pages and download workers share slots.
COPPERMINE_REQUEST_INTERVAL_SECONDS = 3.0
PAGE_REQUEST_RETRY_DELAY = 1.0
PAGE_REQUEST_RETRYABLE_STATUSES = {403, 404, 429, 500, 502, 503, 504}
PAGE_REQUEST_INITIAL_BACKOFF = 0.15
PAGE_REQUEST_MAX_BACKOFF = 2.0
PAGE_REQUEST_RECOVERY_SUCCESSES = 8
_page_request_lock = threading.Lock()
_page_request_state = {}


def _same_origin_referer(url):
    """Return an origin-level Referer for a gallery-page request."""
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/"
    return url


def _page_state(url):
    host = urlparse(url).netloc.lower()
    if not host:
        return None, None
    return host, _page_request_state.setdefault(
        host,
        {"delay": 0.0, "last_request": 0.0, "successes": 0},
    )


def _wait_for_page_request(url, stop_flag=None):
    """Apply adaptive pacing only while a host is recovering from failures."""
    with _page_request_lock:
        host, state = _page_state(url)
        if not host:
            return
        delay = state["delay"]
        if delay <= 0:
            state["last_request"] = time.monotonic()
            return
        now = time.monotonic()
        scheduled = max(now, state["last_request"] + delay)
        state["last_request"] = scheduled

    wait_time = scheduled - now
    if wait_time > 0:
        if stop_flag is not None:
            if stop_flag.wait(wait_time):
                raise PacingCancelled("Discovery cancelled during host backoff")
        else:
            time.sleep(wait_time)


def _activate_page_backoff(url, *, severe=False):
    """Increase host pacing after a confirmed transient failure."""
    with _page_request_lock:
        host, state = _page_state(url)
        if not host:
            return
        floor = 0.5 if severe else PAGE_REQUEST_INITIAL_BACKOFF
        current = state["delay"]
        state["delay"] = min(
            PAGE_REQUEST_MAX_BACKOFF,
            max(floor, current * 2 if current else floor),
        )
        state["successes"] = 0


def _record_page_success(url):
    """Gradually return a recovering host to unthrottled operation."""
    with _page_request_lock:
        host, state = _page_state(url)
        if not host or state["delay"] <= 0:
            return
        state["successes"] += 1
        if state["successes"] < PAGE_REQUEST_RECOVERY_SUCCESSES:
            return
        state["delay"] *= 0.5
        state["successes"] = 0
        if state["delay"] < 0.05:
            state["delay"] = 0.0


def _page_retry_delay(response):
    """Return the cooldown before retrying a transient-looking response."""
    retry_after = (
        response.headers.get("Retry-After")
        if getattr(response, "headers", None)
        else None
    )
    try:
        if retry_after is not None:
            return max(PAGE_REQUEST_RETRY_DELAY, float(retry_after))
    except (TypeError, ValueError):
        pass
    return PAGE_REQUEST_RETRY_DELAY


def _discovery_request(
    method,
    url,
    headers=None,
    timeout=20,
    log=lambda msg: None,
    indent="",
    stop_flag=None,
):
    """Issue a gallery-page request with adaptive host backoff and one retry."""
    request_headers = {"Referer": _same_origin_referer(url)}
    if headers:
        request_headers.update(headers)

    requester = getattr(session, method.lower())
    first_status = None
    for attempt in range(2):
        if stop_flag is not None and stop_flag.is_set():
            raise PacingCancelled("Discovery cancelled before next request")
        if stop_flag is not None:
            _wait_for_page_request(url, stop_flag=stop_flag)
        else:
            _wait_for_page_request(url)
        request_options = {
            "headers": request_headers,
            "allow_redirects": True,
            "timeout": timeout,
        }
        if stop_flag is not None:
            request_options["_pacing_stop_event"] = stop_flag
        response = requester(url, **request_options)
        status = response.status_code
        if status in {403, 429}:
            # Access denial is not a signal to hammer the same host again.
            _activate_page_backoff(url, severe=True)
            details = []
            # Log bounded, non-sensitive diagnostics instead of challenge HTML,
            # cookies, server-set tokens, or request authentication headers.
            for name in ("Server", "Retry-After", "CF-Mitigated", "CF-Ray"):
                value = response.headers.get(name) if response.headers else None
                if value:
                    details.append(f"{name}={str(value).strip()[:80]!r}")
            diagnostic = f" ({', '.join(details)})" if details else ""
            log(
                f"{indent}HTTP {status} from {url}{diagnostic}; "
                "stopping discovery requests to this host"
            )
            return response
        if status not in PAGE_REQUEST_RETRYABLE_STATUSES:
            if first_status == 404:
                # A 404 followed by success is direct evidence that this host can
                # use 404 as a transient anti-burst response.
                _activate_page_backoff(url)
            _record_page_success(url)
            return response

        if attempt == 1:
            # Two consecutive 404s are treated as a genuinely missing resource;
            # don't punish the whole host for stale Coppermine links.
            if status != 404:
                _activate_page_backoff(url, severe=status in {403, 429})
            return response

        first_status = status
        if status != 404:
            _activate_page_backoff(url, severe=status in {403, 429})
        delay = _page_retry_delay(response)
        log(
            f"{indent}HTTP {status} from {url}; "
            f"retrying after {delay:g}s"
        )
        if stop_flag is not None:
            if stop_flag.wait(delay):
                raise PacingCancelled("Discovery cancelled during retry delay")
        else:
            time.sleep(delay)

    return response


def fetch_html_cached(url, page_cache, log=lambda msg: None, quick_scan=True, indent="", stop_flag=None, referer=None):
    """Fetch gallery HTML with at most one HTTP request per cache revalidation.

    A conditional GET replaces the previous HEAD + GET pair. A blocking 403/429
    must propagate to discovery, including for stale cached pages, so that the
    crawler stops contacting that host instead of treating a block as success.
    """
    if stop_flag is not None and stop_flag.is_set():
        raise PacingCancelled("Discovery cancelled")
    entry = page_cache.get(url)
    if entry and not quick_scan and entry.get("final_url"):
        log(f"{indent}Using cached page: {url}")
        return entry["html"], False

    if entry and quick_scan and entry.get("final_url"):
        timestamp = entry.get("timestamp")
        if timestamp is not None and time.time() - timestamp <= PAGE_CACHE_FRESH_SECONDS:
            log(f"{indent}Using fresh cached page: {url}")
            return entry["html"], False

    headers = {"Referer": referer} if referer is not None else {}
    if entry and quick_scan:
        if entry.get("etag"):
            headers["If-None-Match"] = entry["etag"]
        if entry.get("last_modified"):
            headers["If-Modified-Since"] = entry["last_modified"]

    try:
        resp = _discovery_request(
            "get", url, headers=headers or None, timeout=20,
            log=log, indent=indent, stop_flag=stop_flag,
        )
        if entry and resp.status_code == 304:
            entry["timestamp"] = time.time()
            if getattr(resp, "url", None):
                entry["final_url"] = resp.url
            log(f"{indent}Using cached page (304): {url}")
            return entry["html"], False
        resp.raise_for_status()
        html = resp.text
        new_hash = hashlib.sha1(html.encode("utf-8")).hexdigest()
        old_hash = (
            entry.get("html_hash")
            or hashlib.sha1(entry["html"].encode("utf-8")).hexdigest()
        ) if entry else None
        changed = old_hash != new_hash
        metadata = {
            "html": html,
            "html_hash": new_hash,
            "timestamp": time.time(),
            "etag": resp.headers.get("ETag"),
            "last_modified": resp.headers.get("Last-Modified"),
            "final_url": resp.url,
        }
        if entry and not changed:
            # Preserve expensive album-image and child-list extraction on a
            # byte-identical 200 response (some servers don't send validators).
            entry.update(metadata)
        else:
            page_cache[url] = metadata
        log(
            f"{indent}Fetched: {url} -> {resp.url}"
            if resp.url != url else f"{indent}Fetched: {url}"
        )
        return html, changed
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if isinstance(exc, PacingCancelled) or status in {403, 429} or not entry:
            raise
        # A transient failure must not delete a usable cached page.
        log(f"{indent}Using cached page after revalidation failed: {url}")
        return entry["html"], False

BASE_URL = ""  # Will be set from GUI

# Single User-Agent used for all outbound HTTP requests. Some sites,
# including 4chan, are sensitive to persistent connections or unusual
# headers, so we keep it simple.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/138.0.0.0 Safari/537.36"
)

session = PacedSession()
session.headers.update({'User-Agent': DEFAULT_USER_AGENT})
session.headers.update({
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.livejournal.com/",
    "Connection": "keep-alive",
})

CACHE_DIR = ".coppermine_cache"
# Version 4 drops trees that incorrectly persisted breadcrumb/backlink
# placeholders as incomplete categories. Page HTML remains reusable.
TREE_CACHE_VERSION = 4
IMAGE_EXTRACTOR_VERSION = 5
DOWNLOAD_WORKERS = 4


# The per-host pacer is attached to the shared session. All requests through
# this session (including IMDb GraphQL pagination) use the same scheduler.
IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.bmp', '.webp')
MEDIA_EXTS = ('.webm', '.mp4', '.gif')

def undersized_image_dimensions(path, min_width=0, min_height=0):
    """Return dimensions when an image fails either minimum."""
    if not min_width and not min_height:
        return None
    if Image is None:
        raise RuntimeError("Pillow is required for image-resolution filtering")
    with Image.open(path) as image:
        width, height = image.size
    return (width, height) if width < min_width or height < min_height else None


class UndersizedImageError(Exception):
    """An image candidate is below the requested minimum resolution."""


def _coppermine_image_key(url):
    """Stable asset key shared by original, normal, and thumbnail variants.

    Normalize encoded spaces without changing the query or decoding reserved
    URL separators. This key is for Coppermine image identity only.
    """
    parsed = urlparse(str(url).split("#", 1)[0])
    parts = [p for p in re.sub(r"(?i)%20", " ", parsed.path).split("/")
             if p and p != "thumbs"]
    if not parts:
        return None
    name = parts[-1]
    for prefix in ("normal_", "thumb_", "full_", "orig_"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    stem, ext = os.path.splitext(name)
    for suffix in ("-normal", "_normal", "-thumb", "_thumb"):
        if stem.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    path = "/" + "/".join(parts[:-1] + [stem + ext])
    return (parsed.scheme.lower(), parsed.netloc.lower(), path.lower())


_ORIGINAL_DIMENSIONS_RE = re.compile(
    r"\b(?:dimensions?|resolution|original.size)\s*[:=]\s*"
    r"(\d{2,6})\s*[x×]\s*(\d{2,6})",
    re.I,
)


def _coppermine_listing_dimensions(anchor):
    """Find *original* dimensions explicitly provided by the thumbnail UI.

    Never use an img element's width/height attributes: those describe the
    rendered thumbnail, not the original JPEG. Limit nearby markup to a single
    linked image so neighboring thumbnails cannot supply each other's size.
    """
    nodes = [anchor]
    nodes.extend(anchor.find_all(["img", "span"], limit=12))
    cell = anchor.find_parent(["td", "li", "article"])
    if cell is not None and len(cell.find_all(
        "a", href=lambda href: href and "displayimage.php" in href
    )) == 1:
        nodes.append(cell)
        nodes.extend(cell.find_all(
            class_=lambda value: value and "thumb_dimensions" in (
                value if isinstance(value, list) else str(value).split()
            )
        ))
    for node in nodes:
        values = []
        for name in ("title", "onmouseover", "data-tooltip", "data-original-size",
                     "data-dimensions", "data-content"):
            value = node.get(name)
            if isinstance(value, str):
                values.append(value)
        if "thumb_dimensions" in node.get("class", []):
            values.append("Dimensions: " + node.get_text(" ", strip=True))
        for value in values:
            match = _ORIGINAL_DIMENSIONS_RE.search(value)
            if match:
                width, height = map(int, match.groups())
                if width > 0 and height > 0:
                    return width, height
    return None


def _coppermine_image_dimensions_on_page(soup, album_url):
    """Map known full-size asset URLs to original sizes with zero extra I/O."""
    dimensions = {}
    for anchor in soup.find_all("a", href=True):
        if "displayimage.php" not in anchor["href"]:
            continue
        size = _coppermine_listing_dimensions(anchor)
        if size is None:
            continue
        img = anchor.find("img", src=True)
        if img is None:
            continue
        thumb = urljoin(album_url, img["src"])
        variants = coppermine_url_variants(thumb)
        if not variants:
            continue
        key = _coppermine_image_key(variants[0])
        if key is not None:
            dimensions["|".join(key)] = list(size)
    return dimensions


def _coppermine_filter_listed_images(
    entries, page_cache, album_pages, min_width, min_height, log,
    skipped_stats=None,
):
    if not min_width and not min_height:
        return entries
    sizes = {}
    for page in album_pages:
        sizes.update((page_cache.get(page) or {}).get("image_dimensions", {}))
    filtered, count = [], 0
    for entry in entries:
        key = _coppermine_image_key(_decode_candidate_metadata(entry[1][0])[0])
        size = sizes.get("|".join(key)) if key is not None else None
        if size is not None and (size[0] < min_width or size[1] < min_height):
            count += 1
        else:
            filtered.append(entry)
    if count:
        log(
            f"Prefiltered {count} undersized image(s) using original dimensions "
            "already present in Coppermine album pages (no image requests)."
        )
        if skipped_stats is not None:
            skipped_stats["skipped_small"] = skipped_stats.get("skipped_small", 0) + count
    return filtered


def _thumbnail_candidate(url):
    """Recognize generated Coppermine thumbnails, not arbitrary image URLs."""
    path = urlparse(url).path.lower()
    basename = path.rsplit("/", 1)[-1]
    return (
        basename.startswith("thumb_") or "/thumbs/" in path
        or basename.endswith("_thumb.jpg") or basename.endswith("-thumb.jpg")
        or basename.endswith("_thumb.png") or basename.endswith("-thumb.png")
    )


def _request_url_key(url):
    """Treat literal spaces and percent-encoded spaces as the same request."""
    parsed = urlparse(url)
    return urlunparse(parsed._replace(
        path=re.sub(r"(?i)%20", " ", parsed.path),
        fragment="",
    ))


def get_soup(url, log=lambda msg: None, referer=None):
    headers = {"Referer": referer} if referer else None
    resp = _discovery_request(
        "get",
        url,
        headers=headers,
        timeout=20,
        log=log,
    )
    resp.raise_for_status()
    return BeautifulSoup(resp.text, "html.parser")

def fetch_json_simple(url: str):
    """Return JSON while honoring the official 4chan API request-rate rule."""
    if urlparse(url).hostname == "a.4cdn.org":
        # 4chan's API documents no more than one metadata request/second.
        session.pacer.set_host_min_interval(url, 1.0)
        # The shared session has a LiveJournal Referer for a different adapter.
        # Suppress it for official 4chan metadata rather than presenting an
        # unrelated origin to the API. Requests removes headers set to None.
        response = session.get(url, headers={"Referer": None})
    else:
        response = session.get(url)
    response.raise_for_status()
    return response.json()

def sanitize_name(name: str) -> str:
    """Return a filesystem-safe version of *name*."""
    cleaned = "".join(c for c in name if c.isalnum() or c in " _-").strip()
    return cleaned or "unnamed"

def sanitize_folder_name(name: str) -> str:
    """Sanitize a folder name by replacing illegal characters."""
    return re.sub(r'[\\/*?:"<>|]', '_', name)

def get_downloaded_file_count(folder: str) -> int:
    """Return the number of downloaded media files in *folder*."""
    if not os.path.isdir(folder):
        return 0
    exts = ('*.jpg', '*.jpeg', '*.png', '*.gif', '*.webm', '*.mp4')
    count = 0
    for ext in exts:
        count += len(glob.glob(os.path.join(folder, ext)))
    return count

def _album_count_from_listing(anchor):
    """Return the album count exposed beside a Coppermine album link, if any."""
    def parse_stat(stat):
        text = " ".join(stat.stripped_strings)
        total_match = re.search(r"\b(\d+)\s+files?\s+total\b", text, re.I)
        if total_match:
            return int(total_match.group(1))
        match = re.search(r"\b(\d+)\b", text)
        return int(match.group(1)) if match else None

    def album_stat_in(node):
        if node is None:
            return None
        stat = node.find(
            class_=lambda value: value
            and "album_stat" in (
                value if isinstance(value, list) else str(value).split()
            )
        )
        return parse_stat(stat) if stat else None

    cell = anchor.find_parent("td")
    if cell is not None:
        count = album_stat_in(cell)
        if count is not None:
            return count
        for sibling in cell.find_next_siblings("td", limit=3):
            # Stop before wandering into the next album cell.
            other_album = sibling.find(
                "a",
                href=lambda value: value
                and "thumbnails.php" in value
                and "album=" in value,
            )
            stat = sibling.find(
                class_=lambda value: value
                and "album_stat" in (
                    value if isinstance(value, list) else str(value).split()
                )
            )
            if stat:
                return parse_stat(stat)
            if other_album:
                break

    # Responsive/custom themes often keep the link and album_stat in a shared
    # div/li rather than the classic three-cell table layout. Only accept an
    # ancestor when it contains exactly one album link to avoid cross-album
    # count attribution on multi-column rows.
    depth = 0
    for parent in anchor.parents:
        if getattr(parent, "name", None) not in {"div", "li", "article", "section"}:
            continue
        depth += 1
        album_links = parent.find_all(
            "a",
            href=lambda value: value
            and "thumbnails.php" in value
            and "album=" in value,
        )
        if len(album_links) == 1:
            count = album_stat_in(parent)
            if count is not None:
                return count
        if depth >= 4:
            break
    return None


def get_album_image_count(album_url, page_cache=None):
    """Extract an album count tied to the current cached HTML version."""
    if page_cache is None:
        page_cache = {}

    html, _ = fetch_html_cached(
        album_url,
        page_cache,
        log=lambda m: None,
        quick_scan=True,
    )
    entry = page_cache.setdefault(album_url, {"html": html})
    html_hash = entry.get("html_hash")
    if not html_hash:
        html_hash = hashlib.sha1(html.encode("utf-8")).hexdigest()
        entry["html_hash"] = html_hash

    if (
        "image_count" in entry
        and entry.get("image_count_html_hash") == html_hash
    ):
        return entry["image_count"]

    soup = BeautifulSoup(html, "html.parser")
    filecount = None
    info_div = soup.find(string=re.compile(r"files", re.I))
    if info_div:
        m = re.search(r"(\d+)\s+files?", info_div)
        if m:
            filecount = int(m.group(1))
    if not filecount:
        filecount = len(soup.find_all("a", href=re.compile(r"displayimage\.php")))

    entry["image_count"] = filecount
    entry["image_count_html_hash"] = html_hash
    return filecount

SPECIALS = [
    ("Last uploads", "lastup"),
    ("Last comments", "lastcom"),
    ("Most viewed", "topn"),
    ("Top rated", "toprated"),
    ("My Favorites", "favpics"),
    ("Random", "random"),
    ("By date", "date"),
    ("Search", "search"),
]

def discover_tree(root_url, parent_cat=None, parent_title=None, log=lambda msg: None, depth=0, visited=None, page_cache=None, quick_scan=True, cached_nodes=None, blocked_hosts=None, probe_album_counts=False, stop_flag=None):
    """Recursively build nested tree of categories, albums, and special albums.

    Parameters
    ----------
    root_url: str
        URL of the category/album to crawl.
    parent_cat: str | None
        Parent category id.
    parent_title: str | None
        Title of the parent category.
    log: callable
        Logger function accepting a single string argument. It should be thread
        safe if used from a thread.
    depth: int
        Current recursion depth (used for log indentation).
    visited: set | None
        Set of URLs that have already been crawled. Used to avoid recursion
        loops when categories link back to their parents.
    cached_nodes: dict | None
        Mapping of previously discovered nodes keyed by URL. Used for quick
        delta scans to skip unchanged subtrees.
    """
    if stop_flag is not None and stop_flag.is_set():
        raise PacingCancelled("Coppermine discovery stopped by user")
    if visited is None:
        visited = set()
    if blocked_hosts is None:
        blocked_hosts = set()
    indent = "  " * depth
    if root_url in visited:
        log(f"{indent}↪ Already visited: {root_url}, skipping.")
        return None
    visited.add(root_url)
    log(f"{indent}→ Crawling: {root_url}")

    if page_cache is None:
        page_cache = {}

    html, _ = fetch_html_cached(
        root_url, page_cache, log=log, quick_scan=quick_scan,
        indent=indent, stop_flag=stop_flag,
    )
    soup = BeautifulSoup(html, "html.parser")
    page_url = page_cache.get(root_url, {}).get("final_url") or root_url
    base_tag = soup.find("base", href=True)
    link_base_url = urljoin(page_url, base_tag["href"]) if base_tag else page_url
    cat_title = parent_title or soup.title.text.strip()
    log(f"{indent}   In category: {cat_title}")

    match = re.search(r'cat=(\d+)', page_url)
    cat_id = match.group(1) if match else "0"

    node = {
        "type": "category",
        "name": cat_title,
        "url": root_url,
        "cat_id": cat_id,
        "children": [],
        "specials": [],
        "albums": [],
        "incomplete": False,
    }

    for label, key in SPECIALS:
        special_url = urljoin(
            link_base_url,
            f"thumbnails.php?album={key}{f'&cat={cat_id}' if cat_id != '0' else ''}",
        )
        node["specials"].append({"type": "special", "name": label, "url": special_url})

    # Aggregate all pagination pages belonging to this category before
    # interpreting category/album links. Coppermine page selectors use the same
    # index.php?cat=<id> URL with page=N; they are navigation, not subcategories.
    page_contexts = [(root_url, link_base_url, soup)]
    queued_pages = []
    seen_page_urls = {root_url}
    seen_page_numbers = set()
    try:
        root_query = parse_qs(urlparse(root_url).query)
        root_page_raw = root_query.get("page", [None])[0]
        if root_page_raw is not None and str(root_page_raw).isdigit():
            seen_page_numbers.add(int(root_page_raw))
        else:
            # Coppermine normally treats the implicit category URL as page 1,
            # but some installs expose page=0 and use the implicit URL for page 0.
            implicit_page_zero = False
            for root_link in soup.find_all("a", href=True):
                candidate = urljoin(link_base_url, root_link.get("href") or "")
                parsed = urlparse(candidate)
                if not parsed.path.lower().endswith("index.php"):
                    continue
                query = parse_qs(parsed.query)
                if (
                    query.get("cat", [None])[0] == cat_id
                    and query.get("page", [None])[0] == "0"
                ):
                    implicit_page_zero = True
                    break
            seen_page_numbers.add(0 if implicit_page_zero else 1)
    except Exception:
        seen_page_numbers.add(1)

    def enqueue_pagination(page_soup, page_base):
        for link in page_soup.find_all("a", href=True):
            href = link.get("href") or ""
            candidate = urljoin(page_base, href)
            try:
                parsed = urlparse(candidate)
                if not parsed.path.lower().endswith("index.php"):
                    continue
                query = parse_qs(parsed.query)
                linked_cat = query.get("cat", [None])[0]
                page_num = query.get("page", [None])[0]
                if linked_cat != cat_id or not (page_num and str(page_num).isdigit()):
                    continue
                page_i = int(page_num)
                if page_i in seen_page_numbers:
                    continue
                query.pop("sort", None)
                query.pop("sort_order", None)
                candidate = urlunparse(
                    parsed._replace(
                        query=urlencode(sorted(query.items()), doseq=True),
                        fragment="",
                    )
                )
            except Exception:
                continue
            if candidate not in seen_page_urls:
                seen_page_urls.add(candidate)
                seen_page_numbers.add(page_i)
                queued_pages.append(candidate)

    enqueue_pagination(soup, link_base_url)
    while queued_pages:
        if stop_flag is not None and stop_flag.is_set():
            raise PacingCancelled("Coppermine discovery stopped by user")
        pagination_url = queued_pages.pop(0)
        if urlparse(pagination_url).netloc.lower() in blocked_hosts:
            node["incomplete"] = True
            continue
        try:
            page_html, _ = fetch_html_cached(
                pagination_url,
                page_cache,
                log=log,
                quick_scan=quick_scan,
                indent=indent + "  ",
                stop_flag=stop_flag,
            )
        except requests.RequestException as exc:
            if isinstance(exc, PacingCancelled):
                raise
            node["incomplete"] = True
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {403, 429}:
                blocked_hosts.add(urlparse(pagination_url).netloc.lower())
            detail = f"HTTP {status}" if status is not None else exc.__class__.__name__
            log(
                f"{indent}   Skipping unavailable category page: "
                f"{pagination_url} ({detail})"
            )
            continue
        page_soup = BeautifulSoup(page_html, "html.parser")
        effective_url = page_cache.get(pagination_url, {}).get("final_url") or pagination_url
        page_base_tag = page_soup.find("base", href=True)
        page_base = (
            urljoin(effective_url, page_base_tag["href"])
            if page_base_tag
            else effective_url
        )
        page_contexts.append((pagination_url, page_base, page_soup))
        enqueue_pagination(page_soup, page_base)

    subcats = []
    seen_subcat_ids = set()
    for _, page_base, page_soup in page_contexts:
        for a in page_soup.find_all("a", href=True):
            href = a["href"]
            subcat_url = urljoin(page_base, href)
            try:
                parsed = urlparse(subcat_url)
                if not parsed.path.lower().endswith("index.php"):
                    continue
                query = parse_qs(parsed.query)
                linked_cat = query.get("cat", [None])[0]
                if not linked_cat or linked_cat == cat_id or linked_cat == parent_cat:
                    continue
                query.pop("page", None)
                query.pop("sort", None)
                query.pop("sort_order", None)
                subcat_url = urlunparse(
                    parsed._replace(
                        query=urlencode(sorted(query.items()), doseq=True),
                        fragment="",
                    )
                )
            except Exception:
                continue
            name = a.text.strip()
            if not name or name == cat_title or linked_cat in seen_subcat_ids:
                continue
            if subcat_url in visited:
                # Coppermine breadcrumb/navigation links can point back to
                # already explored ancestors or other categories. They are
                # not children and must not become incomplete placeholders.
                log(f"{indent}   ↪ Navigation link to visited category: {name}; ignoring.")
                continue
            seen_subcat_ids.add(linked_cat)
            subcats.append((name, subcat_url))
            log(f"{indent}   Found subcategory: {name}")

    albums = []
    # Album counts displayed on category pages are sufficient for discovery.
    # Opening every thumbnails.php page just to populate a count can multiply
    # the request volume by the number of albums on a large gallery.
    previous_counts = {
        album.get("url"): album.get("image_count")
        for album in ((cached_nodes or {}).get(root_url) or {}).get("albums", [])
    }
    seen_album_ids = set()
    special_keys = {key for _, key in SPECIALS}
    for _, page_base, page_soup in page_contexts:
        for a in page_soup.find_all("a", href=True):
            href = a["href"]
            name = a.text.strip()
            album_url = urljoin(page_base, href)
            try:
                parsed = urlparse(album_url)
                if not parsed.path.lower().endswith("thumbnails.php"):
                    continue
                query = parse_qs(parsed.query)
                album_id = query.get("album", [None])[0]
            except Exception:
                continue
            if not album_id or not name or album_id in special_keys:
                continue
            if album_id in seen_album_ids:
                continue
            seen_album_ids.add(album_id)
            try:
                query.pop("page", None)
                query.pop("sort", None)
                query.pop("sort_order", None)
                album_url = urlunparse(
                    parsed._replace(
                        query=urlencode(sorted(query.items()), doseq=True),
                        fragment="",
                    )
                )
            except Exception:
                pass
            listing_count = _album_count_from_listing(a)
            try:
                if listing_count is not None:
                    img_count = listing_count
                elif not probe_album_counts:
                    img_count = previous_counts.get(album_url)
                    if img_count is None:
                        cached_page = page_cache.get(album_url) or {}
                        img_count = (
                            cached_page.get("image_count", "?")
                            if cached_page.get("image_count_html_hash")
                            == cached_page.get("html_hash")
                            else "?"
                        )
                else:
                    img_count = (
                        "?" if urlparse(album_url).netloc.lower() in blocked_hosts
                        else get_album_image_count(album_url, page_cache)
                    )
            except requests.HTTPError as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in {404, 410}:
                    log(
                        f"{indent}     Skipping unavailable album: {name} "
                        f"({album_url}, HTTP {status})"
                    )
                    continue
                node["incomplete"] = True
                if status in {403, 429}:
                    blocked_hosts.add(urlparse(album_url).netloc.lower())
                detail = f"HTTP {status}" if status is not None else exc.__class__.__name__
                log(
                    f"{indent}     Could not count album: {name} "
                    f"({album_url}, {detail}); keeping it with unknown count"
                )
                img_count = "?"
            except requests.RequestException as exc:
                node["incomplete"] = True
                log(
                    f"{indent}     Could not count album: {name} "
                    f"({album_url}, {exc.__class__.__name__}); "
                    "keeping it with unknown count"
                )
                img_count = "?"
            albums.append({
                "type": "album",
                "name": name,
                "url": album_url,
                "image_count": img_count,
            })
            log(f"{indent}     Found album: {name} ({img_count} images)")

    child_hash = compute_child_hash(subcats, albums)
    if root_url in page_cache:
        page_cache[root_url]['child_hash'] = child_hash
    node['child_hash'] = child_hash

    cached_node = None
    if quick_scan and cached_nodes:
        cached_node = cached_nodes.get(root_url)
    if (quick_scan and cached_node and not node["incomplete"]
            and not cached_node.get("incomplete")
            and cached_node.get('child_hash') == child_hash):
        log(f"{indent}   No changes detected; skipping subtree")
        if cached_node.get('name') != cat_title:
            cached_node = dict(cached_node)
            cached_node['name'] = cat_title
        # A reused subtree is already explored for this scan. Register all
        # its descendants so later breadcrumb links cannot create duplicates.
        visited.update(url for url in _build_url_map(cached_node) if url)
        return cached_node

    seen_cats = set()
    for name, subcat_url in subcats:
        if stop_flag is not None and stop_flag.is_set():
            raise PacingCancelled("Coppermine discovery stopped by user")
        cat_num = re.search(r'cat=(\d+)', subcat_url)
        if not cat_num:
            continue
        if cat_num.group(1) in seen_cats:
            continue
        seen_cats.add(cat_num.group(1))
        # Earlier siblings may have visited this URL after the links above
        # were parsed. Ignore these navigation/cross-links as well.
        if subcat_url in visited:
            log(f"{indent}   ↪ Already explored category: {name}; ignoring.")
            continue
        host = urlparse(subcat_url).netloc.lower()
        child = None
        if host not in blocked_hosts:
            try:
                child = discover_tree(
                    subcat_url,
                    parent_cat=cat_id,
                    parent_title=name,
                    log=log,
                    depth=depth + 1,
                    visited=visited,
                    page_cache=page_cache,
                    quick_scan=quick_scan,
                    cached_nodes=cached_nodes,
                    blocked_hosts=blocked_hosts,
                    probe_album_counts=probe_album_counts,
                    stop_flag=stop_flag,
                )
            except requests.RequestException as exc:
                if isinstance(exc, PacingCancelled):
                    raise
                status = getattr(getattr(exc, "response", None), "status_code", None)
                detail = f"HTTP {status}" if status is not None else exc.__class__.__name__
                if status in {403, 429}:
                    blocked_hosts.add(host)
                log(
                    f"{indent}  Unavailable subcategory: {name} "
                    f"({subcat_url}, {detail}); retaining its place in the tree"
                )
        if child is None:
            # The visited-before-request guard above rejects navigation links.
            # A URL added to visited during a *failed* fetch still needs an
            # incomplete placeholder and any previously cached albums.
            # Preserve any previously discovered albums, otherwise keep a
            # navigable placeholder for a category seen on its parent's page.
            previous = (cached_nodes or {}).get(subcat_url)
            child = dict(previous) if previous else {
                "type": "category", "name": name, "url": subcat_url,
                "cat_id": cat_num.group(1), "children": [],
                "albums": [], "specials": [],
            }
            child["incomplete"] = True
        if child.get("incomplete"):
            node["incomplete"] = True
        node['children'].append(child)

    node['albums'] = albums

    if node["incomplete"]:
        # A temporarily inaccessible pagination page must not erase entries
        # that were successfully discovered in a previous scan.
        previous = (cached_nodes or {}).get(root_url) or {}
        known_children = {child.get("url") for child in node["children"]}
        for old in previous.get("children", []):
            if old.get("url") not in known_children:
                retained = dict(old)
                retained["incomplete"] = True
                node["children"].append(retained)
        known_albums = {album.get("url") for album in node["albums"]}
        for old in previous.get("albums", []):
            if old.get("url") not in known_albums:
                node["albums"].append(dict(old))

    log(
        f"{indent}   -> {len(node['children'])} subcategories | {len(node['albums'])} albums"
    )

    return node


def site_cache_path(root_url):
    h = hashlib.sha1(root_url.encode()).hexdigest()
    if not os.path.exists(CACHE_DIR):
        os.makedirs(CACHE_DIR)
    return os.path.join(CACHE_DIR, f"{h}.json")


def load_page_cache(root_url):
    """Return the per-page cache and previously saved tree for *root_url*."""
    if select_adapter_for_url(root_url) in {"4chan", "yandex"}:
        return {}, None
    path = site_cache_path(root_url)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        pages = data.get("pages", {})
        tree = (
            data.get("tree")
            if data.get("tree_v") == TREE_CACHE_VERSION
            else None
        )
        return pages, tree
    return {}, None


def save_page_cache(root_url, tree, pages):
    if select_adapter_for_url(root_url) in {"4chan", "yandex"}:
        return
    path = site_cache_path(root_url)
    gallery_title = tree.get("name") if tree else root_url
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "timestamp": time.time(),
            "root_url": root_url,
            "gallery_title": gallery_title,
            "tree_v": TREE_CACHE_VERSION,
            "tree": tree,
            "pages": pages,
        }, f, indent=2)


def list_cached_galleries():
    """Return a list of cached galleries as (url, title) tuples."""
    galleries = []
    if not os.path.exists(CACHE_DIR):
        return galleries
    for filename in glob.glob(os.path.join(CACHE_DIR, "*.json")):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                data = json.load(f)
            url = data.get("root_url")
            title = data.get("gallery_title", url)
            ts = data.get("timestamp", 0)
            if url:
                galleries.append((ts, url, title))
        except Exception:
            continue
    galleries.sort(key=lambda x: x[0], reverse=True)
    seen = set()
    ordered = []
    for _, url, title in galleries:
        if url not in seen:
            ordered.append((url, title))
            seen.add(url)
    return ordered


def _build_url_map(node, mapping=None):
    """Return a dictionary mapping URLs to nodes for *node* and its children."""
    if mapping is None:
        mapping = {}
    if not node:
        return mapping
    mapping[node.get("url")] = node
    for child in node.get("children", []):
        _build_url_map(child, mapping)
    return mapping


def _avpgalaxy_fetcher(root_url, pages, log, quick_scan, stop_flag):
    # A browser-imported root explicitly selects offline metadata discovery.
    # Individual imported album pages are also shared across gallery roots.
    offline = avpgalaxy.has_snapshot(CACHE_DIR, root_url)

    def fetch(url):
        if stop_flag is not None and stop_flag.is_set():
            raise PacingCancelled("AvPGalaxy discovery cancelled")
        return avpgalaxy.fetch_metadata(
            CACHE_DIR, url,
            lambda target: fetch_html_cached(
                target, pages, log=log, quick_scan=quick_scan,
                stop_flag=stop_flag, referer="",
            )[0],
            log, offline=offline,
        )

    return fetch


def discover_or_load_gallery_tree(
    root_url,
    log,
    quick_scan=True,
    force_refresh=False,
    yandex_reuse_browser_cookies=False,
    stop_flag=None,
    archive_data=None,
    avp_browser=False,
    ig_source="",
    ig_polite=False,
):
    """Discover galleries using cached pages when possible."""
    if instagram_api.matches(root_url):
        import instagram_archive
        return instagram_archive.discover(root_url, log, stop_flag, ig_source, ig_polite)
    pages, cached_tree = load_page_cache(root_url)
    retained_pages = pages
    if force_refresh:
        log("Forcing full refresh (ignoring cache)...")
        pages = {}
    elif cached_tree:
        log("Cache found; using quick scan" if quick_scan else "Cache found.")
    cached_nodes = _build_url_map(cached_tree) if cached_tree else None
    site_type = select_adapter_for_url(root_url)
    log(f"[DEBUG] Adapter chosen: {site_type}")
    if site_type == "coppermine":
        session.pacer.set_host_min_interval(
            root_url, COPPERMINE_REQUEST_INTERVAL_SECONDS
        )
        log(
            "Coppermine protective pacing: at least 3 seconds between requests "
            "to the same host; album pages are not probed for counts."
        )
    if site_type == "universal":
        rules = select_universal_rules(root_url)
        tree = universal_discover_tree(
            root_url,
            rules,
            log=log,
            page_cache=pages,
            quick_scan=quick_scan,
            cached_nodes=cached_nodes,
        )
    elif site_type == "avpgalaxy":
        if avp_browser:
            with avpgalaxy_browser.BrowserSession(CACHE_DIR, log, stop_flag) as browser:
                tree = avpgalaxy.discover_tree(root_url, browser.metadata)
        else:
            tree = avpgalaxy.discover_tree(
                root_url, _avpgalaxy_fetcher(root_url, pages, log, quick_scan, stop_flag),
            )
    elif site_type == "imdb":
        tree = imdb_gallery.discover_tree(
            root_url, session, pages, log=log, quick_scan=quick_scan,
            stop_flag=stop_flag,
        )
    elif site_type == "yandex":
        tree = yandex_discover_tree(
            root_url,
            log=log,
            quick_scan=quick_scan,
            reuse_browser_cookies=yandex_reuse_browser_cookies,
        )
    elif site_type == "4chan":
        tree = fourchan_discover_tree(
            root_url,
            log=log,
            quick_scan=quick_scan,
            archive_data=archive_data,
        )
    else:
        try:
            tree = discover_tree(
                root_url,
                log=log,
                page_cache=pages,
                quick_scan=quick_scan,
                cached_nodes=cached_nodes,
                stop_flag=stop_flag,
            )
        except requests.RequestException as exc:
            if isinstance(exc, PacingCancelled):
                raise
            if not cached_tree:
                raise
            tree = dict(cached_tree)
            tree["incomplete"] = True
            log("Gallery access denied or unavailable; retaining previously discovered categories.")
    if site_type not in {"4chan", "yandex"}:
        # A failed forced scan must not erase pages collected on earlier runs.
        save_page_cache(root_url, tree, {**retained_pages, **pages})
    return tree

def get_image_links_from_js(album_url, html=None, log=lambda msg: None):
    """Extract image URLs from the fb_imagelist JavaScript variable."""
    if html is None:
        soup = get_soup(album_url, log=log)
        html = str(soup)
    js_var_pattern = re.compile(
        r'var\s+js_vars\s*=\s*(\{.*?"fb_imagelist".*?\});',
        re.DOTALL,
    )
    match = js_var_pattern.search(html)
    if not match:
        print(f"[DEBUG] js_vars not found in {album_url}")
        return []
    js_vars_json = match.group(1)
    try:
        if js_vars_json.endswith(";"):
            js_vars_json = js_vars_json[:-1]
        js_vars_json = js_vars_json.replace("'", '"')
        js_vars_json = re.sub(r'([,{])(\w+):', r'\1"\2":', js_vars_json)
        js_vars = json.loads(js_vars_json)
        fb_imagelist = js_vars.get("fb_imagelist", [])
        base = album_url.split("/thumbnails.php")[0]
        image_urls = []
        for img in fb_imagelist:
            src = img.get("src")
            if src and not src.startswith("http"):
                full_url = base + "/" + src.replace("\\/", "/").lstrip("/")
            else:
                full_url = src
            image_urls.append(full_url)
        return image_urls
    except Exception as e:
        print(f"[DEBUG] Error parsing fb_imagelist: {e}")
        return []


def extract_album_image_links(html, album_url):
    """Return list of image or displayimage links found in album HTML."""
    links = []
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "displayimage.php" in href and "pid=" in href:
            links.append(urljoin(album_url, href))
        elif re.search(r"\.(jpe?g|png|gif|webp|bmp|tiff)(?:\?.*)?$", href, re.I):
            links.append(urljoin(album_url, href))

    js_var_pattern = re.compile(
        r'var\s+js_vars\s*=\s*(\{.*?"fb_imagelist".*?\});',
        re.DOTALL,
    )
    match = js_var_pattern.search(html)
    if match:
        js_vars_json = match.group(1)
        try:
            if js_vars_json.endswith(";"):
                js_vars_json = js_vars_json[:-1]
            js_vars_json = js_vars_json.replace("'", '"')
            js_vars_json = re.sub(r'([,{])(\w+):', r'\1"\2":', js_vars_json)
            js_vars = json.loads(js_vars_json)
            base = album_url.split("/thumbnails.php")[0]
            for img in js_vars.get("fb_imagelist", []):
                src = img.get("src")
                if src:
                    if src.startswith("http"):
                        links.append(src)
                    else:
                        links.append(base + "/" + src.replace("\\/", "/").lstrip("/"))
        except Exception:
            pass
    return list(dict.fromkeys(links))


def compute_album_image_hash(html, album_url):
    """Return a stable hash for the image links inside an album page."""
    links = extract_album_image_links(html, album_url)
    return compute_hash_from_list(links)


def get_base_for_relative_images(page_url):
    """Return the base URL for resolving relative image paths.

    Coppermine installs often live in subdirectories like ``/photos/`` or
    ``/gallery/``. Pages such as ``displayimage.php`` then reference images
    relative to that directory (e.g. ``albums/foo/bar.jpg``).  Without using
    this base, ``urljoin`` would incorrectly resolve those paths against the
    domain root and yield 404 errors.
    """
    # Example: https://example.com/photos/displayimage.php?id=1 -> https://example.com/photos/
    return page_url.rsplit('/', 1)[0] + '/'


def _fetch_fullsize_image(full_url, log, referer=None):
    """Retrieve <img src> from a fullsize link or return the URL if it's an image."""
    try:
        headers = {"Referer": referer} if referer else None
        resp = _discovery_request(
            "get",
            full_url,
            headers=headers,
            timeout=20,
            log=log,
        )
        resp.raise_for_status()
        ctype = resp.headers.get("Content-Type", "")
        if ctype.startswith("image") or ctype.startswith("video"):
            return [full_url]
        sub = BeautifulSoup(resp.text, "html.parser")
        base = get_base_for_relative_images(full_url)
        img = sub.find("img")
        if img and img.get("src"):
            return [urljoin(base, img["src"])]
    except Exception as e:
        log(f"[DEBUG] Failed to fetch fullsize {full_url}: {e}")
    return []


def extract_all_displayimage_candidates(
    displayimage_url,
    log=lambda msg: None,
    referer=None,
):
    """Return every plausible original image URL from a displayimage.php page.

    Parses fancybox links, <img> tags, onclick handlers and data-* attributes
    to gather potential full-size image URLs.
    """
    try:
        soup = get_soup(displayimage_url, log=log, referer=referer)
    except Exception as e:
        log(f"[DEBUG] Failed to load {displayimage_url}: {e}")
        return []

    candidates = []
    base = get_base_for_relative_images(displayimage_url)

    # 0. Follow any explicit fullsize links or onclick targets first
    fullsize_links = []
    for tag in soup.find_all(["a", "img"]):
        if tag.get("href") and "fullsize" in tag["href"]:
            fullsize_links.append(urljoin(base, tag["href"]))
        oc = tag.get("onclick")
        if oc:
            m = re.search(r"(displayimage\.php[^'\"\s]*fullsize=1[^'\"\s]*)", oc)
            if m:
                fullsize_links.append(urljoin(base, m.group(1)))
    fullsize_links = list(dict.fromkeys(fullsize_links))
    for fl in fullsize_links:
        candidates.extend(_fetch_fullsize_image(fl, log, referer=displayimage_url))

    # 1. <a class="fancybox" href="...">
    for a in soup.find_all("a", href=True):
        classes = a.get("class", [])
        rels = a.get("rel", [])
        if "fancybox" in classes or "fancybox-thumb" in classes or "fancybox-thumb" in rels:
            href = a["href"]
            if re.search(r"\.(jpe?g|png|gif|webp|bmp|tiff)(?:\?.*)?$", href, re.I):
                candidates.append(urljoin(base, href))

    # 2. <img class="image" src="...">
    img = soup.find("img", class_="image")
    if img and img.get("src"):
        candidates.append(urljoin(base, img["src"]))

    # 3. Largest <img> on the page
    imgs = soup.find_all("img")
    if imgs:
        imgs = sorted(
            imgs,
            key=lambda i: int(i.get("width", 0)) * int(i.get("height", 0)),
            reverse=True,
        )
        if imgs[0].get("src"):
            candidates.append(urljoin(base, imgs[0]["src"]))

    # 4. Any <a href="..."> that points directly to an image
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if re.search(r"\.(jpe?g|png|gif|webp|bmp|tiff)(?:\?.*)?$", href, re.I):
            candidates.append(urljoin(base, href))

    # 5. Look for URLs inside onclick handlers or data-* attributes
    pattern = re.compile(
        r"['\"]([^'\"\s]+\.(?:jpe?g|png|gif|webp|bmp|tiff)(?:\?[^\s'\"<>]*)?)['\"]",
        re.I,
    )
    for tag in soup.find_all(["a", "img"]):
        oc = tag.get("onclick")
        if oc:
            for m in pattern.findall(oc):
                candidates.append(urljoin(base, m))
        for attr, val in tag.attrs.items():
            if attr.startswith("data") and isinstance(val, str) and re.search(
                r"\.(jpe?g|png|gif|webp|bmp|tiff)(?:\?[^\s'\"<>]*)?$",
                val,
                re.I,
            ):
                candidates.append(urljoin(base, val))

    # Deduplicate
    seen = set()
    unique_candidates = []
    for c in candidates:
        if c not in seen:
            unique_candidates.append(c)
            seen.add(c)

    expanded = []
    for c in unique_candidates:
        expanded.extend(coppermine_url_variants(c))
    # Drop UI chrome before ranking; album-level filtering remains a second guard.
    expanded = [
        u
        for u in expanded
        if not is_ui_image(
            u,
            os.path.basename(u.split("?", 1)[0]),
        )
    ]
    unique_candidates = list(dict.fromkeys(expanded))

    def score(url):
        u = url.lower()
        s = 0
        if "thumb" in u:
            s += 2
        if "normal_" in u:
            s += 1
        return s

    unique_candidates.sort(key=score)

    log(f"[DEBUG] Candidates from {displayimage_url}: {unique_candidates}")
    return unique_candidates


def _encode_candidate_metadata(url, referer=None, display_url=None):
    """Store downloader-only metadata in a URL fragment that is never requested."""
    base = url.split("#", 1)[0]
    metadata = []
    if display_url:
        metadata.append(("__display__", display_url))
    if referer:
        metadata.append(("__ref__", referer))
    return f"{base}#{urlencode(metadata)}" if metadata else base


def _decode_candidate_metadata(value, default_referer=None):
    """Return (url, referer, lazy display page) from an encoded candidate."""
    if isinstance(value, tuple):
        url = value[0]
        referer = value[1] if len(value) > 1 else default_referer
        return url, (referer or default_referer), None
    if not isinstance(value, str) or "#" not in value:
        return value, default_referer, None

    base, fragment = value.split("#", 1)
    metadata = parse_qs(fragment, keep_blank_values=True)
    referer = metadata.get("__ref__", [default_referer])[0] or default_referer
    display_url = metadata.get("__display__", [None])[0] or None
    return base, referer, display_url


def get_all_candidate_images_from_album(album_url, log=lambda msg: None, visited=None, page_cache=None, quick_scan=True, _implicit_first_page=None, min_width=0, min_height=0, skipped_stats=None):
    """Return all candidate image URLs from an album.

    The return value is a list of tuples ``(display_title, [url1, url2, ...], referer)``
    where ``referer`` is the page URL the candidates were extracted from. Some
    galleries require that same page be supplied as the HTTP ``Referer`` when
    fetching the direct image URLs.
    """
    if visited is None:
        visited = set()
    if album_url in visited:
        return []
    visited.add(album_url)

    if page_cache is None:
        page_cache = {}

    html, changed = fetch_html_cached(album_url, page_cache, log=log, quick_scan=quick_scan)
    entry = page_cache.get(album_url, {})
    if quick_scan and not changed and entry.get("images"):
        if entry.get("images_v") == IMAGE_EXTRACTOR_VERSION:
            log(f"[DEBUG] Using cached image list for {album_url}")
            album_id = parse_qs(urlparse(album_url).query).get("album")
            album_pages = [
                key for key in page_cache
                if parse_qs(urlparse(key).query).get("album") == album_id
                and urlparse(key).path.lower().endswith("thumbnails.php")
            ]
            return _coppermine_filter_listed_images(
                entry["images"], page_cache, album_pages, min_width, min_height,
                log, skipped_stats,
            )
        log(f"[DEBUG] Cached image list version mismatch; recomputing for {album_url}")

    soup = BeautifulSoup(html, "html.parser")
    log = log or (lambda msg: None)
    if album_url in page_cache:
        page_cache[album_url]["image_dimensions"] = (
            _coppermine_image_dimensions_on_page(soup, album_url)
        )
    image_entries = []
    unique_urls = set()

    # 1. Try JS fb_imagelist (if present, it's best)
    js_links = get_image_links_from_js(album_url, html=html, log=log)
    if js_links:
        log(f"Found {len(js_links)} images via fb_imagelist.")
        for idx, url in enumerate(js_links, 1):
            if url and url not in unique_urls:
                log(f"[DEBUG] fb_imagelist -> {url}")
                image_entries.append((f"Image {idx}", [url], album_url))
                unique_urls.add(url)

    # 2. Resolve displayimage links lazily when the thumbnail URL already
    # exposes the standard Coppermine original path. This avoids opening one
    # PHP detail page per image while preserving it as a fallback if the
    # directly-derived original fails during download.
    display_links = []
    display_total = 0
    lazy_display_count = 0
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "displayimage.php" not in href:
            continue
        display_total += 1
        durl = urljoin(album_url, href)
        try:
            pu = urlparse(durl)
            durl = urlunparse(pu._replace(fragment=""))
        except Exception:
            pass

        thumb = a.find("img", src=True)
        if thumb is not None:
            thumb_url = urljoin(album_url, thumb.get("src") or "")
            thumb_name = os.path.basename(thumb_url.split("?", 1)[0])
            if thumb_url and not is_ui_image(thumb_url, thumb_name):
                variants = coppermine_url_variants(thumb_url)
                if variants and variants[0] != thumb_url:
                    key_url = variants[0].split("#", 1)[0]
                    if key_url not in unique_urls:
                        lazy_variants = list(variants)
                        lazy_variants[0] = _encode_candidate_metadata(
                            lazy_variants[0],
                            display_url=durl,
                        )
                        image_entries.append(
                            ("Image (thumb->orig)", lazy_variants, album_url)
                        )
                        unique_urls.add(key_url)
                    lazy_display_count += 1
                    continue

        display_links.append(durl)

    display_links = list(dict.fromkeys(display_links))
    if display_total:
        if lazy_display_count:
            log(
                f"[DEBUG] Found {display_total} displayimage links; "
                f"deferred {lazy_display_count} behind direct originals"
            )
        else:
            log(f"[DEBUG] Found {display_total} displayimage links")

    for idx, dlink in enumerate(display_links, 1):
        candidates = extract_all_displayimage_candidates(
            dlink,
            log,
            referer=album_url,
        )
        good_candidates = [url for url in candidates if url not in unique_urls]
        if good_candidates:
            image_entries.append((f"Image (displayimage) {idx}", good_candidates, dlink))
            unique_urls.update(good_candidates)

    # 3. Thumbnail <img> sources -> attempt Coppermine "original" variants.
    # This is a fast path and also a fallback for galleries where thumbnail
    # links don't include pid/album information.
    for img in soup.find_all("img", src=True):
        src = img["src"]
        src_l = (src or "").lower()
        if src_l.startswith("data:"):
            continue
        if not (
            "thumb" in src_l
            or "/thumbs/" in src_l
            or re.search(r"_(s|t|thumb)\.", src_l)
        ):
            continue
        url = urljoin(album_url, src)
        if not url:
            continue
        fname = os.path.basename(url.split("?", 1)[0])
        if is_ui_image(url, fname):
            continue
        variants = coppermine_url_variants(url)
        # Prefer dedupe by the most-likely original URL first.
        key_url = variants[0].split("#", 1)[0]
        if key_url not in unique_urls:
            log(f"[DEBUG] thumb img -> {variants}")
            image_entries.append(("Image (thumb->orig)", variants, album_url))
            unique_urls.add(key_url)

    # 4. Direct <img> links that aren't thumbnails
    for img in soup.find_all("img", src=True):
        src = img["src"]
        src_l = (src or "").lower()
        if src_l.startswith("data:"):
            continue
        if (
            "thumb" in src_l
            or "/thumbs/" in src_l
            or re.search(r"_(s|t|thumb)\.", src_l)
        ):
            continue
        width = int(img.get("width", 0))
        height = int(img.get("height", 0))
        if width and height and (width < 300 or height < 200):
            continue
        url = urljoin(album_url, src)
        if not url or url in unique_urls:
            continue
        fname = os.path.basename(url.split("?", 1)[0])
        if is_ui_image(url, fname):
            continue
        log(f"[DEBUG] img tag -> {url}")
        image_entries.append((f"Image (img tag)", [url], album_url))
        unique_urls.add(url)

    # 5. Direct <a> links to image files
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if re.search(r"\.(jpe?g|png|webp|gif)(?:\?.*)?$", href, re.I):
            url = urljoin(album_url, href)
            if not url or url in unique_urls:
                continue
            fname = os.path.basename(url.split("?", 1)[0])
            if is_ui_image(url, fname):
                continue
            log(f"[DEBUG] a tag -> {url}")
            image_entries.append((f"Image (a tag)", [url], album_url))
            unique_urls.add(url)

    # 6. Pagination support (recurse only true page navigation; ignore sort links)
    pagelinks = set()
    try:
        cur = urlparse(album_url)
        cur_q = parse_qs(cur.query)
        cur_album = cur_q.get("album", [None])[0]

        cur_page_raw = cur_q.get("page", [None])[0]
        implicit_page = cur_page_raw is None
        if implicit_page and _implicit_first_page is None:
            # Determine the album's pagination convention once, from its base
            # page, then carry it through recursive page fetches. On normal
            # Coppermine installs the implicit URL is page 1. A few installs
            # expose page=0 and use the implicit URL as page 0 instead.
            has_page0 = False
            for _a in soup.find_all("a", href=True):
                _href = _a.get("href") or ""
                if "thumbnails.php" not in _href or "page=" not in _href:
                    continue
                try:
                    _pu = urlparse(urljoin(album_url, _href))
                    _q = parse_qs(_pu.query)
                    if cur_album and _q.get("album", [None])[0] != cur_album:
                        continue
                    if _q.get("page", [None])[0] == "0":
                        has_page0 = True
                        break
                except Exception:
                    pass
            _implicit_first_page = 0 if has_page0 else 1

        if cur_page_raw and str(cur_page_raw).isdigit():
            cur_page = int(cur_page_raw)
        elif _implicit_first_page is not None:
            cur_page = _implicit_first_page
        else:
            cur_page = 1

        cur_norm_q = dict(cur_q)
        cur_norm_q.pop("sort", None)
        cur_norm_q.pop("sort_order", None)
        cur_norm = urlunparse(cur._replace(query=urlencode(cur_norm_q, doseq=True), fragment=""))
    except Exception:
        cur_album, cur_page, cur_norm = None, 1, album_url

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "page=" not in href:
            continue
        # Only follow Coppermine thumbnail pages.
        if "thumbnails.php" not in href:
            continue

        pl = urljoin(album_url, href)
        try:
            pu = urlparse(pl)
            q = parse_qs(pu.query)
            page = q.get("page", [None])[0]
            if not (page and str(page).isdigit()):
                continue
            page_i = int(page)
            if page_i < 1:
                continue
            # The base thumbnails.php?album=... URL is page 1 on normal
            # Coppermine installs. Once that convention is established at the
            # album root, never walk back to an explicit page=1 alias from
            # page=2/3/etc. Some installs use implicit page 0; those retain a
            # real page=1 and therefore do not take this branch.
            if _implicit_first_page == 1 and page_i == 1:
                continue
            if page_i == cur_page:
                continue
            if cur_album and q.get("album", [None])[0] != cur_album:
                continue

            # Canonicalize: drop sort params so "page=1&sort=da/pd/..." collapses to one URL.
            q.pop("sort", None)
            q.pop("sort_order", None)
            pu = pu._replace(query=urlencode(q, doseq=True), fragment="")
            pl = urlunparse(pu)

            # Skip if it normalizes to the current page URL (prevents loops/duplicates).
            if pl == cur_norm:
                continue
        except Exception:
            continue

        pagelinks.add(pl)
    def _pagination_sort_key(url):
        try:
            value = parse_qs(urlparse(url).query).get("page", ["0"])[0]
            return int(value)
        except Exception:
            return 0

    for pl in sorted(pagelinks, key=_pagination_sort_key):
        log(f"[DEBUG] pagination -> {pl}")
        try:
            page_entries = get_all_candidate_images_from_album(
                pl,
                log=log,
                visited=visited,
                page_cache=page_cache,
                quick_scan=quick_scan,
                _implicit_first_page=_implicit_first_page,
            )
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {403, 429}:
                # Never save a partial image list as though the album were
                # complete after the server has denied additional pages.
                raise
            detail = f"HTTP {status}" if status is not None else exc.__class__.__name__
            log(f"[DEBUG] Skipping unavailable pagination page: {pl} ({detail})")
            continue
        image_entries.extend(page_entries)

    if image_entries:
        log(f"Found {len(image_entries)} images total after all strategies.")
    else:
        log("No images found in album after all strategies.")

    # --- Consolidate variants (prefer originals over normal/thumb) ---
    def _canon_key(u: str):
        return _coppermine_image_key(_decode_candidate_metadata(u)[0])

    def _quality_rank(u: str) -> int:
        s = u.lower()
        r = 0
        if "/thumbs/" in s or "thumb_" in s or "_thumb" in s or "-thumb" in s:
            r -= 2
        if "normal_" in s or "_normal" in s or "-normal" in s:
            r -= 1
        if "orig" in s or "full" in s:
            r += 1
        return r

    grouped = {}
    for title, urls, ref in image_entries:
        for u in urls:
            k = _canon_key(u)
            lst = grouped.setdefault(k, [])
            lst.append((u, ref, _quality_rank(u), title))

    # Build one entry per canonical file. Originals first, fall back to lower-res if needed.
    consolidated = []
    for k, items in grouped.items():
        # De-dup the actual resource URL while preserving downloader metadata.
        seen = set()
        items_sorted = sorted(items, key=lambda t: t[2], reverse=True)
        ordered_urls, ref, name = [], None, None
        for u, rref, _, tname in items_sorted:
            clean_url, encoded_ref, display_url = _decode_candidate_metadata(
                u,
                rref or album_url,
            )
            if clean_url in seen:
                continue
            seen.add(clean_url)
            ordered_urls.append(
                _encode_candidate_metadata(
                    clean_url,
                    referer=encoded_ref or rref or album_url,
                    display_url=display_url,
                )
            )
            ref = ref or rref
            name = name or tname
        consolidated.append((name or "Image", ordered_urls, ref or album_url))

    image_entries = consolidated

    filtered_entries = []
    for name, candidates, referer in image_entries:
        main_url = candidates[0]
        main_url_clean = main_url.split("#", 1)[0]
        fname = os.path.basename(main_url_clean.split("?", 1)[0])
        if is_ui_image(main_url_clean, fname):
            log(f"Skipping UI/icon image: {fname}")
            continue
        filtered_entries.append((name, candidates, referer))

    entry_urls = []
    for _, candidates, _ in filtered_entries:
        for u in candidates:
            entry_urls.append(u.split("#", 1)[0])  # ignore per-URL referer in hash
    img_hash = compute_hash_from_list(entry_urls)
    if album_url in page_cache:
        page_cache[album_url]["images"] = filtered_entries
        page_cache[album_url]["image_hash"] = img_hash
        page_cache[album_url]["images_v"] = IMAGE_EXTRACTOR_VERSION

    return _coppermine_filter_listed_images(
        filtered_entries, page_cache, visited, min_width, min_height,
        log, skipped_stats,
    )

def download_image_candidates(candidate_urls, output_dir, log, index=None, total=None,
                             album_stats=None, max_attempts=3, referer=None,
                             filename_hint=None, stop_flag=None,
                             min_width=0, min_height=0,
                             abort_on_block=False, fixed_filename=False):
    """Try every candidate once, then retry the whole block if all fail.

    Parameters
    ----------
    candidate_urls : list[str]
        Possible URLs for the same image (largest first).
    output_dir : str
        Folder where the file should be saved.
    log : callable
        Logging function.
    index : int | None
        Index of the current file within the batch (for progress messages).
    total : int | None
        Total number of files in the batch.
    album_stats : dict | None
        Dictionary used to accumulate statistics across an album.
    max_attempts : int
        How many times to retry the whole block of URLs if all fail.
    referer : str | None
        Optional Referer header value to send with the request. Some galleries
        require a valid Referer to allow direct image downloads.
    """

    # Candidate fragments can carry a per-URL referer and a lazy
    # displayimage.php fallback. Fragments are stripped before HTTP requests.
    _paired = [
        _decode_candidate_metadata(candidate, referer)
        for candidate in list(candidate_urls)
    ]
    _resolved_display_cache = {}
    rejected_undersized = set()

    def _filename_from_headers(default_name: str, headers: dict, content_type: str, filename_hint: str = None) -> str:
        """Best-effort filename inference for endpoints like download.php."""
        name = os.path.basename(default_name) or "file"
        cd = headers.get("Content-Disposition", "") or headers.get("content-disposition", "")
        if cd:
            # filename*=UTF-8''... or filename="..."
            m = re.search(r"filename\*=UTF-8''([^;]+)", cd, flags=re.I)
            if m:
                try:
                    name = unquote(m.group(1)).strip().strip('"')
                except Exception:
                    pass
            else:
                m = re.search(r"filename=\"?([^;\"]+)\"?", cd, flags=re.I)
                if m:
                    name = m.group(1).strip()

        name = os.path.basename(name)  # strip any path
        ext = os.path.splitext(name)[1].lower()
        stem = os.path.splitext(name)[0]
        generic_name = (name.lower() in GENERIC_DOWNLOAD_BASENAMES or stem.lower() in GENERIC_DOWNLOAD_BASENAMES)
        if ext in IMAGE_EXTS or ext in MEDIA_EXTS:
            if filename_hint and generic_name:
                hinted_stem = sanitize_name(filename_hint)[:160] or stem or "file"
                return hinted_stem + ext
            return name

        # Map content-type -> extension when the URL doesn't carry one.
        ct = (content_type or "").split(";", 1)[0].strip().lower()
        ct_map = {
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/bmp": ".bmp",
            "video/webm": ".webm",
            "video/mp4": ".mp4",
        }
        suffix = ct_map.get(ct, "")
        if not suffix:
            return name

        stem = sanitize_name(filename_hint)[:160] if filename_hint else (os.path.splitext(name)[0] or "file")
        stem = stem or "file"
        return stem + suffix

    for block_attempt in range(1, max_attempts + 1):
        candidate_queue = list(_paired)
        attempted_urls = set()
        queue_index = 0
        while queue_index < len(candidate_queue):
            candidate, candidate_ref, display_url = candidate_queue[queue_index]
            queue_index += 1
            candidate_key = _request_url_key(candidate)
            if candidate_key in attempted_urls or candidate_key in rejected_undersized:
                continue
            if (min_width or min_height) and _thumbnail_candidate(candidate):
                # Generated Coppermine thumbs are intentionally excluded from
                # a minimum-original-resolution download. Their HTML width/
                # height attributes are not evidence of original dimensions.
                rejected_undersized.add(candidate_key)
                continue
            attempted_urls.add(candidate_key)

            # Use the URL path name as a default; some Coppermine endpoints are PHP
            # but still return images (we'll fix the extension after headers).
            parsed = urlparse(candidate)
            url_name = filename_hint if fixed_filename else (os.path.basename(parsed.path) or "file")
            url_ext = os.path.splitext(url_name)[1].lower()
            prechecked_path = None
            if fixed_filename or url_ext in IMAGE_EXTS or url_ext in MEDIA_EXTS:
                prechecked_path = os.path.join(output_dir, url_name)
                if os.path.exists(prechecked_path):
                    log(f"Already downloaded: {url_name}")
                    return False
            r = None
            partial_path = None
            try:
                headers = {}
                ref_to_use = candidate_ref or referer
                if ref_to_use:
                    headers['Referer'] = ref_to_use
                log(f"[DEBUG] Attempting download: {candidate} (Referer: {ref_to_use})")
                r = session.get(
                    candidate, headers=headers, stream=True, timeout=20,
                    _pacing_kind="download", _pacing_stop_event=stop_flag,
                )
                if abort_on_block and r.status_code in {403, 429}:
                    log(
                        f"HTTP {r.status_code} from {candidate}; stopping "
                        "downloads to avoid further requests to a restricted host."
                    )
                    if stop_flag is not None:
                        stop_flag.set()
                    return False
                if r.status_code == 429:
                    retry = retry_after_seconds(r.headers.get("Retry-After"))
                    delay = min(30.0, max(1.0, 5.0 if retry is None else retry))
                    log(f"Rate limited. Backing off for {delay:g}s...")
                    time.sleep(delay)
                    continue
                r.raise_for_status()
                ctype = r.headers.get("Content-Type", "")
                if not (ctype.startswith("image") or ctype.startswith("video")):
                    raise Exception(
                        f"URL does not return media: {candidate} (Content-Type: {ctype})"
                    )
                fname = url_name if fixed_filename else _filename_from_headers(
                    url_name, r.headers, ctype, filename_hint=filename_hint
                )
                fpath = os.path.join(output_dir, fname)
                if os.path.exists(fpath):
                    log(f"Already downloaded: {fname}")
                    return False
                total_bytes = 0
                start_time = time.time()
                probe = (
                    ImageFile.Parser()
                    if (min_width or min_height) and ctype.lower().startswith("image/")
                    and ImageFile is not None else None
                )
                probe_bytes = 0
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=output_dir, prefix=".copperminer-",
                    suffix=".part", delete=False,
                ) as f:
                    partial_path = f.name
                    for chunk in r.iter_content(1024 * 16):
                        if not chunk:
                            continue
                        if probe is not None:
                            try:
                                probe.feed(chunk)
                                probe_bytes += len(chunk)
                                header_image = probe.image
                                if header_image is not None:
                                    width, height = header_image.size
                                    if width < min_width or height < min_height:
                                        rejected_undersized.add(candidate_key)
                                        raise UndersizedImageError(
                                            f"{width}x{height} below "
                                            f"{min_width}x{min_height} minimum "
                                            "(detected from image header)"
                                        )
                                    probe = None
                                elif probe_bytes >= 262144:
                                    # Some formats have large metadata before
                                    # their dimensions. Preserve the existing
                                    # full-file Pillow check for these images.
                                    probe = None
                            except UndersizedImageError:
                                raise
                            except (OSError, ValueError, SyntaxError):
                                probe = None
                        f.write(chunk)
                        total_bytes += len(chunk)
                if total_bytes == 0:
                    raise requests.RequestException("Media response contained no image/video bytes")
                if ctype.lower().startswith("image/"):
                    dims = undersized_image_dimensions(partial_path, min_width, min_height)
                    if dims is not None:
                        rejected_undersized.add(candidate_key)
                        raise UndersizedImageError(
                            f"{dims[0]}x{dims[1]} below {min_width}x{min_height} minimum"
                        )
                os.replace(partial_path, fpath)
                partial_path = None
                elapsed = time.time() - start_time
                speed = total_bytes / 1024 / elapsed if elapsed > 0 else 0
                size_str = (
                    f"{total_bytes / 1024 / 1024:.2f} MB" if total_bytes > 1024 * 1024 else f"{total_bytes / 1024:.1f} KB"
                )
                speed_str = (
                    f"{speed / 1024:.2f} MB/s" if speed > 1024 else f"{speed:.1f} KB/s"
                )
                prefix = ""
                if index is not None and total is not None:
                    prefix = f"File {index} of {total}: "
                log(f"{prefix}Downloaded: {fname} ({size_str}) at {speed_str}")
                if album_stats is not None:
                    album_stats['total_bytes'] += total_bytes
                    album_stats['total_time'] += elapsed
                    album_stats['downloaded'] += 1
                return True
            except PacingCancelled:
                return False
            except Exception as e:
                if isinstance(e, UndersizedImageError):
                    log(f"Skipping undersized candidate {candidate}: {e}")
                else:
                    log(f"Error downloading {candidate}: {e}")
                # The unprefixed file derived from Coppermine's thumb_
                # filename is its actual original. If its decoded header
                # proves it undersized, revisiting displayimage.php can only
                # repeat the same original and generate extra host requests.
                original_name = os.path.basename(urlparse(candidate).path).lower()
                known_small_original = (
                    isinstance(e, UndersizedImageError) and display_url
                    and not _thumbnail_candidate(candidate)
                    and not original_name.startswith(("normal_", "thumb_"))
                )
                if display_url and not known_small_original:
                    resolved = _resolved_display_cache.get(display_url)
                    if resolved is None:
                        resolved = extract_all_displayimage_candidates(
                            display_url,
                            log,
                            referer=candidate_ref or referer,
                        )
                        if resolved:
                            _resolved_display_cache[display_url] = resolved
                    if resolved:
                        fallback_pairs = []
                        for resolved_url in resolved:
                            clean_resolved, _, _ = _decode_candidate_metadata(
                                resolved_url,
                                display_url,
                            )
                            if _request_url_key(clean_resolved) in attempted_urls:
                                continue
                            fallback_pairs.append(
                                (clean_resolved, display_url, None)
                            )
                        if fallback_pairs:
                            candidate_queue[queue_index:queue_index] = fallback_pairs
            finally:
                if r is not None:
                    r.close()
                if partial_path is not None:
                    try:
                        os.remove(partial_path)
                    except OSError:
                        pass
        if rejected_undersized and (
            not attempted_urls or attempted_urls.issubset(rejected_undersized)
        ):
            break
        if block_attempt < max_attempts:
            log(f"All candidate URLs failed for this image (attempt {block_attempt}/{max_attempts}), retrying all methods.")
            time.sleep(1.0)
        else:
            if not rejected_undersized:
                log(f"FAILED to download after {max_attempts} attempts: {candidate_urls}")
                if album_stats is not None:
                    album_stats['errors'] += 1
    if rejected_undersized:
        log("Skipped image: no candidate met the minimum image resolution.")
        if album_stats is not None:
            album_stats['skipped_small'] = album_stats.get('skipped_small', 0) + 1
    return False


def download_4chan_image_oldschool(
    url, output_dir, log, fname=None, index=None, total=None,
    album_stats=None, max_attempts=3, stop_flag=None, polite=None,
    require_original=False, expected=None,
    min_width=0, min_height=0, linked_media=False,
):
    """Download 4chan media through urllib, sharing the normal per-host pacer."""
    if fname is None:
        fname = os.path.basename(urlparse(url).path)
    fpath = os.path.join(output_dir, fname)
    if os.path.exists(fpath):
        log(f"Already downloaded: {fname}")
        return False

    extension = os.path.splitext(urlparse(url).path)[1].lower()
    kind = "video" if extension in MEDIA_EXTS or (
        linked_media and extension in fourchan_links.DIRECT_VIDEO_EXTENSIONS
    ) else "download"
    for attempt in range(1, max_attempts + 1):
        partial_path = None
        if stop_flag is not None and stop_flag.is_set():
            return False
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
            session.pacer.wait(url, kind=kind, stop_event=stop_flag, polite=polite)
            start_time = time.time()
            # External post links are untrusted: validate redirects before
            # following them, including HTTPS-to-HTTP/local-network attempts.
            open_request = (
                urllib.request.build_opener(
                    fourchan_links.PublicMediaRedirectHandler()
                ).open if linked_media else urllib.request.urlopen
            )
            with open_request(req, timeout=60) as resp:
                session.pacer.record_response(url, resp.status, resp.headers)
                if linked_media and not fourchan_links.public_https_url(resp.geturl()):
                    raise IOError("External media redirected to an unsafe URL")
                if require_original:
                    content_type = (
                        (resp.headers.get("Content-Type", "") or "")
                        .split(";", 1)[0].strip().lower()
                    )
                    permitted = (
                        content_type.startswith(("image/", "video/"))
                        or (linked_media and content_type.startswith("audio/"))
                        or content_type in {
                            "application/octet-stream", "application/pdf",
                            "application/x-shockwave-flash",
                            *({
                                "application/zip", "application/x-zip-compressed",
                                "application/vnd.rar", "application/x-rar-compressed",
                                "application/x-7z-compressed",
                            } if linked_media else set()),
                        }
                    )
                    if content_type and not permitted:
                        raise IOError(
                            f"Original media unavailable (Content-Type: {content_type})"
                        )
                    final_url = resp.geturl()
                    if isinstance(final_url, str) and any(
                        part in {"thumb", "thumbnail", "preview"}
                        for part in urlparse(final_url).path.lower().split("/")
                    ):
                        raise IOError("Archive redirected original media to a thumbnail")
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=output_dir, prefix=".copperminer-",
                    suffix=".part", delete=False,
                ) as out:
                    partial_path = out.name
                    total_bytes = 0
                    digest = hashlib.md5() if require_original and expected and "md5" in expected else None
                    while True:
                        if stop_flag is not None and stop_flag.is_set():
                            return False
                        chunk = resp.read(1024 * 16)
                        if not chunk:
                            break
                        if require_original and not total_bytes and chunk.lstrip()[:32].lower().startswith(
                            (b"<html", b"<!doctype html", b'{"error"')
                        ):
                            raise IOError("Original media URL returned an HTML/JSON error")
                        out.write(chunk)
                        total_bytes += len(chunk)
                        if digest is not None:
                            digest.update(chunk)
            if total_bytes == 0:
                raise IOError("Media response contained no bytes")
            if require_original and expected:
                expected_size = expected.get("size")
                if expected_size is not None and total_bytes != expected_size:
                    raise IOError(
                        f"Original media size mismatch: {total_bytes} != {expected_size}"
                    )
                if digest is not None and digest.digest() != expected["md5"]:
                    raise IOError("Original media MD5 does not match archive metadata")
            if (os.path.splitext(fname)[1].lower() in IMAGE_EXTS + ('.gif',)
                    or (linked_media and os.path.splitext(fname)[1].lower() in ('.tif', '.tiff'))):
                dims = undersized_image_dimensions(partial_path, min_width, min_height)
                if dims is not None:
                    log(
                        f"Skipping undersized image {fname}: "
                        f"{dims[0]}x{dims[1]} below {min_width}x{min_height} minimum"
                    )
                    if album_stats is not None:
                        album_stats['skipped_small'] = album_stats.get('skipped_small', 0) + 1
                    return False
            if require_original:
                # Publishing a completed archive file must never overwrite a
                # file that another running ripper created in the meantime.
                if os.name == "nt":
                    os.rename(partial_path, fpath)  # Windows: no replace
                else:
                    os.link(partial_path, fpath)  # POSIX: no-clobber hard link
                    os.unlink(partial_path)
            else:
                os.replace(partial_path, fpath)
            partial_path = None
            elapsed = time.time() - start_time
            speed = total_bytes / 1024 / elapsed if elapsed > 0 else 0
            size_str = (
                f"{total_bytes / 1024 / 1024:.2f} MB" if total_bytes > 1024 * 1024 else f"{total_bytes / 1024:.1f} KB"
            )
            speed_str = f"{speed / 1024:.2f} MB/s" if speed > 1024 else f"{speed:.1f} KB/s"
            prefix = f"File {index} of {total}: " if (index and total) else ""
            log(f"{prefix}Downloaded: {fname} ({size_str}) at {speed_str}")
            if album_stats is not None:
                album_stats['total_bytes'] += total_bytes
                album_stats['total_time'] += elapsed
                album_stats['downloaded'] += 1
            return True
        except urllib.error.HTTPError as exc:
            session.pacer.record_response(url, exc.code, exc.headers)
            log(f"HTTP {exc.code} downloading {url} (attempt {attempt}/{max_attempts})")
            if exc.code != 429 and attempt < max_attempts:
                time.sleep(1.0)
        except Exception as exc:
            log(f"Error downloading {url}: {exc}")
            if attempt < max_attempts:
                time.sleep(1.0)
        finally:
            if partial_path is not None:
                try:
                    os.remove(partial_path)
                except OSError:
                    pass
    if album_stats is not None:
        album_stats['errors'] += 1
    return False


def download_4chan_archive_candidates(
    urls, output_dir, log, fname, index, total, album_stats,
    verification=None, stop_flag=None, polite=None,
    min_width=0, min_height=0,
):
    """Try archived original-media sources, counting a missing file only once."""
    if os.path.exists(os.path.join(output_dir, fname)):
        log(f"Already downloaded: {fname}")
        return False
    skipped_small = False
    for url in urls:
        if stop_flag is not None and stop_flag.is_set():
            return False
        attempt_stats = {
            "total_bytes": 0, "total_time": 0.0, "downloaded": 0, "errors": 0,
        }
        if download_4chan_image_oldschool(
            url, output_dir, log, fname, index, total, attempt_stats,
            2, stop_flag, polite, require_original=True,
            expected=verification, min_width=min_width, min_height=min_height,
        ):
            for key in ("total_bytes", "total_time", "downloaded"):
                album_stats[key] += attempt_stats[key]
            return True
        if attempt_stats.get("skipped_small"):
            skipped_small = True
        if os.path.exists(os.path.join(output_dir, fname)):
            log(f"Already downloaded: {fname}")
            return False
    if stop_flag is None or not stop_flag.is_set():
        if skipped_small:
            album_stats["skipped_small"] = album_stats.get("skipped_small", 0) + 1
        else:
            album_stats["errors"] += 1
            log(f"Original unavailable after checking {len(urls)} source(s): {fname}")
    return False


def threaded_download_worker(download_queue, log, stop_flag, polite=False,
                             min_width=0, min_height=0, abort_on_block=False,
                             fixed_filename=False):
    """Drain queued downloads, even when cancellation or a worker error occurs."""
    while True:
        try:
            args = download_queue.get_nowait()
        except queue.Empty:
            return

        try:
            if stop_flag is not None and stop_flag.is_set():
                continue
            (
                idx, album_name, outdir, candidate_urls, referer,
                filename_hint, total_images, stats,
            ) = args
            if stats['downloaded'] > 0:
                avg_time = stats['total_time'] / stats['downloaded']
                eta = avg_time * (total_images - idx + 1)
                eta_str = f" (ETA {int(eta)//60}:{int(eta)%60:02d})"
            else:
                eta_str = ""

            log(f"File {idx} of {total_images}{eta_str}... [{album_name}]")
            os.makedirs(outdir, exist_ok=True)
            with session.polite_mode(polite):
                download_image_candidates(
                    candidate_urls, outdir, log, index=idx,
                    total=total_images, album_stats=stats,
                    referer=referer, filename_hint=filename_hint,
                    stop_flag=stop_flag,
                    min_width=min_width, min_height=min_height,
                    abort_on_block=abort_on_block,
                    **({"fixed_filename": True} if fixed_filename else {}),
                )
        except Exception as exc:
            log(f"Unexpected download worker error: {exc}")
            # The downloader accounts for ordinary download failures itself.
            if len(args) == 8:
                args[-1]['errors'] += 1
        finally:
            download_queue.task_done()


def _rip_avpgalaxy_browser(selected_albums, output_root, log, stop_flag, min_width, min_height):
    """Traverse selected albums and retrieve originals in one visible browser."""
    downloaded = existing = skipped = errors = total_bytes = 0
    with avpgalaxy_browser.BrowserSession(CACHE_DIR, log, stop_flag) as browser:
        for album_name, album_url, album_path in selected_albums:
            avpgalaxy_browser._check_stop(stop_flag)
            log(f"\nScraping album in browser: {album_name}")
            try:
                entries = avpgalaxy.image_entries(album_url, browser.metadata, sanitize_name)
            except (avpgalaxy_browser.BrowserError, PacingCancelled):
                raise
            except requests.RequestException as exc:
                errors += 1
                log(f"Unable to read album {album_name}: {exc}")
                continue
            folder = os.path.join(output_root, *[sanitize_name(p) for p in album_path])
            log(f"  Found {len(entries)} original image links in {album_name}.")
            for idx, (_, candidates, referer, filename) in enumerate(entries, 1):
                avpgalaxy_browser._check_stop(stop_flag)
                try:
                    result, size = avpgalaxy_browser.download_one(
                        browser, candidates[0], referer, folder, filename,
                        min_width, min_height,
                    )
                except avpgalaxy_browser.BrowserMediaError as exc:
                    errors += 1
                    log(f"  [{idx}/{len(entries)}] Failed {filename}: {exc}")
                    continue
                except (avpgalaxy_browser.BrowserError, PacingCancelled):
                    raise
                except (OSError, ValueError) as exc:
                    errors += 1
                    log(f"  [{idx}/{len(entries)}] Failed {filename}: {exc}")
                    continue
                if result == "downloaded":
                    downloaded += 1
                    total_bytes += size
                elif result == "existing":
                    existing += 1
                else:
                    skipped += 1
                log(f"  [{idx}/{len(entries)}] {result}: {filename}")
    log(f"Browser downloads: {downloaded} new, {existing} existing, "
        f"{skipped} undersized, {errors} errors; {total_bytes / (1024 * 1024):.1f} MiB.")


def rip_galleries(selected_albums, output_root, log, root_url, quick_scan=True, mimic_human=False, stop_flag=None, workers=None, archive_data=None, min_width=0, min_height=0, avp_browser=False,
                  ig_plan=None, ig_source="", ig_sidecars=False):
    """Run one download job under its selected request-pacing policy."""
    if instagram_api.matches(root_url) or ig_plan is not None:
        import instagram_archive
        return instagram_archive.download(
            root_url, selected_albums, output_root, log, ig_plan, ig_source,
            ig_sidecars, quick_scan, (min_width, min_height), stop_flag, mimic_human,
        )
    if avp_browser and select_adapter_for_url(root_url) == "avpgalaxy":
        try:
            return _rip_avpgalaxy_browser(
                selected_albums, output_root, log, stop_flag, min_width, min_height,
            )
        except PacingCancelled:
            log("Browser download stopped by user.")
            return
    with session.polite_mode(mimic_human):
        return _rip_galleries_impl(
            selected_albums, output_root, log, root_url,
            quick_scan=quick_scan, mimic_human=mimic_human,
            stop_flag=stop_flag, workers=workers, archive_data=archive_data,
            min_width=min_width, min_height=min_height,
        )


def _rip_galleries_impl(selected_albums, output_root, log, root_url, quick_scan=True, mimic_human=False, stop_flag=None, workers=None, archive_data=None, min_width=0, min_height=0):
    """Build and download a gallery queue with independent host scheduling."""
    workers = max(1, min(16, int(DOWNLOAD_WORKERS if workers is None else workers)))
    site_type = select_adapter_for_url(root_url)
    if site_type == "coppermine":
        session.pacer.set_host_min_interval(
            root_url, COPPERMINE_REQUEST_INTERVAL_SECONDS
        )
        # GUI jobs already have a stop event. Direct API calls also need a
        # shared signal to stop their remaining queue after an HTTP block.
        if stop_flag is None:
            stop_flag = threading.Event()
        if workers > 1:
            log(
                f"Coppermine protection: using 1 download worker instead of "
                f"{workers} to avoid parallel requests."
            )
            workers = 1
    if site_type == "avpgalaxy" and stop_flag is None:
        stop_flag = threading.Event()
    log(
        "Will download {} album(s): {}".format(
            len(selected_albums), ["/".join(a[2]) for a in selected_albums]
        )
    )

    if site_type == "4chan":
        log("Detected 4chan; using fast download path.")

        async def rip_4chan():
            stats = {
                'total_bytes': 0,
                'total_time': 0.0,
                'downloaded': 0,
                'errors': 0,
                'skipped_small': 0,
                'start_time': time.time(),
            }
            loop = asyncio.get_event_loop()
            for album_name, album_url, album_path in selected_albums:
                if stop_flag and stop_flag.is_set():
                    log("Download stopped by user.")
                    return
                log(f"\nScraping 4chan thread: {album_name}")
                board, tid = album_url.split(":", 1)[-1].split("/", 1)
                board = board.strip().strip("/")
                tid = tid.strip().split("/")[0]
                is_archive = archived_moe.parse_thread_url(album_url) is not None
                if is_archive:
                    # An imported snapshot is valid only for its selected thread.
                    # A live 4chan URL that expired during discovery may
                    # already have an archived snapshot. Match by thread ID
                    # regardless of whether discovery began on the live URL.
                    selected_archive = archive_data if (
                        fourchan_thread_identity(root_url) == (board, tid)
                    ) else None
                    _, image_entries = archived_moe_thread_images(
                        board, tid, log=log, archive_data=selected_archive
                    )
                else:
                    image_entries = fourchan_thread_images(board, tid, log=log)
                log(f"  Found {len(image_entries)} media files (attachments and direct links) in {album_name}.")
                outdir = fourchan_output_directory(
                    output_root, album_url, album_path
                )
                os.makedirs(outdir, exist_ok=True)
                total_images = len(image_entries)

                sem = asyncio.Semaphore(workers)

                async def worker(idx, fname, urls, verification, linked):
                    if stop_flag and stop_flag.is_set():
                        return
                    async with sem:
                        if is_archive and not linked:
                            args = (
                                urls, outdir, log, fname, idx, total_images,
                                stats, verification, stop_flag, mimic_human,
                            )
                            downloader = download_4chan_archive_candidates
                            extra = {}
                        else:
                            args = (
                                urls[0], outdir, log, fname, idx, total_images,
                                stats, 3, stop_flag, mimic_human,
                            )
                            downloader = download_4chan_image_oldschool
                            extra = {"require_original": True, "linked_media": True} if linked else {}
                        await loop.run_in_executor(
                            None,
                            lambda: downloader(
                                *args, min_width=min_width, min_height=min_height, **extra
                            ),
                        )

                tasks = [
                    asyncio.create_task(worker(
                        idx, entry[0], entry[1], entry[2],
                        len(entry) == 4 and entry[3],
                    ))
                    for idx, entry in enumerate(image_entries, 1)
                ]
                await asyncio.gather(*tasks)

            total_mb = stats['total_bytes'] / 1024 / 1024
            elapsed = time.time() - stats['start_time']
            avg_speed = total_mb / elapsed if elapsed > 0 else 0
            log(
                f"\nFinished all downloads!\n"
                f"  Downloaded {stats['downloaded']} files, {total_mb:.2f} MB in {elapsed:.1f}s\n"
                f"  Avg speed: {avg_speed:.2f} MB/s | Errors: {stats['errors']} "
                f"| Undersized skipped: {stats['skipped_small']}"
            )
        asyncio.run(rip_4chan())
        return
    pages, tree = load_page_cache(root_url)
    rules = select_universal_rules(root_url) if site_type == "universal" else None
    download_queue = []
    metadata_stats = {"skipped_small": 0}
    for album_name, album_url, album_path in selected_albums:
        if stop_flag and stop_flag.is_set():
            log("Download stopped by user.")
            return
        log(f"\nScraping album: {album_name}")
        try:
            if site_type == "universal":
                image_entries = universal_get_all_candidate_images_from_album(
                    album_url, rules, log=log, page_cache=pages, quick_scan=quick_scan
                )
            elif site_type == "avpgalaxy":
                image_entries = avpgalaxy.image_entries(
                    album_url, _avpgalaxy_fetcher(root_url, pages, log, quick_scan, stop_flag),
                    sanitize_name,
                )
            elif site_type == "yandex":
                image_entries = yandex_result_image_entries(album_url, log=log)
            elif site_type == "imdb":
                image_entries = imdb_gallery.image_entries(
                    album_url, session, pages, log=log, quick_scan=quick_scan,
                    stop_flag=stop_flag,
                )
            else:
                image_entries = get_all_candidate_images_from_album(
                    album_url, log=log, page_cache=pages, quick_scan=quick_scan,
                    min_width=min_width, min_height=min_height,
                    skipped_stats=metadata_stats,
                )
        except avpgalaxy.BrowserHTMLRequired as exc:
            log(f"  Skipping unavailable album: {album_name}: {exc}")
            if exc.blocked:
                log("AvPGalaxy metadata access restricted; stopping further album requests.")
                save_page_cache(root_url, tree, pages)
                return
            continue
        except PacingCancelled:
            log("Download stopped by user.")
            return
        except imdb_gallery.IMDbError as exc:
            if stop_flag and stop_flag.is_set():
                log("Download stopped by user.")
                return
            log(f"  Skipping unavailable IMDb album: {album_name} ({album_url}, {exc})")
            continue
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            detail = f"HTTP {status}" if status is not None else (
                str(exc) if site_type == "avpgalaxy" else exc.__class__.__name__
            )
            log(
                f"  Skipping unavailable album: {album_name} "
                f"({album_url}, {detail})"
            )
            if site_type in {"coppermine", "avpgalaxy"} and status in {403, 429}:
                log(f"Access restricted: stopping remaining {site_type} album requests.")
                if stop_flag is not None:
                    stop_flag.set()
                save_page_cache(root_url, tree, pages)
                return
            continue
        log(f"  Found {len(image_entries)} images in {album_name}.")
        if not image_entries:
            continue
        for entry in image_entries:
            if len(entry) == 4:
                entry_name, candidates, referer, filename_hint = entry
            else:
                entry_name, candidates, referer = entry
                filename_hint = None
            download_queue.append((album_name, album_path, candidates, referer, filename_hint))

    total_images = len(download_queue)
    if total_images == 0:
        if metadata_stats["skipped_small"]:
            log(
                f"No eligible images to download; skipped "
                f"{metadata_stats['skipped_small']} below the metadata resolution threshold."
            )
        else:
            log("No images to download.")
        save_page_cache(root_url, tree, pages)
        return

    stats = {
        'total_bytes': 0,
        'total_time': 0.0,
        'downloaded': 0,
        'errors': 0,
        'skipped_small': metadata_stats["skipped_small"],
        'start_time': time.time(),
    }

    log(f"Total images in queue: {total_images}")

    q = queue.Queue()
    for idx, (album_name, album_path, candidate_urls, referer, filename_hint) in enumerate(download_queue, 1):
        outdir = os.path.join(
            output_root,
            *[sanitize_name(p) for p in album_path],
        )
        q.put((idx, album_name, outdir, candidate_urls, referer, filename_hint, total_images, stats))

    threads = []
    for _ in range(workers):
        t = threading.Thread(
            target=threaded_download_worker,
            args=(
                q, log, stop_flag, mimic_human, min_width, min_height,
                site_type in {"coppermine", "avpgalaxy"}, site_type == "avpgalaxy",
            ),
        )
        t.daemon = True
        t.start()
        threads.append(t)

    q.join()
    for t in threads:
        t.join()

    total_mb = stats['total_bytes'] / 1024 / 1024
    elapsed = time.time() - stats['start_time']
    avg_speed = total_mb / elapsed if elapsed > 0 else 0
    log(
        f"\nFinished all downloads!\n"
        f"  Downloaded {stats['downloaded']} files, {total_mb:.2f} MB in {elapsed:.1f}s\n"
        f"  Avg speed: {avg_speed:.2f} MB/s | Errors: {stats['errors']} "
        f"| Undersized skipped: {stats['skipped_small']}"
    )
    save_page_cache(root_url, tree, pages)
# ---------- GUI ----------
class GalleryRipperApp(tb.Window):
    def __init__(self):
        super().__init__(themename="darkly")
        self.title("Coppermine Gallery Ripper")
        self.geometry("980x700")
        self.minsize(700, 480)
        self.albums_tree_data = None
        self._archive_snapshot = None
        self.download_thread = None
        self.discovery_thread = None
        self.stop_flag = threading.Event()
        self.discovery_stop_flag = threading.Event()
        self.history_stack = []
        self.forward_stack = []

        self.url_var = tk.StringVar()
        self.path_var = tk.StringVar()
        settings = load_settings()
        if "download_folder" in settings:
            self.path_var.set(settings["download_folder"])

        control_frame = ttk.Frame(self)
        control_frame.pack(fill="x", padx=10, pady=(10, 0))

        urlf = ttk.Frame(control_frame)
        urlf.pack(fill="x")
        ttk.Label(urlf, text="Gallery Root URL:").pack(side="left")
        nav = ttk.Frame(urlf)
        nav.pack(side="left", padx=(5, 0))
        self.back_btn = ttk.Button(nav, text="<-", width=3, command=self.go_back, state="disabled")
        self.back_btn.pack(side="left")
        self.fwd_btn = ttk.Button(nav, text="->", width=3, command=self.go_forward, state="disabled")
        self.fwd_btn.pack(side="left")
        url_entry = ttk.Entry(urlf, textvariable=self.url_var, width=60)
        url_entry.pack(side="left", padx=5, expand=True, fill="x")
        ttk.Button(urlf, text="Discover Galleries", command=self.discover_albums).pack(side="left")
        ttk.Button(urlf, text="Yandex Search", command=self.discover_yandex_from_url).pack(side="left", padx=(5, 0))
        ttk.Button(urlf, text="Yandex HTML", command=self.import_yandex_html).pack(side="left", padx=(5, 0))
        ttk.Button(urlf, text="History", command=self.show_history).pack(side="left", padx=(5, 0))

        ig = ttk.Frame(control_frame)
        self.ig_mode = tk.StringVar(
            value=persistent_instagram_mode(settings.get("instagram_session"))
        )
        self.ig_mode.trace_add("write", self.save_instagram_session_preference)
        self.ig_file = ""
        self.ig_sidecars = tk.BooleanVar(value=False)
        ttk.Label(ig, text="Instagram session").pack(side="left")
        mode = ttk.Combobox(ig, textvariable=self.ig_mode, width=23, state="readonly",
                            values=("Public", "Browser capture", "Existing Chrome session", "Browser login", "Firefox", "Chrome", "Edge", "Cookie file"))
        mode.pack(side="left", padx=5)

        def choose_cookies():
            path = filedialog.askopenfilename(title="Instagram Netscape cookie file")
            if path:
                self.ig_file = path
                self.ig_mode.set("Cookie file")
                self.log("Cookie file selected. Discover to validate the Instagram account.")

        ttk.Button(ig, text="Choose cookie file", command=choose_cookies).pack(side="left")
        ttk.Button(ig, text="Browser setup", command=self.instagram_browser_setup).pack(side="left", padx=5)
        ttk.Checkbutton(ig, text="JSON sidecars", variable=self.ig_sidecars).pack(side="left", padx=8)

        avpf = ttk.Frame(control_frame)

        def show_instagram(*_):
            if instagram_api.matches(self.url_var.get()):
                ig.pack(fill="x", before=avpf, pady=(5, 0))
            else:
                ig.pack_forget()

        self.url_var.trace_add("write", show_instagram)
        avpf.pack(fill="x", pady=(5, 0))
        ttk.Label(avpf, text="AvPGalaxy:").pack(side="left")
        self.avp_browser_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(avpf, text="Use browser session", variable=self.avp_browser_var).pack(side="left", padx=(5, 0))
        ttk.Button(avpf, text="AvPGalaxy HTML", command=self.import_avpgalaxy_html).pack(side="left", padx=(5, 0))
        ttk.Button(avpf, text="Forget saved HTML", command=self.forget_avpgalaxy_html).pack(side="left", padx=(5, 0))

        archivef = ttk.Frame(control_frame)
        archivef.pack(fill="x", pady=(5, 0))
        ttk.Label(archivef, text="4chan Archives:").pack(side="left")
        ttk.Button(
            archivef, text="Open archive API",
            command=self.open_archive_api_in_browser,
        ).pack(side="left", padx=(5, 0))
        ttk.Button(
            archivef, text="Open /b/ alternate API",
            command=self.open_secondary_archive_api_in_browser,
        ).pack(side="left", padx=(5, 0))
        ttk.Button(
            archivef, text="Import saved thread JSON",
            command=self.import_archived_moe_json,
        ).pack(side="left", padx=(5, 0))

        pathf = ttk.Frame(control_frame)
        pathf.pack(fill="x", pady=(8, 0))
        ttk.Label(pathf, text="Download Folder:").pack(side="left")
        ttk.Entry(pathf, textvariable=self.path_var, width=50).pack(side="left", padx=5, expand=True, fill="x")
        ttk.Button(pathf, text="Browse...", command=self.select_folder).pack(side="left")

        optionsf = ttk.Frame(control_frame)
        optionsf.pack(fill="x", pady=(4, 0))

        self.mimic_var = tk.BooleanVar(value=False)
        mimic_chk = ttk.Checkbutton(optionsf, text="Polite request pacing", variable=self.mimic_var)
        mimic_chk.pack(side="left")
        ToolTip(
            mimic_chk,
            text="Recommended for all galleries. Coppermine always uses a conservative "
                 "3-second per-host minimum and one download worker, even if unchecked. "
                 "Pacing does not bypass site restrictions.",
        )

        self.show_specials_var = tk.BooleanVar(value=False)
        specials_chk = ttk.Checkbutton(optionsf, text="Show special galleries", variable=self.show_specials_var, command=self.refresh_tree)
        specials_chk.pack(side="left", padx=(10, 0))

        self.quick_scan_var = tk.BooleanVar(value=True)
        quick_chk = ttk.Checkbutton(optionsf, text="Quick scan", variable=self.quick_scan_var)
        quick_chk.pack(side="left", padx=(10, 0))

        ttk.Button(optionsf, text="IMDb Filters…", command=self.configure_imdb_filters).pack(side="left", padx=(10, 0))

        self.yandex_reuse_browser_cookies_var = tk.BooleanVar(
            value=bool(settings.get("yandex_reuse_browser_cookies", False))
        )

        def save_yandex_cookie_setting():
            current = load_settings()
            current["yandex_reuse_browser_cookies"] = self.yandex_reuse_browser_cookies_var.get()
            save_settings(current)

        yandex_cookie_chk = ttk.Checkbutton(
            optionsf,
            text="Reuse Yandex browser cookies",
            variable=self.yandex_reuse_browser_cookies_var,
            command=save_yandex_cookie_setting,
        )
        yandex_cookie_chk.pack(side="left", padx=(10, 0))
        ToolTip(
            yandex_cookie_chk,
            text="Opt in to retry blocked Yandex searches with local browser cookies.",
        )

        self.download_workers_var = IntVar(value=DOWNLOAD_WORKERS)

        def update_worker_label(value):
            self.worker_label.config(text=f"Workers: {int(float(value))}")

        workerf = ttk.Frame(control_frame)
        workerf.pack(fill="x", pady=(4, 0))

        self.worker_label = ttk.Label(workerf, text=f"Workers: {DOWNLOAD_WORKERS}")
        self.worker_label.pack(side="left")

        self.worker_slider = ttk.Scale(
            workerf,
            from_=1,
            to=16,
            orient="horizontal",
            variable=self.download_workers_var,
            command=update_worker_label,
            length=160,
        )
        self.worker_slider.pack(side="left", padx=(5, 0))
        ToolTip(
            self.worker_slider,
            text="Maximum concurrent downloads. Host pacing is shared across workers.",
        )

        qualityf = ttk.Frame(control_frame)
        qualityf.pack(fill="x", pady=(4, 0))
        self.skip_small_var = tk.BooleanVar(
            value=bool(settings.get("skip_small_images", False))
        )
        self.min_width_var = tk.StringVar(
            value=str(settings.get("min_image_width", 512))
        )
        self.min_height_var = tk.StringVar(
            value=str(settings.get("min_image_height", 512))
        )
        quality_chk = ttk.Checkbutton(
            qualityf, text="Skip undersized images", variable=self.skip_small_var
        )
        quality_chk.pack(side="left")
        ttk.Label(qualityf, text="Minimum width:").pack(side="left", padx=(10, 3))
        ttk.Entry(qualityf, textvariable=self.min_width_var, width=6).pack(side="left")
        ttk.Label(qualityf, text="Minimum height:").pack(side="left", padx=(10, 3))
        ttk.Entry(qualityf, textvariable=self.min_height_var, width=6).pack(side="left")
        ttk.Label(qualityf, text="pixels").pack(side="left", padx=(5, 0))
        ToolTip(
            quality_chk,
            text="Check the downloaded image's actual dimensions before saving. "
                 "Videos and already-downloaded files are left unchanged.",
        )
        btf = ttk.Frame(control_frame)
        btf.pack(fill="x", pady=(8, 0))

        left_buttons = ttk.Frame(btf)
        left_buttons.pack(side="left")
        ttk.Button(left_buttons, text="Select All", command=self.select_all_leaf_albums).pack(side="left")
        ttk.Button(left_buttons, text="Unselect All", command=self.unselect_all_leaf_albums).pack(side="left", padx=(5, 0))

        right_buttons = ttk.Frame(btf)
        right_buttons.pack(side="right")
        self.version_label = ttk.Label(right_buttons, text="Current version: " + get_git_version())
        self.version_label.pack(side="right", padx=6)
        ttk.Button(right_buttons, text="Update from Git", command=self.start_git_update).pack(side="right", padx=5)
        ttk.Button(right_buttons, text="Stop", command=self.stop_download).pack(side="right", padx=5)
        ttk.Button(right_buttons, text="Start Download", command=self.start_download, width=16).pack(side="right")

        # -- Search/filter frame --
        search_frame = ttk.Frame(control_frame)
        search_frame.pack(fill="x", pady=(8, 0))
        ttk.Label(search_frame, text="Search:").pack(side="left")
        self.search_var = tk.StringVar()
        search_entry = ttk.Entry(search_frame, textvariable=self.search_var, width=30)
        search_entry.pack(side="left", fill="x", expand=True)
        self.search_var.trace_add("write", self.on_search)

        self._all_albums = None

        # Button for Coppermine/tree search
        self.search_all_btn = ttk.Button(
            search_frame,
            text="Search All Albums in Tree",
            command=self.search_all_albums_in_tree,
        )
        self.search_all_btn.pack(side="left", padx=5)
        self.search_all_btn.pack_forget()

        paned = ttk.Panedwindow(self, orient="vertical")
        paned.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        treeframe = ttk.LabelFrame(paned, text="Albums & Categories (expand/collapse and select leafs to download)")
        treeframe.pack(fill="both", expand=True, pady=0)

        self.tree = tb.Treeview(treeframe, show="tree", bootstyle="dark", selectmode="extended")
        ysb = ttk.Scrollbar(treeframe, orient="vertical", command=self.tree.yview)
        self.tree.config(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")

        self.tree["columns"] = ("sel",)
        self.tree.column("sel", width=30, anchor="center")
        self.tree.heading("sel", text="\u2714")

        self.selected_album_urls = set()
        self.item_to_album = {}
        self.item_to_category = {}
        self.album_url_to_item = {}
        self.yandex_results = []
        self.yandex_preview_window = None
        self._prev_selection = set()

        logframe = ttk.LabelFrame(paned, text="Log")
        logframe.pack(fill="both", expand=False, pady=0)
        self.log_box = ScrolledText(logframe, height=10, state='disabled', font=("Consolas", 9),
                                    background="#181818", foreground="#EEEEEE", insertbackground="#EEEEEE")
        self.log_box.pack(fill="both", expand=True)

        paned.add(treeframe, weight=3)
        paned.add(logframe, weight=1)

        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)
        self.tree.bind("<Double-1>", self.on_tree_doubleclick)
        self.tree.bind("<Button-1>", self.on_tree_click)

    def select_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.path_var.set(folder)
            settings = load_settings()
            settings["download_folder"] = folder
            save_settings(settings)

    def discover_yandex_from_url(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("Missing Yandex query", "Paste an image URL, keyword/search text, or a Yandex Images search URL first.")
            return
        if not is_yandex_query_url(url):
            self.url_var.set(YANDEX_QUERY_PREFIX + url)
        self.discover_albums()

    def configure_imdb_filters(self):
        try:
            spec = imdb_gallery.parse_gallery_url(self.url_var.get().strip())
        except imdb_gallery.IMDbError as exc:
            messagebox.showwarning("IMDb filters", str(exc))
            return
        win = tk.Toplevel(self)
        win.title("IMDb photo filters")
        win.transient(self)
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Comma-separated IMDb IDs. Filter groups are combined; leave a field empty to include all.", wraplength=580).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
        fields = {}
        for row, (key, label, constraint, field) in enumerate([
            ("names", "People: any (nm…)", "nameConstraints", "anyNameIds"),
            ("allNames", "People: all (nm…)", "nameConstraints", "allNameIds"),
            ("titles", "Titles: any (tt…)", "titleConstraints", "anyTitleIds"),
            ("allTitles", "Titles: all (tt…)", "titleConstraints", "allTitleIds"),
            ("galleries", "Galleries: any (rg…)", "galleryConstraints", "anyGalleryIds"),
            ("allGalleries", "Galleries: all (rg…)", "galleryConstraints", "allGalleryIds"),
            ("types", "Types (still_frame, poster, event, publicity…)", None, None),
        ], 1):
            value = spec["filter"].get(constraint, {}).get(field, []) if constraint else spec["filter"].get("types", [])
            variable = tk.StringVar(value=",".join(value))
            fields[key] = variable
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Entry(frame, textvariable=variable, width=45).grid(row=row, column=1, sticky="ew", pady=4)
        frame.columnconfigure(1, weight=1)

        def apply_filters():
            params = {key: variable.get().strip() for key, variable in fields.items() if variable.get().strip()}
            url = spec["url"].split("?", 1)[0]
            if params:
                url += "?" + urlencode(params)
            try:
                canonical = imdb_gallery.parse_gallery_url(url)["url"]
            except imdb_gallery.IMDbError as exc:
                messagebox.showerror("IMDb filters", str(exc), parent=win)
                return
            self.url_var.set(canonical)
            win.destroy()
            self.discover_albums()

        ttk.Button(frame, text="Apply and Discover", command=apply_filters).grid(row=8, column=0, columnspan=2, sticky="e", pady=(12, 0))

    def import_yandex_html(self):
        path = filedialog.askopenfilename(
            title="Import saved Yandex Images HTML",
            filetypes=[("HTML files", "*.html *.htm"), ("All files", "*.*")],
        )
        if not path:
            return
        self.url_var.set(YANDEX_HTML_PREFIX + path)
        self.discover_albums()

    def _avpgalaxy_import_allowed(self):
        if any(thread and thread.is_alive() for thread in (self.discovery_thread, self.download_thread)):
            messagebox.showwarning("Operation running", "Stop the current operation before changing saved gallery HTML.")
            return False
        if not avpgalaxy.is_gallery_url(self.url_var.get().strip()):
            messagebox.showwarning("Missing gallery URL", "Enter the exact AvPGalaxy page URL in the URL field.")
            return False
        return True

    def import_avpgalaxy_html(self):
        if not self._avpgalaxy_import_allowed():
            return
        url = self.url_var.get().strip()
        path = filedialog.askopenfilename(
            title="Import AvPGalaxy page saved as HTML only",
            filetypes=[("HTML files", "*.html *.htm"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "rb") as file:
                avpgalaxy.import_snapshot(CACHE_DIR, url, file.read())
        except (ValueError, OSError) as exc:
            messagebox.showerror("AvPGalaxy HTML import failed", str(exc))
            return
        self.log(f"Saved AvPGalaxy browser HTML for: {url}")
        self.avp_browser_var.set(False)
        self.discover_albums()

    def forget_avpgalaxy_html(self):
        if not self._avpgalaxy_import_allowed():
            return
        url = self.url_var.get().strip()
        if not messagebox.askyesno("Forget saved HTML", "Remove the imported HTML snapshot for this exact page? Downloaded media is unaffected."):
            return
        try:
            avpgalaxy.forget_snapshot(CACHE_DIR, url)
        except OSError as exc:
            messagebox.showerror("Cannot remove saved HTML", str(exc))
            return
        self.log(f"Removed imported AvPGalaxy HTML for: {url}")

    def handle_avpgalaxy_blocked(self, err):
        self.log(f"Discovery failed: {err}")
        if messagebox.askyesno(
            "AvPGalaxy browser HTML required",
            f"{err}\n\n"
            "Paste this exact page URL into Copperminer, save the gallery from "
            "your browser as HTML only (not the verification page), and click AvPGalaxy HTML. "
            "For a multi-page album, import each missing page. "
            "Image downloads remain subject to the site's access restrictions.\n\n"
            "Open the required page in your browser?",
        ):
            webbrowser.open(err.url)

    def _archive_data_for_url(self, url):
        identity = fourchan_thread_identity(url)
        if self._archive_snapshot and identity == self._archive_snapshot[0]:
            return self._archive_snapshot[1]
        return None

    def open_archive_api_in_browser(self):
        url = self.url_var.get().strip()
        identity = fourchan_thread_identity(url)
        if not identity:
            messagebox.showwarning(
                "4chan archive", "Paste a 4chan or supported archive thread URL first."
            )
            return
        preferred = (urlparse(url).hostname or "archived.moe").lower()
        api_urls = archived_moe.thread_api_candidates(
            *identity, preferred=preferred
        )
        self._archive_import_origin = (identity, urlparse(api_urls[0]).hostname)
        webbrowser.open(api_urls[0])

    def open_secondary_archive_api_in_browser(self):
        identity = fourchan_thread_identity(self.url_var.get().strip())
        if not identity or identity[0] != "b":
            messagebox.showwarning(
                "4chan archive", "The alternative archive API is available for /b/ threads."
            )
            return
        urls = archived_moe.thread_api_candidates(*identity)
        self._archive_import_origin = (identity, urlparse(urls[1]).hostname)
        webbrowser.open(urls[1])

    def import_archived_moe_json(self):
        url = self.url_var.get().strip()
        identity = fourchan_thread_identity(url)
        if not identity:
            messagebox.showwarning(
                "4chan archive", "Paste a 4chan or supported archive thread URL first."
            )
            return
        if (
            self.download_thread and self.download_thread.is_alive()
        ) or (
            self.discovery_thread and self.discovery_thread.is_alive()
        ):
            messagebox.showinfo(
                "Job running", "Finish the current discovery or download first."
            )
            return
        path = filedialog.askopenfilename(
            title="Select browser-saved 4chan archive API JSON",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            data = archived_moe.load_saved_thread_json(path, *identity)
            source = (urlparse(url).hostname or "archived.moe").lower()
            if source not in {
                "archived.moe", "www.archived.moe",
                "thebarchive.com", "www.thebarchive.com",
            }:
                source = "archived.moe"
            opened = getattr(self, "_archive_import_origin", None)
            if isinstance(opened, tuple) and len(opened) == 2 and opened[0] == identity:
                source = opened[1]
            data = archived_moe.resolve_relative_media_links(
                data, *identity, source
            )
        except (OSError, ValueError) as exc:
            messagebox.showerror("Invalid archive JSON", str(exc))
            return
        # Keep the validated metadata in memory; discovery and downloads use
        # the same snapshot, including if the archive still returns HTTP 403.
        self._archive_snapshot = (identity, data)
        self.thread_safe_log(
            f"Imported browser-saved archive metadata for /{identity[0]}/{identity[1]}."
        )
        self.discover_albums()

    def show_history(self):
        history = list_cached_galleries()
        if not history:
            messagebox.showinfo("History", "No cached galleries found.")
            return
        win = tk.Toplevel(self)
        win.title("Recent Galleries")
        win.geometry("440x340")
        listbox = tk.Listbox(win, activestyle="dotbox")
        for url, title in history:
            listbox.insert(tk.END, f"{title} | {url}")
        listbox.pack(fill="both", expand=True, padx=10, pady=10)

        button_frame = ttk.Frame(win)
        button_frame.pack(pady=5)

        def do_select(event=None):
            selection = listbox.curselection()
            if selection:
                idx = selection[0]
                self.url_var.set(history[idx][0])
                win.destroy()
                self.discover_albums()

        def do_delete():
            selection = listbox.curselection()
            if not selection:
                messagebox.showinfo("Delete", "No gallery selected to delete.")
                return
            idx = selection[0]
            url, title = history[idx]
            # Ask for confirmation
            answer = messagebox.askyesno(
                "Delete Gallery Cache",
                f"Do you really want to delete the cached gallery:\n\n{title}\n{url}?"
            )
            if not answer:
                return
            # Remove the cache file
            import hashlib, os
            cache_file = os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest() + ".json")
            deleted = False
            if os.path.exists(cache_file):
                try:
                    os.remove(cache_file)
                    deleted = True
                except Exception as e:
                    messagebox.showerror("Delete", f"Error deleting file:\n{e}")
                    return
            else:
                messagebox.showinfo("Delete", "Cache file not found.")
            # If currently loaded gallery matches, clear the tree
            current = self.url_var.get().strip()
            if deleted and current == url:
                self.tree.delete(*self.tree.get_children())
                self.albums_tree_data = None
                self.selected_album_urls.clear()
                self.item_to_album.clear()
                self.album_url_to_item.clear()
                self._prev_selection.clear()
                self.log(f"Gallery cache for '{title}' deleted and main tree cleared.")
            elif deleted:
                self.log(f"Gallery cache for '{title}' deleted.")
            # Refresh the list
            win.destroy()
            self.show_history()

        listbox.bind("<Double-1>", do_select)
        ttk.Button(button_frame, text="Select", command=do_select).pack(side="left", padx=(0, 8))
        ttk.Button(button_frame, text="Delete Selected", command=do_delete).pack(side="left")
        ttk.Button(win, text="Close", command=win.destroy).pack(pady=(0, 5))

    def update_nav_buttons(self):
        state = "normal" if self.history_stack else "disabled"
        self.back_btn.configure(state=state)
        state = "normal" if self.forward_stack else "disabled"
        self.fwd_btn.configure(state=state)

    def go_back(self):
        if self.history_stack:
            current = self.url_var.get()
            self.forward_stack.append(current)
            prev_url = self.history_stack.pop()
            self.url_var.set(prev_url)
            self.discover_albums()
        self.update_nav_buttons()

    def go_forward(self):
        if self.forward_stack:
            current = self.url_var.get()
            self.history_stack.append(current)
            next_url = self.forward_stack.pop()
            self.url_var.set(next_url)
            self.discover_albums()
        self.update_nav_buttons()

    def log(self, msg):
        self.log_box.configure(state='normal')
        self.log_box.insert(tk.END, msg+'\n')
        self.log_box.see(tk.END)
        self.log_box.configure(state='disabled')
        self.update_idletasks()

    def thread_safe_log(self, msg):
        """Log from worker threads without touching tkinter from outside"""
        self.after(0, lambda m=msg: self.log(m))

    def insert_album_nodes(self, albums):
        """Insert the given albums into the tree under root."""
        self.tree.delete(*self.tree.get_children())
        self.selected_album_urls.clear()
        self.item_to_album.clear()
        self.item_to_category.clear()
        self.album_url_to_item.clear()
        self._prev_selection.clear()
        for alb in albums:
            img_count = alb.get("image_count", "?")
            label = alb["name"]
            album_path = alb.get("path") or [alb["name"]]
            if isinstance(img_count, int):
                dl_folder = fourchan_output_directory(
                    self.path_var.get().strip(), alb["url"], album_path
                ) if archived_moe.parse_thread_url(alb["url"]) else os.path.join(
                    self.path_var.get().strip(),
                    *[sanitize_name(p) for p in album_path],
                )
                existing = get_downloaded_file_count(dl_folder)
                missing = img_count - existing
                if missing <= 0:
                    label = f"{alb['name']} ({img_count}) [\u2713]"
                else:
                    label = f"{alb['name']} ({img_count}) [+{missing}]"
            else:
                label = f"{alb['name']} ({img_count})"
            alb_id = self.tree.insert(
                "",
                "end",
                text=f"\U0001F4F7 {label}",
                open=False,
            )
            self.tree.set(alb_id, "sel", "\u25A1")
            self.item_to_album[alb_id] = (alb['name'], alb['url'], album_path)
            self.album_url_to_item[alb['url']] = alb_id

    def on_search(self, *args):
        """Filter albums in the tree based on search."""
        term = self.search_var.get().strip().lower()
        # Flat mode (universal adapter)
        if self._all_albums is not None:
            if not term:
                albums = self._all_albums
            else:
                albums = [a for a in self._all_albums if term in a['name'].lower()]
            self.insert_album_nodes(albums)
        else:
            # Tree mode: restore tree when clearing search
            if not term:
                self.insert_tree_root_safe(self.albums_tree_data)

    def search_all_albums_in_tree(self):
        """Collect all albums in the current tree and list them for searching."""

        def collect_albums(node):
            albums = list(node.get("albums", []))
            for child in node.get("children", []):
                albums.extend(collect_albums(child))
            return albums

        if self.albums_tree_data:
            all_albums = collect_albums(self.albums_tree_data)
            self._search_tree_albums = all_albums
            self.insert_album_nodes(all_albums)
            self.search_var.trace_add("write", self.on_tree_album_search)

    def on_tree_album_search(self, *args):
        term = self.search_var.get().strip().lower()
        albums = getattr(self, "_search_tree_albums", [])
        if not term:
            filtered = albums
        else:
            filtered = [a for a in albums if term in a['name'].lower()]
        self.insert_album_nodes(filtered)

    def insert_tree_root_safe(self, tree_data):
        # Clear any previous items and related state before inserting a new tree
        # to avoid stale item IDs causing TclError callbacks
        self.tree.selection_remove(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        self.selected_album_urls.clear()
        self.item_to_album.clear()
        self.item_to_category.clear()
        self.album_url_to_item.clear()
        self._prev_selection.clear()
        if "albums" in tree_data and not tree_data.get("children") and not tree_data.get("specials"):
            self._all_albums = tree_data["albums"]
            self.insert_album_nodes(self._all_albums)
            self.search_all_btn.pack_forget()
            return
        # Tree mode
        self._all_albums = None
        self.insert_tree_node("", tree_data, [])
        if tree_data.get("adapter") == "imdb":
            for root in self.tree.get_children(""):
                self.tree.item(root, open=True)
        self.search_all_btn.pack(side="left", padx=5)

    def _select_album_by_url(self, album_url, selected=True):
        item = self.album_url_to_item.get(album_url)
        if not item:
            return False
        if selected:
            self.selected_album_urls.add(item)
            self.tree.selection_add(item)
            self.tree.set(item, "sel", "\u2611")
        else:
            self.selected_album_urls.discard(item)
            self.tree.selection_remove(item)
            self.tree.set(item, "sel", "\u25A1")
        self._prev_selection = set(self.tree.selection())
        return True

    def _is_album_url_selected(self, album_url):
        item = self.album_url_to_item.get(album_url)
        return item in self.selected_album_urls if item else False

    def show_yandex_preview(self, results):
        """Open/update a sortable thumbnail overview for Yandex image results."""
        if not results:
            messagebox.showinfo("Yandex Images", "No Yandex image results were found.")
            return
        if self.yandex_preview_window and self.yandex_preview_window.winfo_exists():
            self.yandex_preview_window.destroy()

        win = tk.Toplevel(self)
        self.yandex_preview_window = win
        win.title("Yandex image results")
        win.geometry("1120x760")
        win.minsize(820, 520)

        header = ttk.Frame(win)
        header.pack(fill="x", padx=10, pady=(10, 6))
        ttk.Label(header, text=f"Yandex results: {len(results)}").pack(side="left")

        sort_var = tk.StringVar(value="resolution")
        desc_var = tk.BooleanVar(value=True)
        limit_var = tk.IntVar(value=min(120, len(results)))

        ttk.Label(header, text="Sort:").pack(side="left", padx=(18, 4))
        sort_box = ttk.Combobox(
            header,
            textvariable=sort_var,
            state="readonly",
            width=16,
            values=("resolution", "width", "height", "file size", "domain", "title", "result order"),
        )
        sort_box.pack(side="left")
        ttk.Checkbutton(header, text="Descending", variable=desc_var).pack(side="left", padx=(8, 0))
        ttk.Label(header, text="Cards:").pack(side="left", padx=(18, 4))
        ttk.Spinbox(header, from_=20, to=max(20, len(results)), increment=20, textvariable=limit_var, width=6).pack(side="left")

        body = ttk.Frame(win)
        body.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        canvas = tk.Canvas(body, background="#181818", highlightthickness=0)
        ysb = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=ysb.set)
        canvas.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        grid = ttk.Frame(canvas)
        canvas_window = canvas.create_window((0, 0), window=grid, anchor="nw")

        def _on_frame_configure(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(event=None):
            if event:
                canvas.itemconfigure(canvas_window, width=event.width)

        grid.bind("<Configure>", _on_frame_configure)
        canvas.bind("<Configure>", _on_canvas_configure)

        footer = ttk.Frame(win)
        footer.pack(fill="x", padx=10, pady=(0, 10))

        status_var = tk.StringVar(value="")
        ttk.Label(footer, textvariable=status_var).pack(side="left", fill="x", expand=True)

        def _sort_key(result):
            mode = sort_var.get()
            if mode == "resolution":
                return result.get("pixels") or 0
            if mode == "width":
                return result.get("width") or 0
            if mode == "height":
                return result.get("height") or 0
            if mode == "file size":
                return result.get("size_bytes") or 0
            if mode == "domain":
                return (result.get("domain") or "").lower()
            if mode == "title":
                return (result.get("title") or "").lower()
            return result.get("result_order") or result.get("index") or 0

        def _best_image_url(result):
            urls = result.get("candidate_urls") or []
            return result.get("image_url") or (urls[0] if urls else result.get("thumbnail_url"))

        def _selected_visible(card_results, selected=True):
            changed = 0
            for result in card_results:
                if self._select_album_by_url(result.get("album_url"), selected=selected):
                    changed += 1
            status_var.set(f"{'Selected' if selected else 'Cleared'} {changed} visible result(s).")

        def _probe_sizes(card_results):
            probe_btn.configure(state="disabled")
            status_var.set("Probing missing file sizes with HEAD requests...")

            def worker():
                changed = 0
                for result in card_results:
                    if result.get("size_bytes"):
                        continue
                    url = _best_image_url(result)
                    if not url:
                        continue
                    try:
                        r = session.head(url, allow_redirects=True, timeout=10)
                        size = _to_int(r.headers.get("Content-Length") or r.headers.get("content-length"))
                        if size:
                            result["size_bytes"] = size
                            changed += 1
                    except Exception:
                        continue
                self.after(0, lambda: (status_var.set(f"Probed sizes for {changed} result(s)."), probe_btn.configure(state="normal"), render()))

            threading.Thread(target=worker, daemon=True).start()

        def render(event=None):
            for child in grid.winfo_children():
                child.destroy()
            ordered = list(results)
            reverse = desc_var.get()
            ordered.sort(key=_sort_key, reverse=reverse)
            try:
                limit = max(1, min(int(limit_var.get()), len(ordered)))
            except Exception:
                limit = min(120, len(ordered))
            card_results = ordered[:limit]
            status_var.set(f"Showing {len(card_results)} of {len(results)} result(s).")

            # Approximate responsive card count. Re-rendering on every resize is noisy, so keep this stable.
            columns = 4
            for idx, result in enumerate(card_results):
                row, col = divmod(idx, columns)
                card = ttk.Frame(grid, padding=6, relief="ridge")
                card.grid(row=row, column=col, sticky="nsew", padx=5, pady=5)
                grid.columnconfigure(col, weight=1)

                thumb = tk.Label(card, text="thumbnail", width=22, height=9, background="#222222", foreground="#DDDDDD")
                thumb.pack(fill="x")
                thumb_url = result.get("thumbnail_url") or _best_image_url(result)
                if thumb_url:
                    self._load_preview_thumbnail(thumb, thumb_url)

                dim = "?"
                if result.get("width") and result.get("height"):
                    dim = f"{result['width']}×{result['height']}"
                domain = result.get("domain") or urlparse(result.get("source_page_url") or "").netloc or "unknown"
                size = _format_bytes(result.get("size_bytes"))
                title = (result.get("title") or "").strip() or "Yandex image result"
                title = title[:92] + ("..." if len(title) > 92 else "")
                ttk.Label(card, text=f"#{result.get('index', '?')}  {dim}  {size}", anchor="w").pack(fill="x", pady=(6, 0))
                ttk.Label(card, text=domain[:80], anchor="w").pack(fill="x")
                ttk.Label(card, text=title, anchor="w", wraplength=230).pack(fill="x", pady=(0, 4))

                selected_var = tk.BooleanVar(value=self._is_album_url_selected(result.get("album_url")))
                ttk.Checkbutton(
                    card,
                    text="Select for download",
                    variable=selected_var,
                    command=lambda r=result, v=selected_var: self._select_album_by_url(r.get("album_url"), v.get()),
                ).pack(fill="x")

                buttons = ttk.Frame(card)
                buttons.pack(fill="x", pady=(4, 0))
                ttk.Button(
                    buttons,
                    text="Similar",
                    width=8,
                    command=lambda r=result: self._yandex_search_similar(r),
                ).pack(side="left")
                ttk.Button(
                    buttons,
                    text="Image",
                    width=7,
                    command=lambda r=result: webbrowser.open(_best_image_url(r) or ""),
                ).pack(side="left", padx=(4, 0))
                ttk.Button(
                    buttons,
                    text="Source",
                    width=7,
                    command=lambda r=result: webbrowser.open(r.get("source_page_url") or _best_image_url(r) or ""),
                ).pack(side="left", padx=(4, 0))

            win._visible_yandex_results = card_results

        def _select_visible_cmd():
            _selected_visible(getattr(win, "_visible_yandex_results", []), selected=True)
            render()

        def _clear_visible_cmd():
            _selected_visible(getattr(win, "_visible_yandex_results", []), selected=False)
            render()

        ttk.Button(header, text="Refresh view", command=render).pack(side="left", padx=(10, 0))
        ttk.Button(header, text="Select visible", command=_select_visible_cmd).pack(side="left", padx=(8, 0))
        ttk.Button(header, text="Clear visible", command=_clear_visible_cmd).pack(side="left", padx=(8, 0))
        probe_btn = ttk.Button(header, text="Probe sizes", command=lambda: _probe_sizes(getattr(win, "_visible_yandex_results", [])))
        probe_btn.pack(side="left", padx=(8, 0))
        ttk.Button(footer, text="Download selected", command=self.start_download).pack(side="right")

        sort_box.bind("<<ComboboxSelected>>", render)
        desc_var.trace_add("write", lambda *_: render())
        limit_var.trace_add("write", lambda *_: render())
        render()

    def _load_preview_thumbnail(self, label, url):
        if Image is None or ImageTk is None:
            label.configure(text="Pillow missing\n(no thumbnail)")
            return

        def worker():
            try:
                r = session.get(url, timeout=12)
                r.raise_for_status()
                img = Image.open(io.BytesIO(r.content))
                img.thumbnail((220, 160))
                img = img.convert("RGBA")
            except Exception:
                def apply_failed():
                    try:
                        if label.winfo_exists():
                            label.configure(text="thumbnail failed")
                    except Exception:
                        pass
                self.after(0, apply_failed)
                return

            def apply_image():
                try:
                    if not label.winfo_exists():
                        return
                    photo = ImageTk.PhotoImage(img)
                    label.configure(image=photo, text="")
                    label.image = photo
                except Exception:
                    try:
                        if label.winfo_exists():
                            label.configure(text="thumbnail failed")
                    except Exception:
                        pass

            self.after(0, apply_image)

        threading.Thread(target=worker, daemon=True).start()

    def _yandex_search_similar(self, result):
        query = result.get("image_url") or result.get("thumbnail_url")
        if not query:
            messagebox.showwarning("Yandex Images", "This result has no searchable image URL.")
            return
        if self.yandex_preview_window and self.yandex_preview_window.winfo_exists():
            self.yandex_preview_window.destroy()
        self.url_var.set(YANDEX_QUERY_PREFIX + query)
        self.discover_albums()


    def _avp_browser_options(self, url):
        """Return the browser-mode and dependency-install choices for a job."""
        enabled = avpgalaxy.is_gallery_url(url) and bool(self.avp_browser_var.get())
        if not enabled:
            return False, False
        if any(thread and thread.is_alive() for thread in (self.discovery_thread, self.download_thread)):
            messagebox.showwarning("Operation running", "Finish the current operation before opening another AvPGalaxy browser session.")
            return None
        install = importlib.util.find_spec("playwright") is None
        if install and not messagebox.askyesno(
            "Install browser support",
            "Install the Playwright Python package in Copperminer's environment? "
            "This uses your installed Chrome or Edge with a separate browser profile. "
            "Installation is required only once.",
        ):
            return None
        return True, install

    def _install_avp_browser(self, install):
        if not install:
            return
        self.thread_safe_log("Installing browser support...")
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "playwright>=1.50,<2"],
                check=True, capture_output=True, text=True, timeout=180,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"Browser support installation failed: {exc}") from exc
        importlib.invalidate_caches()
        self.thread_safe_log("Browser support installed.")

    def save_instagram_session_preference(self, *_):
        current = load_settings()
        mode = persistent_instagram_mode(self.ig_mode.get())
        if current.get("instagram_session", "Public") == mode:
            return
        current["instagram_session"] = mode
        try:
            save_settings(current)
        except OSError:
            self.log("Could not save Instagram session preference.")


    def instagram_browser_setup(self):
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_extension")
        self.clipboard_clear()
        self.clipboard_append(folder)
        self.ig_mode.set("Browser capture")
        messagebox.showinfo(
            "Browser capture",
            "In your regular Chrome profile:\n"
            "1. Open chrome://extensions and enable Developer mode.\n"
            "2. Choose Load unpacked and select the browser_extension folder.\n"
            "The folder path has been copied to your clipboard:\n" + folder + "\n\n"
            "3. Open a signed-in Instagram tab for account verification.\n"
            "4. Start Discover Galleries, then open the Copperminer extension.\n"
            "5. Select the tab, enable automatic navigation and paste the connection code.\n"
            "6. Keep both tabs open. Leave the muted worker tab in the background.\n\n"
            "Chrome displays a debugging notice during capture. No per-profile confirmation is required."
        )

    def instagram_source(self, url):
        if not instagram_api.matches(url) or self.ig_mode.get() == "Public":
            return ""
        try:
            if instagram_api.parse(url)[0] == "Direct":
                return ""
        except (instagram_api.Error, ValueError):
            # Discovery reports the invalid URL without requiring credentials.
            return ""
        if self.ig_mode.get() == "Cookie file":
            if not self.ig_file:
                messagebox.showwarning("Instagram", "Choose a Netscape cookie file first.")
                return None
            return self.ig_file
        return self.ig_mode.get().lower()

    def discover_albums(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("Missing URL", "Please enter the gallery URL.")
            return
        if self.discovery_thread and self.discovery_thread.is_alive():
            messagebox.showinfo("Discovery running", "Please wait for the current discovery to finish.")
            return
        browser_options = self._avp_browser_options(url) if avpgalaxy.is_gallery_url(url) else (False, False)
        if browser_options is None:
            return
        avp_browser, install_browser = browser_options
        ig_source = self.instagram_source(url)
        if ig_source is None:
            return
        self.thread_safe_log("Discovering Instagram collections..." if instagram_api.matches(url)
                             else f"Discovering albums from: {url}")
        self.albums_tree_data = None
        self.selected_album_urls.clear()
        self.item_to_album.clear()
        self._all_albums = None
        self.tree.delete(*self.tree.get_children())
        quick = self.quick_scan_var.get()
        archive_data = self._archive_data_for_url(url)
        reuse_browser_cookies = self.yandex_reuse_browser_cookies_var.get()
        self.discovery_stop_flag.clear()
        polite = bool(self.mimic_var.get())
        self.discovery_thread = threading.Thread(
            target=self.do_discover,
            args=(url, quick, reuse_browser_cookies, polite, archive_data, avp_browser, install_browser, ig_source),
            daemon=True,
        )
        self.discovery_thread.start()
        self.update_nav_buttons()

    def do_discover(self, url, quick, reuse_browser_cookies=False, polite=False, archive_data=None, avp_browser=False, install_browser=False, ig_source=""):
        try:
            self._install_avp_browser(install_browser)
            with session.polite_mode(polite):
                tree_data = discover_or_load_gallery_tree(
                    url,
                    self.thread_safe_log,
                    quick_scan=quick,
                    force_refresh=not quick,
                    yandex_reuse_browser_cookies=reuse_browser_cookies,
                    stop_flag=self.discovery_stop_flag,
                    archive_data=archive_data,
                    avp_browser=avp_browser,
                    ig_source=ig_source, ig_polite=polite,
                )
            # Retain the successfully retrieved archive snapshot for download.
            # In particular, a live 4chan 404 that fell back to archived.moe
            # must not request its metadata API a second time on Start.
            snapshot = tree_data.pop("_archive_data", None)
            identity = fourchan_thread_identity(url)
            if snapshot is not None and identity is not None:
                self._archive_snapshot = (identity, snapshot)
            self.albums_tree_data = tree_data
            self.after(0, self.insert_tree_root_safe, tree_data)
            if tree_data.get("adapter") == "yandex":
                self.yandex_results = tree_data.get("yandex_results", [])
                self.after(0, lambda results=self.yandex_results: self.show_yandex_preview(results))
            if tree_data.get("adapter") == "instagram":
                status = ("Captured collections are partial." if tree_data["_instagram"].get("capture")
                          else "Highlight list incomplete." if tree_data.get("incomplete") else "Collections ready.")
                if tree_data["_instagram"].get("blocked"):
                    self.thread_safe_log("Collections retained. Resolve the Instagram restriction and rediscover before downloading.")
                else:
                    self.thread_safe_log(status + " Select albums to scan and download their media.")
            elif tree_data.get("incomplete"):
                self.after(0, lambda: self.log(
                    "Discovery INCOMPLETE: unavailable categories are retained. "
                    "Retry discovery when site access returns; existing results are saved."
                ))
            else:
                self.after(0, lambda: self.log("Discovery complete."))
        except PacingCancelled:
            self.after(0, lambda: self.log("Discovery stopped by user."))
        except avpgalaxy.BrowserHTMLRequired as e:
            self.after(0, lambda err=e: self.handle_avpgalaxy_blocked(err))
        except YandexBlockedError as e:
            self.after(0, lambda err=e: self.handle_yandex_blocked(err))
        except archived_moe.ArchiveAccessBlockedError as e:
            self.after(0, lambda err=e: self.handle_archived_moe_blocked(err))
        except Exception as e:
            self.after(0, lambda err=e: self.log(f"Discovery failed: {err}"))

    def handle_archived_moe_blocked(self, err):
        self.log(f"Archive discovery blocked: {err}")
        if messagebox.askyesno(
            "4chan archive API access denied",
            f"Archive metadata returned HTTP {err.status_code}.\n\n"
            "Both archived.moe and TheBArchive may require browser verification "
            "or restrict automated requests. No empty album was created.\n\n"
            "Open an archive API URL in your browser. If it returns valid JSON, "
            "save that JSON (Ctrl+S) and select 'Import saved thread JSON'. "
            "The imported snapshot will be reused for discovery and download.\n\n"
            f"Open {err.api_url} now?",
        ):
            webbrowser.open(err.api_url)

    def handle_yandex_blocked(self, err):
        details = f"Discovery failed: {err}"
        if err.diagnostics:
            details += f"\nDiagnostics: {err.diagnostics}"
        if err.search_url:
            details += f"\nRequest URL: {err.search_url}"
        if err.captcha_url and err.captcha_url != err.search_url:
            details += f"\nChallenge URL: {err.captcha_url}"
        details += "\n\nUse the Yandex HTML button after saving a solved browser result page if direct requests remain blocked."
        self.log(details)
        if err.search_url and messagebox.askyesno(
            "Yandex blocked automated request",
            "Yandex returned a CAPTCHA/block page instead of image results.\n\n"
            "Open the request URL in your browser now?\n\n"
            "After solving it, retry the search. If direct requests still fail, "
            "save the browser result page as HTML and import it with the Yandex HTML button.",
        ):
            webbrowser.open(err.search_url)

    def insert_tree_node(self, parent, node, path=None):
        path = path or []
        label = node["name"]
        if node.get("incomplete"):
            label += " [incomplete]"
        is_cat = node["type"] == "category"
        node_icon = "\U0001F4C1" if is_cat else "\U0001F4F7"
        node_id = self.tree.insert(parent, "end", text=f"{node_icon} {label}", open=False)
        self.tree.set(node_id, "sel", "\u25A1")
        node_path = path + [node["name"]]
        if is_cat:
            self.item_to_category[node_id] = (node["name"], node.get("url"), node_path)

        if self.show_specials_var.get():
            for spec in node.get("specials", []):
                spec_id = self.tree.insert(node_id, "end", text=f"\u2605 {spec['name']}", open=False)
                self.tree.set(spec_id, "sel", "\u25A1")
                self.item_to_album[spec_id] = (spec['name'], spec['url'], node_path + [spec['name']])

        for alb in node.get("albums", []):
            img_count = alb.get("image_count", "?")
            album_path = alb.get("path") or node_path + [alb['name']]
            label = alb['name']
            if isinstance(img_count, int):
                dl_folder = fourchan_output_directory(
                    self.path_var.get().strip(), alb["url"], album_path
                ) if archived_moe.parse_thread_url(alb["url"]) else os.path.join(
                    self.path_var.get().strip(),
                    *[sanitize_name(p) for p in album_path],
                )
                existing = get_downloaded_file_count(dl_folder)
                missing = img_count - existing
                if missing <= 0:
                    label = f"{alb['name']} ({img_count}) [\u2713]"
                else:
                    label = f"{alb['name']} ({img_count}) [+{missing}]"
            else:
                label = f"{alb['name']} ({img_count})"
            alb_id = self.tree.insert(
                node_id,
                "end",
                text=f"\U0001F4F7 {label}",
                open=False,
            )
            self.tree.set(alb_id, "sel", "\u25A1")
            self.item_to_album[alb_id] = (alb['name'], alb['url'], album_path)
            self.album_url_to_item[alb['url']] = alb_id

        for child in node.get("children", []):
            self.insert_tree_node(node_id, child, node_path)

    def refresh_tree(self):
        if self.albums_tree_data:
            self.insert_tree_root_safe(self.albums_tree_data)

    def on_tree_select(self, event=None):
        if getattr(self, "_ignore_next_select", False):
            self._ignore_next_select = False
            return

        previous_selection = getattr(self, "_prev_selection", set())
        current_selection = set()
        for item in self.tree.selection():
            try:
                self.tree.item(item)
            except tk.TclError:
                continue  # Skip items that vanished due to a tree refresh
            current_selection.add(item)

        newly_selected = current_selection - previous_selection
        newly_unselected = previous_selection - current_selection

        for item in newly_selected:
            text = self.tree.item(item, "text")
            if text.strip().startswith("\U0001F4C1"):
                self.select_descendants(item)
                self.tree.set(item, "sel", "\u2611")
            elif item in self.item_to_album:
                if item not in self.selected_album_urls:
                    self.selected_album_urls.add(item)
                    self.tree.set(item, "sel", "\u2611")

        for item in newly_unselected:
            text = self.tree.item(item, "text")
            if text.strip().startswith("\U0001F4C1"):
                self.unselect_descendants(item)
                self.tree.set(item, "sel", "\u25A1")
            elif item in self.selected_album_urls:
                self.selected_album_urls.discard(item)
                self.tree.set(item, "sel", "\u25A1")

        self._prev_selection = set(self.tree.selection())

    def select_descendants(self, parent):
        for child in self.tree.get_children(parent):
            text = self.tree.item(child, "text")
            if text.strip().startswith("\u2605") and not self.show_specials_var.get():
                continue
            if child in self.item_to_album:
                self.selected_album_urls.add(child)
                self.tree.selection_add(child)
                self.tree.set(child, "sel", "\u2611")
            self.select_descendants(child)

    def unselect_descendants(self, parent):
        for child in self.tree.get_children(parent):
            if child in self.selected_album_urls:
                self.selected_album_urls.discard(child)
                self.tree.selection_remove(child)
                self.tree.set(child, "sel", "\u25A1")
            self.unselect_descendants(child)

    def on_tree_doubleclick(self, event):
        item = self.tree.focus()
        if item in self.item_to_category:
            name, url, _ = self.item_to_category[item]
            after = url.split(":", 1)[-1]
            if select_adapter_for_url(url) == "4chan" and "/" not in after:
                if url != "4chan" and (
                    not self.history_stack or self.history_stack[-1] != self.url_var.get()
                ):
                    self.history_stack.append(self.url_var.get())
                    self.forward_stack.clear()
                self.url_var.set(url)
                self.discover_albums()
                self.update_nav_buttons()
                return
        if self.tree.get_children(item):
            self.tree.item(item, open=not self.tree.item(item, "open"))

    def on_tree_click(self, event):
        """Allow expand/collapse, but ignore selection when clicking the arrow."""
        item = self.tree.identify_row(event.y)
        region = self.tree.identify("region", event.x, event.y)
        if region == "tree":
            bbox = self.tree.bbox(item)
            if bbox and event.x < bbox[0] + 20:
                self._ignore_next_select = True
                return
        self._ignore_next_select = False

    def select_all_leaf_albums(self):
        for item in self.item_to_album:
            label = self.tree.item(item, "text")
            if label.lstrip().startswith("\u2605"):
                continue
            self.selected_album_urls.add(item)
            self.tree.selection_add(item)
            self.tree.set(item, "sel", "\u2611")

    def unselect_all_leaf_albums(self):
        for item in list(self.selected_album_urls):
            self.selected_album_urls.discard(item)
            self.tree.selection_remove(item)
            self.tree.set(item, "sel", "\u25A1")

    def start_download(self):
        if self.download_thread and self.download_thread.is_alive():
            messagebox.showinfo("Download running", "Please wait for the current download to finish.")
            return
        output_dir = self.path_var.get().strip()
        if not output_dir:
            messagebox.showwarning("Missing folder", "Please select a download folder.")
            return
        selected = [self.item_to_album[item] for item in self.selected_album_urls]
        if not selected:
            messagebox.showwarning("No albums selected", "Select at least one album to download.")
            return
        workers = max(1, min(16, int(self.download_workers_var.get())))
        skip_small = self.skip_small_var.get() is True
        try:
            configured_width = int(self.min_width_var.get().strip())
            configured_height = int(self.min_height_var.get().strip())
            if not (1 <= configured_width <= 16384 and 1 <= configured_height <= 16384):
                raise ValueError("dimensions outside 1..16384")
        except (ValueError, TypeError, AttributeError):
            if skip_small:
                messagebox.showwarning(
                    "Invalid resolution", "Enter minimum width and height in pixels (1–16384)."
                )
                return
            configured_width, configured_height = 512, 512
        if skip_small and Image is None:
            messagebox.showerror(
                "Pillow missing", "Install Pillow to enable image-resolution filtering."
            )
            return
        if isinstance(self.skip_small_var, tk.BooleanVar):
            current_settings = load_settings()
            current_settings.update({
                "skip_small_images": skip_small,
                "min_image_width": configured_width,
                "min_image_height": configured_height,
            })
            save_settings(current_settings)
        min_width = configured_width if skip_small else 0
        min_height = configured_height if skip_small else 0
        polite = bool(self.mimic_var.get())
        quick_scan = bool(self.quick_scan_var.get())
        root_url = self.url_var.get().strip()
        archive_data = self._archive_data_for_url(root_url)
        browser_options = self._avp_browser_options(root_url) if avpgalaxy.is_gallery_url(root_url) else (False, False)
        if browser_options is None:
            return
        avp_browser, install_browser = browser_options
        ig_source = self.instagram_source(root_url)
        if ig_source is None:
            return
        ig_plan = (self.albums_tree_data or {}).get("_instagram")
        if ig_plan or instagram_api.matches(root_url):
            workers = 1
        self.log(f"Starting download of {len(selected)} albums with {1 if avp_browser else workers} workers...")
        self.stop_flag.clear()
        self.download_thread = threading.Thread(
            target=self.download_worker,
            args=(selected, output_dir, root_url, workers, polite, quick_scan, archive_data),
            kwargs={"min_width": min_width, "min_height": min_height,
                    "avp_browser": avp_browser, "install_browser": install_browser,
                    "ig_plan": ig_plan, "ig_source": ig_source, "ig_sidecars": self.ig_sidecars.get()},
            daemon=True,
        )
        self.download_thread.start()

    def stop_download(self):
        self.log("Stop requested by user. Attempting to stop current operation...")
        self.stop_flag.set()
        self.discovery_stop_flag.set()

    def download_worker(self, selected, output_dir, root_url, workers, polite,
                        quick_scan, archive_data=None, min_width=0, min_height=0,
                        avp_browser=False, install_browser=False,
                        ig_plan=None, ig_source="", ig_sidecars=False):
        try:
            self._install_avp_browser(install_browser)
            rip_galleries(
                selected,
                output_dir,
                self.thread_safe_log if ig_plan else self.log,
                root_url,
                quick_scan=quick_scan,
                mimic_human=polite,
                stop_flag=self.stop_flag,
                workers=workers,
                archive_data=archive_data,
                min_width=min_width,
                min_height=min_height,
                avp_browser=avp_browser,
                ig_plan=ig_plan, ig_source=ig_source, ig_sidecars=ig_sidecars,
            )
            if not ig_plan:
                self.log("All downloads finished or stopped!")
        except PacingCancelled:
            self.thread_safe_log("Download stopped.")
        except Exception as e:
            self.thread_safe_log(f"Download error: {e}")
        finally:
            self.stop_flag.clear()

    def start_git_update(self):
        repo_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
        ensure_https_remote(repo_dir)
        self.log("Checking for updates via git...")
        try:
            prev_commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
            ).strip()
            result = subprocess.run(
                ["git", "pull"],
                cwd=repo_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.log(result.stdout)
            if result.stderr:
                self.log(result.stderr)
            if result.returncode:
                raise RuntimeError("Git pull failed. Resolve the error and retry.")
            new_commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
            ).strip()
            # Retry dependency installation even if a previous pull succeeded
            # but installation failed. Use the running application's interpreter.
            self.log("Checking application dependencies...")
            install = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
                cwd=repo_dir, capture_output=True, text=True, timeout=600,
            )
            if install.stdout:
                self.log(install.stdout)
            if install.stderr:
                self.log(install.stderr)
            if install.returncode:
                raise RuntimeError("Dependency installation failed. Retry Update from Git before restarting.")
            if prev_commit != new_commit:
                self.log("Update applied! Restarting app...")
            else:
                self.log("App is up to date. Dependencies checked; restarting app...")
            self.restart_app()
        except Exception as e:
            self.log(f"Update failed: {e}")
            messagebox.showerror("Update failed", str(e))

    def restart_app(self):
        python = sys.executable
        script = sys.argv[0]
        args = [python, script] + sys.argv[1:]
        self.log("Restarting app...")
        self.after(1000, lambda: subprocess.Popen(args))
        self.after(1500, self.quit)

if __name__ == "__main__":
    GalleryRipperApp().mainloop()
