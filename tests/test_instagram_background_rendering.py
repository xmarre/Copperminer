"""Native Chromium renderer lifecycle regression, without Playwright page emulation."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


FIXTURE = """<!doctype html><main><div style="height:2400px">First page</div>
<div id="end">End</div></main><script>
window.framesSeen = 0; window.scrolls = 0; window.intersections = 0;
window.loadedMore = false;
function frame() { framesSeen++; requestAnimationFrame(frame); }
requestAnimationFrame(frame);
addEventListener('scroll', () => scrolls++);
new IntersectionObserver(entries => {
  for (const entry of entries) if (entry.isIntersecting) {
    intersections++;
    requestAnimationFrame(() => { if (!document.hidden) loadedMore = true; });
  }
}).observe(document.querySelector('#end'));
</script>"""


@unittest.skipUnless(os.environ.get("COPPERMINER_TEST_BROWSER") == "1",
                     "requires the Chromium browser test installation")
class NativeBackgroundRendering(unittest.TestCase):
    def test_inactive_renderer_delivers_frames_and_intersections_until_detach(self):
        # Obtain only the executable path from Playwright. Its page sessions
        # emulate focus automatically and its launch flags alter throttling.
        from playwright.sync_api import sync_playwright
        import websocket

        with sync_playwright() as pw:
            executable = pw.chromium.executable_path
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
            process = subprocess.Popen(
                [executable, "--headless=new", "--no-sandbox",
                 "--remote-debugging-port=0", f"--user-data-dir={profile}",
                 "--no-first-run", "--no-default-browser-check",
                 "--disable-background-networking", "--disable-component-update",
                 "--window-size=1000,800", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            ws = None
            try:
                endpoint = Path(profile) / "DevToolsActivePort"
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail(f"Chromium exited during startup: {process.returncode}")
                    if endpoint.exists():
                        lines = endpoint.read_text().splitlines()
                        if len(lines) >= 2:
                            break
                    time.sleep(0.05)
                else:
                    self.fail("Chromium DevTools endpoint did not become ready")
                ws = websocket.create_connection(
                    f"ws://127.0.0.1:{lines[0]}{lines[1]}",
                    suppress_origin=True, timeout=15)
                sequence = 0

                def command(method, params=None, session=None):
                    nonlocal sequence
                    sequence += 1
                    message = dict(id=sequence, method=method, params=params or {})
                    if session:
                        message["sessionId"] = session
                    ws.send(json.dumps(message))
                    while True:
                        result = json.loads(ws.recv())
                        if result.get("id") == sequence:
                            self.assertNotIn("error", result, method)
                            return result.get("result", {})

                def evaluate(session, expression):
                    result = command("Runtime.evaluate", {
                        "expression": expression, "returnByValue": True,
                        "awaitPromise": True}, session)
                    self.assertNotIn("exceptionDetails", result)
                    return result["result"].get("value")

                def wait(session, expression, seconds=10):
                    deadline = time.monotonic() + seconds
                    while time.monotonic() < deadline:
                        if evaluate(session, expression):
                            return
                        time.sleep(0.05)
                    self.fail(f"Renderer condition did not become true: {expression}")

                def attach(target):
                    return command("Target.attachToTarget", {
                        "targetId": target, "flatten": True})["sessionId"]

                pages = [t for t in command("Target.getTargets")["targetInfos"]
                         if t["type"] == "page"]
                front = attach(pages[0]["targetId"])
                worker = command("Target.createTarget", {
                    "url": "about:blank", "background": True})["targetId"]
                session = attach(worker)
                inject = "document.open();document.write(" + json.dumps(FIXTURE) + ");document.close()"
                evaluate(session, inject)
                wait(session, "document.hidden && !document.hasFocus()")
                self.assertFalse(evaluate(front, "document.hidden"))
                evaluate(session, "scrollTo({top:document.documentElement.scrollHeight,behavior:'instant'})")
                self.assertGreater(evaluate(session, "scrollY"), 0)
                self.assertFalse(evaluate(session, "loadedMore"))

                command("Emulation.setFocusEmulationEnabled", {"enabled": True}, session)
                wait(session, "!document.hidden && loadedMore && framesSeen>0 && scrolls>0 && intersections>0")
                self.assertFalse(evaluate(front, "document.hidden"))

                # The same debugger session must remain effective after a
                # new document, then release the renderer on detach.
                command("Page.navigate", {"url": "about:blank"}, session)
                wait(session, "typeof framesSeen === 'undefined'")
                evaluate(session, inject)
                wait(session, "!document.hidden && framesSeen>0")
                command("Target.detachFromTarget", {"sessionId": session})
                session = attach(worker)
                wait(session, "document.hidden && !document.hasFocus()")
                self.assertFalse(evaluate(front, "document.hidden"))
                try:
                    command("Browser.close")
                except websocket.WebSocketConnectionClosedException:
                    pass
            finally:
                if ws is not None:
                    ws.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
