"""Opt-in visible browser transport for AvPGalaxy.

Uses a dedicated Chrome/Edge profile, with manual site verification only.
All Playwright objects are confined to the calling job's thread.
"""
import base64
import io
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

import requests
from PIL import Image

import avpgalaxy
from request_pacing import PacingCancelled


class BrowserError(requests.RequestException):
    pass


class BrowserBlocked(BrowserError):
    pass


def _check_stop(stop):
    if stop is not None and stop.is_set():
        raise PacingCancelled("AvPGalaxy browser operation cancelled")


def _same_page(expected, actual):
    return avpgalaxy.is_gallery_url(actual) and avpgalaxy._page_key(expected) == avpgalaxy._page_key(actual)


def _valid_media(url):
    return avpgalaxy._image_url(url, url) is not None


class BrowserSession:
    """One visible browser per job; a persistent dedicated profile across jobs."""

    def __init__(self, directory, log, stop=None):
        self.profile = str(Path(directory).resolve() / "avpgalaxy-browser")
        self.log = log
        self.stop = stop
        self.driver = self.context = self.page = None
        self._last_request = 0.0

    def __enter__(self):
        _check_stop(self.stop)
        try:
            from playwright.sync_api import sync_playwright, Error
        except ImportError as exc:
            raise BrowserError("Browser support is not installed. Click Install browser support in Copperminer.") from exc
        self.error_type = Error
        try:
            self.driver = sync_playwright().start()
            for channel in ("chrome", "msedge"):
                try:
                    self.context = self.driver.chromium.launch_persistent_context(
                        self.profile, channel=channel, headless=False,
                        accept_downloads=False, timeout=30000,
                    )
                    break
                except Error:
                    self.context = None
            if self.context is None:
                raise BrowserError("Could not open Chrome or Edge. Install a supported browser and close any existing Copperminer browser window.")
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            self.log("AvPGalaxy browser opened. Complete any site verification in this window; do not close it while the job runs.")
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        try:
            if self.context is not None:
                self.context.close()
        finally:
            if self.driver is not None:
                self.driver.stop()
            self.context = self.driver = self.page = None

    def _pace(self):
        # Sequential requests with a conservative minimum interval.
        _check_stop(self.stop)
        delay = max(0, self._last_request + 1.0 - time.monotonic())
        if self.stop is not None:
            if self.stop.wait(delay):
                _check_stop(self.stop)
        else:
            time.sleep(delay)
        self._last_request = time.monotonic()

    def _navigate(self, url):
        self._pace()
        try:
            return self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except self.error_type as exc:
            _check_stop(self.stop)
            raise BrowserError(f"Browser navigation failed: {url}") from exc

    def metadata(self, url):
        if not avpgalaxy.is_gallery_url(url):
            raise BrowserError("Refusing non-gallery navigation")
        self.log(f"Browser gallery: {url}")
        response = self._navigate(url)
        status = response.status if response else None
        if status == 429:
            raise BrowserBlocked(f"AvPGalaxy returned HTTP 429: {url}")
        # A visible challenge is for the user to solve. Do not reload, solve
        # challenges programmatically, or repeatedly issue requests.
        deadline = time.monotonic() + 180
        announced = False
        while True:
            _check_stop(self.stop)
            try:
                current = self.page.url
                title = self.page.title().casefold()
                challenge = ("just a moment" in title or "attention required" in title
                             or self.page.locator("#challenge-form, #cf-challenge-running, #challenge-running").count() > 0)
                if _same_page(url, current) and not challenge:
                    html = self.page.content()
                    content, _ = avpgalaxy._content(html)
                    if avpgalaxy._child_albums(content, url) or any(avpgalaxy._direct_images(content, url)):
                        return html
                    if status in (403, 429):
                        raise BrowserBlocked(f"Browser access denied (HTTP {status}): {url}")
                    raise BrowserError(f"No supported gallery links in browser page: {url}")
                if not challenge:
                    raise BrowserBlocked(f"Browser did not reach the requested gallery: {url}")
                if not announced:
                    self.log("Site verification required. Complete it manually in the browser window.")
                    announced = True
                if time.monotonic() >= deadline:
                    raise BrowserBlocked(f"Browser verification did not complete: {url}")
                self.page.wait_for_timeout(500)
            except self.error_type as exc:
                _check_stop(self.stop)
                raise BrowserError(f"Browser closed or navigation interrupted: {url}") from exc

    def media(self, url, referer):
        """Read one original through the browser's normal same-origin fetch."""
        if not _valid_media(url) or not avpgalaxy.is_gallery_url(referer):
            raise BrowserError("Invalid browser media URL or referer")
        # Browser fetch needs a document on the image's origin. Navigate to
        # the source gallery once, then reuse it for all same-origin images.
        if not _same_page(referer, self.page.url) or urlsplit(url).netloc != urlsplit(self.page.url).netloc:
            self.metadata(referer)
        if (urlsplit(url).scheme, urlsplit(url).netloc) != (
                urlsplit(self.page.url).scheme, urlsplit(self.page.url).netloc):
            raise BrowserError(f"Image is not on the gallery origin: {url}")
        self._pace()
        try:
            result = self.page.evaluate(
                """async (url) => {
                    const controller = new AbortController();
                    const timer = setTimeout(() => controller.abort(), 45000);
                    try {
                        const r = await fetch(url, {credentials: 'same-origin',
                            redirect: 'error', signal: controller.signal});
                        const type = r.headers.get('content-type') || '';
                        if (!r.ok || !type.toLowerCase().startsWith('image/'))
                            return {status: r.status, type};
                        const blob = await r.blob();
                        const data = await new Promise((resolve, reject) => {
                            const reader = new FileReader();
                            reader.onload = () => resolve(reader.result.split(',')[1]);
                            reader.onerror = reject;
                            reader.readAsDataURL(blob);
                        });
                        return {status: r.status, type, data};
                    } finally { clearTimeout(timer); }
                }""", url,
            )
        except self.error_type as exc:
            _check_stop(self.stop)
            raise BrowserError(f"Browser media request failed: {url}") from exc
        _check_stop(self.stop)
        if result["status"] in (403, 429):
            raise BrowserBlocked(f"Browser media access denied (HTTP {result['status']}): {url}")
        if not result.get("data"):
            raise BrowserError(f"Browser response is not an image (HTTP {result['status']}): {url}")
        return base64.b64decode(result["data"], validate=True)


def download_one(browser, url, referer, folder, name, min_width=0, min_height=0):
    """Validate original bytes and atomically save them; never overwrite existing media."""
    path = Path(folder) / name
    if path.exists():
        return "existing", 0
    data = browser.media(url, referer)
    _check_stop(browser.stop)
    with Image.open(io.BytesIO(data)) as image:
        if image.width < min_width or image.height < min_height:
            return "undersized", 0
        image.verify()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".copperminer-", suffix=".part", delete=False) as file:
            temporary = file.name
            file.write(data)
        _check_stop(browser.stop)
        # Exclusive publication on the same filesystem; no replacement of
        # an existing image if a concurrent process created the destination.
        try:
            os.link(temporary, path)
        except FileExistsError:
            return "existing", 0
        return "downloaded", len(data)
    finally:
        if temporary is not None:
            os.unlink(temporary)
