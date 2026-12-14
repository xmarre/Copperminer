chrome.action.onClicked.addListener(() => {
  chrome.tabs.create({url: chrome.runtime.getURL("connect.html")});
});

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
  port.onDisconnect.addListener(() => { closed = true; void release(); });
  port.onMessage.addListener(async msg => {
    if (closed) return;
    if (msg?.type === "detach") {
      await release();
      if (!closed) try { port.postMessage({type: "detached"}); } catch {}
      return;
    }
    if (msg?.type !== "attach" || lease || !Number.isInteger(msg.tabId)) return;
    try {
      const previous = leases.get(msg.tabId);
      if (previous?.releasing && previous.owner === port.sender.documentId)
        await previous.releasing;
      const currentTab = await chrome.tabs.get(msg.tabId);
      if (closed || lease || leases.has(msg.tabId) || currentTab.incognito ||
          (msg.automatic ? currentTab.active || !workers.has(msg.tabId) ||
            workers.get(msg.tabId) !== port.sender.documentId :
            new URL(currentTab.url).origin !== "https://www.instagram.com")) throw new Error();
      const current = {tabId: msg.tabId, owner: port.sender.documentId};
      lease = current;
      leases.set(msg.tabId, current);
      current.attach = chrome.debugger.attach({tabId: msg.tabId}, "1.3");
      await current.attach;
      if (closed) { await release(); return; }
      port.postMessage({type: "attached"});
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
chrome.runtime.onConnect.addListener(port => {
  if (port.name !== "copperminer-worker" ||
      port.sender?.url !== chrome.runtime.getURL("connect.html")) return;
  let closed = false, relinquished = false, id, created = false;
  let releasing = false;
  const activatedIds = new Set();

  function owns() {
    return !closed && !relinquished && id !== undefined &&
      workers.get(id) === port.sender.documentId;
  }
  async function release(remove) {
    closed = true;
    if (id === undefined || releasing) return;
    releasing = true;
    const tabId = id;
    workers.delete(tabId);
    // Keep observing activation until the last removal decision. Never
    // remove a tab after the user has selected it, even if it is now hidden.
    try {
      if (remove && !relinquished) {
        const tab = await chrome.tabs.get(tabId);
        if (!relinquished && !tab.active) await chrome.tabs.remove(tabId);
      }
    } catch {}
    finally {
      chrome.tabs.onActivated.removeListener(activated);
      chrome.tabs.onRemoved.removeListener(removed);
      id = undefined;
    }
  }
  function activated(info) {
    if (!created) activatedIds.add(info.tabId);
    if (info.tabId === id) {
      relinquished = true;
      void release(false);
      port.disconnect();
    }
  }
  function removed(tabId) {
    if (tabId === id) { relinquished = true; void release(false); port.disconnect(); }
  }
  chrome.tabs.onActivated.addListener(activated);
  chrome.tabs.onRemoved.addListener(removed);
  port.onDisconnect.addListener(() => { void release(true); });
  port.onMessage.addListener(async msg => {
    if (msg?.type !== "navigate" || typeof msg.requestId !== "number") return;
    const reply = ok => { try { port.postMessage({requestId: msg.requestId, ok}); } catch {} };
    try {
      if (!owns()) { reply(false); return; }
      const url = new URL(msg.url);
      if (url.href !== "about:blank" &&
          (url.origin !== "https://www.instagram.com" || url.username || url.password)) {
        reply(false); return;
      }
      const tab = await chrome.tabs.get(id);
      if (!owns() || tab.active || tab.incognito ||
          !Number.isFinite(msg.deadline) || Date.now() >= msg.deadline) {
        reply(false); return;
      }
      // Chrome does not expose a conditional/atomic inactive-tab navigation.
      // No await occurs between the last ownership check and dispatch.
      await chrome.tabs.update(tab.id, {url: url.href});
      reply(owns());
    } catch { reply(false); }
  });
  void (async () => {
    const tab = await chrome.tabs.create({windowId: port.sender.tab.windowId,
      url: "about:blank", active: false});
    id = tab.id;
    created = true;
    if (tab.active || activatedIds.has(id)) relinquished = true;
    activatedIds.clear();
    if (closed || tab.incognito || relinquished) throw new Error();
    workers.set(id, port.sender.documentId);
    const current = await chrome.tabs.get(id);
    if (!owns() || current.active) { relinquished = true; throw new Error(); }
    await chrome.tabs.update(id, {muted: true});
    if (owns()) port.postMessage({id});
    else throw new Error();
  })().catch(() => {
    if (id === undefined) {
      chrome.tabs.onActivated.removeListener(activated);
      chrome.tabs.onRemoved.removeListener(removed);
    }
    void release(true);
    try { port.disconnect(); } catch {}
  });
});
