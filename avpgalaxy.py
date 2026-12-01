"""Direct-image galleries and movie gallery indexes on AvPGalaxy."""
import hashlib
import posixpath
import re
from collections import Counter, deque
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import requests


HOSTS = {"avpgalaxy.net", "www.avpgalaxy.net"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif"}
PAGE_KEYS = {"page", "paged", "pagenum", "gallerypage", "nggpage", "gpage", "pg"}
PAGE_PATH = re.compile(r"/page/\d+/?$", re.I)


def is_gallery_url(url):
    try:
        p = urlsplit(url)
        return (p.scheme in {"http", "https"} and p.hostname in HOSTS
                and p.username is None and p.password is None
                and p.port in (None, 80, 443)
                and "gallery" in p.path.strip("/").split("/"))
    except ValueError:
        return False


def _album_path(url):
    return PAGE_PATH.sub("/", urlsplit(url).path).rstrip("/") + "/"


def _url(base, raw):
    if not raw or not isinstance(raw, str):
        return None
    try:
        p = urlsplit(urljoin(base, raw.strip()))
        if (p.scheme not in {"https", "http"} or p.hostname not in HOSTS
                or p.username is not None or p.password is not None
                or p.port not in (None, 80, 443)):
            return None
        return urlunsplit((p.scheme, p.netloc, quote(p.path, safe="/%:@!$&'()*+,;=-._~"),
                           p.query, ""))
    except ValueError:
        return None


def _page_key(url):
    p = urlsplit(url)
    return (p.path.rstrip("/"), tuple(sorted(parse_qsl(p.query, keep_blank_values=True))))


def _image_url(base, raw):
    url = _url(base, raw)
    if not url:
        return None
    path = unquote(urlsplit(url).path)
    name = posixpath.basename(path).lower()
    parts = path.lower().split("/")
    if posixpath.splitext(name)[1] not in IMAGE_SUFFIXES:
        return None
    if (any(part in {"thumbs", "thumbnails", "thumb", "cache", "themes", "plugins",
                     "icons", "avatars"} for part in parts)
            or name.startswith(("thumb_", "thumb-", "thumbnail_", "thumbnail-"))
            or re.search(r"-\d+x\d+\.[a-z]+$", name)):
        return None
    return url


def _content(html):
    soup = BeautifulSoup(html, "html.parser")
    content = (soup.select_one(".entry-content, .post-content, .page-content")
               or soup.select_one("main, [role=main], article, #content")
               or soup.body or soup)
    title = soup.find("h1") or soup.find("title")
    page_title = title.get_text(" ", strip=True) if title else ""
    for chrome in content.select(
        "nav, header, footer, aside, script, style, #comments, .comments-area, "
        ".sidebar, .breadcrumb, .breadcrumbs, .related-posts, .social-share"
    ):
        if chrome.parent is not None:
            chrome.decompose()
    return content, page_title


def _direct_images(content, page):
    for anchor in content.select("a[href], a[data-full], a[data-full-url], a[data-fullsize]"):
        img = anchor.find("img")
        # A linked thumbnail or an explicitly marked gallery/lightbox item.
        # Plain image links in the main content are also legitimate album links.
        candidates = [
            anchor.get("data-full"), anchor.get("data-full-url"),
            anchor.get("data-fullsize"),
            img.get("data-full") if img else None,
            img.get("data-full-url") if img else None,
            anchor.get("href"), anchor.get("data-large_image"),
            img.get("data-large_image") if img else None,
        ]
        for raw in candidates:
            url = _image_url(page, raw)
            if url:
                yield url
                break
    # Some lightboxes put the original directly on the image element.
    for img in content.select("img[data-full], img[data-full-url], img[data-large_image]"):
        if img.find_parent("a"):
            continue
        for attr in ("data-full", "data-full-url", "data-large_image"):
            url = _image_url(page, img.get(attr))
            if url:
                yield url
                break


def _pagination(content, page, album_url):
    album_path = _album_path(album_url)
    root_query = [(k, v) for k, v in parse_qsl(urlsplit(album_url).query, keep_blank_values=True)
                  if k.lower() not in PAGE_KEYS]
    for anchor in content.select("a[href]"):
        target = _url(page, anchor.get("href"))
        if not target or _album_path(target) != album_path:
            continue
        query = parse_qsl(urlsplit(target).query, keep_blank_values=True)
        other = [(k, v) for k, v in query if k.lower() not in PAGE_KEYS]
        if sorted(other) != sorted(root_query):
            continue
        if (PAGE_PATH.search(urlsplit(target).path)
                or any(k.lower() in PAGE_KEYS and v.isdigit() for k, v in query)
                or _page_key(target) == _page_key(album_url)):
            yield target


def _child_albums(content, root_url):
    root_path = _album_path(root_url)
    if not root_path.endswith("/gallery/"):
        return []
    albums = {}
    for anchor in content.select("a[href]"):
        target = _url(root_url, anchor.get("href"))
        if not target or not is_gallery_url(target):
            continue
        p = urlsplit(target)
        path = _album_path(target)
        if p.query or not path.startswith(root_path):
            continue
        remainder = path[len(root_path):].strip("/")
        if not remainder or "/" in remainder or remainder == "page":
            continue
        name = anchor.get_text(" ", strip=True) or anchor.get("title", "")
        count = re.search(r"([\d,]+)\s+Images?\b", name, re.I)
        if count:
            name = name[:count.start()].strip(" |-")
        key = _page_key(target)
        previous = albums.get(key)
        if previous is None or (count and previous["image_count"] == "?"):
            albums[key] = {"type": "album", "name": name or unquote(remainder).replace("-", " ").title(),
                           "url": target, "image_count": int(count.group(1).replace(",", "")) if count else "?"}
    return list(albums.values())


def _scan(album_url, fetch, first=None):
    pending = deque([album_url])
    queued = {_page_key(album_url)}
    images = {}
    title = ""
    while pending:
        page = pending.popleft()
        content, page_title = first if page == album_url and first is not None else _content(fetch(page))
        if not title:
            title = page_title
        for url in _direct_images(content, page):
            p = urlsplit(url)
            key = (unquote(p.path), p.query)
            images.setdefault(key, (url, page))
        for target in _pagination(content, page, album_url):
            key = _page_key(target)
            if key not in queued:
                if len(queued) >= 10000:
                    raise requests.RequestException("AvPGalaxy pagination exceeded its safety limit")
                queued.add(key)
                pending.append(target)
    if not images:
        raise requests.RequestException(
            "No original image links found in AvPGalaxy album; unsupported markup or access restriction"
        )
    return title, list(images.values())


def discover_tree(root_url, fetch):
    first = _content(fetch(root_url))
    content, title = first
    albums = _child_albums(content, root_url)
    if not albums:
        title, images = _scan(root_url, fetch, first)
        albums = [{"type": "album", "name": title or unquote(_album_path(root_url).strip("/").split("/")[-1]),
                   "url": root_url, "image_count": len(images)}]
    return {"type": "category", "name": title or root_url, "url": root_url,
            "children": [], "specials": [], "albums": albums}


def image_entries(album_url, fetch, sanitize_name):
    _, images = _scan(album_url, fetch)
    names = []
    for url, _ in images:
        stem, ext = posixpath.splitext(posixpath.basename(unquote(urlsplit(url).path)))
        # Retain legal filename characters and the original file extension.
        # Windows device names are invalid even with an extension.
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).rstrip(" .")[:150]
        stem = stem or sanitize_name(stem)
        if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", stem.split(".")[0]):
            stem = "_" + stem
        names.append(stem + ext.lower())
    counts = Counter(name.casefold() for name in names)
    entries = []
    for (url, page), name in zip(images, names):
        if counts[name.casefold()] > 1:
            stem, ext = posixpath.splitext(name)
            digest = hashlib.sha256(url.encode()).hexdigest()[:12]
            name = f"{stem[:150]}-{digest}{ext}"
        entries.append((name, [url], page, name))
    return entries
