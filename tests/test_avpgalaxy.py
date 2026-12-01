"""Synthetic fixtures for AvPGalaxy direct-image galleries."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import avpgalaxy as avp
import gallery_ripper as gr

ROOT = "https://www.avpgalaxy.net/alien-movies/prometheus/gallery/"
ALBUM = ROOT + "behind-the-scenes/"
PAGE2 = ALBUM + "?page=2"
PAGE3 = ALBUM + "?page=3"
MEDIA = "https://www.avpgalaxy.net/gallery/albums/"


def page(body):
    return '<html><head><title>Prometheus Gallery</title></head><body><nav>' \
        '<a href="/logo.jpg"><img src="/logo-thumb.jpg"></a>' \
        '</nav><main><h1>Behind the scenes</h1><div class="entry-content">' \
        + body + '</div></main></body></html>'


def image(path):
    return f'<a href="{MEDIA}{path}"><img src="/thumbs/preview.jpg"></a>'


class AvPGalaxyTests(unittest.TestCase):
    def test_exact_host_and_gallery_route(self):
        for url in (ROOT, ALBUM, PAGE2, ROOT.replace("www.", "")):
            self.assertEqual(gr.select_adapter_for_url(url), "avpgalaxy")
        for url in (ALBUM.replace("avpgalaxy.net", "avpgalaxy.net.example.org"),
                    "https://www.avpgalaxy.net/forum/", "https://example.org/gallery/"):
            self.assertFalse(avp.is_gallery_url(url))

    def test_album_index_no_album_requests(self):
        calls = []
        def fetch(url):
            calls.append(url)
            return page(
                '<a href="behind-the-scenes/">Prometheus Behind-The-Scenes 828 Images | 12-Nov-20</a>'
                '<a href="concept-art/">Concept Art 112 Images</a>'
                '<a href="behind-the-scenes/"><img src="/cover.jpg"></a>'
                '<a href="/alien-movies/alien/gallery/production-stills/">Other movie</a>'
            )
        tree = avp.discover_tree(ROOT, fetch)
        self.assertEqual(calls, [ROOT])
        self.assertEqual([(a["url"], a["image_count"]) for a in tree["albums"]],
                         [(ALBUM, 828), (ROOT + "concept-art/", 112)])

    def test_follow_pagination_deduplicate_and_reject_thumbnails(self):
        pages = {
            ALBUM: page(image("one.jpg") + image("folder/two.jpg") +
                        '<a href="/thumbs/not-original.jpg"><img src="/x.jpg"></a>'
                        '<a href="/wordpress/wp-content/uploads/photo-150x150.jpg">thumb</a>'
                        '<a href="https://elsewhere.org/image.jpg">external</a>'
                        '<a href="?page=2">Next</a><a href="?unrelated=3">Other</a>'),
            PAGE2: page(image("one.jpg") + image("another/two.jpg") +
                        '<a href="?page=3">Next</a><a href="?page=2#top">Current</a>'),
            PAGE3: page('<a href="/thumbs/three.jpg" data-full="/gallery/albums/three.png">'
                        '<img src="/thumbs/three.jpg"></a>'
                        '<a href="?page=2">Previous</a>'),
        }
        calls = []
        def fetch(url):
            calls.append(url)
            return pages[url]
        entries = avp.image_entries(ALBUM, fetch, gr.sanitize_name)
        self.assertEqual(calls, [ALBUM, PAGE2, PAGE3])
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[0], ("one.jpg", [MEDIA + "one.jpg"], ALBUM, "one.jpg"))
        self.assertEqual(entries[-1], ("three.png", [MEDIA + "three.png"], PAGE3, "three.png"))
        self.assertEqual(len({entry[3].casefold() for entry in entries}), 4)
        self.assertTrue(all(entry[3].endswith(".jpg") for entry in entries[1:3]))
        self.assertEqual(avp.discover_tree(ALBUM, pages.__getitem__)["albums"][0]["image_count"], 4)

    def test_empty_or_blocked_does_not_report_success(self):
        with self.assertRaisesRegex(requests.RequestException, "No original"):
            avp.discover_tree(ALBUM, lambda _: page('<img src="/thumbs/one.jpg">'))
        error = requests.HTTPError("403")
        with self.assertRaises(requests.HTTPError):
            avp.discover_tree(ALBUM, lambda _: (_ for _ in ()).throw(error))

    def test_preserve_filename_extension_and_escape_reserved_name(self):
        entries = avp.image_entries(
            ALBUM, lambda _: page(image("CON.jpg") + image("a%20b.JPG") +
                                  image("x%5Cy.png")), gr.sanitize_name)
        self.assertEqual([entry[3] for entry in entries], ["_CON.jpg", "a b.jpg", "x_y.png"])

    def test_discovery_and_worker_integration(self):
        with patch.object(gr, "load_page_cache", return_value=({}, None)), \
             patch.object(gr, "save_page_cache"), \
             patch.object(gr, "fetch_html_cached", return_value=(page(image("photo.jpg")), True)) as fetch:
            tree = gr.discover_or_load_gallery_tree(ALBUM, lambda _: None)
            self.assertEqual(tree["albums"][0]["image_count"], 1)
            self.assertEqual(fetch.call_count, 1)
            with tempfile.TemporaryDirectory() as output, \
                 patch.object(gr, "download_image_candidates") as download:
                gr._rip_galleries_impl(
                    [("Behind the scenes", ALBUM, ["Prometheus", "Behind the scenes"])],
                    output, lambda _: None, ALBUM, workers=1, min_width=512, min_height=512,
                )
                args, kwargs = download.call_args
                self.assertEqual(args[0], [MEDIA + "photo.jpg"])
                self.assertTrue(kwargs["fixed_filename"])
                self.assertEqual(kwargs["filename_hint"], "photo.jpg")
                self.assertEqual(kwargs["referer"], ALBUM)
                self.assertEqual(kwargs["min_width"], 512)
                self.assertTrue(Path(args[1]).is_dir())
            self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
