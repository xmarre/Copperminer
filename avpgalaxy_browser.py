"""Opt-in visible browser transport for AvPGalaxy.

Uses a dedicated Chrome/Edge profile, with manual site verification only.
All Playwright objects are confined to the calling job's thread.
"""
import io
import os
from pathlib import Path
import tempfile
import time

import requests
from PIL import Image

import avpgalaxy
from request_pacing import PacingCancelled


class BrowserError(requests.RequestException):
    pass


class BrowserBlocked(BrowserError):
    pass


class BrowserMediaError(BrowserError):
    """One invalid or missing image; the browser is still usable."""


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
        self.driver = self.context = self.page = self.media_page = None
        self._last_request = 0.0

    def __enter__(self):
        _check_stop(self.stop)
        try:
            from playwright.sync_api import sync_playwright, Error
        except ImportError as exc:
            raise BrowserError("Browser support is not installed. Enable Use browser session in Copperminer and accept the installation prompt.") from exc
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
                try:
                    self.context.close()
                except self.error_type:
                    pass
        finally:
            if self.driver is not None:
                self.driver.stop()
            self.context = self.driver = self.page = self.media_page = None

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
        try:
            self.page.bring_to_front()
        except self.error_type as exc:
            raise BrowserError("Browser window was closed.") from exc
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
                    if status == 403 and not announced:
                        raise BrowserBlocked(f"Browser access denied (HTTP 403): {url}")
                    if avpgalaxy._child_albums(content, url) or any(avpgalaxy._direct_images(content, url)):
                        return html
                    if status in (403, 429):
                        raise BrowserBlocked(f"Browser access denied (HTTP {status}): {url}")
                    raise BrowserError(f"No supported gallery links in browser page: {url}")
                if not challenge:
                    raise BrowserBlocked(f"Browser did not reach the requested gallery: {url}")
                if not announced:
                    self.page.bring_to_front()
                    self.log("Site verification required. Complete it manually in the browser window.")
                    announced = True
                if time.monotonic() >= deadline:
                    raise BrowserBlocked(f"Browser verification did not complete: {url}")
                self.page.wait_for_timeout(500)
            except self.error_type as exc:
                _check_stop(self.stop)
                raise BrowserError(f"Browser closed or navigation interrupted: {url}") from exc

    def media(self, url, referer):
        """Read an original through a regular browser image navigation."""
        if not _valid_media(url) or not avpgalaxy.is_gallery_url(referer):
            raise BrowserError("Invalid browser media URL or referer")
        self._pace()
        try:
            if self.media_page is None:
                self.media_page = self.context.new_page()
            response = self.media_page.goto(url, referer=referer,
                                            wait_until="load", timeout=45000)
            _check_stop(self.stop)
            if response is None:
                raise BrowserMediaError(f"No browser media response: {url}")
            if response.status in (403, 429):
                raise BrowserBlocked(f"Browser media access denied (HTTP {response.status}): {url}")
            if not _valid_media(response.url):
                raise BrowserMediaError(f"Media redirected outside supported original URLs: {url}")
            if not response.ok or not response.headers.get("content-type", "").lower().startswith("image/"):
                raise BrowserMediaError(f"Browser response is not an image (HTTP {response.status}): {url}")
            data = response.body()
            _check_stop(self.stop)
            return data
        except self.error_type as exc:
            _check_stop(self.stop)
            raise BrowserError(f"Browser media navigation failed: {url}") from exc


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
        # Match the regular downloader's atomic publication semantics;
        # browser downloads are sequential, and exFAT need not support links.
        if path.exists():
            return "existing", 0
        os.replace(temporary, path)
        temporary = None
        return "downloaded", len(data)
    finally:
        if temporary is not None:
            os.unlink(temporary)
