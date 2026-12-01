"""Browser-mode integration, cancellation, and original-byte validation."""
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import avpgalaxy_browser as browser
import gallery_ripper as gr
from request_pacing import PacingCancelled
from test_avpgalaxy import ROOT, ALBUM, PAGE2, MEDIA, page, image


def png(width=20, height=10):
    data = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(data, format="PNG")
    return data.getvalue()


class BrowserIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = self.temp.name
        cache = patch.object(gr, "CACHE_DIR", self.directory)
        cache.start()
        self.addCleanup(cache.stop)

    def test_browser_discovery_and_multiple_albums_use_single_download_session(self):
        another = ROOT + "concept-art/"
        metadata = {
            ROOT: page('<a href="behind-the-scenes/">Behind the Scenes 2 Images</a>'
                       '<a href="concept-art/">Concept Art 1 Image</a>'),
            ALBUM: page(image("a.png") + '<a href="?page=2">Next</a>'),
            PAGE2: page(image("b.png")),
            another: page(image("c.png")),
        }
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.metadata.side_effect = metadata.__getitem__
        session.media.return_value = png()
        session.stop = None
        with patch.object(browser, "BrowserSession", return_value=session) as factory, \
                patch.object(gr, "fetch_html_cached") as direct:
            tree = gr.discover_or_load_gallery_tree(ROOT, lambda _: None, avp_browser=True)
            self.assertEqual(len(tree["albums"]), 2)
            gr.rip_galleries(
                [("Behind the Scenes", ALBUM, ["Prometheus", "Behind the Scenes"]),
                 ("Concept Art", another, ["Prometheus", "Concept Art"])],
                self.directory, lambda _: None, ROOT, workers=4, avp_browser=True,
            )
            self.assertEqual(factory.call_count, 2)  # discovery, then one download job
            self.assertEqual(session.metadata.call_count, 4)
            self.assertEqual([call.args for call in session.media.call_args_list],
                             [(MEDIA + "a.png", ALBUM), (MEDIA + "b.png", PAGE2),
                              (MEDIA + "c.png", another)])
            direct.assert_not_called()
        self.assertEqual(len(list(Path(self.directory).rglob("*.png"))), 3)

    def test_blocked_media_stops_queue_and_closes_session(self):
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.metadata.return_value = page(image("a.png") + image("b.png"))
        session.media.side_effect = browser.BrowserBlocked("HTTP 403")
        session.stop = None
        with patch.object(browser, "BrowserSession", return_value=session):
            with self.assertRaises(browser.BrowserBlocked):
                gr.rip_galleries([("Album", ALBUM, ["Album"])], self.directory,
                                 lambda _: None, ROOT, avp_browser=True)
        session.media.assert_called_once()
        session.__exit__.assert_called_once()
        self.assertFalse(list(Path(self.directory).rglob("*.png")))

    def test_existing_and_undersized_files_and_cancellation(self):
        session = Mock()
        session.stop = threading.Event()
        session.media.return_value = png()
        self.assertEqual(browser.download_one(session, MEDIA + "a.png", ALBUM,
                         self.directory, "a.png", 30, 30), ("undersized", 0))
        self.assertFalse(Path(self.directory, "a.png").exists())
        self.assertEqual(browser.download_one(session, MEDIA + "a.png", ALBUM,
                         self.directory, "a.png"), ("downloaded", len(png())))
        self.assertEqual(Path(self.directory, "a.png").read_bytes(), png())
        session.media.reset_mock()
        self.assertEqual(browser.download_one(session, MEDIA + "a.png", ALBUM,
                         self.directory, "a.png"), ("existing", 0))
        session.media.assert_not_called()
        def cancel(*args):
            session.stop.set()
            return png()
        session.media.side_effect = cancel
        with self.assertRaises(PacingCancelled):
            browser.download_one(session, MEDIA + "b.png", ALBUM, self.directory, "b.png")
        self.assertFalse(Path(self.directory, "b.png").exists())
        self.assertFalse(list(Path(self.directory).glob("*.part")))

    def test_non_image_never_saved(self):
        session = Mock()
        session.stop = None
        session.media.return_value = b"<html>not an image</html>"
        with self.assertRaises(OSError):
            browser.download_one(session, MEDIA + "a.png", ALBUM, self.directory, "a.png")
        self.assertFalse(Path(self.directory, "a.png").exists())


class BrowserTransportTests(unittest.TestCase):
    def test_real_chrome_routed_gallery_and_original(self):
        # No live external site requests. Exercise the actual browser
        # navigation, response body, and Referer against routed fixtures.
        try:
            from playwright.sync_api import sync_playwright, Error
        except ImportError:
            self.skipTest("Playwright is not installed")
        with sync_playwright() as driver:
            try:
                chrome = driver.chromium.launch(channel="chrome", headless=True)
            except Error as exc:
                self.skipTest(f"Chrome unavailable: {exc}")
            with chrome:
                context = chrome.new_context(accept_downloads=False)
                original = MEDIA + "a.png"
                requests_seen = []
                def route_handler(route):
                    if route.request.url == ALBUM:
                        route.fulfill(status=200, content_type="text/html",
                                      body=page(image("a.png")))
                    elif route.request.url == original:
                        requests_seen.append(route.request.headers.get("referer"))
                        route.fulfill(status=200, content_type="image/png", body=png())
                    else:
                        route.abort()
                context.route("**/*", route_handler)
                with tempfile.TemporaryDirectory() as directory:
                    transport = browser.BrowserSession(directory, lambda _: None)
                    transport.context = context
                    transport.page = context.new_page()
                    transport.error_type = Error
                    with patch.object(transport, "_pace"):
                        self.assertIn("a.png", transport.metadata(ALBUM))
                        self.assertEqual(transport.media(original, ALBUM), png())
                    self.assertEqual(requests_seen, [ALBUM])
                context.close()


if __name__ == "__main__":
    unittest.main()
