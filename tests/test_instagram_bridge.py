"""Regression coverage for the explicitly paired Chrome metadata bridge."""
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

import instagram_api as api
import instagram_bridge as bridge

ORIGIN = "chrome-extension://" + "a" * 32
OTHER = "chrome-extension://" + "b" * 32


class Protocol(unittest.TestCase):
    def setUp(self):
        self.b = bridge.Bridge()
        self.addCleanup(self.b.close)
        self.base = f"http://127.0.0.1:{self.b.port}"
        self.token = self.b.pair_token

    def send(self, path, body=None, token=None, origin=ORIGIN, **headers):
        return requests.post(
            self.base + path, json={} if body is None else body,
            headers={"Origin": origin, "Authorization": "Bearer " + (token or self.token), **headers},
            timeout=18,
        )

    def pair(self):
        pair = self.send("/pair", {"protocol": bridge.PROTOCOL})
        self.assertEqual(pair.status_code, 200)
        self.token = pair.json()["token"]

    def test_pairing_origin_token_and_replay(self):
        self.assertEqual(self.send("/pair", origin="https://www.instagram.com").status_code, 403)
        self.assertEqual(self.send("/pair", token="wrong").status_code, 403)
        self.assertEqual(self.send("/pair", Host="example.test").status_code, 403)
        old = self.token
        self.pair()
        self.assertNotEqual(self.token, old)
        self.assertEqual(self.send("/pair", token=old).status_code, 403)
        self.assertEqual(self.send("/poll", token=old).status_code, 403)
        self.assertEqual(self.send("/disconnect", origin=OTHER).status_code, 403)
        self.assertEqual(self.send("/disconnect").status_code, 200)
        self.assertEqual(self.send("/poll").status_code, 403)

    def test_metadata_roundtrip_and_stale_response(self):
        self.pair()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.b.request, "feed/user/57/", False,
                                 {"count": 30, "max_id": None}, None, "9")
            cmd = self.send("/poll").json()["request"]
            self.assertEqual(cmd["params"], {"count": "30"})
            self.assertEqual(cmd["viewer"], "9")
            self.assertEqual(self.send("/result", {"id": "stale"}).status_code, 409)
            body = dict(id=cmd["id"], status=429, retry_after="45", json=True, data=[])
            self.assertEqual(self.send("/result", body).status_code, 200)
            self.assertEqual(result.result(timeout=3), (429, "45", [], True))
            self.assertEqual(self.send("/result", body).status_code, 200)
            # Even a modified duplicate cannot replace the accepted result.
            self.assertEqual(self.send("/result", dict(body, status=200)).status_code, 200)
            next_result = pool.submit(self.b.request, "document/identity", False, {}, None, "9")
            next_cmd = self.send("/poll").json()["request"]
            self.assertNotEqual(next_cmd["id"], cmd["id"])
            self.assertEqual(self.send("/result", body).status_code, 200)
            self.assertFalse(next_result.done())
            self.assertEqual(self.send("/result", dict(id=next_cmd["id"], status=200, json=True,
                                                       data={"viewer": "9"})).status_code, 200)
            self.assertEqual(next_result.result(timeout=3), (200, "", {"viewer": "9"}, True))

    def test_lost_poll_response_redelivers_same_command(self):
        self.pair()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.b.request, "capture/prepare", False, {"job": "fixture"}, None, "9")
            first = self.send("/poll").json()["request"]
            # The relay never received the first HTTP response.
            second = self.send("/poll").json()["request"]
            self.assertEqual(first, second)
            self.assertEqual(self.send("/result", dict(id=second["id"], status=200,
                                                       json=True, data={"state": "ready"})).status_code, 200)
            self.assertEqual(result.result(timeout=3), (200, "", {"state": "ready"}, True))

    def test_transport_timeout_distinguishes_delivery_phase(self):
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                if delivered:
                    # Use a fresh paired session after the previous timeout.
                    self.b.close()
                    self.b = bridge.Bridge()
                    self.addCleanup(self.b.close)
                    self.base = f"http://127.0.0.1:{self.b.port}"
                    self.token = self.b.pair_token
                self.pair()
                with patch.object(bridge, "CAPTURE_COMMAND_TIMEOUT", 1), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(self.b.request, "capture/status", False, {}, None, "9")
                    if delivered:
                        self.assertIsNotNone(self.send("/poll").json()["request"])
                    phase = "command delivered, no result" if delivered else "command not delivered"
                    with self.assertRaisesRegex(bridge.TransportLost, "capture/status.*" + phase):
                        future.result(timeout=3)
                self.assertIsNone(self.b.session)

    def test_opaque_redirect_preserves_unknown_status(self):
        self.pair()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.b.request, "document/identity", False, {}, None)
            cmd = self.send("/poll").json()["request"]
            self.assertEqual(self.send("/result", {
                "id": cmd["id"], "status": 0, "redirect": True, "json": False
            }).status_code, 200)
            self.assertEqual(result.result(timeout=3), (0, "", None, False))

    def test_cancel_retires_connection(self):
        self.pair()
        stop = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.b.request, "document/identity", False, {}, stop)
            cmd = self.send("/poll").json()["request"]
            stop.set()
            with self.assertRaises(bridge.PacingCancelled):
                result.result(timeout=3)
            self.assertEqual(self.send("/result", {"id": cmd["id"]}).status_code, 403)

    def test_allowlist(self):
        for path, post in [
            ("accounts/logout/", True), ("friendships/create/12/", True),
            ("https://other.test/", False), ("../accounts/current_user/", False),
            ("clips/user/", False), ("feed/reels_media/", True),
            ("accounts/current_user/", False), ("document/identity", True),
            ("web/search/topsearch/", False), ("document/profile", True),
        ]:
            with self.subTest(path=path, post=post):
                self.assertFalse(bridge.allowed(path, post))
                with self.assertRaises(bridge.BridgeError):
                    self.b.request(path, post, {}, None)
        self.assertTrue(bridge.allowed("clips/user/", True))
        self.assertTrue(bridge.allowed("feed/reels_media/", False))
        self.assertTrue(bridge.allowed("document/profile", False))
        self.assertTrue(bridge.allowed("capture/prepare", False))
        self.assertTrue(bridge.allowed("capture/status", False))
        self.assertFalse(bridge.allowed("capture/prepare", True))

    def test_stale_extension_rejected_before_connection(self):
        self.assertEqual(self.send("/pair", {"protocol": 1}).status_code, 409)
        self.assertIsNone(self.b.session)
        with self.assertRaisesRegex(bridge.BridgeError, "Reload the unpacked"):
            self.b.pair(lambda _: None, None)

    def test_pair_expiry_and_stop(self):
        self.b.pair_deadline = time.monotonic() - 1
        self.assertEqual(self.send("/pair").status_code, 403)
        with self.assertRaises(bridge.BridgeError):
            self.b.pair(lambda _: None, None)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(bridge.PacingCancelled):
            self.b.pair(lambda _: None, stop)


class Client(unittest.TestCase):
    def setUp(self):
        self.transport = Mock()
        self.transport.request.return_value = (200, "", {"source": "document", "viewer": "9"}, True)
        self.pacer = Mock()
        p = patch.object(api, "PACER", self.pacer)
        p.start()
        self.addCleanup(p.stop)
        with patch.object(bridge, "connect", return_value=self.transport), patch.object(api, "cookies") as cookies:
            self.c = api.Client(bridge.SOURCE, lambda _: None, None)
            cookies.assert_not_called()
        self.addCleanup(self.c.close)

    def test_account_and_metadata_routing(self):
        self.c.validate()
        self.assertEqual(self.c.viewer, "9")
        self.assertFalse(self.c.web.cookies)
        self.assertFalse(self.c.files.cookies)
        self.transport.request.side_effect = [
            (200, "", {"source": "document", "user": None, "reason": "different_page"}, True),
            (200, "", {"data": {"user": {"pk": "57", "username": "example"}}}, True),
        ]
        self.assertEqual(self.c.profile("example")["pk"], "57")
        self.transport.request.assert_called_with(
            "users/web_profile_info/", False, {"username": "example"}, None, "9"
        )
        self.assertEqual(self.pacer.wait.call_count, 1)
        self.assertEqual(self.transport.request.call_args_list[0].args,
                         ("document/identity", False, {}, None, ""))
        with self.assertRaises(api.Error):
            self.c.share(api.WEB + "share/p/ABC/")
        with self.assertRaises(api.Error):
            with self.c.request(api.WEB):
                pass

    def test_matching_private_document_profile(self):
        self.c.validate()
        user = {"pk": "57", "username": "example", "is_private": True, "followed_by_viewer": True}
        self.transport.request.return_value = (200, "", {"source": "document", "user": user}, True)
        self.assertEqual(self.c.profile("example"), user)
        self.transport.request.assert_called_with(
            "document/profile", False, {"username": "example"}, None, "9"
        )
        self.pacer.wait.assert_not_called()
        for follow in (False, None):
            user["followed_by_viewer"] = follow
            with self.assertRaisesRegex(api.Intervention, "does not establish access"):
                self.c.profile("example")
        self.pacer.wait.assert_not_called()

    def test_profile_unavailable_does_not_call_legacy_search(self):
        self.c.validate()
        self.transport.request.side_effect = [
            (200, "", {"source": "document", "user": None, "reason": "no_profile_data"}, True),
            (404, "", None, False),
        ]
        with self.assertRaisesRegex(api.Unavailable, "web_profile_info/.*HTTP 404.*exact target profile"):
            self.c.profile("example")
        self.assertEqual([call.args[0] for call in self.transport.request.call_args_list],
                         ["document/identity", "document/profile", "users/web_profile_info/"])

    def test_identity_fails_closed(self):
        for data in ({"viewer": "9"}, {"source": "document", "viewer": "0"},
                     {"source": "document", "viewer": 9}, {"source": "document", "viewer": "123x"}):
            self.transport.request.return_value = (200, "", data, True)
            with self.assertRaisesRegex(api.Intervention, "Could not establish"):
                self.c.validate()
            self.assertEqual(self.c.viewer, "")
        self.assertEqual(self.pacer.wait.call_count, 0)
        self.assertTrue(all(call.args[0] == "document/identity"
                            for call in self.transport.request.call_args_list))

    def test_rate_limit_and_non_json(self):
        for response, expected in [
            ((429, "45", [], True), "rate limit"),
            ((200, "", None, False), "non-JSON"),
            ((401, "", {}, True), "sign-in"),
        ]:
            self.transport.request.return_value = response
            with self.assertRaisesRegex(api.Intervention, expected):
                self.c.api("feed/reels_media/", reel_ids="57")
        self.pacer.record_response.assert_called()

    def test_diagnostics_distinguish_redirect_and_http_401(self):
        self.c.validate()
        self.transport.request.return_value = (0, "", None, False)
        with self.assertRaisesRegex(api.Intervention, r"users/web_profile_info/.*redirect.*status.*hidden") as exc:
            self.c.api("users/web_profile_info/", username="example")
        self.assertNotIn("401", str(exc.exception))
        self.pacer.record_response.assert_not_called()
        self.transport.request.return_value = (401, "", {"message": "login_required"}, True)
        with self.assertRaisesRegex(api.Intervention, r"users/web_profile_info/.*HTTP 401, JSON.*sign-in requirement"):
            self.c.api("users/web_profile_info/", username="example")
        self.assertEqual(self.c.viewer, "9")
        self.transport.request.return_value = (403, "", {"message": "private"}, True)
        with self.assertRaisesRegex(api.Error, r"feed/user/<id>/.*HTTP 403") as exc:
            self.c.api("feed/user/123456/", max_id="secret-cursor")
        self.assertNotIn("123456", str(exc.exception))
        self.assertNotIn("secret-cursor", str(exc.exception))


@unittest.skipUnless(os.environ.get("COPPERMINER_TEST_BROWSER") == "1",
                     "requires the Playwright Chromium test installation")
class BrowserIntegration(unittest.TestCase):
    def test_real_extension_on_synthetic_instagram_tab(self):
        # The extension runs in a real Chromium document. Every Instagram
        # response is synthetic; no credentials or real site traffic are used.
        from playwright.sync_api import sync_playwright

        bridge.disconnect()
        self.addCleanup(bridge.disconnect)
        extension = Path(__file__).resolve().parents[1] / "browser_extension"
        manifest = json.loads((extension / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("cookies", manifest["permissions"])
        self.assertNotIn("externally_connectable", manifest)
        logs = []
        calls = []
        redirect_metadata = False
        bootstrap_id = "9"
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
                    if path in ("/", "/example/"):
                        bootstrap = json.dumps({"define": [
                            ["PolarisViewer", [], {"id": bootstrap_id,
                              "data": {"id": bootstrap_id, "username": "viewer"}}, 270],
                            ["XIGSharedData", [], {"native": {"config": {"viewerId": bootstrap_id}}}, 271],
                            ["CurrentUserInitialData", [], {"IG_USER_EIMU": "123456"}, 272],
                            ["OtherProfile", [], {"id": "57"}, 1],
                        ], "result": {"xig_user_by_username": {
                            "pk": "57", "username": "example", "is_private": True,
                            "friendship_status": {"following": True},
                            "profile_pic_url": "https://test.cdninstagram.com/avatar.jpg",
                            "unrelated_token": "must-not-export"
                        }} if path == "/example/" else {}})
                        r.fulfill(status=200, content_type="text/html",
                                  body="<html><title>Synthetic Instagram</title><body>Fixture"
                                       '<script type="application/json">' + bootstrap + "</script></body></html>")
                        return
                    calls.append((path, r.request.method, r.request.all_headers()))
                    if path == "/api/v1/accounts/current_user/":
                        # The legacy account endpoint is unavailable even
                        # when the document is signed in.
                        r.fulfill(status=302, headers={"Location": api.WEB})
                        return
                    elif path in ("/api/v1/users/web_profile_info/", "/web/search/topsearch/"):
                        r.fulfill(status=404, content_type="text/html", body="Unavailable")
                        return
                    elif path == "/api/v1/highlights/57/highlights_tray/":
                        data = {"tray": [{"id": "highlight:11", "title": "Travel"}]}
                    elif path == "/api/v1/feed/user/57/":
                        data = {"items": [{"pk": "111", "code": "Bv",
                                           "media_type": 1,
                                           "user": {"pk": "57", "username": "example"},
                                           "image_versions2": {"candidates": [
                                               {"url": "https://test.cdninstagram.com/photo.jpg",
                                                "width": 64, "height": 64}
                                           ]}}],
                                "more_available": False}
                    elif path == "/api/v1/feed/reels_media/":
                        if redirect_metadata:
                            r.fulfill(status=302, headers={"Location": api.WEB})
                            return
                        data = {"status": "ok", "reels_media": []}
                    else:
                        r.fulfill(status=404, content_type="application/json", body="{}")
                        return
                    r.fulfill(status=200, content_type="application/json", body=json.dumps(data))
                context.route("https://www.instagram.com/**", route)
                context.add_cookies([
                    {"name": "sessionid", "value": "synthetic-only", "domain": ".instagram.com",
                     "path": "/", "secure": True, "httpOnly": True},
                    {"name": "ds_user_id", "value": "9", "domain": ".instagram.com", "path": "/", "secure": True},
                ])
                tab = context.new_page()
                tab.goto(api.WEB + "example/")
                worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
                extension_id = worker.url.split("/")[2]
                helper = context.new_page()
                helper.goto(f"chrome-extension://{extension_id}/connect.html")
                helper.bring_to_front()
                helper.locator("#tab option").first.wait_for(state="attached")
                self.assertEqual(helper.locator("#tab option").count(), 1)
                helper.locator("#tab").select_option(index=0)
                import instagram_archive as archive
                stop = threading.Event()
                with ThreadPoolExecutor(max_workers=1) as pool, patch.object(api, "PACER", Mock()):
                    future = pool.submit(archive.discover, api.WEB + "example/", logs.append, stop, bridge.SOURCE)
                    try:
                        deadline = time.monotonic() + 10
                        code = None
                        while time.monotonic() < deadline:
                            code = next((s for s in logs if re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s)), None)
                            if code:
                                break
                            helper.wait_for_timeout(50)
                        self.assertIsNotNone(code, logs)
                        helper.locator("#code").fill(code)
                        helper.locator("#connect").click()
                        # Observe the actual discovery result rather than an
                        # intermediate UI message on a browser animation frame.
                        # Keep pumping browser events for the routed responses.
                        deadline = time.monotonic() + 35
                        while not future.done() and time.monotonic() < deadline:
                            helper.wait_for_timeout(50)
                        status = helper.locator("#status").inner_text()
                        self.assertTrue(future.done(), f"Discovery did not complete; extension: {status}")
                        tree = future.result()
                        self.assertTrue(status.startswith("Connected"), status)
                        self.assertEqual(tree["name"], "@example")
                        self.assertIn("ig:Stories:", tree["_instagram"]["albums"])
                        self.assertEqual(tree["_instagram"]["user"], {"pk": "57", "username": "example"})
                        self.assertNotIn("/api/v1/users/web_profile_info/", [p for p, _, _ in calls])
                        self.assertNotIn("/web/search/topsearch/", [p for p, _, _ in calls])
                        # Exercise the actual archive worker, including a fresh
                        # document-based profile lookup at download time, a feed
                        # request and a separate CDN transfer without cookies.
                        import io
                        from PIL import Image
                        image = io.BytesIO()
                        Image.new("RGB", (64, 64)).save(image, format="JPEG")
                        payload = image.getvalue()

                        def cdn_request(session, method, url, **kwargs):
                            self.assertEqual(url, "https://test.cdninstagram.com/photo.jpg")
                            self.assertFalse(session.cookies)
                            response = requests.Response()
                            response.status_code = 200
                            response.headers["Content-Length"] = str(len(payload))
                            response._content = payload
                            response._content_consumed = True
                            return response

                        selected = [("Posts", "ig:Posts:", [])]
                        with tempfile.TemporaryDirectory() as output, patch.object(
                            api.PacedSession, "request", autospec=True, side_effect=cdn_request
                        ):
                            future = pool.submit(
                                archive.download, api.WEB + "example/", selected, output,
                                logs.append, tree["_instagram"], bridge.SOURCE,
                            )
                            deadline = time.monotonic() + 20
                            while not future.done() and time.monotonic() < deadline:
                                helper.wait_for_timeout(50)
                            future.result(timeout=1)
                            photos = list(Path(output).rglob("*.jpg"))
                            self.assertEqual(len(photos), 1)
                            self.assertEqual(photos[0].read_bytes(), payload)
                            self.assertNotIn("unrelated_token", json.dumps(tree))
                            self.assertIn("/api/v1/feed/user/57/", [p for p, _, _ in calls])
                            self.assertNotIn("/api/v1/users/web_profile_info/", [p for p, _, _ in calls])
                        # Verify the serialized profile is restricted to the
                        # required fields, and a private profile whose following
                        # flag becomes false cannot start a metadata request.
                        def read_profile():
                            with archive.job(bridge.SOURCE, logs.append, stop, False) as c:
                                return c.profile("example")
                        future = pool.submit(read_profile)
                        deadline = time.monotonic() + 15
                        while not future.done() and time.monotonic() < deadline:
                            helper.wait_for_timeout(50)
                        self.assertEqual(future.result(timeout=1), {
                            "pk": "57", "username": "example", "is_private": True,
                            "followed_by_viewer": True,
                            "profile_pic_url": "https://test.cdninstagram.com/avatar.jpg",
                        })
                        # Change only the synthetic fixture's authorization flag.
                        # No real Instagram page or account is modified.
                        tab.evaluate("""() => {
                            const script = document.querySelector('script[type="application/json"]');
                            const data = JSON.parse(script.textContent);
                            data.result.xig_user_by_username.friendship_status.following = false;
                            script.textContent = JSON.stringify(data);
                        }""")
                        count = len(calls)
                        future = pool.submit(read_profile)
                        deadline = time.monotonic() + 15
                        while not future.done() and time.monotonic() < deadline:
                            helper.wait_for_timeout(50)
                        with self.assertRaisesRegex(api.Intervention, "does not establish access"):
                            future.result(timeout=1)
                        self.assertEqual(len(calls), count)
                        tab.evaluate("""() => {
                            const script = document.querySelector('script[type="application/json"]');
                            const data = JSON.parse(script.textContent);
                            data.result.xig_user_by_username.friendship_status.following = true;
                            script.textContent = JSON.stringify(data);
                        }""")
                        # New client uses the same browser connection without
                        # sending a new pairing code or exporting cookies.
                        def stories():
                            with archive.job(bridge.SOURCE, logs.append, stop, False) as c:
                                return c.stories("57"), bool(c.web.cookies)
                        future = pool.submit(stories)
                        deadline = time.monotonic() + 15
                        while not future.done() and time.monotonic() < deadline:
                            helper.wait_for_timeout(50)
                        self.assertEqual(future.result(timeout=1), ([], False))
                        self.assertEqual(sum(bool(re.fullmatch(r"\d+:[A-Za-z0-9_-]{32}", s)) for s in logs), 1)
                        self.assertTrue(calls)
                        self.assertTrue(all("sessionid=synthetic-only" in h.get("cookie", "") for _, _, h in calls))
                        self.assertNotIn("synthetic-only", "\n".join(logs))
                        self.assertNotIn("/api/v1/accounts/current_user/", [p for p, _, _ in calls])
                        redirect_metadata = True
                        future = pool.submit(stories)
                        deadline = time.monotonic() + 15
                        while not future.done() and time.monotonic() < deadline:
                            helper.wait_for_timeout(50)
                        with self.assertRaisesRegex(api.Intervention, "redirect.*status.*hidden") as exc:
                            future.result(timeout=1)
                        self.assertNotIn("401", str(exc.exception))
                        self.assertNotIn("/accounts/login/", [p for p, _, _ in calls])
                        redirect_metadata = False
                        # A stale/mismatched cookie cannot validate a
                        # different account or trigger a metadata request.
                        context.add_cookies([{
                            "name": "ds_user_id", "value": "8", "domain": ".instagram.com",
                            "path": "/", "secure": True,
                        }])
                        count = len(calls)
                        future = pool.submit(stories)
                        deadline = time.monotonic() + 15
                        while not future.done() and time.monotonic() < deadline:
                            helper.wait_for_timeout(50)
                        with self.assertRaisesRegex(api.Intervention, "No matching signed-in account"):
                            future.result(timeout=1)
                        self.assertEqual(len(calls), count)
                    finally:
                        stop.set()
                        bridge.disconnect()
            finally:
                context.close()


if __name__ == "__main__":
    unittest.main()
