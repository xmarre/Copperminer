"use strict";

const $ = id => document.getElementById(id);
let connection = null;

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
  $("connect").disabled = !!connection || !$("tab").options.length;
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

// Runs only in the explicitly selected Instagram document, in an isolated
// extension world. No cookie values are returned to the extension or app.
async function metadata(command) {
  const getPath = /^(?:accounts\/current_user\/|users\/web_profile_info\/|web\/search\/topsearch\/|users\/[0-9]+\/info\/|media\/[0-9]+\/info\/|feed\/user\/[0-9]+\/|usertags\/[0-9]+\/feed\/|highlights\/[0-9]+\/highlights_tray\/|feed\/reels_media\/)$/;
  if (location.origin !== "https://www.instagram.com" ||
      /\/(?:accounts\/login|challenge|checkpoint|two_factor)(?:\/|$)/.test(location.pathname) ||
      !(command.post ? command.path === "clips/user/" : getPath.test(command.path))) {
    return {error: "tab"};
  }
  const cookie = name => {
    const prefix = name + "=";
    const value = document.cookie.split("; ").find(s => s.startsWith(prefix));
    return value ? value.slice(prefix.length) : "";
  };
  const current = cookie("ds_user_id");
  if (command.viewer && current && current !== command.viewer) return {error: "account"};
  const url = new URL(command.path === "web/search/topsearch/" ?
    "/" + command.path : "/api/v1/" + command.path, location.origin);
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
  try {
    const target = c.documentId ? {tabId: c.tab, documentIds: [c.documentId]} :
      {tabId: c.tab, frameIds: [0]};
    const results = await chrome.scripting.executeScript({target, func: metadata, args: [request]});
    if (results.length !== 1 || !results[0].documentId) return {error: "tab"};
    if (c.documentId && c.documentId !== results[0].documentId) return {error: "tab"};
    c.documentId = results[0].documentId;
    return results[0].result || {error: "tab"};
  } catch {
    return {error: "tab"};
  }
}

async function pump(c) {
  while (connection === c) {
    try {
      const {request} = await local(c, "/poll", {});
      if (request) {
        const result = await execute(c, request);
        if (connection !== c) return;
        await local(c, "/result", {id: request.id, ...result});
        const operation = request.path.replace(/[0-9]+/g, "<id>");
        const outcome = result.redirect ? "redirect (status hidden)" :
          result.error ? "request failed" : "HTTP " + result.status + (result.json ? " (JSON)" : " (non-JSON)");
        status("Connected. Last Instagram request: " + operation + " — " + outcome);
        if (result.error) throw new Error("Instagram request failed");
      }
    } catch {
      if (connection === c) {
        connection = null;
        status("Connection ended. Start discovery again in Copperminer and enter the new code.");
        controls();
      }
      return;
    }
    // The local poll waits for a command instead of relying on background-tab timers.
  }
}

function controls() {
  $("tab").disabled = !!connection;
  $("refresh").disabled = !!connection;
  $("code").disabled = !!connection;
  $("connect").disabled = !!connection || !$("tab").options.length;
  $("disconnect").disabled = !connection;
}

$("refresh").addEventListener("click", () => refreshTabs().catch(() => status("Cannot list Instagram tabs.")));
$("form").addEventListener("submit", async event => {
  event.preventDefault();
  if (connection || $("connect").disabled) return;
  const match = /^([0-9]{1,5}):([A-Za-z0-9_-]{32})$/.exec($("code").value.trim());
  const tab = Number($("tab").value);
  if (!match || Number(match[1]) < 1 || Number(match[1]) > 65535 || !Number.isInteger(tab) || tab < 1) {
    status("Enter the connection code displayed in Copperminer and select an Instagram tab.");
    return;
  }
  $("connect").disabled = true;
  $("code").value = "";
  const c = {base: "http://127.0.0.1:" + Number(match[1]), token: match[2], tab};
  try {
    const paired = await local(c, "/pair", {});
    c.token = paired.token;
    if (typeof c.token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(c.token)) throw new Error();
    connection = c;
    controls();
    status("Connected. Waiting for Instagram account validation. Keep both tabs open.");
    void pump(c);
  } catch {
    controls();
    status("Connection failed. Check Copperminer and use its current connection code.");
  }
});
$("disconnect").addEventListener("click", async () => {
  const c = connection;
  if (!c) return;
  connection = null;
  controls();
  try { await local(c, "/disconnect", {}); } catch {}
  status("Disconnected. Start a new discovery to connect again.");
});
refreshTabs().catch(() => status("Cannot list Instagram tabs."));
