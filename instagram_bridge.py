"""Local, explicitly paired browser transport for Instagram metadata.

Authentication remains in the selected browser document. No cookies or
browser credentials are imported by this transport.
"""
import atexit
import hmac
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from request_pacing import PacingCancelled

MAX_BODY = 24 * 1024 * 1024
PAIR_TIMEOUT = 300
REQUEST_TIMEOUT = 60
CAPTURE_COMMAND_TIMEOUT = 90
PROTOCOL = 9
SOURCE = "existing chrome session"
CAPTURE_SOURCE = "browser capture"
ORIGIN = re.compile(r"chrome-extension://[a-p]{32}\Z")
# These are read-only metadata operations, including the POST-based clips feed.
GET_PATH = re.compile(
    r"(?:users/web_profile_info/|"
    r"users/[0-9]+/info/|media/[0-9]+/info/|feed/user/[0-9]+/|"
    r"usertags/[0-9]+/feed/|highlights/[0-9]+/highlights_tray/|feed/reels_media/)\Z"
)


class BridgeError(RuntimeError):
    pass


class TransportLost(BridgeError):
    """The local transport ended; no conclusion about Instagram access."""


def check(stop):
    if stop is not None and stop.is_set():
        raise PacingCancelled("Instagram stopped.")


def allowed(path, post):
    return path == "clips/user/" if post else (
        path in ("document/identity", "document/profile", "capture/prepare", "capture/status", "capture/cancel", "capture/release")
        or bool(GET_PATH.fullmatch(path))
    )


class Bridge:
    def __init__(self):
        self.condition = threading.Condition()
        self.pair_token = secrets.token_urlsafe(24)
        self.pair_deadline = time.monotonic() + PAIR_TIMEOUT
        self.pair_error = False
        self.session = None
        self.origin = None
        self.pending = None
        self.result = None
        self.claimed = False
        self.last_result_id = None
        self.polling = False
        self.last_seen = time.monotonic()
        self.closed = False
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.bridge = self
        self.server.daemon_threads = True
        self.server.block_on_close = False
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    def dispatch(self, route, origin, token, body):
        with self.condition:
            if self.closed or not ORIGIN.fullmatch(origin):
                return 403, {}
            if route == "/pair":
                if (self.session or time.monotonic() > self.pair_deadline
                        or not self.pair_token or not hmac.compare_digest(token, self.pair_token)):
                    return 403, {}
                if type(body.get("protocol")) is not int or body["protocol"] != PROTOCOL:
                    self.pair_error = True
                    self.pair_token = None
                    self.condition.notify_all()
                    return 409, {}
                self.session = secrets.token_urlsafe(32)
                self.origin = origin
                self.pair_token = None
                self.last_seen = time.monotonic()
                self.condition.notify_all()
                return 200, {"token": self.session}
            if (not self.session or origin != self.origin
                    or not hmac.compare_digest(token, self.session)):
                return 403, {}
            self.last_seen = time.monotonic()
            if route == "/disconnect":
                self.session = None
                self.condition.notify_all()
                return 200, {}
            if route == "/poll":
                if self.polling:
                    return 409, {}
                self.polling = True
                try:
                    deadline = time.monotonic() + 12
                    while self.session and not self.closed:
                        # The single serial relay may have lost the HTTP
                        # response before receiving this command. Redeliver
                        # its ID, never create a second browser operation.
                        if self.pending is not None and self.result is None:
                            self.claimed = True
                            return 200, {"request": self.pending}
                        left = deadline - time.monotonic()
                        if left <= 0:
                            return 200, {"request": None}
                        self.condition.wait(left)
                    return 403, {}
                finally:
                    self.polling = False
            if route == "/result":
                # A lost result acknowledgement must not cause another
                # Instagram operation. A duplicate ID can only acknowledge
                # the already accepted result, never replace it.
                if self.last_result_id is not None and body.get("id") == self.last_result_id:
                    return 200, {}
                if (not self.pending or not self.claimed or self.result is not None
                        or body.get("id") != self.pending["id"]):
                    return 409, {}
                self.result = body
                self.last_result_id = body["id"]
                self.condition.notify_all()
                return 200, {}
            return 404, {}

    def pair(self, log, stop):
        with self.condition:
            if self.session:
                return
            if self.pair_error:
                raise BridgeError("Reload the unpacked Copperminer extension in chrome://extensions; the browser protocol has changed.")
            if not self.pair_token:
                raise TransportLost("Browser connection ended. Reconnect in Chrome.")
            log("In regular Chrome, open the Copperminer extension and enter this connection code:")
            log(f"{self.port}:{self.pair_token}")
            log("Keep the selected Instagram tab and the extension connection tab open.")
            while not self.session:
                check(stop)
                if self.pair_error:
                    raise BridgeError("Reload the unpacked Copperminer extension in chrome://extensions; the browser protocol has changed.")
                if self.closed or time.monotonic() >= self.pair_deadline:
                    raise TransportLost("Browser connection expired. Reconnect in Chrome.")
                self.condition.wait(0.2)

    def request(self, path, post, params, stop, viewer=""):
        if not allowed(path, post):
            raise BridgeError("This operation is not supported by the browser connection.")
        with self.condition:
            check(stop)
            if self.closed or not self.session:
                raise TransportLost("Browser connection ended. Reconnect in Chrome.")
            if self.pending:
                raise BridgeError("Browser connection already has a pending operation.")
            self.pending = dict(id=secrets.token_hex(16), path=path, post=post,
                                params={k: str(v) for k, v in params.items() if v is not None},
                                viewer=viewer)
            self.result = None
            self.claimed = False
            self.condition.notify_all()
            started = time.monotonic()
            timeout = CAPTURE_COMMAND_TIMEOUT if path.startswith("capture/") else REQUEST_TIMEOUT
            deadline = started + timeout
            operation = re.sub(r"[0-9]+", "<id>", path)
            try:
                while self.result is None:
                    if path not in ("capture/prepare", "capture/status", "capture/cancel", "capture/release"):
                        check(stop)
                    now = time.monotonic()
                    if self.closed or not self.session or now >= deadline:
                        state = "command delivered, no result" if self.claimed else "command not delivered"
                        reason = "ended" if self.closed or not self.session else "timed out"
                        raise TransportLost(
                            f"Browser transport {reason} during {operation} "
                            f"({state}; {now - started:.1f}s). Reconnect in Chrome."
                        )
                    self.condition.wait(0.2)
                result = self.result
                if result.get("error"):
                    messages = {
                        "tab": "Selected Instagram document unavailable or changed.",
                        "account": "Selected Instagram account changed or is no longer identifiable.",
                        "identity": (
                            "No matching signed-in account identity in the loaded document. "
                            "Reload the Instagram tab and the unpacked extension, then reconnect."
                        ),
                        "fetch": "Browser could not complete the Instagram request.",
                        "size": "Instagram response exceeds the browser transport limit.",
                    }
                    code = result["error"]
                    if code in ("controller-timeout", "transport"):
                        raise TransportLost(
                            f"Browser controller did not complete {operation}. "
                            "Reconnect in Chrome."
                        )
                    message = messages.get(code) if isinstance(code, str) else None
                    raise BridgeError((message or "Instagram browser request failed.") + " Reconnect in the browser.")
                status = result.get("status")
                if type(status) is int and status == 0 and result.get("redirect") is True:
                    return 0, "", None, False
                if type(status) is not int or not 100 <= status <= 599:
                    raise BridgeError("Invalid browser response.")
                retry = result.get("retry_after")
                if not isinstance(retry, str) or len(retry) > 128:
                    retry = ""
                return status, retry, result.get("data"), result.get("json") is True
            except (BridgeError, PacingCancelled):
                # The browser may still be completing a claimed request. Do
                # not let that response or connection be reused for a new job.
                self.session = None
                self.condition.notify_all()
                raise
            finally:
                self.pending = None
                self.result = None
                self.claimed = False
                self.condition.notify_all()

    def close(self):
        with self.condition:
            if self.closed:
                return
            self.closed = True
            self.session = None
            self.pair_token = None
            self.condition.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(4)

    def log_message(self, *_):
        # No tokens or response data in application/HTTP logs.
        pass

    def send_json(self, status, value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        bridge = self.server.bridge
        origin = self.headers.get("Origin", "")
        auth = self.headers.get("Authorization", "")
        if (self.headers.get("Host") != f"127.0.0.1:{bridge.port}"
                or not ORIGIN.fullmatch(origin)
                or not auth.startswith("Bearer ")
                or len(auth) > 128
                or self.headers.get("Content-Type") != "application/json"
                or self.headers.get("Transfer-Encoding")):
            self.send_json(403, {})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                self.send_json(413, {})
                return
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, OSError, UnicodeError):
            self.send_json(400, {})
            return
        status, response = bridge.dispatch(self.path, origin, auth[7:], body)
        self.send_json(status, response)


_bridge = None
_lock = threading.Lock()


def disconnect():
    global _bridge
    with _lock:
        if _bridge:
            _bridge.close()
            _bridge = None


def connect(log, stop):
    global _bridge
    with _lock:
        check(stop)
        if _bridge and (not _bridge.session or _bridge.closed
                        or time.monotonic() - _bridge.last_seen > 45):
            _bridge.close()
            _bridge = None
        if _bridge is None:
            _bridge = Bridge()
        bridge = _bridge
    try:
        bridge.pair(log, stop)
        return bridge
    except (BridgeError, PacingCancelled):
        disconnect()
        raise


atexit.register(disconnect)
