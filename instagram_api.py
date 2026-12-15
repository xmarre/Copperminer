"""Instagram web transport. Only the fixed web origin receives imported cookies."""

import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import time
import warnings
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
import instagram_bridge
from bs4 import BeautifulSoup

from request_pacing import (
    HostRequestPacer,
    PacedSession,
    PacingCancelled,
    retry_after_seconds,
)

WEB = "https://www.instagram.com/"
PACER = HostRequestPacer()
PACER.set_host_min_interval(WEB, 3)
NAV = {
    "Accept": "text/html",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
}
APP = {
    "X-IG-App-ID": "936619743392459",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": WEB,
}
TIMELINE = "polaris_ordered_timeline_connection"


class Error(RuntimeError):
    """Only fixed, non-sensitive messages may cross the worker boundary."""


class Intervention(Error):
    pass


class CaptureTransportLost(Intervention):
    """Explicit reconnection can resume an existing verified capture plan."""


class Unavailable(Error):
    pass


class Expired(Error):
    pass


def check(stop):
    if stop and stop.is_set():
        raise PacingCancelled("Instagram stopped.")


def cdn(url):
    p = urlsplit(url)
    return (
        p.scheme == "https"
        and not p.username
        and not p.password
        and p.port in (None, 443)
        and (p.hostname or "").endswith((".cdninstagram.com", ".fbcdn.net"))
    )


def normalize(url):
    url = url.strip()
    return url if "://" in url else "https://" + url


def matches(url):
    try:
        p = urlsplit(normalize(url))
        return p.hostname in {
            "instagram.com",
            "www.instagram.com",
            "m.instagram.com",
            "instagr.am",
            "www.instagr.am",
        } or cdn(normalize(url))
    except ValueError:
        return False


def parse(url):
    url = normalize(url)
    p = urlsplit(url)
    if (
        not matches(url)
        or p.scheme not in ("https", "http")
        or p.username
        or p.port not in (None, 443)
    ):
        raise Error("Invalid Instagram origin.")
    if cdn(url):
        return "Direct", url, ""
    path = p.path.strip("/")
    for pattern, kind in [
        (r"share/(?:p/|reel/|stories/)?([\w-]+)", "Share"),
        (r"stories/highlights/(\d+)", "Highlights"),
        (r"stories/([\w.]+)(?:/(\d+))?", "Stories"),
        (r"(?:[\w.]+/)?(?:p|reels?|tv)/([\w-]+)(?:/embed)?", "Post"),
        (r"(?:_u/)?([\w.]{1,30})(?:/(reels|tagged|posts))?", "Profile"),
    ]:
        match = re.fullmatch(pattern, path, re.ASCII)
        if match:
            name, detail = (match.groups() + ("",))[:2]
            if name in (".", "..") or (
                kind == "Profile"
                and name.lower()
                in {
                    "explore",
                    "accounts",
                    "direct",
                    "reels",
                    "stories",
                    "p",
                    "share",
                    "reel",
                    "tv",
                }
            ):
                break
            return kind, name, detail or ""
    raise Error(
        "Unsupported Instagram link. Paste a profile, post, reel, story or highlight."
    )


def pk(item):
    value = str(item.get("pk") or item.get("id") or "").split("_")[0]
    if not re.fullmatch("[0-9]{1,30}", value):
        raise Error("Missing Instagram numeric identifier.")
    return value


def sequence(obj, key):
    if not isinstance(obj, dict) or not isinstance(obj.get(key), list):
        raise Error("Incomplete Instagram collection response.")
    return obj[key]


def browser_login(log, stop):
    """Use a dedicated local browser profile. The user completes sign-in in Chrome or Edge."""
    from playwright.sync_api import Error as BrowserError
    from playwright.sync_api import sync_playwright

    home = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    folder = home / "Copperminer" / "instagram-browser"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sync_playwright() as driver:
        for channel in ("chrome", "msedge"):
            try:
                context = driver.chromium.launch_persistent_context(
                    str(folder / channel),
                    channel=channel,
                    headless=False,
                    accept_downloads=False,
                )
                break
            except BrowserError:
                check(stop)
        else:
            raise Intervention(
                "Cannot start the dedicated Instagram profile. Check Chrome or Edge and close any open Copperminer sign-in window."
            )
        try:
            check(stop)
            page = context.pages[0] if context.pages else context.new_page()
            log(
                "Complete Instagram sign-in and verification in the browser. Use Stop to cancel."
            )
            check(stop)
            page.goto(WEB, wait_until="domcontentloaded")
            while not page.is_closed():
                check(stop)
                if urlsplit(page.url).hostname == "www.instagram.com" and not any(
                    part in urlsplit(page.url).path
                    for part in (
                        "/challenge/",
                        "/accounts/login",
                        "/checkpoint/",
                        "/two_factor/",
                    )
                ):
                    values = {
                        c["name"]: c["value"]
                        for c in context.cookies([WEB])
                        if c["name"] in COOKIE_NAMES
                    }
                    if all(values.get(k) for k in REQUIRED):
                        return values
                page.wait_for_timeout(500)
            raise Intervention("Instagram sign-in window closed.")
        finally:
            context.close()


REQUIRED = ("sessionid", "csrftoken", "ds_user_id")
COOKIE_NAMES = {*REQUIRED, "mid", "ig_did", "rur", "datr"}


def cookies(source, log=None, stop=None):
    if not source:
        return {}
    try:
        if source == "browser login":
            return browser_login(log, stop)
        if source in ("chrome", "firefox", "edge"):
            import browser_cookie3

            jar = getattr(browser_cookie3, source)(domain_name="instagram.com")
        else:
            jar = http.cookiejar.MozillaCookieJar(source)
            # MozillaCookieJar can include a malformed input line in a warning.
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                jar.load(ignore_discard=True)
        values = {}
        for c in jar:
            if (
                c.domain.lstrip(".") in ("instagram.com", "www.instagram.com")
                and not c.is_expired()
                and c.name in COOKIE_NAMES
            ):
                if c.name in values and values[c.name] != c.value:
                    raise ValueError
                values[c.name] = c.value
    except (PacingCancelled, Intervention):
        raise
    except Exception:
        raise Intervention(
            "Cannot import one Instagram account. Use Existing Chrome session or a Netscape cookie file."
        ) from None
    if (
        not all(values.get(k) for k in ("sessionid", "csrftoken", "ds_user_id"))
        or not values["ds_user_id"].isdigit()
    ):
        raise Intervention(
            "Instagram cookies missing or expired. Sign in again and reimport."
        )
    return values


def embedded(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("xig_user_by_username", "xig_polaris_media") and isinstance(
                value, dict
            ):
                yield key, value
            elif isinstance(value, (list, dict)):
                yield from embedded(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from embedded(value)


def classify(response, data=None, media=False, browser=False):
    status = response.status_code
    location = response.headers.get("Location", "").lower()
    data = data or {}
    message = (
        str(data.get("message", "")).lower()
        + " "
        + location
        + " "
        + str(data.get("error_type", ""))
    )
    if status == 429 or any(
        s in message
        for s in ("please wait", "rate_limit", "feedback_required", "try again later")
    ):
        delay = retry_after_seconds(response.headers.get("Retry-After"))
        hint = f" Retry after {delay:g} seconds." if delay is not None else ""
        raise Intervention(("CDN" if media else "Instagram") + " rate limit." + hint)
    if media and status in (401, 403, 404, 410):
        raise Expired("Media URL expired or access denied.")
    if (
        any(s in message for s in ("challenge", "checkpoint", "two_factor", "consent"))
        or data.get("two_factor_required")
        or data.get("challenge")
        or data.get("checkpoint_url")
        or data.get("challenge_url")
    ):
        raise Intervention(
            "Complete Instagram verification in the selected browser tab."
            if browser else
            "Complete Instagram verification in your browser and reimport cookies."
        )
    if status == 401 or "login" in message or location == WEB:
        if browser:
            raise Intervention(
                "Instagram rejected the API request with a sign-in requirement; "
                "this does not establish that the browser session has expired."
            )
        raise Intervention("Instagram sign-in required or session expired.")
    if status == 403 or "not authorized" in message or "private" in message:
        raise Error("Instagram access denied. Check account permissions.")
    if status in (404, 410):
        raise Unavailable("Instagram content unavailable or removed.")
    if status != 200 or data.get("status") == "fail" or data.get("errors"):
        raise Error(f"Instagram request failed (HTTP {status}).")


class Client:
    def __init__(self, source, log, stop, polite=False):
        self.transfer_seconds = self.verify_seconds = 0.0
        self.abort_capture = False
        self.bridge = None
        self.capture_mode = source == instagram_bridge.CAPTURE_SOURCE
        if self.capture_mode or source == instagram_bridge.SOURCE:
            try:
                self.bridge = instagram_bridge.connect(log, stop)
            except instagram_bridge.TransportLost as exc:
                raise (CaptureTransportLost if self.capture_mode else Intervention)(str(exc)) from None
            except instagram_bridge.BridgeError as exc:
                raise Intervention(str(exc)) from None
            values = {}
        else:
            values = cookies(source, log, stop)
        self.log, self.stop, self.polite = log, stop, polite
        self.web, self.files = PacedSession(), PacedSession()
        for session in (self.web, self.files):
            session.pacer = PACER
            session.headers["User-Agent"] = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
            )
        self.viewer = values.get("ds_user_id", "")
        self.scope = hashlib.sha256(self.viewer.encode()).hexdigest()[:20]
        for k, v in values.items():
            self.web.cookies.set(k, v, domain=".instagram.com", secure=True)
        self.tokens = None

    def close(self):
        if getattr(self, "_release_capture", False):
            try:
                self.bridge.request("capture/release", False, {}, None, self.viewer)
            except instagram_bridge.BridgeError:
                instagram_bridge.disconnect()
        for session in (self.web, self.files):
            session.cookies.clear()
            session.close()

    def validate(self):
        if self.bridge is not None:
            self.log("Checking the account identity in the selected Chrome document.")
            try:
                status, _, data, is_json = self.bridge.request(
                    "document/identity", False, {}, self.stop, ""
                )
            except instagram_bridge.TransportLost as exc:
                raise (CaptureTransportLost if self.capture_mode else Intervention)(
                    f"Instagram browser identity: {exc}"
                ) from None
            except instagram_bridge.BridgeError as exc:
                raise Intervention(f"Instagram browser identity: {exc}") from None
            if (status != 200 or not is_json or not isinstance(data, dict)
                    or data.get("source") != "document"
                    or not isinstance(data.get("viewer"), str)
                    or not re.fullmatch(r"[1-9][0-9]{0,29}", data["viewer"])):
                raise Intervention(
                    "Could not establish the signed-in account from the selected Chrome document. "
                    "Reload the unpacked Copperminer extension and select an already signed-in Instagram tab."
                )
            self.viewer = data["viewer"]
            self.automatic_capture = data.get("automatic") is True
            self.capture_visible = data.get("visible") is True
            self.scope = hashlib.sha256(self.viewer.encode()).hexdigest()[:20]
            self.log("Instagram document account identified through regular Chrome. "
                     "Instagram still decides access for each metadata request.")
            return
        if self.viewer:
            try:
                data = self.api("accounts/current_user/", edit="true")
            except Unavailable:
                with self.request(WEB, headers=NAV) as response:
                    html = response.text
                # Only accept a signed-in home page with a matching viewer.
                if '"DTSGInitialData"' not in html or not re.search(
                    r'"(?:viewerId|viewer_id|IG_USER_ID)":"?'
                    + re.escape(self.viewer)
                    + r'(?=["},])',
                    html,
                ):
                    raise Intervention(
                        "Instagram could not validate the current account."
                    )
                data = {"user": {"pk": self.viewer}}
            if not data.get("user") or pk(data["user"]) != self.viewer:
                raise Intervention(
                    "Cannot validate Instagram session. Reimport cookies."
                )
            self.log("Instagram session verified.")

    @contextmanager
    def request(
        self, url, *, media=False, form=None, headers=None, redirect=False, params=None
    ):
        if not (cdn(url) if media else url.startswith(WEB)):
            raise Error("Untrusted Instagram destination.")
        if self.bridge is not None and not media:
            raise Error("Browser connection only supports Instagram metadata API operations.")
        session = self.files if media else self.web
        for attempt in range(3):
            check(self.stop)
            try:
                with session.polite_mode(self.polite):
                    r = session.request(
                        "POST" if form else "GET",
                        url,
                        data=form,
                        headers=headers,
                        params=params,
                        timeout=(10, 30),
                        stream=media,
                        allow_redirects=False,
                        _pacing_stop_event=self.stop,
                    )
            except PacingCancelled:
                raise
            except requests.RequestException:
                if attempt == 2:
                    raise Error("Instagram connection failed.") from None
            else:
                if r.status_code not in (500, 502, 503, 504) or attempt == 2:
                    with r:
                        if not (redirect and r.is_redirect) and (
                            media or not headers or headers == NAV or r.is_redirect
                        ):
                            classify(r, media=media)
                        yield r
                    return
                r.close()
            self.log(f"Transient Instagram connection error. Retry {attempt + 1}/2.")

    def browser_api(self, path, post, params):
        if self.capture_mode:
            raise Error("Browser capture cannot issue Instagram metadata requests.")
        if not instagram_bridge.allowed(path, post):
            raise Error("This operation is not supported by the browser connection.")
        url = WEB + "api/v1/" + path
        # Only the allowlisted operation name, never query values, identifiers
        # or response contents, may appear in diagnostic messages.
        operation = re.sub(r"[0-9]+", "<id>", path)
        for attempt in range(3):
            PACER.wait(url, stop_event=self.stop, polite=self.polite)
            try:
                status, retry, data, is_json = self.bridge.request(
                    path, post, params, self.stop, self.viewer
                )
            except instagram_bridge.BridgeError as exc:
                raise Intervention(f"Instagram browser request {operation}: {exc}") from None
            if status == 0:
                raise Intervention(
                    f"Instagram browser request {operation}: redirect (HTTP status and "
                    "destination hidden by the browser). Check the selected Instagram "
                    "tab for access or verification requirements."
                )
            response = requests.Response()
            response.status_code = status
            if retry:
                response.headers["Retry-After"] = retry
            PACER.record_response(url, status, response.headers)
            if status in (500, 502, 503, 504) and attempt < 2:
                self.log(f"Transient Instagram connection error. Retry {attempt + 1}/2.")
                continue
            kind = "JSON" if is_json else "non-JSON"
            try:
                classify(response, data if isinstance(data, dict) and is_json else None,
                         browser=True)
                if not is_json:
                    raise Intervention(
                        "Instagram returned a non-JSON response. Check the selected Chrome tab."
                    )
                if not isinstance(data, dict):
                    raise Error("Invalid Instagram response.")
            except Error as exc:
                raise type(exc)(
                    f"Instagram browser request {operation} (HTTP {status}, {kind}): {exc}"
                ) from None
            return data

    def api(self, path, post=False, **params):
        if self.bridge is not None:
            return self.browser_api(path, post, params)
        headers = dict(APP)
        csrf = self.web.cookies.get_dict().get("csrftoken")
        if csrf:
            headers["X-CSRFToken"] = csrf
        if path == "web/search/topsearch/":
            url = WEB + path
        elif path == "graphql":
            url = WEB + "api/graphql"
            headers["X-FB-LSD"] = params["lsd"]
        else:
            url = WEB + "api/v1/" + path
        with self.request(
            url, headers=headers, **({"form": params} if post else {"params": params})
        ) as r:
            try:
                data = r.json()
            except ValueError:
                classify(r)
                if path == "graphql" and not self.viewer:
                    raise Intervention(
                        f"Public Instagram pagination returned a non-JSON response (HTTP {r.status_code}). "
                        "Profile history is incomplete. Resolve any access requirements in Chrome, "
                        "select Browser capture and run Discover Galleries again."
                    ) from None
                raise Intervention(
                    "Instagram returned a non-JSON response. Check sign-in and verification."
                ) from None
            if not isinstance(data, dict):
                classify(r)
                raise Error("Invalid Instagram response.")
            classify(r, data)
            return data

    def share(self, url):
        if self.bridge is not None:
            raise Error("Open the share link in regular Chrome and paste the resulting Instagram URL.")
        url = WEB + urlsplit(normalize(url)).path.lstrip("/")
        for _ in range(4):
            with self.request(url, headers=NAV, redirect=True) as r:
                if not r.is_redirect:
                    break
                dest = urljoin(url, r.headers["Location"])
                if not matches(dest) or cdn(dest):
                    break
                if "/accounts/" in dest or "/challenge/" in dest:
                    classify(r)
                if parse(dest)[0] != "Share":
                    return dest
                url = WEB + urlsplit(dest).path.lstrip("/")
        raise Error("Share link unresolved. Paste the destination URL.")

    def page(self, path, key):
        with self.request(WEB + path, headers=NAV) as r:
            html = r.text
        result = {}
        for script in BeautifulSoup(html, "html.parser").select(
            'script[type="application/json"]'
        ):
            check(self.stop)
            try:
                content = json.loads(script.string or "")
            except ValueError:
                continue
            for name, obj in embedded(content):
                if name == key:
                    result.update(obj)
        if not result:
            raise Intervention(
                "No embedded Instagram data. Check sign-in, availability and access."
            )
        return result

    def capture(self, kind, value, detail):
        """Wait for browser capture using the connection's navigation consent."""
        if not self.capture_mode or not self.viewer:
            raise Error("Browser capture requires an identified Chrome account.")
        if kind not in ("Profile", "Post", "Stories", "Highlights"):
            raise Error("Open a profile, post, story or highlight in Chrome before capture.")
        from instagram_capture_index import CaptureIndex
        index = CaptureIndex()
        job_id = secrets.token_hex(16)
        retain_connection = False
        handed_off = False
        try:
            def command(path, params):
                try:
                    status, _, data, is_json = self.bridge.request(
                        path, False, dict(params, job=job_id), self.stop, self.viewer
                    )
                except instagram_bridge.TransportLost as exc:
                    raise CaptureTransportLost(str(exc)) from None
                except instagram_bridge.BridgeError as exc:
                    raise Intervention(str(exc)) from None
                if status != 200 or not is_json or not isinstance(data, dict):
                    raise Error("Invalid browser capture response. Reload the extension.")
                return data

            result = command("capture/prepare", {"kind": kind, "value": value, "detail": detail})
            if result.get("state") != "ready":
                if result.get("reason") == "rejected":
                    raise Intervention("Instagram rejected a metadata request. Capture stopped.")
                if result.get("reason") == "limit":
                    raise Intervention("Browser capture reached its response limit.")
                raise Intervention("Select the exact target in Chrome before starting capture.")
            automatic = result.get("automatic") is True
            if automatic:
                if kind != "Post":
                    self.log("Automatic browser capture started in a separate capture window."
                             if result.get("visible") is True else
                             "Automatic browser capture started in an inactive tab. Keep the connected Chrome tab open.")
            else:
                self.log("Manual capture: click Start capture, browse the target, then Finish capture. "
                         "Enable automatic navigation when connecting to avoid these steps.")
            # No total-history size/time cap. Require real progress, not
            # merely recurring responses. A manual capture has its own
            # explicit bounded consent interval.
            deadline = time.monotonic() + (180 if automatic else 900)
            indexed = 0
            last_category = ""
            state = "ready"
            progress = None
            last_report = 0.0
            while time.monotonic() < deadline:
                check(self.stop)
                if self.abort_capture:
                    raise PacingCancelled("Archive writer stopped.")
                result = command("capture/status", {"indexed": indexed})
                new_state = result.get("state")
                if new_state in ("recording", "finishing", "finished"):
                    records = result.get("records", [])
                    if (not isinstance(records, list) or len(records) > 5000 or
                            (records and result.get("viewer") != self.viewer)):
                        raise Error("Invalid browser capture batch.")
                    inserted = index.add(records) if records else 0
                    indexed += inserted
                    category = result.get("category", "")
                    if automatic and (inserted or category != last_category or new_state != state):
                        deadline = time.monotonic() + 180
                        last_category = category
                if new_state in ("finished", "failed"):
                    stats = result.get("stats")
                    fields = ("responses", "bodies", "roots", "bootstrap", "candidates", "normalized")
                    if isinstance(stats, dict):
                        fields += tuple(k for k in ("attachments", "navigations", "navigationMs",
                                                    "settleMs", "parseMs", "leaseRecoveries",
                                                    "scrollProbes", "taggedUnmatched", "guardPending",
                                                    "parkingMs", "focusEmulation") if k in stats)
                    if isinstance(stats, dict) and all(type(stats.get(key)) is int and
                            0 <= stats[key] <= 10**9 for key in fields):
                        self.log("Capture diagnostics: " + ", ".join(
                            f"{key}={stats[key]}" for key in fields))
                if new_state == "finished":
                    retain_connection = True
                    if automatic and kind == "Post":
                        self._release_capture = True
                    result.pop("records", None)
                    result["index"] = index
                    handed_off = True
                    return result
                if new_state == "failed":
                    reason = result.get("reason")
                    # An ordinary empty result is not an account or
                    # transport failure. Keep the consent session so another
                    # profile can be tried without pairing again.
                    retain_connection = automatic and reason in ("empty", "cancelled")
                    messages = {
                        "worker": "Background tab closed or selected. Capture stopped.",
                        "scope": "The selected tab left the capture target.",
                        "account": "Chrome account identity changed or could not be verified.",
                        "limit": "Capture reached its response or memory limit.",
                        "conflict": "Instagram returned conflicting detail metadata. Capture stopped.",
                        "debugger": "Chrome lost the capture debugger or its lease. Reconnect and try again.",
                        "debugger-cancelled": "Chrome debugging was cancelled. Capture stopped.",
                        "network-busy": "Browser metadata requests did not settle. Capture stopped without starting another page.",
                        "empty": "No supported media metadata was captured from the target.",
                        "navigation": "Instagram did not finish loading the requested page. Check the selected tab.",
                        "cancelled": "Browser capture cancelled.",
                        "rejected": "Instagram rejected a metadata request during capture. Capture stopped; resolve access or rate-limit requirements in Chrome.",
                    }
                    message = messages.get(reason, "Browser capture failed. Reconnect and try again.")
                    stage, detached = result.get("stage"), result.get("detachReason")
                    if stage in ("prepare", "lease-drain", "lease-probe", "lease-transfer", "attach",
                                 "page-enable", "frame-tree", "network-enable", "recording", "lease-park"):
                        message += f" Capture stage: {stage}."
                    if detached in ("target_closed", "canceled_by_user", "unknown"):
                        message += f" Debugger detach: {detached}."
                    if automatic and reason == "empty":
                        raise Unavailable(message)
                    raise Intervention(message)
                if new_state not in ("ready", "recording", "finishing"):
                    raise Error("Invalid browser capture state.")
                if new_state != state and new_state == "recording" and (not automatic or kind != "Post"):
                    self.log("Browser capture running." if automatic else
                             "Browser capture running. Browse the target in Chrome; finish in the extension.")
                category = result.get("category")
                if (automatic and kind != "Post" and new_state == "recording" and
                        category in ("Posts", "Reels", "Tagged", "Stories", "Highlights")):
                    now = time.monotonic()
                    if progress is None or progress[0] != category or now - last_report >= 10:
                        count = sum(n for handle, n in index.counts().items()
                                    if handle.startswith(category + ":"))
                        if progress != (category, count):
                            self.log(f"Browser capture · {category} · {count} entries collected")
                        progress, last_report = (category, count), now
                state = new_state
                interval = 0.2 if automatic and kind == "Post" else 0.7
                if self.stop is not None:
                    self.stop.wait(interval)
                else:
                    time.sleep(interval)
            self.log("Browser capture stopped after a period without progress.")
            raise PacingCancelled("Browser capture stopped after a period without progress.")
        except PacingCancelled:
            try:
                status, _, data, is_json = self.bridge.request(
                    "capture/cancel", False, {"job": job_id}, None, self.viewer
                )
                retain_connection = (status == 200 and is_json and isinstance(data, dict)
                                     and data.get("state") in ("cancelled", "finished"))
                if retain_connection and data.get("state") == "finished":
                    records = data.get("records")
                    if (data.get("viewer") != self.viewer or not isinstance(records, list)
                            or len(records) > 5000):
                        retain_connection = False
                        raise Error("Invalid cancelled capture result.")
                    index.add(records)
                    data.pop("records", None)
                    data["index"] = index
                    self.log("Capture stopped. Retaining verified entries from the interrupted scan.")
                    handed_off = True
                    return data
            except instagram_bridge.BridgeError:
                pass
            raise
        finally:
            if not handed_off:
                index.close()
            if not retain_connection:
                # The extension detaches when its next local poll fails.
                instagram_bridge.disconnect()

    def browser_profile(self, name):
        """Read a matching profile from the authorized, selected document."""
        try:
            status, _, data, is_json = self.bridge.request(
                "document/profile", False, {"username": name}, self.stop, self.viewer
            )
        except instagram_bridge.BridgeError as exc:
            raise Intervention(f"Instagram browser profile: {exc}") from None
        if status != 200 or not is_json or not isinstance(data, dict):
            raise Error("Invalid browser profile response. Reload the Copperminer extension.")
        if data.get("source") != "document":
            raise Error("Invalid browser profile source.")
        user = data.get("user")
        if user is None:
            reason = data.get("reason")
            if reason not in ("different_page", "no_profile_data"):
                raise Error("Invalid browser profile response.")
            return None
        if (not isinstance(user, dict)
                or str(user.get("username", "")).lower() != name.lower()
                or type(user.get("is_private")) is not bool):
            raise Error("Invalid profile metadata in the selected Instagram document.")
        uid = pk(user)
        if user["is_private"] and uid != self.viewer and user.get("followed_by_viewer") is not True:
            raise Intervention(
                "The selected Instagram document does not establish access to this private profile. "
                "Open the profile in the signed-in Chrome tab and verify that its posts are accessible."
            )
        self.log("Instagram profile identified from the selected Chrome document.")
        return user

    def profile(self, name):
        if self.bridge is not None:
            user = self.browser_profile(name)
            if user is None:
                self.log("Matching profile metadata not found in the selected document; checking Instagram's profile API.")
                try:
                    data = self.api("users/web_profile_info/", username=name)
                except Unavailable as exc:
                    raise Unavailable(
                        f"{exc} Open the exact target profile in regular Chrome, reload that page "
                        "and reconnect the extension. The legacy search fallback is not used in browser mode."
                    ) from None
                details = data.get("data")
                user = details.get("user") if isinstance(details, dict) else None
                if not isinstance(user, dict) or not user:
                    raise Unavailable(
                        "Instagram profile API returned no user. Open the exact target profile "
                        "in regular Chrome, reload that page and reconnect the extension."
                    )
        elif self.viewer:
            try:
                user = (
                    self.api("users/web_profile_info/", username=name).get("data") or {}
                ).get("user")
            except Unavailable:
                user = None
            if not user:
                results = sequence(
                    self.api("web/search/topsearch/", query=name), "users"
                )
                user = next(
                    (
                        r["user"]
                        for r in results
                        if r["user"]["username"].lower() == name.lower()
                    ),
                    None,
                )
        else:
            user = self.page(name.lower() + "/", "xig_user_by_username")
        if not user or str(user.get("username", "")).lower() != name.lower():
            raise Error("Instagram profile unavailable or changed.")
        pk(user)
        return user

    def post(self, code):
        if not re.fullmatch("[A-Za-z0-9_-]+", code):
            raise Error("Invalid post code.")
        if self.viewer:
            number = 0
            for c in code[: len(code) - 28 if len(code) > 28 else len(code)]:
                number = (
                    64 * number
                    + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_".index(
                        c
                    )
                )
            items = sequence(self.api(f"media/{number}/info/"), "items")
            if not items or pk(items[0]) != str(number):
                raise Error("Post unavailable.")
            return items[0]
        obj = self.page(f"p/{code}/", "xig_polaris_media")
        item = obj.get("if_not_gated_logged_out")
        if not item:
            raise Intervention("Sign in to access this Instagram post.")
        if item.get("code") != code:
            raise Error("Unexpected Instagram post.")
        return item

    def connection(self, user, cursor):
        if not cursor:
            return user.get(TIMELINE)
        if not self.tokens:
            with self.request(WEB, headers=NAV) as r:
                html = r.text
            lsd = re.search(r'"LSD",\[\],\{[^{}]*"token":"([^"]+)"', html)
            av = re.search(r'"IG_USER_EIMU":"?(\d+)', html)
            if not (lsd and av):
                raise Intervention(
                    "Public Instagram pagination metadata unavailable. Profile history is incomplete. "
                    "Select Browser capture with a signed-in Chrome account and run Discover Galleries again."
                )
            self.tokens = dict(lsd=lsd[1], av=av[1])
        variables = {
            "id": user["id"],
            "after": cursor,
            "first": 12,
            "before": None,
            "last": None,
            "__relay_internal__pv__PolarisSEOIsCrawlerrelayprovider": False,
        }
        result = self.api(
            "graphql",
            True,
            doc_id="28904005159232689",
            server_timestamps="true",
            variables=json.dumps(variables),
            **self.tokens,
        )
        return result["data"]["node"][TIMELINE]

    def pages(self, user, category):
        uid = pk(user)
        cursor = None
        seen = set()
        while True:
            check(self.stop)
            self.log(f"{category} · page {len(seen) + 1}")
            if not self.viewer:
                if category != "Posts":
                    raise Error(f"Sign in to retrieve {category}.")
                data = self.connection(user, cursor)
                items = [e["node"] for e in sequence(data, "edges")]
                page = data["page_info"]
                more, nxt = page.get("has_next_page"), page.get("end_cursor")
            elif category == "Reels":
                data = self.api(
                    "clips/user/",
                    True,
                    target_user_id=uid,
                    page_size=30,
                    include_feed_video="true",
                    max_id=cursor,
                )
                items = [i["media"] for i in sequence(data, "items")]
                page = data["paging_info"]
                more, nxt = page.get("more_available"), page.get("max_id")
            else:
                path = (
                    f"feed/user/{uid}/"
                    if category == "Posts"
                    else f"usertags/{uid}/feed/"
                )
                data = self.api(path, count=30, max_id=cursor)
                items = sequence(data, "items")
                more, nxt = data.get("more_available"), data.get("next_max_id")
            if not isinstance(more, bool) or (
                more and (not items or not nxt or str(nxt) in seen)
            ):
                raise Error(
                    "Incomplete or cyclic Instagram pagination. Restart discovery."
                )
            if (
                not more
                and not cursor
                and category == "Posts"
                and (user.get("media_count") or user.get("all_media_count"))
                and not items
            ):
                raise Error("Public timeline missing despite a nonempty profile.")
            yield items
            if not more:
                return
            cursor = str(nxt)
            seen.add(cursor)

    def stories(self, key, story=""):
        if not self.viewer:
            raise Error("Stories and highlights require sign-in.")
        data = self.api("feed/reels_media/", reel_ids=key)
        mapping = data.get("reels", {})
        listing = data.get("reels_media", [])
        if (
            not isinstance(mapping, dict)
            or not isinstance(listing, list)
            or not any(field in data for field in ("reels", "reels_media"))
            or any(not isinstance(value, dict) for value in mapping.values())
            or any(
                not isinstance(value, dict) or not value.get("id") for value in listing
            )
        ):
            raise Error("Malformed Instagram story response.")
        if data.get("status", "ok") != "ok":
            raise Error("Instagram story request failed.")
        reel = mapping.get(key)
        if reel is None:
            reel = next((v for v in listing if str(v["id"]) == key), None)
        if reel is None:
            if not mapping and not listing and data.get("status") == "ok":
                if story:
                    raise Error("Story expired or unavailable.")
                if not key.startswith("highlight:"):
                    return []
            raise Error("Story collection unavailable. Check access.")
        if str(reel.get("id", key)) != key:
            raise Error("Unexpected Instagram story collection.")
        items = sequence(reel, "items")
        if reel.get("more_available") or int(reel.get("media_count") or 0) > len(items):
            raise Error("Instagram returned a partial story collection.")
        if story:
            items = [m for m in items if pk(m) == story]
            if not items:
                raise Error("Story expired or unavailable.")
        return items
