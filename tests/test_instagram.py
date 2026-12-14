import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from PIL import Image

import gallery_ripper as gr
import instagram_api as api
import instagram_archive as archive
import instagram_media as media

CDN = "https://test.cdninstagram.com/"
ROOT = api.WEB + "example/"
USER = {"pk": "57", "username": "example"}


def photo(number):
    return dict(
        pk=str(number),
        media_type=1,
        user=USER,
        code="B",
        image_versions2={"candidates": [{"url": CDN + str(number)}]},
    )


def jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (32, 24)).save(buf, format="JPEG", icc_profile=b"test profile")
    return buf.getvalue()


def stream(data):
    return nullcontext(
        Mock(headers={"Content-Length": str(len(data))}, iter_content=lambda _: [data])
    )


def select(tree):
    return [(a["name"], a["url"], []) for a in tree["albums"]] + [
        a for child in tree.get("children", []) for a in select(child)
    ]


class Transport(unittest.TestCase):
    def setUp(self):
        self.c = api.Client("", lambda _: None, None)
        self.addCleanup(self.c.close)

    def test_routes(self):
        for url, expected in [
            ("m.instagram.com/_u/a.b/?igsh=abc", ("Profile", "a.b", "")),
            ("https://instagr.am/p/A-b/embed/", ("Post", "A-b", "")),
            (ROOT + "reel/A_1/?x=1", ("Post", "A_1", "")),
            (ROOT + "tagged/", ("Profile", "example", "tagged")),
            (api.WEB + "stories/name/123/", ("Stories", "name", "123")),
            (api.WEB + "stories/highlights/22/", ("Highlights", "22", "")),
            (api.WEB + "share/reel/Abc/", ("Share", "Abc", "")),
            (CDN + "a.mp4", ("Direct", CDN + "a.mp4", "")),
        ]:
            self.assertEqual(gr.select_adapter_for_url(url), "instagram")
            self.assertEqual(api.parse(url), expected)
        for url in [
            "https://instagram.com.example/p/X/",
            "https://www.instagram.com@other.test/",
            "https://cdninstagram.com.test/x",
            "https://instagram.com/explore/",
        ]:
            with self.assertRaises(api.Error):
                api.parse(url)
        self.assertFalse(api.cdn("https://a.cdninstagram.com@other.test/"))

    def test_embedded_data_and_public_pagination(self):
        conn = dict(
            edges=[dict(node=photo(1))],
            page_info=dict(has_next_page=True, end_cursor="next"),
        )
        blocks = [
            dict(xig_user_by_username=USER),
            dict(
                xig_user_by_username=dict(
                    id="page", polaris_ordered_timeline_connection=conn
                )
            ),
        ]
        html = '<script type="application/json">' + json.dumps(blocks) + "</script>"
        self.c.request = Mock(return_value=nullcontext(Mock(text=html)))
        user = self.c.profile("example")
        self.c.tokens = {"lsd": "", "av": "0"}
        self.c.api = Mock(
            return_value={
                "data": {
                    "node": {
                        api.TIMELINE: dict(
                            edges=[], page_info=dict(has_next_page=False)
                        )
                    }
                }
            }
        )
        self.assertEqual(list(self.c.pages(user, "Posts")), [[photo(1)], []])
        self.assertEqual(
            json.loads(self.c.api.call_args.kwargs["variables"])["id"], "page"
        )

    def test_public_pagination_non_json_and_rate_limit(self):
        for status, expected in [(200, "Public Instagram pagination.*HTTP 200.*Browser capture"),
                                 (429, "rate limit"), (401, "sign-in")]:
            with self.subTest(status=status):
                self.c.request = Mock(return_value=nullcontext(
                    Mock(status_code=status, headers={}, json=Mock(side_effect=ValueError))
                ))
                self.c.tokens = {"lsd": "test", "av": "0"}
                with self.assertRaisesRegex(api.Intervention, expected):
                    self.c.connection({"id": "page"}, "next")
                self.c.request.assert_called_once()

    def test_browser_profile_and_stop(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(os.environ, LOCALAPPDATA=d),
            patch("playwright.sync_api.sync_playwright") as driver,
        ):
            context = driver.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value
            page = Mock(url=api.WEB)
            page.is_closed.return_value = False
            context.pages = [page]
            context.cookies.return_value = [
                dict(name=k, value="7") for k in (*api.REQUIRED, "other")
            ]
            self.assertEqual(
                set(api.browser_login(lambda _: None, None)), set(api.REQUIRED)
            )
            context.close.assert_called_once()
            stop = threading.Event()
            launch = driver.return_value.__enter__.return_value.chromium.launch_persistent_context

            def cancel_on_launch(*args, **kwargs):
                stop.set()
                return context

            launch.side_effect = cancel_on_launch
            page.goto.reset_mock()
            context.close.reset_mock()
            with self.assertRaises(api.PacingCancelled):
                api.browser_login(lambda _: None, stop)
            page.goto.assert_not_called()
            context.close.assert_called_once()

    def test_profile_fallback_and_authenticated_post(self):
        self.c.viewer = "9"
        self.c.api = Mock(
            side_effect=[
                api.Unavailable(),
                dict(users=[dict(user=USER)]),
                dict(items=[photo(1)]),
            ]
        )
        self.assertEqual(self.c.profile("example"), USER)
        self.assertEqual(self.c.post("B"), photo(1))
        self.c.api.assert_called_with("media/1/info/")

    def test_auth_and_rate(self):
        for status, data, expected in [
            (429, {}, "45"),
            (401, {}, "sign-in"),
            (400, {"message": "challenge_required"}, "verification"),
            (200, {"two_factor_required": True}, "verification"),
            (200, {"message": "feedback_required"}, "rate limit"),
        ]:
            with self.assertRaisesRegex(api.Intervention, expected):
                api.classify(
                    Mock(status_code=status, headers={"Retry-After": "45"}), data
                )
        with self.assertRaises(api.Expired):
            api.classify(Mock(status_code=403, headers={}), media=True)
        with self.assertRaisesRegex(api.Error, "permissions"):
            api.classify(Mock(status_code=403, headers={}))

    def test_non_object_http_status(self):
        for status, body, expected in [
            (429, [], "rate limit"), (429, None, "rate limit"),
            (401, [], "sign-in"),
        ]:
            with self.subTest(status=status, body=body):
                self.c.request = Mock(return_value=nullcontext(
                    Mock(status_code=status, headers={"Retry-After": "45"},
                         json=Mock(return_value=body))
                ))
                with self.assertRaisesRegex(api.Intervention, expected):
                    self.c.api("highlights/57/highlights_tray/")
        self.c.request = Mock(return_value=nullcontext(
            Mock(status_code=200, headers={}, json=Mock(return_value=[]))
        ))
        with self.assertRaisesRegex(api.Error, "Invalid Instagram response"):
            self.c.api("highlights/57/highlights_tray/")

    def test_cookie_filter_and_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "cookies"
            path.write_text(
                "# Netscape HTTP Cookie File\n"
                + "".join(
                    f".instagram.com\tTRUE\t/\tTRUE\t\t{k}\t{v}\n"
                    for k, v in [
                        ("ds_user_id", "9"),
                        ("csrftoken", "a"),
                        ("sessionid", "b"),
                        ("other", "c"),
                    ]
                ),
                encoding="utf-8",
            )
            client = api.Client(str(path), print, None)
            self.addCleanup(client.close)
            self.assertEqual(client.viewer, "9")
            self.assertFalse(client.files.cookies)
            self.assertNotIn("other", client.web.cookies)
            with self.assertRaises(api.Error):
                with client.request("https://other.test/"):
                    pass
            client.api = Mock(return_value={"user": {"pk": 10}})
            with self.assertRaises(api.Intervention):
                client.validate()
            path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            with self.assertRaises(api.Intervention):
                api.cookies(str(path))

    def test_no_sensitive_exception(self):
        self.c.web.request = Mock(side_effect=requests.ConnectionError("hidden-value"))
        with self.assertRaises(api.Error) as exc:
            self.c.profile("example")
        self.assertNotIn("hidden-value", str(exc.exception))
        self.assertEqual(self.c.web.request.call_count, 3)

    def test_authenticated_pages(self):
        self.c.viewer = "9"
        for cat in ("Reels", "Tagged", "Posts"):

            def page(n, more):
                if cat == "Reels":
                    return dict(
                        items=[dict(media=photo(n))],
                        paging_info=dict(
                            max_id="next" if more else None, more_available=more
                        ),
                    )
                return dict(
                    items=[photo(n)],
                    more_available=more,
                    next_max_id="next" if more else None,
                )

            self.c.api = Mock(side_effect=[page(1, True), page(2, False)])
            self.assertEqual(list(self.c.pages(USER, cat)), [[photo(1)], [photo(2)]])
            self.assertEqual(self.c.api.call_args.kwargs["max_id"], "next")
            self.c.api = Mock(return_value=page(1, True))
            with self.assertRaisesRegex(api.Error, "cyclic"):
                list(self.c.pages(USER, cat))

    def test_story_and_expiry(self):
        self.c.viewer = "9"
        self.c.api = Mock(
            return_value=dict(reels={"57": dict(items=[photo(1), photo(2)])})
        )
        self.assertEqual(self.c.stories("57", "2"), [photo(2)])
        with self.assertRaisesRegex(api.Error, "expired"):
            self.c.stories("57", "3")
        self.c.api.return_value = {"reels": {}, "reels_media": [], "status": "ok"}
        self.assertEqual(self.c.stories("57"), [])
        with self.assertRaises(api.Error):
            self.c.stories("highlight:57")

    def test_story_response_variants(self):
        self.c.viewer = "9"
        reel = dict(id="57", items=[photo(1)])
        for data in (
            dict(reels={}),
            dict(reels_media=[]),
            dict(reels={}, reels_media=[]),
        ):
            self.c.api = Mock(return_value=dict(data, status="ok"))
            self.assertEqual(self.c.stories("57"), [])
            with self.assertRaisesRegex(api.Error, "expired"):
                self.c.stories("57", "1")
            with self.assertRaises(api.Error):
                self.c.stories("highlight:57")
        for data in (
            dict(reels={"57": reel}),
            dict(reels_media=[reel]),
            dict(reels={"57": reel}, reels_media=[reel]),
        ):
            self.c.api = Mock(return_value=data)
            self.assertEqual(self.c.stories("57"), [photo(1)])
        for data in (
            {},
            dict(reels=None),
            dict(reels_media={}),
            dict(reels_media=[None]),
            dict(reels={"57": {}}),
            dict(reels_media=[], status="fail"),
        ):
            self.c.api = Mock(return_value={"status": "ok", **data})
            with self.assertRaises(api.Error):
                self.c.stories("57")

    def test_private(self):
        with patch.object(
            api.Client, "profile", return_value=dict(USER, is_private=True)
        ):
            with self.assertRaisesRegex(api.Intervention, "Private"):
                archive.discover(ROOT, print)


class Storage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "file"
        self.log = []
        self.c = api.Client("", self.log.append, threading.Event())
        self.addCleanup(self.c.close)
        self.c.request = Mock(side_effect=lambda *a, **kw: stream(jpeg()))
        self.c.viewer = "9"
        self.c.validate = Mock()
        self.c.profile = Mock(return_value=USER)
        self.c.api = Mock(
            return_value={"tray": [{"id": "highlight:11", "title": "a/b⭐"}]}
        )
        client = patch.object(archive, "Client", return_value=self.c)
        client.start()
        self.addCleanup(client.stop)

    def test_auxiliary_gainmap_identification(self):
        for hdr in (False, True):
            aux = Image.new("RGB", (16, 12))
            if hdr:
                aux.encoderinfo = {
                    "xmp": b"<apdi:AuxiliaryImageType>urn:com:apple:photo:2020:aux:hdrgainmap</apdi:AuxiliaryImageType>"
                }
            path = self.root / "pair.jpg"
            Image.new("RGB", (32, 24)).save(
                path, format="MPO", save_all=True, append_images=[aux]
            )
            info = media.characteristics(path)
            self.assertTrue(info["mpf"])
            self.assertEqual(info["hdr"], hdr)
            self.assertEqual((info["width"], info["height"]), (32, 24))

    def test_quality_and_gainmap_bytes(self):
        item = photo(7)
        item["image_versions2"]["candidates"] = [
            dict(url=CDN + "a", width=900, height=900),
            dict(url=CDN + "b", width=800, height=800, has_gain_map=True),
        ]
        self.assertEqual(media.choose(item)[0]["url"], CDN + "b")
        buf = io.BytesIO()
        Image.new("RGB", (32, 24)).save(
            buf,
            format="MPO",
            icc_profile=b"test profile",
            xmp=b'<rdf:Description hdrgm:Version="1.0"/>',
            save_all=True,
            append_images=[Image.new("RGB", (16, 12))],
        )
        data = buf.getvalue()
        self.assertIn(b"MPF\x00", data)
        self.assertEqual(data.count(b"\xff\xd8\xff"), 2)
        self.c.request.side_effect = lambda *a, **kw: stream(data)
        path = media.transfer(self.c, item, self.base, (0, 0))
        self.assertEqual(path.read_bytes(), data)
        with Image.open(path) as im:
            self.assertEqual(im.info["icc_profile"], b"test profile")
        self.c.request.side_effect = lambda *a, **kw: stream(data[:-32])
        with self.assertRaises(api.Error):
            media.transfer(self.c, item, self.base, (0, 0))
        self.assertEqual(path.read_bytes(), data)

    def test_broken_stream_cancel_and_filter(self):
        self.assertIsNone(media.transfer(self.c, photo(1), self.base, (100, 0)))
        self.c.request.side_effect = lambda *a, **kw: nullcontext(
            Mock(headers={"Content-Length": "1500"}, iter_content=lambda _: [b"x"])
        )
        with self.assertRaises(api.Error):
            media.transfer(self.c, photo(1), self.base, (0, 0))
        self.c.stop.set()
        with self.assertRaises(api.PacingCancelled):
            media.transfer(self.c, photo(1), self.base, (0, 0))
        self.assertFalse(list(self.root.iterdir()))

    def test_damaged_and_protected_media(self):
        self.base.write_bytes(b"\x00\x00\x00\x40ftypisom")
        with self.assertRaises(api.Error):
            media.inspect_file(self.base, True, True, (0, 0))
        with self.assertRaises(api.Error):
            media.choose(dict(media_type=2, video_dash_manifest="<!DOCTYPE MPD><MPD/>"))
        with self.assertRaises(api.Error):
            archive.parts(
                dict(media_type=8, carousel_media=[photo(1)], carousel_media_count=2)
            )

    @unittest.skipUnless(media.ffmpeg(), "requires ffmpeg")
    def test_mixed_carousel_and_split_tracks(self):
        video = self.root / "v.mp4"
        audio = self.root / "a.mp4"
        for source, target, codec in [
            ("color=size=64x64:duration=1", video, "mpeg4"),
            ("sine=duration=1", audio, "aac"),
        ]:
            subprocess.run(
                [
                    media.ffmpeg(),
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    source,
                    "-c",
                    codec,
                    str(target),
                ],
                check=True,
            )
        mpd = f"""<MPD><Period><AdaptationSet contentType="video">
        <Representation width="64" height="64"><BaseURL>{CDN}v</BaseURL></Representation></AdaptationSet>
        <AdaptationSet contentType="audio"><Representation><BaseURL>{CDN}a</BaseURL></Representation></AdaptationSet></Period></MPD>"""
        clip = dict(pk="3", media_type=2, video_dash_manifest=mpd, has_audio=True)
        self.c.post = Mock(
            return_value=dict(
                pk="4", media_type=8, carousel_media=[photo(2), clip], user=USER
            )
        )
        self.c.request.side_effect = lambda url, **kw: stream(
            {
                CDN + "v": video.read_bytes(),
                CDN + "a": audio.read_bytes(),
                CDN + "2": jpeg(),
            }[url]
        )
        url = api.WEB + "p/E/"
        tree = gr.discover_or_load_gallery_tree(url, self.log.append)
        gr.rip_galleries(
            select(tree), self.root, self.log.append, url, ig_plan=tree["_instagram"]
        )
        self.assertEqual(
            media.tracks(next(self.root.rglob("4_02_3.mp4"))), {b"soun", b"vide"}
        )
        self.assertTrue(list(self.root.rglob("4_01_2.jpg")))

    def test_video_families_and_rates(self):
        prog = dict(
            url=CDN + "movie", width=720, height=1280, codecs="avc1.42", bitrate=100
        )
        for manifest in (
            "<bad",
            "<MPD><Period/><Period/></MPD>",
            "<MPD><Period><ContentProtection/></Period></MPD>",
        ):
            item = dict(
                media_type=2, video_versions=[prog], video_dash_manifest=manifest
            )
            self.assertEqual(media.choose(item)[0]["url"], prog["url"])
            with self.assertRaises(api.Error):
                media.choose(dict(item, video_versions=[]))
        other = dict(prog, url=CDN + "other", codecs="vp09", bitrate=10000)
        item = dict(media_type=2, video_versions=[prog, other])
        self.assertEqual(media.choose(item)[0]["url"], prog["url"])
        other["frameRate"] = "60000/1001"
        self.assertEqual(media.choose(item)[0]["url"], other["url"])
        self.assertAlmostEqual(media.fps(other), 59.94, places=2)

    @unittest.skipUnless(media.ffmpeg(), "requires FFmpeg")
    def test_progressive_audio_invariant(self):
        video = self.root / "video.mp4"
        sound = self.root / "sound.mp4"
        for source, target, codec in [
            ("color=size=64x64:rate=30:duration=1", video, "mpeg4"),
            ("sine=duration=1", sound, "aac"),
        ]:
            subprocess.run(
                [
                    media.ffmpeg(),
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    source,
                    "-c",
                    codec,
                    str(target),
                ],
                check=True,
            )
        manifest = f"""<MPD><Period><AdaptationSet contentType="audio">
        <Representation><BaseURL>{CDN}audio</BaseURL></Representation></AdaptationSet></Period></MPD>"""
        item = dict(
            media_type=2,
            video_versions=[dict(url=CDN + "video")],
            video_dash_manifest=manifest,
        )
        self.c.request.side_effect = lambda url, **kw: stream(
            (sound if url.endswith("audio") else video).read_bytes()
        )
        facts = {}
        joined = media.transfer(self.c, item, self.base, (0, 0), verified=facts)
        self.assertTrue(facts["audio"] and facts["video"])
        if shutil.which("ffprobe"):
            self.assertEqual(
                (facts["width"], facts["height"], facts["fps"]), (64, 64, 30)
            )
        complete = joined.read_bytes()
        self.c.request.reset_mock()
        self.c.request.side_effect = lambda *a, **kw: stream(complete)
        with patch.object(media, "ffmpeg", return_value=None):
            media.transfer(self.c, item, self.base, (0, 0))
        self.assertEqual(joined.read_bytes(), complete)
        self.c.request.assert_called_once()
        self.c.request.side_effect = lambda *a, **kw: stream(video.read_bytes())
        with self.assertRaises(api.Error):
            media.transfer(self.c, item, self.base, (0, 0))
        self.assertEqual(joined.read_bytes(), complete)
        item["video_dash_manifest"] = "<invalid"
        item["has_audio"] = True
        self.c.request.side_effect = [stream(video.read_bytes()), stream(complete)]
        item["video_versions"].append(dict(url=CDN + "complete"))
        self.assertEqual(
            media.transfer(self.c, item, self.base, (0, 0)).read_bytes(), complete
        )

    @unittest.skipUnless(media.ffmpeg(), "requires FFmpeg")
    def test_pq_video_stream_copy(self):
        encoders = subprocess.check_output([media.ffmpeg(), "-v", "error", "-encoders"])
        if b"libx265" not in encoders:
            self.skipTest("requires libx265")
        video, sound, joined = (
            self.root / name for name in ("pq.mp4", "audio.mp4", "joined.mp4")
        )
        args = [media.ffmpeg(), "-v", "error", "-f", "lavfi", "-i"]
        subprocess.run(
            [
                *args,
                "color=size=128x80:rate=30:duration=1",
                "-c:v",
                "libx265",
                "-pix_fmt",
                "yuv420p10le",
                "-x265-params",
                "pools=none:log-level=error:hdr10=1:max-cll=1000,400:colorprim=9:transfer=16:colormatrix=9",
                str(video),
            ],
            check=True,
        )
        subprocess.run(
            [*args, "sine=duration=1", "-c:a", "aac", str(sound)], check=True
        )
        media.mux(video, sound, joined, None)

        def hevc(path):
            return subprocess.check_output(
                [
                    media.ffmpeg(),
                    "-v",
                    "error",
                    "-i",
                    str(path),
                    "-map",
                    "0:v:0",
                    "-c:v",
                    "copy",
                    "-f",
                    "hevc",
                    "-",
                ]
            )

        self.assertEqual(hevc(video), hevc(joined))
        info = media.characteristics(joined)
        self.assertTrue(info["hdr"] and info["audio"])
        self.assertEqual(info["fps"], 30)
        which = shutil.which
        with patch.object(media.shutil, "which", side_effect=lambda name: None if name == "ffprobe" else which(name)):
            info = media.characteristics(joined)
        self.assertEqual(info["inspector"], "pyav")
        self.assertTrue(info["hdr"] and info["audio"])
        self.assertEqual((info["width"], info["height"], info["fps"]), (128, 80, 30))

    @unittest.skipUnless(media.ffmpeg(), "requires FFmpeg")
    def test_quality_variants_and_reinspection(self):
        def video(name, size, audio=False):
            target = self.root / (name + ".mp4")
            args = [media.ffmpeg(), "-v", "error", "-f", "lavfi",
                    "-i", f"color=size={size}:rate=30:duration=1"]
            if audio:
                args += ["-f", "lavfi", "-i", "sine=duration=1", "-c:a", "aac"]
            args += ["-c:v", "mpeg4", "-color_trc", "bt709", str(target)]
            subprocess.run(args, check=True)
            return target.read_bytes()

        high = video("high", "128x96")
        low = video("low", "64x48", True)
        item = dict(photo(1), media_type=2, video_versions=[
            dict(url=CDN + "high", width=128, height=96)
        ])
        self.c.pages = Mock(return_value=[[item]])
        tree = archive.discover(ROOT, self.log.append)

        def run(category):
            archive.download(
                ROOT, [x for x in select(tree) if x[0] == category],
                self.root, self.log.append, tree["_instagram"], sidecars=True,
            )

        self.c.request.side_effect = lambda url, **kw: stream(
            high if url.endswith("high") else low
        )
        with patch.object(media, "video_measurements", return_value={}), patch.object(
            media, "inspection_environment", return_value="none"
        ), patch.object(archive, "inspection_environment", return_value="none"):
            run("Posts")
            item["has_audio"] = True
            item["video_versions"] = [dict(url=CDN + "low", width=64, height=48)]
            run("Posts")
            run("Posts")
        files = list(self.root.rglob("Posts/*.mp4"))
        self.assertEqual({f.read_bytes() for f in files}, {high, low})
        self.assertEqual(len(files), 2)
        self.assertEqual(self.c.request.call_count, 2)
        self.assertTrue(all(f.with_suffix(".json").exists() for f in files))

        # Reuse after installing an inspector enriches the old record and
        # retains the lower-resolution but complete audiovisual version.
        run("Tagged")
        self.assertEqual(self.c.request.call_count, 2)
        self.assertEqual(next(self.root.rglob("Tagged/*.mp4")).read_bytes(), low)
        with closing(sqlite3.connect(self.root / "Instagram" / ".instagram.sqlite3")) as db:
            facts = [json.loads(row[0]) for row in db.execute("select facts from verified")]
        self.assertTrue(all(f.get("width") for f in facts))
        self.assertEqual({f["width"] for f in facts}, {64, 128})

    def test_measured_quality_comparison(self):
        old = dict(video=True, audio=False, hdr=False, width=1080, height=1920,
                   fps=60, codec="vp9", bitrate=5000000)
        self.assertEqual(media.compare_quality(dict(old, bitrate=2000000), old), -1)
        self.assertEqual(media.compare_quality(dict(old, bitrate=8000000), old), 1)
        self.assertIsNone(media.compare_quality(dict(old, hdr=None), old))
        self.assertIsNone(media.compare_quality(dict(old, codec="hevc"), old))
        self.assertIsNone(media.compare_quality(dict(old, bitrate=None), old))

    @unittest.skipUnless(media.ffmpeg(), "requires FFmpeg")
    def test_verified_downgrade_and_unknown_variant(self):
        # Distinct real MP4 files, with deterministic metadata for the bitrate
        # comparison. Do not rely on encoder rate-control behavior.
        sources = []
        for name, color in [("old", "red"), ("new", "blue")]:
            path = self.root / (name + ".mp4")
            subprocess.run(
                [media.ffmpeg(), "-v", "error", "-f", "lavfi", "-i",
                 f"color=c={color}:size=64x48:rate=30:duration=1",
                 "-c:v", "mpeg4", str(path)], check=True,
            )
            sources.append(path.read_bytes())
        old, new = sources
        item = dict(media_type=2, video_versions=[
            dict(url=CDN + "old", width=64, height=48, codecs="mpeg4", bitrate=5000000)
        ])
        self.c.request.side_effect = lambda *a, **kw: stream(old)
        facts = {}
        old_facts = dict(width=64, height=48, fps=30, hdr=False,
                         codec="mpeg4", bitrate=5000000)
        with patch.object(media, "video_measurements", return_value=old_facts):
            canonical = media.transfer(self.c, item, self.base, (0, 0), verified=facts)
        item["video_versions"][0].update(url=CDN + "new", bitrate=8000000)
        row, _ = media.choose(item)
        self.assertTrue(media.needs_upgrade(row, facts))
        self.c.request.side_effect = lambda *a, **kw: stream(new)
        with patch.object(media, "video_measurements",
                          return_value=dict(old_facts, bitrate=2000000)):
            with self.assertRaisesRegex(api.Error, "lose verified quality"):
                media.transfer(self.c, item, self.base, (0, 0),
                               verified={}, previous=facts)
        self.assertEqual(canonical.read_bytes(), old)
        # Without either inspector, even the same advertised upgrade cannot
        # overwrite the known-good local file.
        with patch.object(media, "video_measurements", return_value={}):
            alternate = media.transfer(self.c, item, self.base, (0, 0),
                                       verified={}, previous=facts)
        self.assertNotEqual(alternate, canonical)
        self.assertEqual(alternate.read_bytes(), new)
        self.assertEqual(canonical.read_bytes(), old)

    def test_reuse_filter_and_actual_quality(self):
        tree = archive.discover(ROOT, self.log.append)
        item = photo(1)
        item["image_versions2"]["candidates"][0].update(
            width=1200, height=900, is_hdr=True
        )
        self.c.pages = Mock(return_value=[[item]])

        def run(category, minimum):
            selected = [a for a in select(tree) if a[0] == category]
            archive.download(
                ROOT,
                selected,
                self.root,
                self.log.append,
                tree["_instagram"],
                minimum=minimum,
            )

        run("Posts", (0, 0))
        run("Tagged", (64, 64))
        self.assertEqual(self.c.request.call_count, 1)
        self.assertFalse(list(self.root.rglob("Tagged/*.jpg")))
        self.assertTrue(list(self.root.rglob("Posts/*.jpg")))
        with closing(
            sqlite3.connect(self.root / "Instagram" / ".instagram.sqlite3")
        ) as db:
            facts = json.loads(db.execute("select facts from verified").fetchone()[0])
            self.assertEqual(
                (facts["width"], facts["height"], facts["hdr"]), (32, 24, False)
            )
        item["image_versions2"]["candidates"] = [
            dict(url=CDN + "better", width=128, height=96)
        ]
        buf = io.BytesIO()
        Image.new("RGB", (128, 96)).save(buf, format="JPEG")
        self.c.request.side_effect = lambda *a, **kw: stream(buf.getvalue())
        run("Tagged", (64, 64))
        self.assertEqual(
            next(self.root.rglob("Tagged/*.jpg")).read_bytes(), buf.getvalue()
        )

    def test_eligible_image_precedes_undersized_hdr(self):
        tree = archive.discover(ROOT, self.log.append)
        item = photo(1)
        hdr = dict(url=CDN + "hdr", width=32, height=24, is_hdr=True)
        sdr = dict(url=CDN + "sdr", width=128, height=96)
        item["image_versions2"]["candidates"] = [hdr]
        self.c.pages = Mock(return_value=[[item]])
        buf = io.BytesIO()
        Image.new("RGB", (32, 24)).save(
            buf, format="MPO", xmp=b'<rdf:Description hdrgm:Version="1.0"/>',
            save_all=True, append_images=[Image.new("RGB", (16, 12))],
        )
        hdr_bytes = buf.getvalue()
        buf = io.BytesIO()
        Image.new("RGB", (128, 96)).save(buf, format="JPEG")
        sdr_bytes = buf.getvalue()
        self.c.request.side_effect = lambda url, **kw: stream(
            hdr_bytes if url.endswith("hdr") else sdr_bytes
        )

        def run(category, minimum):
            archive.download(ROOT, [a for a in select(tree) if a[0] == category],
                             self.root, self.log.append, tree["_instagram"],
                             minimum=minimum)

        run("Posts", (0, 0))
        original = next(self.root.rglob("Posts/*.jpg"))
        self.assertTrue(media.characteristics(original)["hdr"])
        item["image_versions2"]["candidates"] = [sdr]
        # An eligible lower-rank image can be added without overwriting HDR.
        run("Posts", (64, 64))
        self.assertEqual(original.read_bytes(), hdr_bytes)
        self.assertEqual({p.read_bytes() for p in self.root.rglob("Posts/*.jpg")},
                         {hdr_bytes, sdr_bytes})
        item["image_versions2"]["candidates"] = [hdr]
        run("Tagged", (64, 64))
        self.assertEqual(self.c.request.call_count, 2)
        self.assertEqual(next(self.root.rglob("Tagged/*.jpg")).read_bytes(), sdr_bytes)

    @unittest.skipUnless(media.ffmpeg(), "requires FFmpeg")
    def test_exact_source_does_not_displace_audio(self):
        root = (self.root / "archive").resolve()
        with closing(archive.database(root)) as db:
            instance = archive.Archive(self.c, db, root, {}, (0, 0), False, True)
            item = dict(photo(1), media_type=2, video_versions=[dict(url=CDN + "silent")])
            row, _ = media.choose(item)
            facts = dict(video=True, width=64, height=48, fps=30, hdr=False,
                         codec="mpeg4", bitrate=1000000,
                         inspection_environment=media.inspection_environment())
            for audio in (False, True):
                target = root / ("complete.mp4" if audio else "silent.mp4")
                args = [media.ffmpeg(), "-v", "error", "-f", "lavfi", "-i",
                        "color=size=64x48:rate=30:duration=1"]
                if audio:
                    args += ["-f", "lavfi", "-i", "sine=duration=1", "-c:a", "aac"]
                subprocess.run(args + ["-c:v", "mpeg4", str(target)], check=True)
                info = dict(facts, audio=audio, source=(
                    media.signature(row) if not audio else "other-source"
                ))
                db.execute("insert into files values(?,?,?)",
                           ("media:1", target.name, target.stat().st_size))
                db.execute("insert into verified values(?,?)",
                           (target.name, json.dumps(dict(info,
                                file_generation=archive.file_generation(target)))))
            folder = root / "Tagged"
            folder.mkdir()
            instance.store(folder, "Tagged", "", "", item, item, 1)
            saved = next(folder.glob("*.mp4"))
            self.assertIn(b"soun", media.tracks(saved))
            self.assertEqual(saved.read_bytes(), (root / "complete.mp4").read_bytes())
            self.c.request.assert_not_called()

    @unittest.skipUnless(media.ffmpeg(), "requires FFmpeg")
    def test_fallback_selection_cache_and_retry(self):
        target = self.root / "source.mp4"
        subprocess.run(
            [media.ffmpeg(), "-v", "error", "-f", "lavfi", "-i",
             "color=size=64x48:rate=30:duration=1", "-c:v", "mpeg4", str(target)],
            check=True,
        )
        video = target.read_bytes()
        preferred = dict(url=CDN + "preferred?token=first", width=128, height=96)
        fallback = dict(url=CDN + "fallback", width=64, height=48)
        item = dict(photo(1), media_type=2, video_versions=[preferred, fallback])
        self.c.pages = Mock(return_value=[[item]])
        tree = archive.discover(ROOT, self.log.append)
        self.c.request.side_effect = lambda url, **kw: stream(
            b"invalid" if "preferred" in url else video
        )
        def run(quick=True):
            archive.download(ROOT, [a for a in select(tree) if a[0] == "Reels"],
                             self.root, self.log.append, tree["_instagram"], quick=quick)
        run()
        saved = next(self.root.rglob("Reels/*.mp4"))
        self.assertEqual(saved.read_bytes(), video)
        self.assertEqual(self.c.request.call_count, 2)
        with closing(sqlite3.connect(self.root / "Instagram" / ".instagram.sqlite3")) as db:
            facts = json.loads(db.execute("select facts from verified").fetchone()[0])
        row, _ = media.choose(item)
        self.assertEqual(facts["fallback_selection"], row["selection"])
        self.assertNotEqual(facts["source"], media.signature(row))
        preferred["url"] = CDN + "preferred?token=rotated"
        run()
        self.assertEqual(self.c.request.call_count, 2)
        # A change in the effective candidate set, even with the same first
        # choice, must invalidate the previous fallback attempt.
        item["video_versions"].append(dict(url=CDN + "extra", width=32, height=24))
        run()
        self.assertEqual(self.c.request.call_count, 4)
        run()
        self.assertEqual(self.c.request.call_count, 4)
        run(False)
        self.assertEqual(self.c.request.call_count, 6)
        saved.unlink()
        run()
        self.assertEqual(self.c.request.call_count, 8)
        self.assertEqual(saved.read_bytes(), video)

    def test_stories_first_overlap_and_renames(self):
        tree = archive.discover(ROOT, self.log.append)
        self.c.stories = Mock(return_value=[photo(1)])
        self.c.pages = Mock(return_value=[[photo(1)]])
        order = Mock()
        order.attach_mock(self.c.stories, "stories")
        order.attach_mock(self.c.pages, "pages")
        selected = [a for a in select(tree) if a[0] in ("Stories", "Posts", "a/b⭐")]
        archive.download(
            ROOT,
            selected,
            self.root,
            self.log.append,
            tree["_instagram"],
            sidecars=True,
        )
        self.assertEqual(self.c.request.call_count, 1)
        self.assertEqual(self.c.stories.call_args_list[0].args[0], "57")
        self.assertEqual([call[0] for call in order.mock_calls], ["stories", "stories", "pages"])
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 3)
        self.c.profile.return_value = dict(USER, username="new")
        archive.download(
            ROOT,
            selected,
            self.root,
            self.log.append,
            tree["_instagram"],
            sidecars=True,
        )
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 3)
        for path in self.root.rglob("*.json"):
            self.assertNotIn(CDN, path.read_text(encoding="utf-8"))
        self.assertNotIn(CDN.encode(), next(self.root.rglob("*.sqlite3")).read_bytes())

    def test_upgrade_explicit_hdr_and_windows_name(self):
        self.assertEqual(archive.label("CON.pics"), "_CON.pics")
        item = photo(1)
        self.c.post = Mock(return_value=item)
        url = api.WEB + "p/B/"
        tree = archive.discover(url, self.log.append)
        for flag in (False, True, False):
            item["image_versions2"]["candidates"][0]["is_hdr"] = flag
            archive.download(
                url, select(tree), self.root, self.log.append, tree["_instagram"]
            )
        self.assertEqual(self.c.request.call_count, 2)

    def test_full_single_post_refresh(self):
        self.c.post = Mock(
            side_effect=[
                photo(1),
                dict(photo(1), media_type=8, carousel_media=[photo(2), photo(3)]),
            ]
        )
        url = api.WEB + "p/B/"
        tree = archive.discover(url, self.log.append)
        archive.download(
            url,
            select(tree),
            self.root,
            self.log.append,
            tree["_instagram"],
            quick=False,
        )
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 2)

    def test_expired_refresh(self):
        self.c.post = Mock(side_effect=[photo(1), photo(1)])
        self.c.request.side_effect = [api.Expired("Expired"), stream(jpeg())]
        url = api.WEB + "p/B/"
        tree = archive.discover(url, self.log.append)
        archive.download(
            url, select(tree), self.root, self.log.append, tree["_instagram"]
        )
        self.assertEqual(self.c.post.call_count, 2)

    def test_interrupted_scan_incremental_and_full(self):
        tree = archive.discover(ROOT, self.log.append)
        albums = [a for a in select(tree) if a[0] == "Posts"]

        def run(quick=True):
            archive.download(
                ROOT,
                albums,
                self.root,
                self.log.append,
                tree["_instagram"],
                quick=quick,
            )

        first = [photo(n) for n in range(1, 13)]

        def partial(*args):
            yield first
            raise api.Error("Incomplete")

        self.c.pages = partial
        with self.assertRaises(api.Error):
            run()
        self.c.pages = lambda *args: iter([first, [photo(13)]])
        run()
        self.assertEqual(self.c.request.call_count, 13)
        self.c.pages = lambda *args: iter([[photo(14)] + first, [photo(13), photo(15)]])
        run()
        self.assertEqual(self.c.request.call_count, 14)
        run(False)
        self.assertEqual(self.c.request.call_count, 15)

    def test_public_page_two_non_json_retains_archive_without_checkpoint(self):
        self.c.viewer = ""
        first = [dict(photo(i), code=str(i)) for i in range(1, 13)]
        self.c.profile.return_value = dict(
            USER, id="page", polaris_ordered_timeline_connection=dict(
                edges=[dict(node=item) for item in first],
                page_info=dict(has_next_page=True, end_cursor="next"),
            ),
        )
        self.c.tokens = {"lsd": "test", "av": "0"}
        self.c.api = api.Client.api.__get__(self.c)
        self.c.post = Mock(side_effect=lambda code: photo(int(code)))
        response = Mock(status_code=200, headers={}, json=Mock(side_effect=ValueError))
        self.c.request = Mock(side_effect=lambda url, **kw: (
            nullcontext(response) if url == api.WEB + "api/graphql" else stream(jpeg())
        ))

        def run(tree):
            albums = [a for a in select(tree) if a[0] == "Posts"]
            archive.download(ROOT, albums, self.root, self.log.append, tree["_instagram"])

        tree = archive.discover(ROOT, self.log.append)
        with self.assertRaisesRegex(api.Intervention, "Public Instagram pagination.*Browser capture"):
            run(tree)
        self.assertIn("Profile history is incomplete", tree["_instagram"]["blocked"])
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 12)
        self.assertEqual(self.c.post.call_count, 12)
        self.assertTrue(any("Posts · page 2" in line for line in self.log))
        self.assertTrue(any("download incomplete" in line for line in self.log))
        with closing(archive.database(self.root / "Instagram")) as db:
            self.assertEqual(db.execute("select count(*) from scans").fetchone()[0], 0)
        requests_before = self.c.request.call_count
        with self.assertRaises(api.Intervention):
            run(tree)
        self.assertEqual(self.c.request.call_count, requests_before)

        # A later authorized, successful public response can resume the same archive.
        response.json.side_effect = None
        response.json.return_value = {"data": {"node": {api.TIMELINE: dict(
            edges=[dict(node=dict(photo(13), code="13"))],
            page_info=dict(has_next_page=False),
        )}}}
        run(archive.discover(ROOT, self.log.append))
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 13)
        self.assertEqual(self.c.post.call_count, 13)

    def test_public_resume_avoids_detail_requests(self):
        self.c.viewer = ""
        self.c.pages = Mock(return_value=[[photo(1)]])
        self.c.post = Mock(return_value=photo(1))
        tree = archive.discover(ROOT, self.log.append)
        albums = [a for a in select(tree) if a[0] == "Posts"]
        for _ in range(2):
            archive.download(
                ROOT, albums, self.root, self.log.append, tree["_instagram"]
            )
        self.assertEqual(self.c.post.call_count, 1)
        next(self.root.rglob("*.jpg")).unlink()
        archive.download(ROOT, albums, self.root, self.log.append, tree["_instagram"])
        self.assertEqual(self.c.post.call_count, 2)

    def test_public_plan_refresh(self):
        self.c.viewer = ""

        def profile(*numbers):
            return dict(
                USER,
                polaris_ordered_timeline_connection=dict(
                    edges=[dict(node=dict(photo(i), code=str(i))) for i in numbers],
                    page_info=dict(has_next_page=False),
                ),
            )

        self.c.profile.side_effect = [
            profile(1),
            profile(2, 1),
            profile(3, 2, 1),
            dict(USER, pk="99"),
        ]
        self.c.post = Mock(side_effect=lambda code: photo(int(code)))
        tree = archive.discover(ROOT, self.log.append)
        plan = tree["_instagram"]
        self.assertNotIn(api.TIMELINE, plan["user"])
        albums = [a for a in select(tree) if a[0] == "Posts"]
        for quick, count in [(True, 2), (False, 3)]:
            archive.download(
                ROOT, albums, self.root, self.log.append, plan, quick=quick
            )
            self.assertEqual(len(list(self.root.rglob("*.jpg"))), count)
        with self.assertRaisesRegex(api.Error, "identity changed"):
            archive.download(ROOT, albums, self.root, self.log.append, plan)

    def test_partial_highlight_isolation(self):
        for exc in (api.Error("Access denied"), api.Intervention("Rate limit")):
            self.c.api.side_effect = [
                dict(
                    tray=[dict(id="highlight:11")], more_available=True, next_max_id="x"
                ),
                exc,
            ]
            tree = archive.discover(ROOT, self.log.append)
            self.assertTrue(tree["incomplete"])
            self.assertEqual(len(tree["children"][0]["albums"]), 1)
            albums = [a for a in select(tree) if a[0] == "Stories"]
            self.c.stories = Mock(return_value=[])
            if isinstance(exc, api.Intervention):
                with self.assertRaises(api.Intervention):
                    archive.download(
                        ROOT, albums, self.root, self.log.append, tree["_instagram"]
                    )
                self.c.stories.assert_not_called()
            else:
                archive.download(
                    ROOT, albums, self.root, self.log.append, tree["_instagram"]
                )
                self.c.stories.assert_called_once()

    def test_public_select_all_and_malformed_highlights(self):
        self.c.viewer = ""
        self.c.profile.return_value = dict(
            USER, profile_pic_url=CDN + "avatar",
            lox_highlights_connection=dict(
                edges=[dict(node=dict(id="11", title="Travel"))],
                page_info=[True],
            ),
        )
        self.c.pages = Mock(return_value=[[photo(1)]])
        self.c.post = Mock(return_value=photo(1))
        tree = archive.discover(ROOT, self.log.append)
        self.assertEqual({a[0] for a in select(tree)}, {"Posts", "Profile Pictures"})
        self.c.api.assert_not_called()
        archive.download(ROOT, select(tree), self.root, self.log.append, tree["_instagram"])
        self.assertEqual(len(list(self.root.rglob("*.jpg"))), 2)
        for url in (ROOT + "reels/", ROOT + "tagged/",
                    api.WEB + "stories/example/", api.WEB + "stories/highlights/11/"):
            with self.assertRaisesRegex(api.Intervention, "Sign in"):
                archive.discover(url, self.log.append)
        # A standalone public Reel is a post, not the authenticated feed.
        self.c.post.return_value = dict(photo(1), product_type="clips")
        tree = archive.discover(api.WEB + "reel/B/", self.log.append)
        self.assertEqual([a[0] for a in select(tree)], ["Reels"])

    def test_malformed_authenticated_highlight_pagination(self):
        for pagination in (dict(more_available=[True]),
                           dict(more_available=True, next_max_id=["next"])):
            self.c.api.return_value = dict(tray=[dict(id="highlight:11")], **pagination)
            tree = archive.discover(ROOT, self.log.append)
            self.assertTrue(tree["incomplete"])
            self.assertNotIn("blocked", tree["_instagram"])
            self.assertEqual(len(tree["children"][0]["albums"]), 1)
            self.assertIn("Posts", {a[0] for a in select(tree)})

    def test_download_interventions_block_original_plan(self):
        self.c.pages = Mock(return_value=[[photo(1)]])
        for operation in (self.c.validate, self.c.profile, self.c.pages):
            with self.subTest(operation=operation):
                tree = archive.discover(ROOT, self.log.append)
                plan = tree["_instagram"]
                albums = [a for a in select(tree) if a[0] == "Posts"]
                operation.side_effect = api.Intervention("Rate limit")
                try:
                    with self.assertRaisesRegex(api.Intervention, "Rate limit"):
                        archive.download(ROOT, albums, self.root, self.log.append, plan)
                finally:
                    operation.side_effect = None
                self.assertEqual(plan["blocked"], "Rate limit")
                with patch.object(archive, "Client") as factory:
                    with self.assertRaisesRegex(api.Intervention, "Discover Galleries"):
                        archive.download(ROOT, albums, self.root, self.log.append, plan)
                    factory.assert_not_called()
                new_tree = archive.discover(ROOT, self.log.append)
                self.assertNotIn("blocked", new_tree["_instagram"])

    def test_highlight_pages(self):
        self.c.api.side_effect = [
            dict(
                tray=[{"id": "highlight:11", "title": "A"}],
                more_available=True,
                next_max_id="x",
            ),
            dict(tray=[{"id": "highlight:12", "title": "B"}]),
        ]
        tree = archive.discover(ROOT, self.log.append)
        self.assertEqual(len(tree["children"][0]["albums"]), 2)

    def test_account_and_url_change(self):
        tree = archive.discover(ROOT, self.log.append)
        with self.assertRaises(api.Error):
            archive.download(
                ROOT + "posts/", select(tree), self.root, print, tree["_instagram"]
            )
        self.c.scope = "different"
        with self.assertRaisesRegex(api.Error, "account"):
            archive.download(ROOT, select(tree), self.root, print, tree["_instagram"])

    def test_old_quality_migration(self):
        with closing(sqlite3.connect(self.root / ".instagram.sqlite3")) as db:
            db.executescript(
                "create table quality(path text,rank text); insert into quality values('img.jpg','[true,true,90000,0]'); pragma user_version=2;"
            )
        with closing(archive.database(self.root)) as db:
            self.assertEqual(
                db.execute("select count(*) from verified").fetchone()[0], 0
            )
            self.assertIsNone(
                db.execute(
                    "select name from sqlite_master where name='quality'"
                ).fetchone()
            )

    def test_schema(self):
        with closing(sqlite3.connect(self.root / ".instagram.sqlite3")) as db:
            db.execute("pragma user_version=1")
        with closing(archive.database(self.root)) as db:
            self.assertEqual(db.execute("pragma user_version").fetchone()[0], 3)
            db.execute("pragma user_version=999")
        with self.assertRaises(api.Error):
            archive.database(self.root)


class Preflight(unittest.TestCase):
    def test_browser_capture_preference(self):
        app = Mock()
        settings = {"download_folder": "archive"}
        with tempfile.TemporaryDirectory() as folder, patch.object(
            gr, "SETTINGS_FILE", str(Path(folder) / "settings.json")
        ):
            gr.save_settings(settings)
            for selected, expected in [
                ("Browser capture", "Browser capture"),
                ("Public", "Public"),
                ("Browser capture", "Browser capture"),
                ("Cookie file", "Public"),
                ("Chrome", "Public"),
            ]:
                app.ig_mode.get.return_value = selected
                gr.GalleryRipperApp.save_instagram_session_preference(app)
                stored = gr.load_settings()
                self.assertEqual(stored["download_folder"], "archive")
                self.assertEqual(gr.persistent_instagram_mode(stored.get("instagram_session")), expected)
            self.assertEqual(gr.persistent_instagram_mode(None), "Public")
            self.assertEqual(gr.persistent_instagram_mode("unknown"), "Public")

    def test_direct_cdn_bypasses_cookie_file(self):
        app = Mock()
        app.ig_mode.get.return_value = "Cookie file"
        app.ig_file = ""
        with patch.object(gr.messagebox, "showwarning") as warn:
            self.assertEqual(gr.GalleryRipperApp.instagram_source(app, CDN + "file"), "")
            warn.assert_not_called()
            self.assertIsNone(gr.GalleryRipperApp.instagram_source(app, ROOT))
            warn.assert_called_once()

    def test_git_update_installs_requirements_before_restart(self):
        for pull_ok, install_ok, same_head in [
            (False, False, False), (True, False, False),
            (True, True, False), (True, True, True),
        ]:
            with self.subTest(pull_ok=pull_ok, install_ok=install_ok, same_head=same_head):
                app = Mock()
                with (
                    patch.object(gr, "ensure_https_remote"),
                    patch.object(gr.subprocess, "check_output",
                                 side_effect=["old", "old" if same_head else "new"]),
                    patch.object(gr.subprocess, "run", side_effect=[
                        Mock(stdout="", stderr="", returncode=0 if pull_ok else 1),
                        Mock(stdout="", stderr="", returncode=0 if install_ok else 1),
                    ]) as run,
                    patch.object(gr.messagebox, "showerror") as error,
                ):
                    gr.GalleryRipperApp.start_git_update(app)
                    self.assertEqual(run.call_count, 2 if pull_ok else 1)
                    if pull_ok:
                        self.assertEqual(run.call_args.args[0],
                                         [gr.sys.executable, "-m", "pip", "install", "-r", "requirements.txt"])
                    if pull_ok and install_ok:
                        app.restart_app.assert_called_once()
                        error.assert_not_called()
                    else:
                        app.restart_app.assert_not_called()
                        error.assert_called_once()


@unittest.skipUnless(
    os.environ.get("DISPLAY") or os.name == "nt", "requires Tk display"
)
class Interface(unittest.TestCase):
    def test_album_selection(self):
        with patch.object(gr, "load_settings", return_value={}):
            app = gr.GalleryRipperApp()
        self.addCleanup(app.destroy)
        app.url_var.set(ROOT)
        self.assertEqual(app.instagram_source(ROOT), "")
        with patch.object(
            api.Client,
            "profile",
            return_value=dict(
                USER,
                lox_highlights_connection=dict(
                    edges=[{"node": {"id": "11", "title": "Travel"}}]
                ),
            ),
        ):
            tree = archive.discover(ROOT, lambda _: None)
        app.insert_tree_root_safe(tree)
        app.select_all_leaf_albums()
        self.assertEqual(len(app.selected_album_urls), 2)
