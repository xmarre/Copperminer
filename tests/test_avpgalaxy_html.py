"""Browser-assisted metadata recovery without automated challenge handling."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import avpgalaxy as avp
import gallery_ripper as gr
from test_avpgalaxy import ROOT, ALBUM, PAGE2, MEDIA, page, image


def blocked(url=ROOT):
    response = requests.Response()
    response.url = url
    response.status_code = 403
    response.headers["CF-Mitigated"] = "challenge"
    return requests.HTTPError("403 Forbidden", response=response)


class BrowserHTMLTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = self.temp.name
        cache = patch.object(gr, "CACHE_DIR", self.directory)
        cache.start()
        self.addCleanup(cache.stop)

    def store(self, url, html):
        avp.import_snapshot(self.directory, url, html.encode("utf-8"))

    def test_http_block_exposes_required_page_no_retry(self):
        with patch.object(gr, "fetch_html_cached", side_effect=blocked()) as fetch:
            with self.assertRaises(avp.BrowserHTMLRequired) as caught:
                gr.discover_or_load_gallery_tree(ROOT, lambda _: None)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(caught.exception.url, ROOT)
        self.assertTrue(caught.exception.blocked)
        self.assertIn("HTTP 403", str(caught.exception))

    def test_reject_challenge_wrong_gallery_and_rewritten_files(self):
        self.store(ALBUM, page(image("old.jpg")))
        for invalid in (
            "<html><title>Just a moment...</title></html>",
            page(image("new.jpg")).replace("<head>", '<head><link rel="canonical" href="' + ROOT + '">'),
            page('<a href="Saved Gallery_files/photo.jpg"><img src="local.jpg"></a>'),
            page("<img src='/thumbs/one.jpg'>"),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.store(ALBUM, invalid)
        saved = avp.fetch_metadata(self.directory, ALBUM, lambda _: self.fail("network"), lambda _: None)
        self.assertIn("old.jpg", saved)
        self.assertNotIn("new.jpg", saved)

    def test_index_snapshot_shared_across_roots_and_offline_download(self):
        self.store(ROOT, page('<a href="behind-the-scenes/">Behind the Scenes 2 Images</a>'))
        self.store(ALBUM, page(image("a.jpg") + '<a href="?page=2">Next</a>'))
        self.store(PAGE2, page(image("b.jpg")))
        with patch.object(gr, "fetch_html_cached", side_effect=AssertionError("network metadata")) as fetch:
            tree = gr.discover_or_load_gallery_tree(ROOT, lambda _: None)
            self.assertEqual(tree["albums"][0]["image_count"], 2)
            gr.discover_or_load_gallery_tree(ALBUM, lambda _: None, force_refresh=True)
            with tempfile.TemporaryDirectory() as output, patch.object(gr, "download_image_candidates") as download:
                gr._rip_galleries_impl(
                    [("Behind the Scenes", ALBUM, ["Prometheus", "Behind the Scenes"])],
                    output, lambda _: None, ROOT, workers=1,
                )
                self.assertEqual(download.call_count, 2)
                self.assertEqual([call.args[0][0] for call in download.call_args_list],
                                 [MEDIA + "a.jpg", MEDIA + "b.jpg"])
                self.assertTrue(all(call.kwargs["abort_on_block"] for call in download.call_args_list))
            fetch.assert_not_called()

    def test_missing_pagination_is_explicit_and_never_uses_network(self):
        self.store(ALBUM, page(image("a.jpg") + '<a href="?page=2">Next</a>'))
        with patch.object(gr, "fetch_html_cached") as fetch:
            with self.assertRaises(avp.BrowserHTMLRequired) as caught:
                gr.discover_or_load_gallery_tree(ALBUM, lambda _: None)
            self.assertEqual(caught.exception.url, PAGE2)
            self.assertFalse(caught.exception.blocked)
            fetch.assert_not_called()
        self.store(PAGE2, page(image("b.jpg")))
        tree = gr.discover_or_load_gallery_tree(ALBUM, lambda _: None)
        self.assertEqual(tree["albums"][0]["image_count"], 2)

    def test_exact_page_identity_and_forget(self):
        self.store(ALBUM, page(image("a.jpg")))
        self.assertTrue(avp.has_snapshot(self.directory, ALBUM.replace("www.", "") + "#top"))
        self.assertFalse(avp.has_snapshot(self.directory, PAGE2))
        avp.forget_snapshot(self.directory, ALBUM)
        self.assertFalse(avp.has_snapshot(self.directory, ALBUM))
        with patch.object(gr, "fetch_html_cached", return_value=(page(image("b.jpg")), True)) as fetch:
            self.assertEqual(gr.discover_or_load_gallery_tree(ALBUM, lambda _: None)["albums"][0]["image_count"], 1)
            fetch.assert_called_once()

    def test_cancel_before_imported_page_read(self):
        self.store(ALBUM, page(image("a.jpg")))
        event = threading.Event()
        event.set()
        with patch.object(avp, "fetch_metadata") as fetch:
            with self.assertRaises(gr.PacingCancelled):
                gr.discover_or_load_gallery_tree(ALBUM, lambda _: None, stop_flag=event)
            fetch.assert_not_called()

    def test_blocked_live_album_stops_other_metadata_requests(self):
        logs = []
        with patch.object(gr, "fetch_html_cached", side_effect=blocked(ALBUM)) as fetch, \
                patch.object(gr, "download_image_candidates") as download:
            gr._rip_galleries_impl(
                [("One", ALBUM, ["One"]), ("Two", ROOT + "concept-art/", ["Two"])],
                self.directory, logs.append, ROOT, workers=1,
            )
        fetch.assert_called_once()
        download.assert_not_called()
        self.assertTrue(any(ALBUM in log and "AvPGalaxy HTML" in log for log in logs))

    def test_missing_offline_album_does_not_prevent_saved_album_download(self):
        self.store(ROOT, page('<a href="behind-the-scenes/">Behind the Scenes</a>'))
        self.store(ALBUM, page(image("a.jpg")))
        logs = []
        with patch.object(gr, "fetch_html_cached") as fetch, \
                patch.object(gr, "download_image_candidates") as download:
            gr._rip_galleries_impl(
                [("Missing", ROOT + "concept-art/", ["Missing"]), ("Saved", ALBUM, ["Saved"])],
                self.directory, logs.append, ROOT, workers=1,
            )
        fetch.assert_not_called()
        download.assert_called_once()
        self.assertTrue(any("Missing saved AvPGalaxy page" in log for log in logs))


if __name__ == "__main__":
    unittest.main()
