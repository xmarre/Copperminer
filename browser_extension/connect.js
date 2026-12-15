"use strict";

const $ = id => document.getElementById(id);
let connection = null;
let disconnecting = false;

async function refreshTabs() {
  const tabs = await chrome.tabs.query({url: "https://www.instagram.com/*"});
  $("tab").replaceChildren();
  for (const tab of tabs) {
    if (tab.incognito) continue;
    const option = document.createElement("option");
    option.value = String(tab.id);
    option.textContent = tab.title || "Instagram";
    $("tab").append(option);
  }
  $("connect").disabled = disconnecting || !!connection || !$("tab").options.length;
}

function status(message) { $("status").textContent = message; }

async function local(c, path, body) {
  const response = await fetch(c.base + path, {
    method: "POST",
    headers: {"Authorization": "Bearer " + c.token, "Content-Type": "application/json"},
    body: JSON.stringify(body),
    credentials: "omit", redirect: "error", cache: "no-store",
    signal: AbortSignal.timeout(path === "/poll" ? 18000 : 6000),
  });
  if (!response.ok) throw new Error("Local connection unavailable");
  return response.json();
}

// Runs only in the selected or worker Instagram document, in an isolated
// extension world. No cookie values are returned to the extension or app.
async function metadata(command) {
  const getPath = /^(?:users\/web_profile_info\/|users\/[0-9]+\/info\/|media\/[0-9]+\/info\/|feed\/user\/[0-9]+\/|usertags\/[0-9]+\/feed\/|highlights\/[0-9]+\/highlights_tray\/|feed\/reels_media\/)$/;
  if (location.origin !== "https://www.instagram.com" ||
      /\/(?:accounts\/login|challenge|checkpoint|two_factor)(?:\/|$)/.test(location.pathname) ||
      !(command.post ? command.path === "clips/user/" :
        ["document/identity", "document/profile"].includes(command.path) || getPath.test(command.path))) {
    return {error: "tab"};
  }
  const cookie = name => {
    const prefix = name + "=";
    const value = document.cookie.split("; ").find(s => s.startsWith(prefix));
    return value ? value.slice(prefix.length) : "";
  };
  const current = cookie("ds_user_id");
  // Read only the account identity from the already loaded first-party
  // bootstrap. A cookie alone can be stale; a target profile's ID is not
  // proof of the viewer. Never send the document or any session tokens.
  if (command.path === "document/identity") {
    if (command.viewer && current !== command.viewer) return {error: "account"};
    if (!/^[1-9][0-9]{0,29}$/.test(current) ||
        document.querySelector('input[type="password"]')) {
      return {error: "identity"};
    }
    const ids = new Set();
    let conflict = false;
    function idValue(value) {
      // Numeric JSON values outside the safe integer range cannot be
      // compared exactly with the cookie.
      if (typeof value === "number" && !Number.isSafeInteger(value)) return;
      if (typeof value !== "string" && typeof value !== "number") return;
      const id = String(value);
      if (/^[1-9][0-9]{0,29}$/.test(id)) return id;
    }
    function add(value) {
      const id = idValue(value);
      if (id) ids.add(id);
      else if (value !== undefined && value !== null) conflict = true;
    }
    function inspect(root) {
      const stack = [root];
      while (stack.length) {
        const node = stack.pop();
        if (!node || typeof node !== "object") continue;
        if (Array.isArray(node)) {
          if (node[0] === "PolarisViewer" && node[2] &&
              typeof node[2] === "object") {
            const outer = idValue(node[2].id);
            const inner = idValue(node[2].data?.id);
            if (!outer || !inner || outer !== inner) conflict = true;
            else ids.add(outer);
          }
          if (node[0] === "XIGSharedData" && node[2] &&
              typeof node[2] === "object") {
            const native = node[2].native;
            if (native && typeof native === "object") add(native.config?.viewerId);
          }
          for (const child of node) if (child && typeof child === "object") stack.push(child);
        } else {
          for (const child of Object.values(node)) if (child && typeof child === "object") stack.push(child);
        }
      }
    }
    // Instagram's structured application/json bootloader modules are
    // scoped to this document. Do not search arbitrary rendered user IDs.
    for (const script of document.querySelectorAll('script[type="application/json"]')) {
      const text = script.textContent || "";
      if (text.length > 12 * 1024 * 1024 ||
          !(text.includes('"PolarisViewer"') || text.includes('"XIGSharedData"'))) continue;
      try { inspect(JSON.parse(text)); } catch {}
    }
    if (conflict || ids.size !== 1 || !ids.has(current)) return {error: "identity"};
    return {status: 200, json: true, data: {source: "document", viewer: current},
      ...(command.localIdentity ? {documentUrl: location.href} : {}), retry_after: ""};
  }
  // The identity probe pins the account as well as the browser document.
  // Losing the identity cookie must stop requests, not relax the check.
  if (!command.viewer || current !== command.viewer) return {error: "account"};
  if (command.path === "document/profile") {
    const username = command.params?.username;
    if (typeof username !== "string" || !/^[a-zA-Z0-9._]{1,30}$/.test(username)) return {error: "tab"};
    const missing = reason => ({
      status: 200, json: true, data: {source: "document", user: null, reason}, retry_after: "",
    });
    // The target must be the actual profile currently loaded. Never treat a
    // suggested profile, a search result or the logged-in viewer as the target.
    const parts = location.pathname.split("/").filter(Boolean);
    if (parts.length !== 1 || parts[0].toLowerCase() !== username.toLowerCase()) {
      return missing("different_page");
    }
    const matches = [];
    function idValue(value) {
      if (typeof value === "number" && !Number.isSafeInteger(value)) return null;
      if (typeof value !== "string" && typeof value !== "number") return null;
      const id = String(value);
      return /^[1-9][0-9]{0,29}$/.test(id) ? id : null;
    }
    for (const script of document.querySelectorAll('script[type="application/json"]')) {
      const text = script.textContent || "";
      if (text.length > 12 * 1024 * 1024 || !text.includes('"xig_user_by_username"')) continue;
      let root;
      try { root = JSON.parse(text); } catch { continue; }
      const stack = [root];
      while (stack.length) {
        const node = stack.pop();
        if (!node || typeof node !== "object") continue;
        const user = node.xig_user_by_username;
        if (user && typeof user === "object" &&
            typeof user.username === "string" && user.username.toLowerCase() === username.toLowerCase()) {
          matches.push(user);
        }
        for (const child of Object.values(node)) if (child && typeof child === "object") stack.push(child);
      }
    }
    const ids = new Set(matches.map(user => idValue(user.pk ?? user.id)).filter(Boolean));
    const valid = matches.filter(user => ids.has(idValue(user.pk ?? user.id)));
    if (ids.size !== 1 || !valid.length) return missing("no_profile_data");
    const privacy = new Set(valid.map(user => user.is_private).filter(v => typeof v === "boolean"));
    if (privacy.size !== 1) return missing("no_profile_data");
    const follow = new Set(valid.flatMap(user =>
      [user.followed_by_viewer, user.friendship_status?.following]).filter(v => typeof v === "boolean"));
    // A conflicting follow flag is never positive authorization.
    const following = follow.size === 1 && follow.has(true);
    const user = {pk: [...ids][0], username: valid[0].username,
                  is_private: [...privacy][0], followed_by_viewer: following};
    // Transfer only the profile fields required by the archive. Do not send
    // the whole embedded response, arbitrary profile metadata or credentials.
    function imageURL(value) {
      if (typeof value !== "string") return false;
      try {
        const url = new URL(value);
        return url.protocol === "https:" && !url.username && !url.password &&
          (!url.port || url.port === "443") &&
          /\.(?:cdninstagram\.com|fbcdn\.net)$/.test(url.hostname);
      } catch { return false; }
    }
    const versions = new Map();
    function addImage(value) {
      if (!value || !imageURL(value.url)) return;
      const image = {url: value.url};
      for (const key of ["width", "height"]) {
        if (Number.isSafeInteger(value[key]) && value[key] > 0) image[key] = value[key];
      }
      versions.set(image.url, image);
    }
    for (const source of valid) {
      for (const key of ["profile_pic_url", "profile_pic_url_hd"]) {
        if (!user[key] && imageURL(source[key])) user[key] = source[key];
      }
      addImage(source.hd_profile_pic_url_info);
      if (Array.isArray(source.hd_profile_pic_versions)) {
        for (const value of source.hd_profile_pic_versions) addImage(value);
      }
    }
    if (versions.size) user.hd_profile_pic_versions = [...versions.values()];
    if (cookie("ds_user_id") !== command.viewer) return {error: "account"};
    return {status: 200, json: true, data: {source: "document", user}, retry_after: ""};
  }
  const url = new URL("/api/v1/" + command.path, location.origin);
  const params = new URLSearchParams(command.params);
  const headers = {"Accept": "application/json", "X-IG-App-ID": "936619743392459",
                   "X-Requested-With": "XMLHttpRequest"};
  const csrf = cookie("csrftoken");
  if (csrf) headers["X-CSRFToken"] = csrf;
  if (!command.post) url.search = params;
  try {
    const response = await fetch(url, {
      method: command.post ? "POST" : "GET",
      headers, body: command.post ? params : undefined,
      credentials: "same-origin", redirect: "manual", cache: "no-store",
      signal: AbortSignal.timeout(30000),
    });
    if (response.type === "opaqueredirect") {
      // Fetch deliberately hides the status and destination of an opaque
      // redirect. Do not invent a 401 or follow it.
      return {status: 0, redirect: true, json: false, data: null, retry_after: ""};
    }
    const retry_after = response.headers.get("Retry-After") || "";
    const text = await response.text();
    if (cookie("ds_user_id") !== command.viewer) return {error: "account"};
    if (text.length > 12 * 1024 * 1024) return {error: "size"};
    try {
      return {status: response.status, json: true, data: JSON.parse(text), retry_after};
    } catch {
      return {status: response.status, json: false, data: null, retry_after};
    }
  } catch {
    return {error: "fetch"};
  }
}

async function execute(c, request) {
  // Automatic-mode jobs can start in a new document after the previous
  // job or an ordinary page reload. Pin the account for the entire consent
  // session, then pin each capture to its own document and loader.
  if (c.automatic && request.path === "document/identity") {
    try {
      const current = await currentCaptureIdentity(c, c.viewer || "");
      if (current?.changed) return {error: "account"};
      if (!current) return {error: "identity"};
      if (c.viewer && current.viewer !== c.viewer) return {error: "account"};
      c.viewer = current.viewer;
      c.documentId = current.documentId;
      return captureResult({source: "document", viewer: c.viewer, automatic: true, visible: c.visible === true});
    } catch { return {error: "tab"}; }
  }
  if (["capture/prepare", "capture/status", "capture/cancel", "capture/release"].includes(request.path)) {
    return captureCommand(c, request);
  }
  try {
    const target = c.documentId ? {tabId: c.tab, documentIds: [c.documentId]} :
      {tabId: c.tab, frameIds: [0]};
    const results = await chrome.scripting.executeScript({target, func: metadata, args: [request]});
    if (results.length !== 1 || !results[0].documentId) return {error: "tab"};
    if (c.documentId && c.documentId !== results[0].documentId) return {error: "tab"};
    c.documentId = results[0].documentId;
    const result = results[0].result || {error: "tab"};
    if (request.path === "document/identity" && result.status === 200 && result.data) {
      result.data.automatic = false;
      result.data.visible = false;
    }
    return result;
  } catch {
    return {error: "tab"};
  }
}

function startRelay(c) {
  const port = chrome.runtime.connect({name: "copperminer-relay"});
  c.relay = port;
  c.timers = new Map();
  c.timerSequence = 0;
  let executing = false;
  port.onDisconnect.addListener(async () => {
    if (c.relay === port) c.relay = null;
    const current = connection === c;
    c.closed = true;
    if (current) connection = null;
    // Unblock capture waits and release controller resources. The service
    // worker has already revoked the worker and debugger ownership.
    for (const callback of [...c.timers.values()]) callback();
    c.timers.clear();
    if (current) {
      disconnecting = true;
      controls();
      await disposeCapture(c);
      disconnecting = false;
      status("Connection ended. Reconnect in Copperminer. Completed downloads remain in the archive.");
      controls();
    }
  });
  port.onMessage.addListener(async message => {
    if (connection !== c || c.closed) return;
    if (message.type === "timer") {
      c.timers.get(message.id)?.();
      return;
    }
    if (message.type === "heartbeat") return;
    if (message.type !== "request" || executing) return;
    executing = true;
    const request = message.request;
    try {
      let result;
      try { result = await execute(c, request); }
      catch { result = {error: "controller"}; }
      if (connection !== c || c.closed) return;
      port.postMessage({type: "result", id: request.id, result});
      const operation = request.path.replace(/[0-9]+/g, "<id>");
      const outcome = result.redirect ? "redirect (status hidden)" :
        result.error ? "request failed" :
        request.path === "document/identity" ? "account identified locally" :
        request.path === "document/profile" ? (result.data?.user ? "profile identified locally" : "no matching profile metadata") :
        request.path.startsWith("capture/") ? "capture " + (result.data?.state || "unavailable") :
        "HTTP " + result.status + (result.json ? " (JSON)" : " (non-JSON)");
      status("Connected. Last Instagram request: " + operation + " — " + outcome);
    } catch {
      try { port.disconnect(); } catch {}
    } finally { executing = false; }
  });
  port.postMessage({type: "start", base: c.base, token: c.token});
}

function controls() {
  $("tab").disabled = !!connection;
  $("automatic").disabled = !!connection || disconnecting;
  $("visible").disabled = !!connection || disconnecting || !$("automatic").checked;
  $("refresh").disabled = !!connection;
  $("code").disabled = !!connection;
  $("connect").disabled = disconnecting || !!connection || !$("tab").options.length;
  $("disconnect").disabled = !connection;
}

$("refresh").addEventListener("click", () => refreshTabs().catch(() => status("Cannot list Instagram tabs.")));
$("automatic").addEventListener("change", controls);
$("form").addEventListener("submit", async event => {
  event.preventDefault();
  if (disconnecting || connection || $("connect").disabled) return;
  const match = /^([0-9]{1,5}):([A-Za-z0-9_-]{32})$/.exec($("code").value.trim());
  const tab = Number($("tab").value);
  if (!match || Number(match[1]) < 1 || Number(match[1]) > 65535 || !Number.isInteger(tab) || tab < 1) {
    status("Enter the connection code displayed in Copperminer and select an Instagram tab.");
    return;
  }
  $("connect").disabled = true;
  $("code").value = "";
  const c = {base: "http://127.0.0.1:" + Number(match[1]), token: match[2], tab,
    automatic: $("automatic").checked, visible: $("automatic").checked && $("visible").checked};
  try {
    const paired = await local(c, "/pair", {protocol: 10});
    c.token = paired.token;
    if (typeof c.token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(c.token)) throw new Error();
    connection = c;
    controls();
    status("Connected. Waiting for Instagram account validation. Keep both tabs open.");
    startRelay(c);
  } catch {
    controls();
    status("Connection failed. Reload the Copperminer extension in chrome://extensions after updating, then use a new connection code.");
  }
});
$("disconnect").addEventListener("click", async () => {
  const c = connection;
  if (!c) return;
  c.closed = true;
  connection = null;
  disconnecting = true;
  $("connect").disabled = true;
  try { c.relay?.disconnect(); } catch {}
  try { await local(c, "/disconnect", {}); } catch {}
  await disposeCapture(c);
  disconnecting = false;
  controls();
  status("Disconnected. Start a new discovery to connect again.");
});
controls();
refreshTabs().catch(() => status("Cannot list Instagram tabs."));

function captureResult(data) {
  return {status: 200, json: true, data, retry_after: ""};
}

async function currentCaptureIdentity(c, expected = "") {
  const results = await chrome.scripting.executeScript({
    target: {tabId: c.tab, frameIds: [0]}, func: metadata,
    args: [{path: "document/identity", post: false, params: {}, viewer: expected, localIdentity: true}],
  });
  const result = results[0];
  if (results.length !== 1 || !result?.documentId) return null;
  if (result.result?.error === "account") return {changed: true};
  if (result.result?.status !== 200) return null;
  return {viewer: result.result.data.viewer, documentId: result.documentId,
    url: result.result.documentUrl};
}

function renderCapture(s) {
  $("capture").hidden = !s;
  if (!s) return;
  const messages = {
    ready: s.automatic ? (s.visible ? "Preparing visible capture window." : "Preparing background capture.") : "Ready to capture " + s.kind + " " + s.value + ". Click Start capture.",
    recording: (s.automatic ? "Automatic capture running. " : "Recording. Browse the target. ") + "Indexed entries: " + s.uniqueCount,
    finishing: "Finishing capture...",
    stopping: "Stopping capture and retaining verified records...",
    finished: "Capture finished. See the indexed collection totals in Copperminer.",
    failed: "Capture stopped. " + (s.reason || "Reconnect and start again."),
  };
  $("captureStatus").textContent = messages[s.state];
  $("startCapture").hidden = s.automatic;
  $("finishCapture").hidden = s.automatic;
  $("startCapture").disabled = s.state !== "ready" || s.starting || s.automatic;
  $("finishCapture").disabled = s.state !== "recording" || s.automatic;
  $("cancelCapture").disabled = !["ready", "recording", "finishing"].includes(s.state);
}

async function ensureWorker(c) {
  if (c.worker && c.workerId != null) return;
  if (c.worker) throw new Error("worker");
  const port = chrome.runtime.connect({name: c.visible ? "copperminer-visible-worker" : "copperminer-worker"});
  c.worker = port;
  c.workerGeneration = (c.workerGeneration || 0) + 1;
  c.workerRequests = new Map();
  await new Promise((resolve, reject) => {
    port.onDisconnect.addListener(() => {
      if (c.worker === port) {
        c.worker = null;
        c.workerId = null;
        c.workerWindowId = null;
        c.workerVisible = false;
        c.workerGeneration++;
        for (const finish of c.workerRequests.values()) finish(false);
        c.workerRequests.clear();
        c.guard?.close();
        c.guard = null;
        void c.capture?.fail(c.restricted || "worker");
        void releaseDebugger(c);
      }
      reject(new Error("worker"));
    });
    port.onMessage.addListener(({id, windowId, visible, requestId, ok, result, reason}) => {
      if (requestId !== undefined) {
        c.workerRequests.get(requestId)?.({ok: ok === true, result, reason});
        return;
      }
      if (c.closed || c.worker !== port || !Number.isInteger(id) ||
          !Number.isInteger(windowId) || visible !== (c.visible === true)) return reject(new Error("worker"));
      c.workerId = id;
      c.workerWindowId = windowId;
      c.workerVisible = visible;
      c.guard = new WorkerRestrictionGuard(c, id);
      resolve();
    });
  });
}

function revokeWorker(c) {
  const port = c.worker;
  c.worker = null;
  c.workerId = null;
  c.workerWindowId = null;
  c.workerVisible = false;
  c.workerGeneration = (c.workerGeneration || 0) + 1;
  c.guard?.close();
  c.guard = null;
  if (c.workerRequests) {
    for (const finish of c.workerRequests.values()) finish(false);
    c.workerRequests.clear();
  }
  try { port?.disconnect(); } catch {}
}

function relinquishVisibleWorker(c) {
  if (!c.workerVisible || !c.worker) return;
  // Immediately invalidate the local navigation generation. The owner
  // releases the worker without deleting a tab the user has repurposed.
  c.workerId = null;
  c.workerGeneration++;
  try { c.worker.postMessage({type: "relinquish"}); } catch {}
}

async function workerRequest(c, generation, type, params) {
  if (c.closed || c.restricted || !c.worker || c.workerGeneration !== generation)
    throw new Error(c.restricted || "worker");
  const requestId = c.workerSequence = (c.workerSequence || 0) + 1;
  const reply = await new Promise(resolve => {
    const finish = value => {
      cancelTimeout();
      c.workerRequests.delete(requestId);
      resolve(value);
    };
    const cancelTimeout = captureSchedule(c, () => finish(false), 10000);
    c.workerRequests.set(requestId, finish);
    try { c.worker.postMessage({...params, type, requestId,
      deadline: Date.now() + 10000}); } catch { finish(false); }
  });
  if (c.closed || c.restricted || c.workerGeneration !== generation)
    throw new Error(c.restricted || "worker");
  if (!reply?.ok) throw new Error(reply?.reason === "scope" ? "scope" : "worker");
  return reply.result;
}

function workerNavigate(c, generation, url) {
  return workerRequest(c, generation, "navigate", {url});
}

async function workerPageOperation(c, generation, type, identity, options = {}) {
  const result = await workerRequest(c, generation, type, {
    url: identity.url, documentId: identity.documentId, ...options,
  });
  if (!Array.isArray(result)) throw new Error("scope");
  return result;
}

async function releaseDebugger(c, keepPage = false) {
  const previous = c.parked;
  if (!previous) return c.releasing;
  c.parked = null;
  previous.expiry?.();
  c.releasing = previous.detach(keepPage);
  await c.releasing;
}

async function disposeCapture(c, reuse = false) {
  if (!reuse) await releaseDebugger(c);
  else await c.releasing;
  if (c.closed && c.worker) revokeWorker(c);
  if (c?.capture && c.capture !== c.parked) {
    await c.capture.dispose();
    c.capture = null;
  }
  if (!connection || connection === c) renderCapture(null);
}

async function captureCommand(c, request) {
  try {
    if (c.closed || connection !== c) return {error: "tab"};
    if (request.path === "capture/release") {
      if (request.viewer !== c.viewer) return {error: "account"};
      await releaseDebugger(c);
      return captureResult({state: "released"});
    }
    if (c.restricted) {
      if (request.path === "capture/prepare")
        return captureResult({state: "failed", reason: c.restricted});
      return captureResult({state: "failed", reason: c.restricted});
    }
    const job = request.params?.job;
    if (typeof job !== "string" || !/^[0-9a-f]{32}$/.test(job)) return {error: "tab"};
    if (request.path === "capture/cancel") {
      const s = c.capture;
      if (!s || s.job !== job) return captureResult({state: "cancelled"});
      if (["recording", "finishing"].includes(s.state) && (s.observations || s.hasAvatar()))
        await s.finishPartial("cancelled", false);
      const result = s.snapshot;
      const unsafe = s.state === "failed" && !["empty", "cancelled"].includes(s.reason);
      await disposeCapture(c);
      if (unsafe) return {error: "account"};
      return captureResult(result || {state: "cancelled"});
    }
    if (request.path === "capture/prepare") {
      await disposeCapture(c, request.params.kind === "Post");
      if (c.closed || connection !== c) return {error: "tab"};
      const identity = await currentCaptureIdentity(c, request.viewer);
      if (c.closed || connection !== c) return {error: "tab"};
      if (!identity || identity.viewer !== request.viewer ||
          (c.automatic && c.viewer !== request.viewer)) return {error: "account"};
      if (c.automatic) {
        await ensureWorker(c);
        if (!c.workerId) return {error: "tab"};
      }
      if (c.closed || connection !== c) return {error: "tab"};
      if (c.restricted) return captureResult({state: "failed", reason: c.restricted});
      const tab = c.automatic ? c.workerId : c.tab;
      const s = new BrowserCapture(c, request, (_, viewer) =>
        currentCaptureIdentity({tab}, viewer), value => {
        if (connection === c && !c.closed && c.capture === value) renderCapture(value);
      });
      if (!s.automatic && !(await s.inScope())) return captureResult({state: "failed", reason: "scope"});
      if (c.closed || connection !== c) return {error: "tab"};
      c.capture = s;
      renderCapture(s);
      if (s.automatic) void s.start();
      return captureResult({state: "ready", automatic: s.automatic, visible: s.visible});
    }
    const s = c.capture;
    if (!s || s.viewer !== request.viewer || s.job !== job) return {error: "account"};
    const indexed = Number(request.params?.indexed || 0);
    if (Number.isSafeInteger(indexed) && indexed > s.uniqueCount) {
      s.uniqueCount = indexed;
      renderCapture(s);
    }
    if (s.state === "finished") {
      if (!s.snapshot) return {error: "tab"};
      const result = s.snapshot;
      s.snapshot = null;
      return captureResult(result);
    }
    if (s.state === "failed") await s.detach();
    const records = ["recording", "finishing"].includes(s.state) ? s.drain() : [];
    return captureResult({state: s.state === "stopping" ? "finishing" : s.state,
      reason: s.reason, stage: s.stage, detachReason: s.detachReason,
      stats: {...s.stats, guardPending: s.stats.guardPending ?? c.guard?.activePending() ?? 0},
      viewer: s.viewer, user: s.user, records, count: s.uniqueCount,
      category: s.route?.category || ""});
  } catch {
    return {error: "tab"};
  }
}

$("startCapture").addEventListener("click", async () => {
  const s = connection?.capture;
  if (s) await s.start();
});
$("finishCapture").addEventListener("click", async () => {
  const s = connection?.capture;
  if (s) await s.finish();
});
$("cancelCapture").addEventListener("click", async () => {
  const s = connection?.capture;
  if (s) await s.fail("cancelled");
});
