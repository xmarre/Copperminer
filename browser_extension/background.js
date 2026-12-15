importScripts("relay.js", "capture_page.js");

chrome.action.onClicked.addListener(() => {
  chrome.tabs.create({url: chrome.runtime.getURL("connect.html")});
});

// Register resources before asynchronous tab creation or attachment.
// Relay loss revokes pending operations as well as established leases.
const ownerResources = new Map();

function registerOwnerResource(owner, abort) {
  let resources = ownerResources.get(owner);
  if (!resources) ownerResources.set(owner, resources = new Set());
  resources.add(abort);
  return () => {
    resources.delete(abort);
    if (!resources.size && ownerResources.get(owner) === resources)
      ownerResources.delete(owner);
  };
}

function revokeRelayResources(owner) {
  for (const abort of [...(ownerResources.get(owner) || [])]) abort();
}

// The debugger belongs to a connection-page lease, not an unattended worker.
const leases = new Map();
chrome.runtime.onConnect.addListener(port => {
  if (port.name !== "copperminer-capture" ||
      port.sender?.url !== chrome.runtime.getURL("connect.html")) return;
  let lease = null, closed = false;
  async function release() {
    const current = lease;
    if (!current) return;
    if (current.releasing) return current.releasing;
    current.releasing = (async () => {
      try {
        await current.attach;
        await current.setup;
        if (leases.get(current.tabId) === current)
          await chrome.debugger.detach({tabId: current.tabId});
      } catch {}
      finally {
        if (leases.get(current.tabId) === current) leases.delete(current.tabId);
        if (lease === current) lease = null;
      }
    })();
    return current.releasing;
  }
  const revoke = (workerLost = false) => {
    closed = true;
    void release();
    // Worker takeover revokes the renderer immediately, but the worker
    // port reports ownership loss to the controller. Keep this port until
    // that notification is handled; otherwise a debugger disconnect can
    // race it and discard a valid partial profile.
    if (!workerLost) {
      unregister();
      try { port.disconnect(); } catch {}
    }
  };
  const unregister = registerOwnerResource(port.sender.documentId, revoke);
  port.onDisconnect.addListener(() => { closed = true; unregister(); void release(); });
  port.onMessage.addListener(async msg => {
    if (msg?.type === "detach") {
      await release();
      try { port.postMessage({type: "detached"}); } catch {}
      return;
    }
    if (closed) return;
    if (msg?.type !== "attach" || lease || !Number.isInteger(msg.tabId)) return;
    try {
      const previous = leases.get(msg.tabId);
      if (previous?.releasing && previous.owner === port.sender.documentId)
        await previous.releasing;
      const currentTab = await chrome.tabs.get(msg.tabId);
      const worker = workers.get(msg.tabId);
      if (closed || lease || leases.has(msg.tabId) || currentTab.incognito ||
          (msg.automatic ? worker?.owner !== port.sender.documentId ||
            !workerTabMatches(currentTab, worker) :
            new URL(currentTab.url).origin !== "https://www.instagram.com")) throw new Error();
      const current = {tabId: msg.tabId, owner: port.sender.documentId, revoke,
        focusEmulated: false};
      lease = current;
      leases.set(msg.tabId, current);
      current.attach = chrome.debugger.attach({tabId: msg.tabId}, "1.3");
      await current.attach;
      if (closed) { await release(); return; }
      if (msg.automatic) {
        const tab = await chrome.tabs.get(msg.tabId);
        if (closed || workers.get(msg.tabId) !== worker ||
            !workerTabMatches(tab, worker)) throw new Error();
        // Keep this dedicated renderer active without selecting its tab.
        // This is a debugger-session setting, not a document shim or a
        // browser-wide flag. Manual capture never changes page focus.
        // Release waits for setup before detaching, even on takeover.
        current.setup = chrome.debugger.sendCommand({tabId: msg.tabId},
          "Emulation.setFocusEmulationEnabled", {enabled: true})
          .then(() => { current.focusEmulated = true; }, () => {});
        await current.setup;
        const verified = await chrome.tabs.get(msg.tabId);
        if (closed || workers.get(msg.tabId) !== worker ||
            !workerTabMatches(verified, worker)) throw new Error();
      }
      if (closed) { await release(); return; }
      port.postMessage({type: "attached", focusEmulated: current.focusEmulated});
    } catch {
      await release();
      if (!closed) try { port.postMessage({type: "failed"}); } catch {}
    }
  });
});

// The connection page owns a dedicated tab until activation or disconnect.
// Register activation before asynchronous creation. Check queued mutations
// in the owner immediately before dispatch.
const workers = new Map();

function workerTabMatches(tab, worker) {
  return !!worker && !tab.incognito && tab.windowId === worker.windowId &&
    tab.active === worker.visible;
}

chrome.runtime.onConnect.addListener(port => {
  if (!["copperminer-worker", "copperminer-visible-worker"].includes(port.name) ||
      port.sender?.url !== chrome.runtime.getURL("connect.html")) return;
  const visible = port.name === "copperminer-visible-worker";
  let closed = false, relinquished = false, id, windowId, created = false;
  let releasing = false;
  const activatedIds = new Set();

  function owns() {
    return !closed && !relinquished && id !== undefined &&
      workers.get(id)?.owner === port.sender.documentId;
  }
  async function release(remove) {
    closed = true;
    if (id === undefined || releasing) return;
    releasing = true;
    const tabId = id;
    workers.delete(tabId);
    // Revoke the debugger in its owning service worker immediately,
    // including an attachment or emulation command still in flight.
    const lease = leases.get(tabId);
    if (lease?.owner === port.sender.documentId) lease.revoke(true);
    // Keep observing activation until the last removal decision. Never
    // remove a tab after the user has selected it, even if it is now hidden.
    try {
      if (remove && !relinquished) {
        const tab = await chrome.tabs.get(tabId);
        // In visible mode, the active tab is the dedicated worker. Never
        // close a moved worker or a window that the user started using.
        const sole = !visible || (await chrome.tabs.query({windowId})).length === 1;
        if (!relinquished && sole && workerTabMatches(tab, {windowId, visible}))
          await chrome.tabs.remove(tabId);
      }
    } catch {}
    finally {
      chrome.tabs.onActivated.removeListener(activated);
      chrome.tabs.onRemoved.removeListener(removed);
      chrome.tabs.onCreated.removeListener(tabCreated);
      chrome.tabs.onDetached.removeListener(detached);
      id = undefined;
    }
  }
  function relinquish() {
    relinquished = true;
    unregister();
    void release(false);
    try { port.disconnect(); } catch {}
  }
  function activated(info) {
    if (!created) activatedIds.add(info.tabId);
    if (visible ? (created && info.windowId === windowId && info.tabId !== id) : info.tabId === id)
      relinquish();
  }
  function removed(tabId) {
    if (tabId === id) relinquish();
  }
  function tabCreated(tab) {
    if (visible && created && tab.windowId === windowId && tab.id !== id) relinquish();
  }
  function detached(tabId) {
    if (tabId === id) relinquish();
  }
  chrome.tabs.onActivated.addListener(activated);
  chrome.tabs.onRemoved.addListener(removed);
  chrome.tabs.onCreated.addListener(tabCreated);
  chrome.tabs.onDetached.addListener(detached);
  const unregister = registerOwnerResource(port.sender.documentId, () => {
    unregister();
    void release(true);
    try { port.disconnect(); } catch {}
  });
  port.onDisconnect.addListener(() => { unregister(); void release(true); });
  port.onMessage.addListener(async msg => {
    if (msg?.type === "relinquish" && visible) { relinquish(); return; }
    if (!["navigate", "inspect", "pause"].includes(msg?.type) ||
        !Number.isSafeInteger(msg.requestId)) return;
    const reply = (ok, result, reason) => {
      try { port.postMessage({requestId: msg.requestId, ok, result, reason}); } catch {}
    };
    try {
      if (!owns()) { reply(false); return; }
      const url = new URL(msg.url);
      const navigation = msg.type === "navigate";
      if (!(navigation && url.href === "about:blank") &&
          (url.origin !== "https://www.instagram.com" || url.username || url.password)) {
        reply(false); return;
      }
      const tab = await chrome.tabs.get(id);
      if (!owns() || !workerTabMatches(tab, {windowId, visible}) ||
          !Number.isFinite(msg.deadline) || Date.now() >= msg.deadline) {
        reply(false); return;
      }
      // Chrome has no conditional/atomic tab mutation API. Dispatch from
      // the owner without an await after the last ownership check.
      if (navigation) {
        await chrome.tabs.update(tab.id, {url: url.href});
        reply(owns());
        return;
      }
      const lease = leases.get(id);
      if (!lease || lease.owner !== port.sender.documentId || lease.releasing) {
        reply(false); return;
      }
      if (typeof msg.documentId !== "string" || !msg.documentId) {
        reply(false, undefined, "scope"); return;
      }
      const target = {tabId: id, documentIds: [msg.documentId]};
      let results;
      try {
        results = await chrome.scripting.executeScript(msg.type === "inspect" ? {
          target, func: inspectCapturePage,
          args: [msg.scroll === true, !visible && !lease.focusEmulated, msg.probe === true, url.href],
        } : {target, func: pauseCaptureMedia, args: [url.href]});
      } catch {
        reply(false, undefined, owns() ? "scope" : "worker"); return;
      }
      reply(owns() && leases.get(id) === lease && !lease.releasing, results);
    } catch { reply(false); }
  });
  void (async () => {
    // A visible worker is a separate, explicitly authorized window. Do
    // not activate or resize any of the user's existing browser tabs.
    const window = visible ? await chrome.windows.create({url: "about:blank",
      type: "normal", focused: false, width: 1000, height: 800}) : null;
    const tab = visible ? (window?.tabs?.[0] ||
      (Number.isInteger(window?.id) ? (await chrome.tabs.query({windowId: window.id}))[0] : null)) :
      await chrome.tabs.create({windowId: port.sender.tab.windowId, url: "about:blank", active: false});
    if (!tab || !Number.isInteger(tab.id)) throw new Error();
    id = tab.id;
    windowId = tab.windowId;
    created = true;
    if (!workerTabMatches(tab, {windowId, visible}) ||
        (!visible && activatedIds.has(id))) relinquished = true;
    activatedIds.clear();
    if (closed || relinquished) throw new Error();
    workers.set(id, {owner: port.sender.documentId, windowId, visible});
    const current = await chrome.tabs.get(id);
    const sole = !visible || (await chrome.tabs.query({windowId})).length === 1;
    if (!owns() || !sole || !workerTabMatches(current, {windowId, visible})) {
      relinquished = true; throw new Error();
    }
    await chrome.tabs.update(id, {muted: true});
    if (owns()) port.postMessage({id, windowId, visible});
    else throw new Error();
  })().catch(() => {
    if (id === undefined) {
      chrome.tabs.onActivated.removeListener(activated);
      chrome.tabs.onRemoved.removeListener(removed);
      chrome.tabs.onCreated.removeListener(tabCreated);
      chrome.tabs.onDetached.removeListener(detached);
    }
    unregister();
    void release(true);
    try { port.disconnect(); } catch {}
  });
});
