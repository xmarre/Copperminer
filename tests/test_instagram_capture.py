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
        self.assertEqual(plan["captured"]["Posts:"], [photo(11)])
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
                    discover_capture(self.c, ROOT, kind, value, detail)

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
                        self.assertNotIn("not-for-export", json.dumps(plan))
                        self.assertNotIn("fixture-only", json.dumps(plan))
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


if __name__ == "__main__":
    unittest.main()
