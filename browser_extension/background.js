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
      const tab = await chrome.tabs.get(msg.tabId);
      if (closed || lease || leases.has(msg.tabId) || tab.incognito ||
          new URL(tab.url).origin !== "https://www.instagram.com") throw new Error();
      const current = {tabId: msg.tabId};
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
