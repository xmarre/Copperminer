"use strict";

// Loopback I/O belongs to the extension service worker, not a hidden
// controller tab. Only an explicitly paired connection page may open it.
// Retry local delivery, never an Instagram request or browser navigation.
async function relayLocal(session, path, body, signal) {
  const attempts = path === "/disconnect" ? 1 : 2;
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (signal?.aborted) throw new Error("transport");
    try {
      const response = await fetch(session.base + path, {
        method: "POST",
        headers: {"Authorization": "Bearer " + session.token, "Content-Type": "application/json"},
        body: JSON.stringify(body),
        credentials: "omit", redirect: "error", cache: "no-store",
        signal: AbortSignal.any([AbortSignal.timeout(path === "/poll" ? 18000 : 8000),
          ...(signal ? [signal] : [])]),
      });
      if (!response.ok) {
        // A cancelled poll can still be returning on the Python server.
        // Its request ID remains available when the relay polls again.
        if (response.status === 409 && path === "/poll" && attempt + 1 < attempts) {
          await new Promise(resolve => setTimeout(resolve, 300));
          continue;
        }
        throw Object.assign(new Error("transport"), {terminal: true});
      }
      return await response.json();
    } catch (error) {
      if (error.terminal || signal?.aborted || attempt + 1 === attempts) throw error;
    }
  }
  throw new Error("transport");
}

chrome.runtime.onConnect.addListener(port => {
  if (port.name !== "copperminer-relay" ||
      port.sender?.url !== chrome.runtime.getURL("connect.html") ||
      typeof port.sender.documentId !== "string") return;
  let closed = false, session = null, pending = null;
  const owner = port.sender.documentId;
  const abort = new AbortController();
  const timers = new Map();

  function close() {
    if (closed) return;
    closed = true;
    abort.abort();
    pending?.finish(null);
    for (const timer of timers.values()) clearTimeout(timer);
    timers.clear();
    // Revoke ownership in the service worker before the possibly hidden
    // controller receives its disconnect notification.
    revokeRelayResources(owner);
    if (session) void relayLocal(session, "/disconnect", {}).catch(() => {});
    try { port.disconnect(); } catch {}
  }

  port.onDisconnect.addListener(close);
  port.onMessage.addListener(message => {
    if (closed || !message || typeof message !== "object") return;
    if (message.type === "start" && !session) {
      const {base, token} = message;
      if (typeof base !== "string" || !/^http:\/\/127\.0\.0\.1:[1-9][0-9]{0,4}$/.test(base) ||
          Number(base.split(":").at(-1)) > 65535 ||
          typeof token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(token)) {
        close(); return;
      }
      session = {base, token};
      void pump();
    } else if (message.type === "result" && pending?.id === message.id) {
      pending.finish(message.result);
    } else if (message.type === "timer" && session && Number.isSafeInteger(message.id) &&
               Number.isFinite(message.ms) && message.ms >= 0 && message.ms <= 60000 &&
               !timers.has(message.id) && timers.size < 64) {
      const id = message.id;
      timers.set(id, setTimeout(() => {
        timers.delete(id);
        if (!closed) try { port.postMessage({type: "timer", id}); } catch { close(); }
      }, message.ms));
    } else if (message.type === "cancel-timer") {
      clearTimeout(timers.get(message.id));
      timers.delete(message.id);
    }
  });

  async function pump() {
    try {
      while (!closed) {
        const {request} = await relayLocal(session, "/poll", {}, abort.signal);
        if (closed) return;
        if (!request) {
          // A port message also keeps the connection's service worker
          // alive while there is no capture or debugger attachment.
          port.postMessage({type: "heartbeat"});
          continue;
        }
        if (typeof request.id !== "string" || !/^[0-9a-f]{32}$/.test(request.id))
          throw new Error("transport");
        const result = await new Promise(resolve => {
          let done = false;
          const finish = value => {
            if (done) return;
            done = true;
            clearTimeout(timeout);
            pending = null;
            resolve(value);
          };
          const timeout = setTimeout(() => {
            revokeRelayResources(owner);
            finish({error: "controller-timeout"});
          }, 55000);
          pending = {id: request.id, finish};
          try { port.postMessage({type: "request", request}); }
          catch { finish(null); }
        });
        if (closed) return;
        if (!result || typeof result !== "object") throw new Error("transport");
        await relayLocal(session, "/result", {...result, id: request.id}, abort.signal);
        if (result.error) return;
      }
    } catch {
      // The desktop distinguishes command delivery and response deadlines.
    } finally { close(); }
  }
});
