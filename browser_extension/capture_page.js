"use strict";

// Standalone functions serialized into a verified capture document by Chrome.
function inspectCapturePage(move, protectFocus, reenter, expectedUrl) {
  // Actual tab selection is enforced by the service-worker owner
  // and tabs.get, independently of emulated renderer focus.
  // Without emulation, also reject newly focused documents.
  if (protectFocus && document.hasFocus()) return {revoked: true};
  const expected = new URL(expectedUrl);
  if (location.origin !== expected.origin || location.pathname !== expected.pathname)
    return {scopeChanged: true};
  const main = document.querySelector("main,[role=main]");
  const documentRoot = document.scrollingElement;
  if (!documentRoot || !main) return null;
  const anchors = [...main.querySelectorAll("a[href]")];
  const links = [], media = [], codes = [];
  for (const anchor of anchors) {
    try {
      const url = new URL(anchor.href);
      if (url.origin !== location.origin) continue;
      if (url.pathname.startsWith("/stories/")) links.push(anchor.href);
      const match = /^\/(?:[A-Za-z0-9._]+\/)?(?:p|reels?|tv)\/([A-Za-z0-9_-]{1,64})\/?$/.exec(url.pathname);
      if (match && anchor.getClientRects().length) {
        media.push(anchor);
        codes.push(match[1]);
      }
    } catch {}
  }
  const evaluated = new Map();
  const scrollable = el => {
    if (!evaluated.has(el)) evaluated.set(el, el.clientHeight > 100 &&
      el.scrollHeight > el.clientHeight + 4 &&
      /^(?:auto|scroll|overlay)$/.test(getComputedStyle(el).overflowY));
    return evaluated.get(el);
  };
  // Choose the scrollable container covering the most actual media
  // tiles, not a trailing suggestion or unrelated smaller widget.
  const memberships = new Map();
  for (const anchor of media) {
    for (let el = anchor.parentElement; el && el !== documentRoot; el = el.parentElement) {
      if (scrollable(el)) memberships.set(el, (memberships.get(el) || 0) + 1);
      if (el === main) break;
    }
  }
  let grid = null;
  for (const [el, count] of memberships)
    if (!grid || count > memberships.get(grid) ||
        (count === memberships.get(grid) && grid.contains(el))) grid = el;
  const roots = [];
  for (let el = grid; el && el !== documentRoot; el = el.parentElement)
    if (scrollable(el)) roots.push(el);
  if (!roots.length && documentRoot.scrollHeight <= documentRoot.clientHeight + 4) {
    const candidates = [main, ...main.querySelectorAll("div")].filter(scrollable);
    if (candidates.length) roots.push(candidates.reduce((a, b) =>
      a.clientHeight * a.clientWidth >= b.clientHeight * b.clientWidth ? a : b));
  }
  roots.push(documentRoot);
  const bottom = el => el.scrollTop + el.clientHeight >= el.scrollHeight - 4;
  const maxScrollRange = Math.max(0, ...roots.map(el => el.scrollHeight - el.clientHeight));
  let moved = false, scrollAttempts = 0;
  if (move) for (const root of roots) {
    if (reenter ? root.scrollTop <= 4 : bottom(root)) continue;
    const before = root.scrollTop;
    const edge = reenter ? 0 : Math.max(0, root.scrollHeight - root.clientHeight);
    let step = reenter ? Math.max(64, Math.min(320, root.clientHeight / 3)) :
      Math.max(100, root.clientHeight * 0.85);
    // Smooth scrolling can defer a scrollTop write. Mandatory scroll
    // snapping can make a small step a no-op. Use an immediate scroll
    // and widen only unsuccessful steps, stopping at the first actual
    // movement so ordinary scrollable grids keep their small steps.
    for (let i = 0; i < 8; i++) {
      const top = reenter ? Math.max(edge, before - step) : Math.min(edge, before + step);
      if (Math.abs(top - before) <= 0.5) break;
      scrollAttempts++;
      root.scrollTo({top, behavior: "instant"});
      if (Math.abs(root.scrollTop - before) > 0.5) {
        moved = true;
        break;
      }
      if (top === edge) break;
      step *= 2;
    }
    if (moved) break;
  }
  return {links, codes, first: codes[0] || "", last: codes.at(-1) || "",
    height: roots.map(el => el.scrollHeight).join(","),
    top: roots.map(el => el.scrollTop).join(","),
    bottom: roots.every(bottom), moved, scrollAttempts, maxScrollRange,
    hidden: document.hidden, scrollable: maxScrollRange > 4};
}

function pauseCaptureMedia(expectedUrl) {
  const expected = new URL(expectedUrl);
  if (location.origin !== expected.origin || location.pathname !== expected.pathname) return false;
  for (const media of document.querySelectorAll("video,audio")) media.pause();
  return true;
}
