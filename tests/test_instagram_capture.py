"""Capture normalization and end-to-end archive tests (no live Instagram traffic)."""

import io
import json
import os
import re
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from PIL import Image

import instagram_api as api
import instagram_archive as archive
import instagram_bridge as bridge
from instagram_capture import discover_capture

ROOT = api.WEB + "example/"
USER = {"pk": "57", "username": "example"}
OTHER = {"pk": "58", "username": "unrelated"}
CDN = "https://test.cdninstagram.com/"


def photo(number, user=USER):
    return {"pk": str(number), "code": "B" + str(number), "user": user, "media_type": 1,
            "image_versions2": {"candidates": [{"url": CDN + str(number) + ".jpg",
                                                 "width": 64, "height": 64}]}}


def snapshot(records):
    return {"state": "finished", "viewer": "9", "user": USER, "records": records}


class CapturePlan(unittest.TestCase):
    def setUp(self):
        self.c = Mock(viewer="9", scope="test-scope", capture_mode=True)

    def test_partial_snapshot_deduplication_and_account_scope(self):
        record = {"category": "Posts", "key": "", "item": photo(11)}
        self.c.capture.return_value = snapshot([record, record])
        tree = discover_capture(self.c, ROOT, "Profile", "example", "")
        plan = tree["_instagram"]
        self.assertTrue(plan["capture"])
        self.assertTrue(plan["incomplete"])
        self.assertEqual([x["pk"] for x in plan["captured"]["Posts:"]], ["11"])
        self.assertEqual(plan["captured"]["Posts:"][0]["image_versions2"], photo(11)["image_versions2"])
        self.assertEqual(plan["scope"], "test-scope")
        self.assertEqual(tree["albums"][0]["name"], "Posts (1 captured)")
        self.c.capture.assert_called_once_with("Profile", "example", "")

    def test_reject_unrelated_media_and_wrong_collection(self):
        for kind, value, detail, record in [
            ("Profile", "example", "", {"category": "Posts", "item": photo(11, OTHER)}),
            ("Profile", "example", "", {"category": "Tagged", "item": photo(11, OTHER)}),
            ("Profile", "example", "reels", {"category": "Posts", "item": photo(11)}),
            ("Post", "wrong", "", {"category": "Posts", "item": photo(11)}),
            ("Highlights", "72", "", {"category": "Highlights", "key": "73", "item": photo(11)}),
            ("Stories", "example", "22", {"category": "Stories", "item": photo(11)}),
        ]:
            with self.subTest(kind=kind, record=record):
                self.c.capture.return_value = snapshot([record])
                with self.assertRaises(api.Error):
                    url = api.WEB + "p/" + value + "/" if kind == "Post" else ROOT
                    discover_capture(self.c, url, kind, value, detail)

    def test_capture_client_does_not_issue_metadata_requests(self):
        with patch.object(bridge, "connect", return_value=Mock()):
            c = api.Client(bridge.CAPTURE_SOURCE, lambda _: None, None)
        self.addCleanup(c.close)
        with self.assertRaisesRegex(api.Error, "cannot issue"):
            c.api("users/web_profile_info/", username="example")
        c.bridge.request.assert_not_called()


@unittest.skipUnless(os.environ.get("COPPERMINER_TEST_BROWSER") == "1",
                     "requires the Playwright Chromium test installation")
class BrowserCaptureIntegration(unittest.TestCase):
    def test_browser_delivered_response_to_archive(self):
        from playwright.sync_api import sync_playwright

        bridge.disconnect()
        self.addCleanup(bridge.disconnect)
        extension = Path(__file__).resolve().parents[1] / "browser_extension"
        logs, requests_seen = [], []
        stop = threading.Event()
        jpeg = io.BytesIO()
        Image.new("RGB", (64, 64)).save(jpeg, format="JPEG")
        payload = jpeg.getvalue()

        # The target media is deliberately absent from the document bootstrap.
        # It exists only in the response to a request made by the fixture page.
        first = photo(111)
        first["video_versions"] = []
        first["unrelated_token"] = "not-for-export"
        first["image_versions2"]["candidates"][0]["has_gain_map"] = True
        other = photo(222, OTHER)
        incomplete = {"pk": "333", "code": "carousel", "user": USER,
                      "media_type": 8, "carousel_media_count": 2,
                      "carousel_media": [photo(334)]}
        data = {"data": {"timeline": {"edges": [{"node": first}, {"node": other},
                                                {"node": incomplete}]}},
                "session": {"token": "not-for-export"}}
        bootstrap = {"define": [
            ["PolarisViewer", [], {"id": "9", "data": {"id": "9"}}, 1],
            ["XIGSharedData", [], {"native": {"config": {"viewerId": "9"}}}, 2],
        ]}

        def cdn_request(session, method, url, **kwargs):
            self.assertEqual(url, CDN + "111.jpg")
            self.assertFalse(session.cookies)
            r = requests.Response()
            r.status_code = 200
            r.headers["Content-Length"] = str(len(payload))
            r._content = payload
            r._content_consumed = True
            return r

        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile, channel="chromium", headless=True,
                args=[f"--disable-extensions-except={extension}",
                      f"--load-extension={extension}"],
            )
            try:
                def route(r):
                    from urllib.parse import urlsplit
                    path = urlsplit(r.request.url).path
                    if path == "/example/":
                        r.fulfill(status=200, content_type="text/html",
                                  body="<html><title>Fixture</title><body>Fixture"
                                       '<script type="application/json">' + json.dumps(bootstrap)
                                       + "</script></body></html>")
                    elif path == "/api/graphql":
                        requests_seen.append(path)
                        r.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(data))
                    else:
                        requests_seen.append(path)
                        r.fulfill(status=404, content_type="application/json", body="{}")

                context.route("https://www.instagram.com/**", route)
                context.add_cookies([
                    {"name": "sessionid", "value": "fixture-only", "domain": ".instagram.com",
                     "path": "/", "secure": True, "httpOnly": True},
                    {"name": "ds_user_id", "value": "9", "domain": ".instagram.com",
                     "path": "/", "secure": True},
                ])
                tab = context.new_page()
                tab.goto(ROOT)
                worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
                helper = context.new_page()
                helper.goto("chrome-extension://" + worker.url.split("/")[2] + "/connect.html")
                helper.bring_to_front()
                helper.locator("#tab option").first.wait_for(state="attached")
                helper.locator("#tab").select_option(index=0)

                def wait_for(predicate, seconds=20):
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline:
                        if predicate():
                            return
                        helper.wait_for_timeout(50)
                    self.fail("Capture did not reach expected state: " +
                              helper.locator("#captureStatus").inner_text())

                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(api, "PACER", Mock()):
                    future = pool.submit(archive.discover, ROOT, logs.append, stop,
                                         bridge.CAPTURE_SOURCE)
                    try:
                        wait_for(lambda: any(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s) for s in logs))
                        code = next(s for s in logs if re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                        helper.locator("#code").fill(code)
                        helper.locator("#connect").click()
                        helper.locator("#startCapture").wait_for(state="visible")
                        self.assertEqual(requests_seen, [])
                        helper.locator("#startCapture").click()
                        wait_for(lambda: helper.locator("#finishCapture").is_enabled())
                        # A real page navigation is allowed within the scope.
                        tab.reload()
                        tab.evaluate("async () => { await (await fetch('/api/graphql', {method:'POST', body:'fixture'})).json(); }")
                        wait_for(lambda: "Captured entries: 1" in helper.locator("#captureStatus").inner_text())
                        helper.locator("#finishCapture").click()
                        wait_for(future.done)
                        plan = future.result()["_instagram"]
                        self.assertTrue(plan["capture"] and plan["incomplete"])
                        self.assertEqual(list(plan["captured"]), ["Posts:"])
                        captured = plan["captured"]["Posts:"]
                        self.assertEqual([x["pk"] for x in captured], ["111"])
                        self.assertTrue(captured[0]["image_versions2"]["candidates"][0]["has_gain_map"])
                        self.assertNotIn("not-for-export", json.dumps(dict(plan, captured=dict(plan["captured"]))))
                        self.assertNotIn("fixture-only", json.dumps(dict(plan, captured=dict(plan["captured"]))))
                        self.assertEqual(requests_seen, ["/api/graphql"])
                        self.assertEqual(worker.evaluate("leases.size"), 0)
                        with tempfile.TemporaryDirectory() as output, patch.object(
                            api.PacedSession, "request", autospec=True, side_effect=cdn_request
                        ):
                            selected = [("Posts", "ig:Posts:", [])]
                            future = pool.submit(archive.download, ROOT, selected, output, logs.append,
                                                 plan, bridge.CAPTURE_SOURCE)
                            wait_for(future.done)
                            future.result()
                            files = list(Path(output).rglob("*.jpg"))
                            self.assertEqual(len(files), 1)
                            self.assertEqual(files[0].read_bytes(), payload)
                            self.assertEqual(requests_seen, ["/api/graphql"])
                        self.assertTrue(any("Full collection coverage is not established" in s for s in logs))
                        self.assertTrue(any("Capture diagnostics: responses=1, bodies=1, roots=1" in s for s in logs))
                        # Disconnect and close without leaving a debugger attached.
                        helper.locator("#disconnect").click()
                        self.assertEqual(worker.evaluate("leases.size"), 0)
                    finally:
                        stop.set()
                        bridge.disconnect()
            finally:
                context.close()


    def test_automatic_navigation_reuses_connection_for_multiple_profiles(self):
        from playwright.sync_api import sync_playwright

        bridge.disconnect()
        self.addCleanup(bridge.disconnect)
        extension = Path(__file__).resolve().parents[1] / "browser_extension"
        logs, requests_seen, navigation = [], [], []
        stop = threading.Event()
        bootstrap = {"define": [
            ["PolarisViewer", [], {"id": "9", "data": {"id": "9"}}, 1],
            ["XIGSharedData", [], {"native": {"config": {"viewerId": "9"}}}, 2],
        ]}
        reel = {"pk": "311", "code": "Reel311", "media_type": 2, "user": USER,
                "video_versions": [{"url": CDN + "311.mp4", "width": 720, "height": 1280}]}
        tagged = photo(411, OTHER)
        tagged["usertags"] = {"in": [{"user": USER}]}
        story = photo(511)
        highlight = photo(611)
        feed = {
            "initial": {"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": {
                "edges": [{"node": photo(111)}, {"node": photo(999, OTHER)}],
                "page_info": {"has_next_page": True, "end_cursor": "next"}}}},
            "next": {"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": {
                "edges": [{"node": photo(211)}], "page_info": {"has_next_page": False}}}},
            "reels": {"data": {"clips": {"edges": [{"node": {"media": reel}}]}}},
            "tagged": {"data": {"tagged": {"edges": [{"node": tagged}]}}},
            "story": {"data": {"xdt_api__v1__feed__reels_media__connection": {
                "edges": [{"node": {"id": "57", "user": USER, "items": [story]}}]}}},
            "highlight": {"data": {"xdt_api__v1__feed__reels_media__connection": {
                "edges": [{"node": {"id": "highlight:72", "user": USER, "items": [highlight]}}]}}},
            "other": {"data": {"timeline": {"edges": [{"node": photo(711, OTHER)}]}}},
        }
        paths = {"/example/": "initial", "/example/reels/": "reels",
                 "/example/tagged/": "tagged", "/stories/example/": "story",
                 "/stories/highlights/72/": "highlight", "/unrelated/": "other"}

        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile, channel="chromium", headless=True,
                args=[f"--disable-extensions-except={extension}",
                      f"--load-extension={extension}"],
            )
            try:
                def route(r):
                    from urllib.parse import urlsplit
                    path = urlsplit(r.request.url).path
                    if path == "/api/graphql":
                        name = r.request.post_data
                        requests_seen.append(name)
                        r.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(feed[name]))
                        return
                    if path not in paths and path != "/":
                        r.fulfill(status=404, content_type="text/html", body="Not found")
                        return
                    navigation.append(path)
                    content = '<main>Fixture'
                    script = ""
                    if path in paths:
                        name = paths[path]
                        script = (
                            "<script>const req=n=>fetch('/api/graphql',{method:'POST',body:n});"
                            "req(" + json.dumps(name) + ");"
                        )
                        if name == "initial":
                            content += ('<a href="/stories/example/">Story</a>'
                                        '<a href="/stories/highlights/72/">Highlight</a>'
                                        '<div style="height:1600px"></div>')
                            script += (
                                "let sent=false;addEventListener('scroll',()=>{"
                                "if(!sent&&scrollY>0){sent=true;req('next');}});"
                            )
                        script += "</script>"
                    r.fulfill(status=200, content_type="text/html",
                              body="<html><title>Fixture</title><body>" + content
                                   + "</main><script type='application/json'>"
                                   + json.dumps(bootstrap) + "</script>" + script + "</body></html>")

                context.route("https://www.instagram.com/**", route)
                context.add_cookies([
                    {"name": "sessionid", "value": "fixture-only", "domain": ".instagram.com",
                     "path": "/", "secure": True, "httpOnly": True},
                    {"name": "ds_user_id", "value": "9", "domain": ".instagram.com",
                     "path": "/", "secure": True},
                ])
                tab = context.new_page()
                tab.goto(api.WEB)  # Neither requested profile is open at pairing.
                worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
                helper = context.new_page()
                helper.goto("chrome-extension://" + worker.url.split("/")[2] + "/connect.html")
                helper.bring_to_front()
                helper.locator("#tab option").first.wait_for(state="attached")
                helper.locator("#tab").select_option(index=0)

                def wait_for(predicate, seconds=100):
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline:
                        if predicate():
                            return
                        helper.wait_for_timeout(50)
                    self.fail("Automatic capture did not complete: " +
                              helper.locator("#captureStatus").inner_text())

                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(api, "PACER", Mock()):
                    future = pool.submit(archive.discover, ROOT, logs.append, stop,
                                         bridge.CAPTURE_SOURCE)
                    try:
                        wait_for(lambda: any(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s) for s in logs), 20)
                        code = next(s for s in logs if re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                        helper.locator("#code").fill(code)
                        helper.locator("#automatic").check()
                        helper.locator("#connect").click()
                        # From here, no browser clicks, scrolls or navigation
                        # are performed by the test.
                        wait_for(future.done)
                        first = future.result()["_instagram"]
                        self.assertEqual(first["user"]["pk"], "57")
                        self.assertEqual(
                            {k: {v["pk"] for v in rows} for k, rows in first["captured"].items()},
                            {"Posts:": {"111", "211"}, "Reels:": {"311"},
                             "Tagged:": {"411"}, "Stories:": {"511"},
                             "Highlights:72": {"611"}},
                        )
                        self.assertTrue(first["incomplete"])
                        self.assertEqual(navigation, ["/", "/example/", "/example/reels/",
                                                      "/example/tagged/", "/stories/example/",
                                                      "/stories/highlights/72/"])
                        self.assertCountEqual(requests_seen, ["initial", "next", "reels", "tagged",
                                                               "story", "highlight"])
                        self.assertEqual(worker.evaluate("leases.size"), 0)

                        future = pool.submit(archive.discover, api.WEB + "unrelated/posts/",
                                             logs.append, stop, bridge.CAPTURE_SOURCE)
                        wait_for(future.done)
                        second = future.result()["_instagram"]
                        self.assertEqual(second["user"]["pk"], "58")
                        self.assertEqual([x["pk"] for x in second["captured"]["Posts:"]], ["711"])
                        self.assertEqual(list(second["captured"]), ["Posts:"])
                        self.assertEqual(navigation[-1], "/unrelated/")
                        self.assertEqual(requests_seen[-1], "other")
                        self.assertEqual(sum(bool(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                                             for s in logs), 1)
                        self.assertEqual(worker.evaluate("leases.size"), 0)
                    finally:
                        stop.set()
                        bridge.disconnect()
            finally:
                context.close()



if __name__ == "__main__":
    unittest.main()
