"""Capture normalization and end-to-end archive tests (no live Instagram traffic)."""

import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from PIL import Image

import instagram_api as api
import instagram_archive as archive
import instagram_bridge as bridge
from instagram_capture import discover_capture, refresh_captured
from instagram_capture_index import CaptureIndex, merge_media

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

    def test_index_exceeds_former_snapshot_limits_and_preserves_richer_variants(self):
        index = CaptureIndex()
        self.addCleanup(index.close)
        for start in range(1, 5201, 200):
            records = []
            for number in range(start, min(start + 200, 5201)):
                item = photo(number)
                item["caption"] = {"text": "x" * 2048}
                records.append({"category": "Posts", "key": "", "item": item})
            self.assertEqual(index.add(records), len(records))
        self.assertEqual(index.counts(), {"Posts:": 5200})
        self.assertGreater(index.path.stat().st_size, 8 * 1024 * 1024)
        self.assertEqual(sum(len(batch) for batch in index.batches("Posts:")), 5200)
        first = photo(1)
        first["image_versions2"]["candidates"][0].update(
            width=256, height=128, has_gain_map=True, codec="hevc")
        index.add([{"category": "Posts", "key": "", "item": first}])
        index.add([{"category": "Posts", "key": "", "item": photo(1)}])
        row = next(index.batches("Posts:"))[0]["image_versions2"]["candidates"][0]
        self.assertEqual((row["width"], row["height"]), (256, 128))
        self.assertTrue(row["has_gain_map"])
        self.assertEqual(row["codec"], "hevc")
        self.assertEqual(index.counts()["Posts:"], 5200)

    def test_detail_type_resolves_grid_conflict(self):
        old = photo(11)
        detail = {"pk": "11", "code": "B11", "media_type": 8, "user": USER,
                  "carousel_media": [photo(12), photo(13)], "_capture_detail": True}
        self.assertEqual(merge_media(old, detail), detail)
        self.assertEqual(merge_media(detail, old), detail)
        self.assertTrue(merge_media(old, dict(detail, _capture_detail=False))["_capture_incomplete"])

    def test_targeted_refresh_rejects_mismatched_identity(self):
        post = photo(11)
        self.c.capture.return_value = snapshot([
            {"category": "Posts", "key": "", "item": photo(12)}])
        with self.assertRaises(api.Unavailable):
            refresh_captured(self.c, {"automatic": True}, "Posts", "", post)
        self.c.capture.assert_called_once_with("Post", "B11", "")

    def test_pipeline_overlap_proof_and_revalidation(self):
        # The second acquisition and first transfer must each start before
        # the other can finish. No timing threshold infers concurrency.
        second_started = threading.Event()
        transfer_started = threading.Event()
        calls = []
        posts = [photo(11), photo(12)]
        self.c.stop = None
        self.c.transfer_seconds = self.c.verify_seconds = 0

        def detail(client, plan, category, key, post):
            calls.append(post["pk"])
            if post["pk"] == "12":
                second_started.set()
                self.assertTrue(transfer_started.wait(3))
            return dict(post, _capture_detail=True)

        def fetch(client, row, path):
            transfer_started.set()
            self.assertTrue(second_started.wait(3))
            Image.new("RGB", (64, 64)).save(path, format="JPEG")

        with tempfile.TemporaryDirectory() as output, patch(
            "instagram_capture.refresh_captured", side_effect=detail
        ), patch("instagram_media.fetch", side_effect=fetch):
            root = Path(output).resolve()

            def run(quick=True):
                plan = dict(capture=True, automatic=True, user=USER, kind="Profile",
                            captured={"Posts:": posts})
                db = archive.database(root)
                try:
                    writer = archive.Archive(self.c, db, root, plan, (0, 0), False, quick)
                    writer.collection("Posts", "", "Posts")
                    return writer.detail_hits
                finally:
                    db.close()

            self.assertEqual(run(), 0)
            self.assertEqual(calls, ["11", "12"])
            self.assertEqual(run(), 2)
            self.assertEqual(calls, ["11", "12"])
            posts[0]["image_versions2"]["candidates"][0]["has_gain_map"] = True
            self.assertEqual(run(), 1)
            self.assertEqual(calls[-1], "11")
            next(root.rglob("12_01_12.jpg")).unlink()
            self.assertEqual(run(), 1)
            self.assertEqual(calls[-1], "12")
            self.assertEqual(run(quick=False), 0)
            self.c.scope = "another-account"
            self.assertEqual(run(), 0)

    def test_same_size_corruption_cannot_inherit_capture_proof(self):
        post = photo(11)
        self.c.stop = None
        self.c.transfer_seconds = self.c.verify_seconds = 0
        plan = dict(capture=True, automatic=True, user=USER, kind="Profile",
                    captured={"Posts:": [post]})
        with tempfile.TemporaryDirectory() as output, patch(
            "instagram_capture.refresh_captured", return_value=dict(post, _capture_detail=True)
        ) as detail, patch("instagram_media.fetch",
                           side_effect=lambda client, row, path:
                           Image.new("RGB", (64, 64)).save(path, format="JPEG")) as fetch:
            root = Path(output).resolve()
            def run():
                with archive.closing(archive.database(root)) as db:
                    writer = archive.Archive(self.c, db, root, plan, (0, 0), False, True)
                    writer.collection("Posts", "", "Posts")
                    return writer.detail_hits
            self.assertEqual(run(), 0)
            self.assertEqual(run(), 1)
            target = next(root.rglob("*.jpg"))
            size = target.stat().st_size
            target.write_bytes(b"x" * size)
            self.assertEqual(run(), 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(detail.call_count, 2)
            valid = []
            for candidate in root.rglob("*.jpg"):
                try:
                    with Image.open(candidate) as im:
                        im.load()
                    valid.append(candidate)
                except OSError:
                    pass
            self.assertEqual(len(valid), 1)
            self.assertEqual(run(), 1)

    def test_offer_fingerprint_keeps_unknown_url_changes_distinct(self):
        post = photo(11)
        original = archive.offer_digest(post)
        post["user"] = dict(USER, profile_pic_url=CDN + "avatar.jpg")
        self.assertEqual(original, archive.offer_digest(post))
        post["image_versions2"]["candidates"][0]["url"] += "?variant=1&sig=a"
        self.assertNotEqual(original, archive.offer_digest(post))
        before = archive.offer_digest(post)
        post["image_versions2"]["candidates"][0]["url"] = CDN + "11.jpg?variant=2&sig=a"
        self.assertNotEqual(before, archive.offer_digest(post))

    def test_lookahead_stops_at_rejection(self):
        self.c.stop = None
        plan = dict(capture=True, automatic=True, user=USER, kind="Profile",
                    captured={"Posts:": [photo(11), photo(12), photo(13)]})
        with tempfile.TemporaryDirectory() as output, patch(
            "instagram_capture.refresh_captured", side_effect=api.Intervention("restricted")
        ) as detail:
            root = Path(output).resolve()
            db = archive.database(root)
            try:
                writer = archive.Archive(self.c, db, root, plan, (0, 0), False, True)
                with self.assertRaisesRegex(api.Intervention, "restricted"):
                    writer.collection("Posts", "", "Posts")
                self.assertEqual(detail.call_count, 1)
            finally:
                db.close()

    def test_interrupted_detail_pipeline_reports_completed_entries(self):
        self.c.stop = None
        self.c.transfer_seconds = self.c.verify_seconds = 0
        posts = [photo(11), photo(12), photo(13)]
        plan = dict(capture=True, automatic=True, user=USER, kind="Profile",
                    captured={"Posts:": posts})
        def detail(client, plan, category, key, post):
            if post["pk"] == "12":
                raise api.Intervention("lost debugger")
            return dict(post, _capture_detail=True)
        with tempfile.TemporaryDirectory() as output, patch(
            "instagram_capture.refresh_captured", side_effect=detail
        ) as refresh, patch("instagram_media.fetch",
                           side_effect=lambda client, row, path:
                           Image.new("RGB", (64, 64)).save(path, format="JPEG")):
            root = Path(output).resolve()
            with archive.closing(archive.database(root)) as db:
                writer = archive.Archive(self.c, db, root, plan, (0, 0), False, True)
                with self.assertRaisesRegex(api.Intervention, "lost debugger"):
                    writer.collection("Posts", "", "Posts")
                self.assertEqual(refresh.call_count, 2)
                self.assertEqual(len(list(root.rglob("*.jpg"))), 1)
                self.assertTrue(any("Posts · 1 entries · 1 saved" in call.args[0]
                                    for call in self.c.log.call_args_list))

    def test_transport_loss_resumes_same_plan_but_restriction_blocks(self):
        self.c.stop = None
        self.c.transfer_seconds = self.c.verify_seconds = 0
        self.c.automatic_capture = True
        self.c.capture.return_value = dict(snapshot([
            {"category": "Posts", "key": "", "item": photo(n)} for n in (11, 12, 13)
        ]), automatic=True)
        plan = discover_capture(self.c, ROOT, "Profile", "example", "")["_instagram"]
        self.addCleanup(plan["captured"].close)
        calls = []
        mode = "transport"

        @contextmanager
        def job(*args):
            yield self.c

        def detail(client, plan, category, key, post):
            calls.append(post["pk"])
            if mode == "transport" and post["pk"] == "12":
                raise api.CaptureTransportLost("fixture transport interruption")
            if mode == "restricted":
                raise api.Intervention("fixture access rejection")
            return dict(post, _capture_detail=True)

        with tempfile.TemporaryDirectory() as output, patch("instagram_archive.job", job), patch(
            "instagram_capture.refresh_captured", side_effect=detail
        ), patch("instagram_media.fetch", side_effect=lambda client, row, path:
                 Image.new("RGB", (64, 64)).save(path, format="JPEG")):
            selected = [("Posts", "ig:Posts:", [])]
            logs = []
            def run():
                archive.download(ROOT, selected, output, logs.append, plan, bridge.CAPTURE_SOURCE)
            with self.assertRaises(api.CaptureTransportLost):
                run()
            self.assertNotIn("blocked", plan)
            self.assertEqual(len(list(Path(output).rglob("*.jpg"))), 1)
            self.assertTrue(any("same account" in line for line in logs))
            mode = "resume"
            self.c.scope = "other-account"
            with self.assertRaisesRegex(api.Error, "account changed"):
                run()
            self.assertEqual(calls, ["11", "12"])
            self.c.scope = plan["scope"]
            self.c.automatic_capture = False
            with self.assertRaisesRegex(api.Error, "automatic navigation"):
                run()
            self.c.automatic_capture = True
            run()
            self.assertEqual(calls, ["11", "12", "12", "13"])
            self.assertEqual(len(list(Path(output).rglob("*.jpg"))), 3)
            # A service restriction on a newly captured row is still a
            # hard stop, not reconnect/resume.
            plan["captured"].add([{"category": "Posts", "key": "", "item": photo(14)}])
            mode = "restricted"
            with self.assertRaisesRegex(api.Intervention, "access rejection"):
                archive.download(ROOT, selected, output, logs.append, plan,
                                 bridge.CAPTURE_SOURCE, quick=False)
            self.assertIn("blocked", plan)
            with self.assertRaisesRegex(api.Intervention, "Discover Galleries"):
                run()

    def test_incomplete_detail_cannot_authorize_reuse(self):
        post = photo(11)
        record = {"category": "Posts", "item": dict(post, _capture_detail=True)}
        for state in ({"stopReason": "cancelled"}, {"coverage": {"Posts:": "network-busy"}}):
            self.c.capture.return_value = dict(snapshot([record]), **state)
            with self.assertRaises(api.Unavailable):
                refresh_captured(self.c, {"automatic": True}, "Posts", "", post)

    def test_avatar_only_profile(self):
        user = dict(USER, hd_profile_pic_versions=[{
            "url": CDN + "avatar.jpg", "width": 640, "height": 640}])
        self.c.capture.return_value = dict(snapshot([]), user=user)
        plan = discover_capture(self.c, ROOT, "Profile", "example", "")["_instagram"]
        self.assertEqual(list(plan["captured"]), ["Profile Pictures:"])
        self.assertEqual(plan["captured"]["Profile Pictures:"][0]["image_versions2"]["candidates"],
                         user["hd_profile_pic_versions"])
        plan["captured"].close()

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

                # Never contact an external service in a controlled fixture.
                # Register the restrictive default before the specific route.
                def reject_external(r):
                    from urllib.parse import urlsplit
                    url = urlsplit(r.request.url)
                    if url.scheme not in ("http", "https") or url.hostname == "127.0.0.1":
                        r.continue_()
                    else:
                        r.abort()

                context.route("**/*", reject_external)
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
                        wait_for(lambda: "Indexed entries: 1" in helper.locator("#captureStatus").inner_text())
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


    def test_background_worker_paginates_and_relay_retries_local_delivery(self):
        from playwright.sync_api import sync_playwright

        bridge.disconnect()
        self.addCleanup(bridge.disconnect)
        extension = Path(__file__).resolve().parents[1] / "browser_extension"
        logs, requests_seen, navigation = [], [], []
        stop = threading.Event()
        dropped = set()
        lock = threading.Lock()
        original_send = bridge.Handler.send_json

        def drop_once(handler, status, value):
            # The server accepts the command/result, but the relay never
            # receives its HTTP response. Only the local delivery is retried.
            eligible = (status == 200 and
                        ((handler.path == "/poll" and value.get("request")) or
                         handler.path == "/result"))
            with lock:
                drop = eligible and handler.path not in dropped
                if drop:
                    dropped.add(handler.path)
            if drop:
                handler.close_connection = True
                try:
                    handler.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            return original_send(handler, status, value)

        bootstrap = {"define": [
            ["PolarisViewer", [], {"id": "9", "data": {"id": "9"}}, 1],
            ["XIGSharedData", [], {"native": {"config": {"viewerId": "9"}}}, 2],
        ]}
        payloads = {
            "first": {"data": {"timeline": {"edges": [{"node": photo(111)}],
                                            "page_info": {"has_next_page": True}}}},
            "next": {"data": {"timeline": {"edges": [{"node": photo(211)}],
                                           "page_info": {"has_next_page": False}}}},
        }

        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile, channel="chromium", headless=True,
                args=[f"--disable-extensions-except={extension}",
                      f"--load-extension={extension}"],
            )
            try:
                def reject_external(r):
                    from urllib.parse import urlsplit
                    url = urlsplit(r.request.url)
                    if url.scheme not in ("http", "https") or url.hostname == "127.0.0.1":
                        r.continue_()
                    else:
                        r.abort()

                def route(r):
                    from urllib.parse import urlsplit
                    path = urlsplit(r.request.url).path
                    if path == "/api/graphql":
                        name = r.request.post_data
                        requests_seen.append(name)
                        r.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(payloads[name]))
                        return
                    navigation.append(path)
                    content = '<main>Selected account</main>'
                    if path == "/example/":
                        content = (
                            '<main><div id="grid" style="height:260px;overflow-y:auto;'
                            'scroll-behavior:smooth;scroll-snap-type:y mandatory">'
                            '<div style="height:260px;scroll-snap-align:start"><a href="/p/B111/">First</a></div>'
                            '<div style="height:1000px"></div>'
                            '<div style="height:260px;scroll-snap-align:start"><a href="/p/B211/">Last</a></div>'
                            '</div></main>'
                            "<script>const req=n=>fetch('/api/graphql',{method:'POST',body:n});"
                            "req('first');let sent=false,reached=false,left=false;"
                            "const grid=document.querySelector('#grid');"
                            "function next(){if(document.hidden)return;"
                            "const bottom=grid.scrollTop+grid.clientHeight>=grid.scrollHeight-4;"
                            "if(bottom){if(reached&&left&&!sent){sent=true;req('next');}reached=true;}"
                            "else if(reached)left=true;}"
                            "grid.addEventListener('scroll',next);document.addEventListener('visibilitychange',next);"
                            "</script>"
                        )
                    r.fulfill(status=200, content_type="text/html",
                              body="<html><body>" + content + '<script type="application/json">'
                                   + json.dumps(bootstrap) + "</script></body></html>")

                context.route("**/*", reject_external)
                context.route("https://www.instagram.com/**", route)
                context.add_cookies([{"name": "ds_user_id", "value": "9", "domain": ".instagram.com",
                                      "path": "/", "secure": True}])
                tab = context.new_page()
                tab.goto(api.WEB)
                worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
                helper = context.new_page()
                helper.goto("chrome-extension://" + worker.url.split("/")[2] + "/connect.html")
                helper.locator("#tab option").first.wait_for(state="attached")
                helper.locator("#tab").select_option(index=0)

                def wait_for(predicate, seconds=35):
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline:
                        if predicate():
                            return
                        helper.wait_for_timeout(50)
                    self.fail("Background capture did not complete: " + repr(logs[-8:]))

                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(
                    bridge.Handler, "send_json", drop_once
                ):
                    future = pool.submit(archive.discover, ROOT + "posts/", logs.append, stop,
                                         bridge.CAPTURE_SOURCE)
                    try:
                        wait_for(lambda: any(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s) for s in logs))
                        code = next(s for s in logs if re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                        helper.locator("#code").fill(code)
                        helper.locator("#automatic").check()
                        helper.evaluate("""() => {
                            window.activations = [];
                            chrome.tabs.onActivated.addListener(({tabId}) => activations.push(tabId));
                        }""")
                        helper.locator("#connect").click()
                        wait_for(lambda: helper.evaluate("connection?.capture?.focusEmulated === true") or future.done())
                        if future.done():
                            future.result()
                        state = helper.evaluate("""async () => {
                            const tab = await chrome.tabs.get(connection.workerId);
                            const original = await chrome.tabs.get(connection.tab);
                            return {active:tab.active, muted:tab.mutedInfo.muted,
                                    separate:tab.windowId !== original.windowId};
                        }""")
                        self.assertEqual(state, {"active": False, "muted": True, "separate": False})
                        wait_for(lambda: any(p.url == ROOT for p in context.pages) or future.done())
                        if future.done():
                            future.result()
                        scan = next(p for p in context.pages if p.url == ROOT)
                        scan.wait_for_function("!document.hidden", timeout=10000)
                        wait_for(future.done)
                        plan = future.result()["_instagram"]
                        try:
                            self.assertEqual([x["pk"] for x in plan["captured"]["Posts:"]], ["111", "211"])
                            self.assertEqual(requests_seen, ["first", "next"])
                            self.assertEqual(navigation, ["/", "/example/"])
                            scan_log = next(s for s in logs if "Posts: pagination-end" in s)
                            self.assertRegex(scan_log, r"visibleSamples=[1-9]")
                            self.assertIn("maxScrollRange=1260", scan_log)
                            moves = int(re.search(r"scrollMoves=(\d+)", scan_log)[1])
                            attempts = int(re.search(r"scrollAttempts=(\d+)", scan_log)[1])
                            self.assertGreaterEqual(moves, 3)
                            self.assertGreater(attempts, moves)
                            self.assertTrue(any(re.search(r"\bscrollProbes=[1-9]", s) for s in logs))
                            self.assertEqual(dropped, {"/poll", "/result"})
                            self.assertEqual(tab.url, api.WEB)
                            self.assertEqual(worker.evaluate("leases.size"), 0)
                            self.assertTrue(any("focusEmulation=1" in s for s in logs))
                            owned = helper.evaluate("connection.workerId")
                            self.assertNotIn(owned, helper.evaluate("activations"))
                            # The extension lacks broad tabs permission, so
                            # chrome.tabs.get cannot expose about:blank's URL.
                            # Read the committed URL through the test browser.
                            wait_for(lambda: scan.url == "about:blank" and helper.evaluate("""async id => {
                                const tab = await chrome.tabs.get(id);
                                return !tab.active && tab.status === "complete";
                            }""", owned), 10)
                            # Optional separate-window ownership is still supported.
                            helper.evaluate("""async () => {
                                window.separateWorker = {automatic:true, visible:true};
                                await ensureWorker(separateWorker);
                            }""")
                            separate = helper.evaluate("separateWorker.workerId")
                            added = helper.evaluate("""async () => {
                                const tab = await chrome.tabs.create({windowId:separateWorker.workerWindowId,
                                    url:"about:blank", active:true});
                                return tab.id;
                            }""")
                            wait_for(lambda: helper.evaluate("separateWorker.workerId === null"))
                            self.assertTrue(helper.evaluate("""async ([a,b]) => {
                                const old = await chrome.tabs.get(a), added = await chrome.tabs.get(b);
                                return old.windowId === added.windowId && added.active;
                            }""", [separate, added]))
                            helper.evaluate("ids => chrome.tabs.remove(ids)", [separate, added])
                        finally:
                            plan["captured"].close()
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
        logs, requests_seen, navigation, unexpected = [], [], [], []
        stop = threading.Event()
        bootstrap = {"define": [
            ["PolarisViewer", [], {"id": "9", "data": {"id": "9"}}, 1],
            ["XIGSharedData", [], {"native": {"config": {"viewerId": "9"}}}, 2],
        ]}
        reel = {"pk": "311", "code": "Reel311", "media_type": 2, "user": USER,
                "video_versions": [{"url": CDN + "311.mp4", "width": 720, "height": 1280}]}
        tagged = photo(411, OTHER)
        # The tagged grid can omit the explicit usertags field. A rendered
        # permalink corroborates membership, unlike the unrendered 412.
        story = photo(511)
        highlight = photo(611)
        carousel = {"pk": "333", "code": "B333", "user": USER, "media_type": 8,
                    "carousel_media_count": 2, "carousel_media": [photo(334)]}
        complete_carousel = dict(carousel, carousel_media=[photo(334), photo(335)])
        detailed = photo(111)
        detailed["image_versions2"]["candidates"] = [
            {"url": CDN + "111-hi.jpg", "width": 128, "height": 128}]
        fresh_story = photo(511)
        fresh_story["image_versions2"]["candidates"][0]["url"] = CDN + "511-fresh.jpg"
        interrupt_user = {"pk": "59", "username": "interrupt"}
        redirected_user = {"pk": "60", "username": "redirected"}
        redirected_tag = photo(912, OTHER)
        redirected_tag["usertags"] = {"in": [{"user": redirected_user}]}
        feed = {
            "initial": {"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": {
                "edges": [{"node": photo(111)}, {"node": carousel}, {"node": photo(999, OTHER)}],
                "page_info": {"has_next_page": True, "end_cursor": "next"}}}},
            "next": {"data": {"user": {**USER, "edge_owner_to_timeline_media": {
                "edges": [{"node": photo(211)}], "page_info": {"has_next_page": False}}}}},
            "reels": {"data": {"clips": {"edges": [{"node": {"media": reel}}]}}},
            "tagged": {"data": {"tagged": {"edges": [{"node": tagged},
                {"node": photo(412, OTHER)}], "page_info": {"has_next_page": False}}}},
            "story": {"data": {"xdt_api__v1__feed__reels_media__connection": {
                "edges": [{"node": {"id": "57", "user": USER, "items": [story]}},
                           {"node": {"id": "highlight:72", "user": USER, "items": [highlight]}}]}}},
            "highlight": {"data": {"xdt_api__v1__feed__reels_media__connection": {
                "edges": [{"node": {"id": "highlight:72", "user": USER, "items": [highlight]}}]}}},
            "other": {"data": {"timeline": {"edges": [{"node": photo(711, OTHER)}]}}},
            "detail111": {"data": {"xig_polaris_media": photo(111)}},
            "detail111_late": {"data": {"xig_polaris_media": detailed}},
            "detail211": {"data": {"xig_polaris_media": photo(211)}},
            "detail333": {"data": {"xig_polaris_media": complete_carousel}},
            "story_fresh": {"data": {"reels": {"id": "57", "user": USER, "items": [fresh_story]}}},
            "interrupt": {"data": {"timeline": {"edges": [{"node": photo(811, interrupt_user)}]}}},
            "restricted": {"status": "fail", "message": "feedback_required"},
            "redirected": {"data": {"timeline": {"edges": [{"node": photo(911, redirected_user)}],
                "page_info": {"has_next_page": False}}}},
            "redirected_tag": {"data": {"tagged": {"edges": [{"node": redirected_tag}],
                "page_info": {"has_next_page": False}}}},
        }
        paths = {"/example/": "initial", "/example/reels/": "reels",
                 "/example/tagged/": "tagged", "/stories/example/": "story",
                 "/stories/highlights/72/": "highlight", "/unrelated/": "other",
                 "/p/B111/": "detail111", "/p/B211/": "detail211", "/p/B333/": "detail333",
                 "/stories/example/511/": "story_fresh", "/interrupt/": "interrupt",
                 "/restricted/": "restricted", "/redirected/": "redirected",
                 "/redirected/tagged/": "redirected_tag"}

        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile, channel="chromium", headless=True,
                ignore_default_args=["--disable-background-timer-throttling",
                                     "--disable-renderer-backgrounding",
                                     "--disable-backgrounding-occluded-windows"],
                args=[f"--disable-extensions-except={extension}",
                      f"--load-extension={extension}"],
            )
            try:
                def route(r):
                    from urllib.parse import urlsplit
                    path = urlsplit(r.request.url).path
                    if path == "/api/graphql":
                        name = r.request.post_data
                        if name not in feed:
                            unexpected.append("unknown metadata request")
                            r.abort()
                            return
                        requests_seen.append(name)
                        if name == "next":
                            # Longer than the old idle threshold and the old
                            # stable-bottom decision window.
                            time.sleep(10)
                        if name == "redirected" and requests_seen.count(name) > 1:
                            time.sleep(1)
                        r.fulfill(status=200, content_type="application/json",
                                  body=json.dumps(feed[name]))
                        return
                    if path == "/redirected/reels/":
                        navigation.append(path)
                        r.fulfill(status=200, content_type="text/html",
                                  body="<script>location.replace('/redirected/')</script>")
                        return
                    if path == "/stories/highlights/73/":
                        navigation.append(path)
                        r.fulfill(status=404, content_type="text/html",
                                  body="<main>Unavailable</main><script type='application/json'>"
                                       + json.dumps(bootstrap) + "</script>")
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
                        if name == "detail111":
                            script += "setTimeout(()=>req('detail111_late'),700);"
                        if name == "interrupt":
                            content += '<div style="height:16000px"></div>'
                        if name == "initial":
                            content += ('<a href="/stories/example/">Story</a>'
                                        '<a href="/stories/highlights/72/">Highlight</a>'
                                        '<a href="/stories/highlights/73/">Unavailable highlight</a>'
                                        '<div id="grid" style="height:260px;overflow-y:auto">'
                                        '<a href="/p/B111/"><div style="height:400px">First</div></a>'
                                        '<a href="/p/B333/"><div style="height:400px">Last</div></a>'
                                        '</div><div style="height:1600px"></div>')
                            script += (
                                "const grid=document.querySelector('#grid');"
                                "let sent=false, reached=false, left=false;"
                                "grid.addEventListener('scroll',()=>{"
                                "const bottom=grid.scrollTop+grid.clientHeight>=grid.scrollHeight-4;"
                                "if(bottom){if(reached&&left&&!sent){sent=true;req('next');}reached=true;}"
                                "else if(reached)left=true;});"
                            )
                        if name == "tagged":
                            content += '<a href="/p/B411/">Tagged tile</a>'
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
                self.assertEqual(helper.evaluate("""() => {
                    const parts = captureParse('--boundary\\r\\nContent-Type: application/json\\r\\n\\r\\n{"data":{"a":1}}\\r\\n--boundary\\r\\nContent-Type: application/json\\r\\n\\r\\n{"errors":[{"extensions":{"code":"feedback_required"}}]}\\r\\n--boundary--');
                    return [parts.length, captureRestriction(parts[1]),
                        captureMetadataURL('https://i.instagram.com/graphql_www'),
                        captureMetadataURL('https://evil.example/graphql'),
                        capturePagination({data:{polaris_ordered_timeline_connection:{page_info:{has_next_page:true}}}}, {category:'Posts'})];
                }"""), [2, True, True, False, True])

                self.assertEqual(helper.evaluate("""async () => {
                    const scope = new BrowserCapture({automatic:true},
                        {viewer:"9",params:{job:"a".repeat(32),kind:"Profile",value:"example"}},
                        async () => null, () => {});
                    scope.state = "recording";
                    const user = {pk:"57",username:"example"};
                    const root = {data:{user:{...user,edge_owner_to_timeline_media:{
                        page_info:{has_next_page:false},edges:[{node:{pk:"1",code:"B1",user,
                        product_type:"clips",media_type:2,
                        video_versions:[{url:"https://test.cdninstagram.com/1.mp4"}]}}]}}}};
                    const wrong = {data:{user:{pk:"58",username:"unrelated",
                        edge_owner_to_timeline_media:{page_info:{has_next_page:false}}}}};
                    const route = {category:"Posts",key:""};
                    await collectCapture(root,scope,route,row=>scope.accept(row),scope.stats,
                        (owner,unavailable)=>scope.acceptProfile(owner,unavailable),scope.generation);
                    const patch = {incremental:[{path:["timeline","page_info"],data:{has_next_page:true}}]};
                    const unrelated = {incremental:[{path:["timeline","edges",0,"comments","page_info"],
                        data:{has_next_page:false}}]};
                    return [capturePagination(root,route,scope),capturePagination(wrong,route,scope),
                        capturePagination(patch,route,scope),capturePagination(unrelated,route,scope),
                        scope.drain().map(row=>row.category)];
                }"""), [False, None, True, None, ["Posts"]])

                self.assertEqual(helper.evaluate("""async () => {
                    const scope = new BrowserCapture({tab:1, automatic:true},
                        {viewer:'9',params:{job:'a'.repeat(32),kind:'Profile',value:'example',detail:''}},
                        async () => null, () => {});
                    scope.state = 'recording';
                    let drained = 0, batches = 0;
                    const drain = setInterval(() => {
                        const n = scope.drain().length;
                        if (n) { drained += n; batches++; }
                    }, 25);
                    try {
                        for (let i=1;i<=5200;i++) {
                            const user = {pk:'57',username:'example'};
                            await scope.accept({category:'Posts',key:'',target:user,item:{
                                pk:String(i),user,media_type:1,caption:{text:'x'.repeat(2048)},
                                image_versions2:{candidates:[{url:'https://test.cdninstagram.com/'+i+'.jpg'}]}
                            }});
                        }
                        drained += scope.drain().length;
                        const before = scope.observations;
                        const generation = scope.generation++;
                        await scope.accept({category:'Posts',key:'',target:{pk:'57',username:'example'},
                            item:{pk:'99999',user:{pk:'57',username:'example'},media_type:1}},generation);
                        return [drained, batches > 0, scope.stopReason, before === scope.observations];
                    } finally {clearInterval(drain);}
                }"""), [5200, True, "", True])

                self.assertEqual(helper.evaluate("""async () => {
                    const scope = new BrowserCapture({automatic:true},
                        {viewer:"9",params:{job:"b".repeat(32),kind:"Post",value:"B111"}},
                        async () => null, () => {});
                    scope.state = "recording";
                    const original = performance.now;
                    let clock = 0, completed = null;
                    performance.now = () => clock;
                    scope.activity = 0;
                    scope.inflight.set("slow", {});
                    scope.delay = async ms => {
                        clock += ms;
                        if (completed === null) {
                            completed = clock;
                            scope.inflight.clear();
                            scope.touch();
                        }
                    };
                    try {
                        return [await scope.waitQuiet(1600), clock - completed];
                    } finally { performance.now = original; }
                }"""), [True, 1600])

                self.assertEqual(helper.evaluate("""() => {
                    const c = {capture:{state:"finished", fail: async reason => {
                        c.failure = reason;
                    }}};
                    const guard = new WorkerRestrictionGuard(c, 123456);
                    guard.frame = "main";
                    try {
                        guard.onEvent("Network.responseReceived", {frameId:"main",
                            type:"Document", response:{status:429,
                            url:"https://www.instagram.com/p/B111/"}});
                        return [c.restricted, c.failure];
                    } finally { guard.close(); }
                }"""), ["rejected", "rejected"])

                self.assertEqual(helper.evaluate("""async () => {
                    const c = {capture:{state:"finished", fail: async reason => {
                        c.failure = reason;
                    }}};
                    const guard = new WorkerRestrictionGuard(c, 123456);
                    try {
                        guard.onEvent("Page.frameNavigated", {frame:{id:"main",loaderId:"old",url:"https://www.instagram.com/example/"}});
                        const request = {frameId:"main",loaderId:"old",requestId:"stale",
                            type:"XHR",request:{url:"https://www.instagram.com/api/graphql"}};
                        guard.onEvent("Network.requestWillBeSent", request);
                        guard.onEvent("Network.responseReceived", {...request,response:{status:200,
                            mimeType:"application/json",url:request.request.url}});
                        const before = guard.activePending();
                        guard.onEvent("Page.frameNavigated", {frame:{id:"main",loaderId:"new",url:"https://www.instagram.com/p/B111/"}});
                        const after = guard.activePending();
                        const retained = guard.pending.has("stale");
                        // Late restrictions still stop the entire connection.
                        guard.onEvent("Network.responseReceived", {...request,response:{status:429,
                            url:request.request.url}});
                        return [before,after,retained,c.restricted,c.failure];
                    } finally {guard.close();}
                }"""), [1, 0, True, "rejected", "rejected"])

                self.assertEqual(helper.evaluate("""async () => {
                    const scope = new BrowserCapture({automatic:true},
                        {viewer:"9",params:{job:"a".repeat(32),kind:"Profile",value:"example"}},
                        async () => null, () => {});
                    scope.state = "recording";
                    scope.scanPage = async () => { throw new Error("scope"); };
                    scope.verify = async () => ({route:{category:"Posts",key:""}});
                    await scope.scanSafely("https://www.instagram.com/example/reels/", true);
                    scope.scanPage = async () => { throw new Error("rejected"); };
                    try { await scope.scanSafely("https://www.instagram.com/example/tagged/", true); }
                    catch (e) { return [scope.coverage["Reels:"], scope.active(), e.message]; }
                }"""), ["redirected", True, "rejected"])

                def wait_for(predicate, seconds=150):
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline:
                        if predicate():
                            return
                        helper.wait_for_timeout(50)
                    self.fail("Automatic capture did not complete: " +
                              helper.locator("#captureStatus").inner_text())

                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(api, "PACER", Mock()):
                    start = time.monotonic()
                    future = pool.submit(archive.discover, ROOT, logs.append, stop,
                                         bridge.CAPTURE_SOURCE)
                    try:
                        wait_for(lambda: any(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s) for s in logs), 20)
                        code = next(s for s in logs if re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                        helper.locator("#code").fill(code)
                        helper.locator("#automatic").check()
                        helper.evaluate("""() => {
                            window.activations = [];
                            chrome.tabs.onActivated.addListener(({tabId}) => activations.push(tabId));
                        }""")
                        helper.locator("#connect").click()
                        wait_for(lambda: "initial" in requests_seen)
                        # The extension owns the renderer emulation. Actual
                        # Chrome tab activation, not document.hasFocus(),
                        # determines ownership.
                        wait_for(lambda: any(page.url == ROOT for page in context.pages), 5)
                        capture_page = next(page for page in context.pages if page.url == ROOT)
                        self.assertEqual(helper.evaluate("activations"), [])
                        # Browse an unrelated tab with normal background timer policy.
                        foreground = context.new_page()
                        foreground.set_content("<input>")
                        foreground.bring_to_front()
                        foreground.locator("input").focus()
                        foreground.wait_for_function(
                            "document.activeElement === document.querySelector('input') && !document.hidden"
                        )
                        foreground.keyboard.type("keep this text")
                        self.assertTrue(helper.evaluate("""async () => {
                            const tab = await chrome.tabs.get(connection.workerId);
                            return !tab.active && connection.capture.focusEmulated;
                        }"""))
                        wait_for(lambda: helper.evaluate("activations.length") == 1, 5)
                        helper.evaluate("activations.length = 0")
                        # From here, no browser clicks, scrolls or navigation
                        # are performed by the test.
                        wait_for(future.done)
                        try:
                            first = future.result()["_instagram"]
                        except Exception:
                            print("Capture failure diagnostics:", [
                                s for s in logs[-12:] if s.startswith("Capture diagnostics:")
                            ], navigation[-8:], flush=True)
                            raise
                        print("discovery", time.monotonic() - start, flush=True)
                        self.assertEqual(first["user"]["pk"], "57")
                        self.assertEqual(
                            {k: {v["pk"] for v in rows} for k, rows in first["captured"].items()},
                            {"Posts:": {"111", "211", "333"}, "Reels:": {"311"},
                             "Tagged:": {"411"}, "Stories:": {"511"},
                             "Highlights:72": {"611"}},
                        )
                        worker_id = helper.evaluate("connection.workerId")
                        self.assertTrue(helper.evaluate("""async () => {
                            const tab = await chrome.tabs.get(connection.workerId);
                            return !tab.active && tab.mutedInfo.muted && tab.id !== connection.tab;
                        }"""))
                        self.assertTrue(first["incomplete"])
                        probes = [int(m.group(1)) for s in logs
                                  if s.startswith("Capture diagnostics:")
                                  for m in re.finditer(r"\bscrollProbes=(\d+)\b", s)]
                        self.assertEqual(len(probes), 1, logs[-12:])
                        self.assertIn(probes[0], (1, 2), logs[-12:])
                        self.assertTrue(any("Tagged: unmatched-metadata" in s for s in logs))
                        self.assertTrue(any("Posts: pagination-end" in s for s in logs))
                        self.assertEqual(navigation, ["/", "/example/", "/example/reels/",
                                                      "/example/tagged/", "/stories/example/",
                                                      "/stories/highlights/72/", "/stories/highlights/73/"])
                        self.assertTrue(any("Highlights:73: unavailable" in s for s in logs))
                        self.assertTrue(next(x for x in first["captured"]["Posts:"] if x["pk"] == "333")["_capture_incomplete"])
                        self.assertCountEqual(requests_seen, ["initial", "next", "reels", "tagged",
                                                               "story", "highlight"])
                        self.assertEqual(worker.evaluate("leases.size"), 0)

                        # A selected story expires after discovery. Refresh
                        # only that story, and enrich captured grid posts by
                        # normal detail navigation before transfer.
                        transfers = []
                        def cdn_request(session, method, url, **kwargs):
                            self.assertFalse(session.cookies)
                            transfers.append(url)
                            response = requests.Response()
                            if url == CDN + "511.jpg":
                                response.status_code = 404
                                response._content = b""
                                response._content_consumed = True
                                return response
                            side = 128 if url == CDN + "111-hi.jpg" else 64
                            image = io.BytesIO()
                            Image.new("RGB", (side, side)).save(image, format="JPEG")
                            response.status_code = 200
                            response._content = image.getvalue()
                            response._content_consumed = True
                            response.headers["Content-Length"] = str(len(response._content))
                            return response
                        with tempfile.TemporaryDirectory() as output, patch.object(
                            api.PacedSession, "request", autospec=True, side_effect=cdn_request
                        ):
                            selected = [("Stories", "ig:Stories:", []), ("Posts", "ig:Posts:", [])]
                            start = time.monotonic()
                            future = pool.submit(archive.download, ROOT, selected, output, logs.append,
                                                 first, bridge.CAPTURE_SOURCE)
                            wait_for(future.done)
                            future.result()
                            timing = [s for s in logs if "Capture diagnostics:" in s]
                            print("download", time.monotonic() - start, timing, flush=True)
                            self.assertEqual(sum("attachments=1" in s for s in timing), 3)
                            self.assertEqual(worker.evaluate("leases.size"), 0)
                            self.assertEqual(len(list(Path(output).rglob("*.jpg"))), 5)
                            self.assertIn(CDN + "111-hi.jpg", transfers)
                            self.assertNotIn(CDN + "111.jpg", transfers)
                            self.assertIn(CDN + "511-fresh.jpg", transfers)
                            self.assertIn(CDN + "334.jpg", transfers)
                            self.assertIn(CDN + "335.jpg", transfers)
                            self.assertIn("/stories/example/511/", navigation)
                            self.assertIn("/p/B333/", navigation)
                            self.assertTrue(next(x for x in first["captured"]["Posts:"] if x["pk"] == "333")["_capture_detail"])

                        future = pool.submit(archive.discover, api.WEB + "unrelated/posts/",
                                             logs.append, stop, bridge.CAPTURE_SOURCE)
                        wait_for(future.done)
                        second = future.result()["_instagram"]
                        self.assertEqual(helper.evaluate("connection.workerId"), worker_id)
                        self.assertEqual(second["user"]["pk"], "58")
                        self.assertEqual([x["pk"] for x in second["captured"]["Posts:"]], ["711"])
                        self.assertEqual(list(second["captured"]), ["Posts:"])
                        self.assertEqual(navigation[-1], "/unrelated/")
                        self.assertEqual(requests_seen[-1], "other")
                        self.assertEqual(sum(bool(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                                             for s in logs), 1)
                        self.assertEqual(worker.evaluate("leases.size"), 0)

                        parked, proceed = threading.Event(), threading.Event()
                        def recover_lease():
                            with archive.job(bridge.CAPTURE_SOURCE, logs.append, stop, False) as client:
                                one = client.capture("Post", "B111", "")
                                one["index"].close()
                                parked.set()
                                if not proceed.wait(10):
                                    raise AssertionError("lease handoff not released")
                                two = client.capture("Post", "B211", "")
                                try:
                                    return two["stats"], two["index"].counts()
                                finally:
                                    two["index"].close()
                        future = pool.submit(recover_lease)
                        wait_for(lambda: parked.is_set() or future.done())
                        if future.done():
                            future.result()
                        try:
                            self.assertTrue(helper.evaluate("""async () => {
                                const lease = connection.parked;
                                if (!lease?.port || !lease.attached) return false;
                                const tree = await chrome.debugger.sendCommand(lease.target, "Page.getFrameTree");
                                if (tree.frameTree.frame.url !== "about:blank") return false;
                                lease.attached = false;
                                return true;
                            }"""))
                        finally:
                            proceed.set()
                        wait_for(future.done)
                        recovered, totals = future.result()
                        self.assertEqual(recovered["leaseRecoveries"], 1)
                        self.assertEqual(recovered["attachments"], 1)
                        self.assertEqual(totals, {"Posts:": 1})
                        self.assertEqual(worker.evaluate("leases.size"), 0)
                        self.assertEqual(helper.evaluate("connection.workerId"), worker_id)
                        future = pool.submit(archive.discover, api.WEB + "redirected/",
                                             logs.append, stop, bridge.CAPTURE_SOURCE)
                        wait_for(future.done)
                        try:
                            redirected = future.result()["_instagram"]
                        except Exception:
                            print("Redirect failure diagnostics:", [
                                s for s in logs[-12:] if s.startswith("Capture diagnostics:")
                            ], navigation[-8:], flush=True)
                            raise
                        self.assertEqual([x["pk"] for x in redirected["captured"]["Posts:"]], ["911"])
                        self.assertEqual([x["pk"] for x in redirected["captured"]["Tagged:"]], ["912"])
                        self.assertIn("/redirected/reels/", navigation)
                        self.assertIn("/redirected/tagged/", navigation)
                        self.assertTrue(any("Reels: redirected" in s for s in logs))
                        self.assertFalse(unexpected)
                        self.assertGreaterEqual(requests_seen.count("redirected"), 2)
                        redirected["captured"].close()
                        # Stop a live scan after records arrived; the
                        # connection and already verified entries survive.
                        future = pool.submit(archive.discover, api.WEB + "interrupt/posts/",
                                             logs.append, stop, bridge.CAPTURE_SOURCE)
                        wait_for(lambda: "interrupt" in requests_seen and
                                 "Indexed entries: 1" in helper.locator("#captureStatus").inner_text())
                        stop.set()
                        wait_for(future.done)
                        interrupted = future.result()["_instagram"]
                        self.assertEqual([x["pk"] for x in interrupted["captured"]["Posts:"]], ["811"])
                        self.assertEqual(worker.evaluate("leases.size"), 0)
                        stop.clear()
                        future = pool.submit(archive.discover, api.WEB + "interrupt/posts/",
                                             logs.append, stop, bridge.CAPTURE_SOURCE)
                        wait_for(lambda: helper.evaluate("connection?.capture?.state === 'recording'") and
                                 "Indexed entries: 1" in helper.locator("#captureStatus").inner_text())
                        owned = helper.evaluate("connection.workerId")
                        helper.evaluate("id => chrome.tabs.update(id, {active:true})", owned)
                        wait_for(future.done)
                        revoked = future.result()["_instagram"]
                        self.assertEqual([x["pk"] for x in revoked["captured"]["Posts:"]], ["811"])
                        self.assertTrue(revoked["incomplete"])
                        self.assertTrue(helper.evaluate("""async id => {
                            const tab = await chrome.tabs.get(id);
                            return tab.active && tab.url === "https://www.instagram.com/interrupt/";
                        }""", owned))
                        revoked["captured"].close()
                        wait_for(lambda: worker.evaluate("leases.size") == 0, 5)
                        foreground.bring_to_front()
                        wait_for(lambda: helper.evaluate("activations.length") >= 2, 5)
                        helper.evaluate("id => chrome.tabs.remove(id)", owned)
                        helper.evaluate("activations.length = 0")
                        future = pool.submit(archive.discover, api.WEB + "restricted/",
                                             logs.append, stop, bridge.CAPTURE_SOURCE)
                        wait_for(future.done)
                        with self.assertRaisesRegex(api.Intervention, "rejected"):
                            future.result()
                        self.assertNotIn("/restricted/reels/", navigation)
                        self.assertEqual(worker.evaluate("leases.size"), 0)
                        self.assertEqual(sum(bool(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s))
                                             for s in logs), 1)
                        # Deterministic disconnect/preparation interleaving.
                        self.assertTrue(helper.evaluate("""async () => {
                            const previous = connection;
                            const original = currentCaptureIdentity;
                            const c = {automatic:true, viewer:'9'};
                            let entered, resume;
                            const waiting = new Promise(resolve => entered = resolve);
                            currentCaptureIdentity = () => new Promise(resolve => {
                                resume = resolve; entered();
                            });
                            connection = c;
                            try {
                                const task = captureCommand(c, {path:'capture/prepare', viewer:'9',
                                    params:{job:'a'.repeat(32),kind:'Profile',value:'example',detail:''}});
                                await waiting;
                                c.closed = true; connection = null;
                                resume({viewer:'9', documentId:'fixture'});
                                const result = await task;
                                return result.error === 'tab' && !c.capture;
                            } finally {
                                currentCaptureIdentity = original; connection = previous;
                            }
                        }"""))
                        wait_for(lambda: worker.evaluate("workers.size") == 0, 10)
                        self.assertEqual(tab.url, api.WEB)
                        self.assertEqual(helper.evaluate("activations"), [])
                        self.assertEqual(foreground.locator("input").input_value(), "keep this text")
                        self.assertTrue(foreground.evaluate("!document.hidden"))
                        first["captured"].close()
                        second["captured"].close()
                        interrupted["captured"].close()

                        # Actual Chrome activation relinquishes the worker.
                        # It remains open and cannot be navigated or removed
                        # by the old connection after ownership is revoked.
                        taken = helper.evaluate("""async () => {
                            window.takeover = {automatic:true};
                            await ensureWorker(takeover);
                            const id = takeover.workerId;
                            const generation = takeover.workerGeneration;
                            await workerNavigate(takeover, generation, "https://www.instagram.com/");
                            return {id,generation};
                        }""")
                        wait_for(lambda: helper.evaluate("""async id => {
                            const tab = await chrome.tabs.get(id);
                            return tab.url === "https://www.instagram.com/" && tab.status === "complete";
                        }""", taken["id"]), 10)
                        helper.evaluate("id => chrome.tabs.update(id, {active:true})", taken["id"])
                        wait_for(lambda: helper.evaluate("takeover.workerId === null"), 10)
                        self.assertTrue(helper.evaluate("""async ({id,generation}) => {
                            try {
                                await workerNavigate(takeover, generation, "https://www.instagram.com/example/");
                                return false;
                            } catch {}
                            takeover.closed = true;
                            await disposeCapture(takeover);
                            const tab = await chrome.tabs.get(id);
                            return tab.active && tab.url === "https://www.instagram.com/";
                        }""", taken))
                        helper.evaluate("id => chrome.tabs.remove(id)", taken["id"])
                    finally:
                        stop.set()
                        bridge.disconnect()
            finally:
                context.close()



if __name__ == "__main__":
    unittest.main()
