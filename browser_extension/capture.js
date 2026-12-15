"use strict";

// Explicit, tab-scoped capture. CDP is used only to read completed responses
// delivered by the site during ordinary browser navigation. No request replay,
// request modification, credential retrieval or persistent raw-body storage.
const CAPTURE_MAX_BODY = 8 * 1024 * 1024;
const CAPTURE_MAX_SNAPSHOT = 8 * 1024 * 1024;
const CAPTURE_MAX_ENTRIES = 5000;

// Timers in an inactive extension page can be throttled. The active
// loopback relay schedules bounded waits outside that page's timer queue.
function captureSchedule(c, callback, ms) {
  if (!c.relay || !c.timers || c.closed) {
    const timer = setTimeout(callback, ms);
    return () => clearTimeout(timer);
  }
  const id = ++c.timerSequence;
  const port = c.relay;
  const cancel = () => {
    if (!c.timers.delete(id)) return;
    try { port.postMessage({type: "cancel-timer", id}); } catch {}
  };
  c.timers.set(id, () => {
    if (!c.timers.delete(id)) return;
    callback();
  });
  try { port.postMessage({type: "timer", id, ms: Math.max(0, ms)}); }
  catch {
    cancel();
    const timer = setTimeout(callback, ms);
    return () => clearTimeout(timer);
  }
  return cancel;
}

function captureSleep(c, ms) {
  return new Promise(resolve => captureSchedule(c, resolve, ms));
}

function captureID(value) {
  if (typeof value === "number" && !Number.isSafeInteger(value)) return null;
  if (typeof value !== "string" && typeof value !== "number") return null;
  const match = /^([1-9][0-9]{0,29})(?:_[0-9]{1,30})?$/.exec(String(value));
  return match ? match[1] : null;
}

function captureUsername(value) {
  return typeof value === "string" && /^[a-zA-Z0-9._]{1,30}$/.test(value) &&
    value !== "." && value !== ".." ? value : null;
}

function captureSameName(a, b) {
  return typeof a === "string" && typeof b === "string" && a.toLowerCase() === b.toLowerCase();
}

function captureURL(value) {
  if (typeof value !== "string" || value.length > 16384 || /[\s\x00-\x1f]/.test(value)) return null;
  try {
    const u = new URL(value);
    return u.protocol === "https:" && !u.username && !u.password &&
      (!u.port || u.port === "443") &&
      /\.(?:cdninstagram\.com|fbcdn\.net)$/.test(u.hostname) ? value : null;
  } catch { return null; }
}

function captureRoute(scope, value) {
  let u;
  try { u = new URL(value); } catch { return null; }
  if (u.origin !== "https://www.instagram.com" || u.username || u.password) return null;
  const p = u.pathname.split("/").filter(Boolean);
  if (scope.kind === "Profile") {
    if (scope.detail === "avatar")
      return p.length === 1 && captureSameName(p[0], scope.value) ?
        {category: "Posts", key: ""} : null;
    if (!scope.detail && p.length === 3 && p[0] === "stories" &&
        p[1] === "highlights" && scope.highlights?.has(p[2]))
      return {category: "Highlights", key: p[2]};
    if (p[0] === "stories" && p.length >= 2 && p.length <= 3 &&
        !scope.detail && captureSameName(p[1], scope.value)) return {category: "Stories", key: ""};
    if (!captureSameName(p[0], scope.value) || p.length > 2) return null;
    const sub = p[1] || "posts";
    if (!["posts", "reels", "tagged"].includes(sub) ||
        (scope.detail && scope.detail !== sub)) return null;
    return {category: {posts: "Posts", reels: "Reels", tagged: "Tagged"}[sub], key: ""};
  }
  if (scope.kind === "Stories") {
    if (p[0] !== "stories" || !captureSameName(p[1], scope.value) || p.length > 3 ||
        (scope.detail && p[2] !== scope.detail)) return null;
    return {category: "Stories", key: ""};
  }
  if (scope.kind === "Highlights") {
    return p.length === 3 && p[0] === "stories" && p[1] === "highlights" &&
      p[2] === scope.value ? {category: "Highlights", key: scope.value} : null;
  }
  if (scope.kind === "Post") {
    const offset = p.length === 3 ? 1 : 0;
    return p.length === offset + 2 && ["p", "reel", "reels", "tv"].includes(p[offset]) &&
      p[offset + 1] === scope.value ? {category: p[offset] === "p" ? "Posts" : "Reels", key: ""} : null;
  }
  return null;
}

function captureMetadataURL(value) {
  try {
    const u = new URL(value);
    if (u.username || u.password || u.protocol !== "https:" || u.port) return false;
    if (u.hostname === "i.instagram.com") return /^\/graphql_www\/?$/.test(u.pathname);
    if (u.hostname === "graphql.instagram.com")
      return /^\/(?:graphql(?:\/query)?|api\/graphql)\/?$/.test(u.pathname);
    if (u.hostname !== "www.instagram.com") return false;
    return /^\/(?:api\/graphql(?:\/|$)|graphql\/query(?:\/|$)|api\/v1\/(?:feed\/|clips\/|highlights\/|usertags\/|media\/|users\/))/.test(u.pathname);
  } catch { return false; }
}

function captureOwner(node) {
  if (!node || typeof node !== "object") return null;
  const pk = captureID(node.pk), id = captureID(node.id);
  if (pk && id && pk !== id) return null;
  const username = captureUsername(node.username);
  if (!(pk || id) || !username) return null;
  const result = {pk: pk || id, username};
  for (const k of ["profile_pic_url", "profile_pic_url_hd"]) {
    const url = captureURL(node[k]);
    if (url) result[k] = url;
  }
  const idValue = captureID(node.profile_pic_id);
  if (idValue) result.profile_pic_id = idValue;
  const variants = captureCandidates(node.hd_profile_pic_versions);
  const info = captureCandidates(node.hd_profile_pic_url_info ? [node.hd_profile_pic_url_info] : []);
  if (variants.length || info.length) result.hd_profile_pic_versions = [...variants, ...info];
  return result;
}

function captureCandidates(rows) {
  if (!Array.isArray(rows)) return [];
  const result = new Map();
  for (const row of rows.slice(0, 128)) {
    if (!row || typeof row !== "object") continue;
    const url = captureURL(row.url || row.src);
    if (!url) continue;
    const v = {url};
    for (const k of ["width", "height", "config_width", "config_height", "type", "bitrate",
      "bandwidth", "FBContentLength"]) {
      const n = row[k];
      if (Number.isSafeInteger(n) && n >= 0) v[k] = n;
      else if (typeof n === "string" && /^[0-9]{1,15}$/.test(n)) v[k] = Number(n);
    }
    for (const k of ["fps", "frame_rate", "frameRate"]) {
      const n = row[k];
      if ((typeof n === "number" && Number.isFinite(n) && n >= 0) ||
          (typeof n === "string" && /^[0-9]+(?:[./][0-9]+)?$/.test(n) && n.length < 24)) v[k] = n;
    }
    for (const k of ["dynamic_range", "video_dynamic_range", "FBEncodingTag", "color_transfer",
      "codecs", "codec", "quality"]) {
      if (typeof row[k] === "string" && row[k].length <= 128) v[k] = row[k];
    }
    for (const k of ["is_hdr", "is_hdr_video", "has_gain_map", "is_preview", "has_audio"]) {
      if (typeof row[k] === "boolean") v[k] = row[k];
    }
    result.set(url, v);
  }
  return [...result.values()];
}

function captureMedia(node, fallbackOwner = null, depth = 0, allowIncomplete = false) {
  if (!node || typeof node !== "object" || depth > 1) return null;
  const pk = captureID(node.pk), id = captureID(node.id);
  if (pk && id && pk !== id) return null;
  if (!(pk || id)) return null;
  const user = captureOwner(node.user) || captureOwner(node.owner) || fallbackOwner;
  if (!user) return null;
  const children = Array.isArray(node.carousel_media) ? node.carousel_media :
    Array.isArray(node.edge_sidecar_to_children?.edges) ?
      node.edge_sidecar_to_children.edges.map(e => e?.node) : null;
  const type = [1, 2, 8].includes(node.media_type) ? node.media_type :
    children || node.__typename === "GraphSidecar" ? 8 :
    node.is_video === true || node.__typename === "GraphVideo" ||
      node.video_url || node.video_versions?.length || node.video_dash_manifest ? 2 :
    node.__typename === "GraphImage" || node.image_versions2 ||
      node.display_url || node.display_resources ? 1 : null;
  if (!type) return null;
  const item = {pk: pk || id, user, media_type: type};
  const code = node.code || node.shortcode;
  if (typeof code === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(code)) item.code = code;
  if (typeof node.product_type === "string" && /^[a-z_]{1,32}$/.test(node.product_type))
    item.product_type = node.product_type;
  if (Number.isSafeInteger(node.taken_at) && node.taken_at >= 0) item.taken_at = node.taken_at;
  else if (Number.isSafeInteger(node.taken_at_timestamp) && node.taken_at_timestamp >= 0)
    item.taken_at = node.taken_at_timestamp;
  for (const key of ["original_width", "original_height"]) {
    if (Number.isSafeInteger(node[key]) && node[key] > 0) item[key] = node[key];
  }
  const caption = node.caption?.text ?? node.edge_media_to_caption?.edges?.[0]?.node?.text;
  if (typeof caption === "string") item.caption = {text: caption.slice(0, 10000)};
  if (typeof node.accessibility_caption === "string")
    item.accessibility_caption = node.accessibility_caption.slice(0, 4000);
  const incomplete = () => allowIncomplete && depth === 0 && item.code ?
    {...item, _capture_incomplete: true} : null;
  if (type === 8) {
    if (!children || !children.length || children.length > 64 ||
        (node.carousel_media_count != null && Number(node.carousel_media_count) !== children.length))
      return incomplete();
    const parts = children.map(child => captureMedia(child, user, depth + 1));
    if (parts.some(part => !part || part.media_type === 8 || part.user.pk !== user.pk) ||
        new Set(parts.map(part => part.pk)).size !== parts.length) return incomplete();
    item.carousel_media = parts;
    item.carousel_media_count = parts.length;
    return item;
  }
  if (type === 2) {
    item.video_versions = captureCandidates(node.video_versions);
    const video = captureURL(node.video_url);
    if (video) item.video_url = video;
    const manifest = node.video_dash_manifest ?? node.dash_info?.video_dash_manifest;
    if (typeof manifest === "string" && manifest.length <= 1024 * 1024)
      item.video_dash_manifest = manifest;
    if (typeof node.has_audio === "boolean") item.has_audio = node.has_audio;
    if (!item.video_versions.length && !item.video_url && !item.video_dash_manifest) return incomplete();
  } else {
    item.image_versions2 = {candidates: captureCandidates(node.image_versions2?.candidates)};
    item.display_resources = captureCandidates(node.display_resources);
    const photo = captureURL(node.display_url);
    if (photo) item.display_url = photo;
    if (!item.image_versions2.candidates.length && !item.display_resources.length && !item.display_url) return incomplete();
  }
  return item;
}

// Do not treat arbitrary image URLs, suggested accounts or individual
// carousel children as posts. The media object must have a stable ID,
// an owner and actual media representation metadata.
function captureLooksLikeMedia(node) {
  return (node.pk != null || node.id != null) &&
    (node.media_type != null || node.is_video != null ||
      /^Graph(?:Image|Video|Sidecar)$/.test(node.__typename || "") ||
      node.carousel_media || node.edge_sidecar_to_children ||
      node.image_versions2 || node.display_resources || node.video_versions || node.video_url);
}

function captureTagTarget(node, username) {
  const tags = Array.isArray(node.usertags?.in) ? node.usertags.in :
    Array.isArray(node.edge_media_to_tagged_user?.edges) ?
      node.edge_media_to_tagged_user.edges.map(edge => edge?.node) : [];
  const owners = tags.map(tag => captureOwner(tag?.user)).filter(Boolean)
    .filter(user => captureSameName(user.username, username));
  return new Set(owners.map(user => user.pk)).size === 1 ? owners[0] : null;
}

async function collectCapture(root, scope, route, accept, stats, acceptProfile, generation) {
  const containers = new Set((Array.isArray(root) ? root : [root])
    .flatMap(envelope => captureCollectionContainers(envelope, scope)));
  const stack = [{node: root, reel: null, storyContext: false, tagged: false}];
  let visited = 0;
  while (stack.length) {
    if (!scope.accepting(generation)) return;
    const {node, reel, storyContext, tagged} = stack.pop();
    if (!node || typeof node !== "object") continue;
    if (++visited > 250000) throw new Error("limit");
    if (Array.isArray(node)) {
      for (const child of node) stack.push({node: child, reel, storyContext, tagged});
      continue;
    }
    // A highlight ID is not a media ID. Only accept items from a reel
    // whose container identifies the selected highlight.
    let nextReel = reel;
    const reelID = typeof node.id === "string" ? /^highlight:([1-9][0-9]{0,29})$/.exec(node.id)?.[1] : null;
    if (Array.isArray(node.items) && (storyContext || reelID || node.reel_type)) {
      nextReel = {
        user: captureOwner(node.user) || captureOwner(node.owner),
        highlight: reelID || (String(node.reel_type || "").includes("highlight") ? captureID(node.id) : null),
      };
    }
    if (captureLooksLikeMedia(node)) {
      stats.candidates++;
      const media = captureMedia(node, reel?.user, 0,
        scope.automatic && scope.kind === "Profile" && ["Posts", "Reels", "Tagged"].includes(route.category));
      if (!media) continue;
      stats.normalized++;
      let category = route.category, target = media.user;
      if (scope.kind === "Post") {
        if (media.code !== scope.value) continue;
        media._capture_detail = true;
      } else if (category === "Highlights") {
        if (reel?.highlight !== route.key ||
            (scope.kind === "Profile" && !captureSameName(media.user.username, scope.value))) continue;
      } else if (category === "Tagged") {
        target = captureTagTarget(node, scope.value);
        if (!target) {
          if (tagged && scope.automatic && scope.kind === "Profile" &&
              media.product_type !== "story" && !reel && media.code)
            await scope.stageTagged(media, generation);
          continue;
        }
      } else {
        if (!captureSameName(media.user.username, scope.value)) continue;
      }
      const isStory = media.product_type === "story" || !!reel;
      if (category === "Stories" || category === "Highlights") {
        if (!isStory || (category === "Stories" && reel?.highlight)) continue;
        if (scope.kind === "Stories" && scope.detail && media.pk !== scope.detail) continue;
      } else {
        if (isStory) continue;
        if (category === "Reels" && media.media_type !== 2) continue;
        // A clip in the profile grid is still a Posts member. The separate
        // Reels collection is populated from its own verified route.
      }
      if (scope.kind === "Profile" && scope.detail === "avatar") continue;
      await accept({category, key: route.key, item: media, target,
        ...(category === "Tagged" ? {tagged_target: target.pk} : {})});
      continue;
    }
    for (const [key, child] of Object.entries(node)) {
      if (!child || typeof child !== "object") continue;
      // Do not descend into unrelated nested profile suggestions, comments,
      // direct messaging or authentication objects.
      if (/^(?:comments|likers|likers_info|suggested_users|suggested_profiles|recommendations|direct_inbox|inbox|viewer|viewer_data|session|credentials|tokens)$/i.test(key))
        continue;
      if (scope.kind === "Profile" && /^(?:xig_user_by_username|xdt_api__v1__users__web_profile_info)$/.test(key)) {
        const profile = child.user || child.data?.user || child;
        const user = captureOwner(profile);
        if (user && captureSameName(user.username, scope.value)) {
          // A profile picture does not establish access to private posts.
          // Only the site's delivered media are accepted separately.
          acceptProfile(user, profile.is_private === true &&
            user.pk !== scope.viewer &&
            (profile.followed_by_viewer === false || profile.friendship_status?.following === false));
        }
      }
      const isReel = /(?:^|_)reels_media(?:__connection)?$|^(?:reels|reel|story_reel)$/.test(key);
      stack.push({node: child, reel: key === "items" ? nextReel : reel,
        storyContext: storyContext || isReel,
        tagged: (tagged && ["edges", "node", "items", "media"].includes(key)) ||
          (route.category === "Tagged" && containers.has(node) && captureTaggedFeedKey(key))});
    }
  }
}


function captureRestriction(root) {
  if (!root || typeof root !== "object") return false;
  const envelopes = Array.isArray(root) ? root : [root];
  for (const value of envelopes) {
    if (!value || typeof value !== "object") continue;
    const errors = Array.isArray(value.errors) ? value.errors : [];
    const incremental = Array.isArray(value.incremental) ? value.incremental : [];
    const candidates = [value, ...errors, ...incremental.flatMap(part =>
      Array.isArray(part?.errors) ? part.errors : [])];
    for (const e of candidates) {
      if (!e || typeof e !== "object") continue;
      const fields = [e.message, e.error_type, e.code, e.extensions?.code,
        e.extensions?.error_type, e.extensions?.message];
      const message = fields.filter(x => typeof x === "string").join(" ").toLowerCase();
      if ([401, 403, 429, "401", "403", "429"].includes(e.code) ||
          [401, 403, 429, "401", "403", "429"].includes(e.extensions?.code) ||
          e.challenge || e.challenge_url || e.checkpoint_url || e.two_factor_required ||
          /login_required|login required|sign.in required|challenge_required|checkpoint|two.factor|consent_required|feedback_required|rate.limit|please wait|try again later|not authorized|access denied|private account|private profile|authentication_required|unauthenticated|forbidden/.test(message))
        return true;
    }
  }
  return false;
}

// Only recognized first-party collection envelopes can establish pagination.
// Nested comments, recommendations and unrelated cursors are not evidence.
function captureCollectionKey(category, key) {
  const patterns = {
    Posts: /(?:feed__user_timeline|user_timeline|polaris_ordered_timeline_connection|edge_owner_to_timeline_media|^timeline$)/i,
    Reels: /(?:clips.*(?:user|connection)|^clips$)/i,
    Tagged: /(?:usertags|tagged.*(?:media|connection)|edge_user_to_photos_of_you|^tagged$)/i,
  };
  return typeof key === "string" && patterns[category]?.test(key) === true;
}

function captureTaggedFeedKey(key) {
  return /^(?:(?:xdt_api__v1__)?usertags(?:__user_id)?(?:__feed)?(?:_+connection(?:_v[0-9]+)?)?|edge_user_to_photos_of_you|tagged_media(?:_connection)?|tagged)$/i.test(key);
}

// Only top-level or explicitly target-bound profile containers establish
// collection pagination or membership. Never search arbitrary nested cursors.
function captureCollectionContainers(root, scope) {
  const data = root?.data;
  if (!data || typeof data !== "object" || Array.isArray(data)) return [];
  const result = [data];
  for (const key of ["user", "node", "xig_user_by_username", "xdt_api__v1__users__web_profile_info"]) {
    const value = data[key];
    const user = value?.user || value?.data?.user || value;
    if (!user || typeof user !== "object") continue;
    const owner = captureOwner(user);
    if (scope?.kind === "Profile" && owner && captureSameName(owner.username, scope.value) &&
        (!scope.user || scope.user.pk === owner.pk)) result.push(user);
    else if (scope?.user && !user.username &&
        captureID(user.pk ?? user.id) === scope.user.pk) result.push(user);
  }
  return result;
}

function capturePagination(root, route, scope) {
  const states = [];
  for (const envelope of Array.isArray(root) ? root : [root]) {
    for (const container of captureCollectionContainers(envelope, scope)) {
      for (const [key, value] of Object.entries(container)) {
        if (!captureCollectionKey(route.category, key)) continue;
        const next = value?.page_info?.has_next_page ?? value?.paging_info?.more_available ??
          value?.more_available;
        if (typeof next === "boolean") states.push(next);
      }
    }
    // Deferred GraphQL responses may deliver page_info separately. Only
    // exact paths at a recognized top-level connection are authoritative.
    const patches = Array.isArray(envelope?.incremental) ? envelope.incremental : [envelope];
    for (const patch of patches) {
      const path = patch?.path;
      if (!Array.isArray(path) || !captureCollectionKey(route.category, path[0])) continue;
      const next = path.length === 1 ? patch.data?.page_info?.has_next_page :
        path.length === 2 && path[1] === "page_info" ? patch.data?.has_next_page : null;
      if (typeof next === "boolean") states.push(next);
    }
  }
  return states.length && states.every(state => state === states[0]) ? states[0] : null;
}

function captureParse(text) {
  if (typeof text !== "string" || text.length > CAPTURE_MAX_BODY) return [];
  const strip = value => value.trim().replace(/^for\s*\(\s*;\s*;\s*\)\s*;\s*/, "");
  const clean = strip(text);
  try { return [JSON.parse(clean)]; } catch {}
  const roots = [];
  function add(value) {
    try { roots.push(JSON.parse(strip(value))); } catch {}
    if (roots.length > 1024) throw new Error("limit");
  }
  // Multipart GraphQL response bodies: parse only the JSON part payloads.
  // Never export MIME headers or raw bodies.
  const boundary = /^--([^\r\n]{1,200})\r?\n/.exec(clean)?.[1];
  if (boundary) {
    const marker = "--" + boundary;
    let part = [], inside = false;
    for (const line of clean.split(/\r?\n/)) {
      if (line === marker || line === marker + "--") {
        if (part.length) {
          const blank = part.indexOf("");
          if (blank >= 0) add(part.slice(blank + 1).join("\n"));
        }
        part = [];
        inside = line === marker;
      } else if (inside) part.push(line);
    }
    return roots;
  }
  // Batched or streamed JSON envelopes, including adjacent objects and
  // newlines inside formatted JSON. Bound traversal by the response size.
  let start = -1, depth = 0, quoted = false, escaped = false;
  for (let i = 0; i < clean.length; i++) {
    const ch = clean[i];
    if (start < 0) {
      if (ch === "{" || ch === "[") { start = i; depth = 1; }
      continue;
    }
    if (quoted) {
      if (escaped) escaped = false;
      else if (ch === "\\") escaped = true;
      else if (ch === '"') quoted = false;
    } else if (ch === '"') quoted = true;
    else if (ch === "{" || ch === "[") depth++;
    else if (ch === "}" || ch === "]") {
      if (--depth === 0) { add(clean.slice(start, i + 1)); start = -1; }
    }
  }
  return roots;
}

function mergeCaptureMedia(old, fresh) {
  if (old.user.pk !== fresh.user.pk || !captureSameName(old.user.username, fresh.user.username) ||
      (old.code && fresh.code && old.code !== fresh.code)) throw new Error("conflict");
  const reconcile = () => {
    if (fresh._capture_detail && !old._capture_detail) return fresh;
    if (old._capture_detail && !fresh._capture_detail) return old;
    if (old._capture_detail && fresh._capture_detail) throw new Error("conflict");
    // A grid cover can have incomplete or inconsistent media type/member
    // information. Preserve its identity and require a detail acquisition.
    return {...old, _capture_incomplete: true};
  };
  if (old.media_type !== fresh.media_type) return reconcile();
  const out = {...old, ...fresh};
  if (old.has_audio === true || fresh.has_audio === true) out.has_audio = true;
  function candidates(a, b) {
    const values = new Map();
    for (const row of [...(a || []), ...(b || [])]) {
      const prior = values.get(row.url) || {};
      const merged = {...prior, ...row};
      for (const key of ["is_hdr", "is_hdr_video", "has_gain_map", "has_audio"])
        if (prior[key] === true || row[key] === true) merged[key] = true;
      if ((prior.width || 0) * (prior.height || 0) > (row.width || 0) * (row.height || 0)) {
        merged.width = prior.width;
        merged.height = prior.height;
      }
      values.set(row.url, merged);
    }
    return [...values.values()];
  }
  if (old._capture_detail || fresh._capture_detail) out._capture_detail = true;
  if (fresh._capture_incomplete && !old._capture_incomplete) return old;
  if (old._capture_incomplete && !fresh._capture_incomplete) {
    delete out._capture_incomplete;
    return out;
  }
  if (old.media_type === 8) {
    if (!old.carousel_media || !fresh.carousel_media) return out;
    if (old.carousel_media.length !== fresh.carousel_media.length ||
        old.carousel_media.some((v, i) => v.pk !== fresh.carousel_media[i].pk)) return reconcile();
    out.carousel_media = old.carousel_media.map((v, i) => mergeCaptureMedia(v, fresh.carousel_media[i]));
  } else if (old.media_type === 1) {
    out.image_versions2 = {candidates: candidates(old.image_versions2?.candidates, fresh.image_versions2?.candidates)};
    out.display_resources = candidates(old.display_resources, fresh.display_resources);
  } else {
    out.video_versions = candidates(old.video_versions, fresh.video_versions);
    // Keep an offered complete DASH manifest if a later observation omits it.
    if (!fresh.video_dash_manifest && old.video_dash_manifest) out.video_dash_manifest = old.video_dash_manifest;
  }
  return out;
}

// Owned by the connection, not an individual capture. Late restrictions
// must remain observable while a debugger is parked or being handed over.
class WorkerRestrictionGuard {
  constructor(c, tabId) {
    this.c = c;
    this.target = {tabId};
    this.frame = null;
    this.loader = null;
    this.pending = new Map();
    this.inflight = new Map();
    this.reads = new Map();
    this.closed = false;
    this.event = (source, method, params) => {
      if (!this.closed && source.tabId === tabId && !source.sessionId)
        this.onEvent(method, params);
    };
    chrome.debugger.onEvent.addListener(this.event);
  }

  reject(reason = "rejected") {
    if (this.closed || this.c.closed || this.c.restricted) return;
    this.c.restricted = reason;
    void this.c.capture?.fail(reason);
    void releaseDebugger(this.c);
    revokeWorker(this.c);
  }

  setLoader(frame) {
    this.frame = frame.id;
    this.loader = frame.loaderId || null;
    // The old document can no longer make progress. Its completed or
    // late responses are still observed below for access restrictions.
    for (const [id, loader] of this.inflight)
      if (loader && this.loader && loader !== this.loader) this.inflight.delete(id);
  }

  onEvent(method, p) {
    if (method === "Page.frameNavigated" && !p.frame.parentId) {
      this.setLoader(p.frame);
      if (/\/(?:accounts\/login|challenge|checkpoint|two_factor)(?:\/|$)/.test(p.frame.url))
        this.reject();
    } else if (method === "Page.navigatedWithinDocument" && p.frameId === this.frame) {
      if (/\/(?:accounts\/login|challenge|checkpoint|two_factor)(?:\/|$)/.test(p.url))
        this.reject();
    } else if (method === "Network.requestWillBeSent") {
      if (p.frameId === this.frame && (!p.type || ["XHR", "Fetch"].includes(p.type)) &&
          captureMetadataURL(p.request?.url)) {
        if (this.inflight.size >= 256) { this.reject("limit"); return; }
        this.inflight.set(p.requestId, p.loaderId || null);
      }
    } else if (method === "Network.responseReceived") {
      const r = p.response;
      if (p.frameId !== this.frame ||
          !(p.type === "Document" || (["XHR", "Fetch"].includes(p.type) &&
            captureMetadataURL(r.url)))) return;
      if ([401, 403, 429].includes(r.status)) { this.reject(); return; }
      if (p.type === "Document" || r.status !== 200 ||
          !/(?:json|javascript|text\/plain|multipart\/mixed)/i.test(r.mimeType || "")) return;
      if (this.pending.size >= 256) { this.reject("limit"); return; }
      this.pending.set(p.requestId, p.loaderId || null);
    } else if (method === "Network.loadingFailed") {
      this.inflight.delete(p.requestId);
      this.pending.delete(p.requestId);
    } else if (method === "Network.loadingFinished") {
      this.inflight.delete(p.requestId);
      if (this.pending.delete(p.requestId) && p.encodedDataLength <= CAPTURE_MAX_BODY)
        void this.read(p.requestId);
    }
  }

  read(id) {
    if (this.reads.has(id)) return this.reads.get(id);
    if (this.closed || this.c.restricted) return Promise.resolve(null);
    if (this.reads.size >= 32) {
      this.reject("limit");
      return Promise.resolve(null);
    }
    const task = (async () => {
      try {
        const body = await chrome.debugger.sendCommand(this.target, "Network.getResponseBody", {requestId: id});
        if (typeof body.body !== "string" || body.body.length > CAPTURE_MAX_BODY) return null;
        const text = body.base64Encoded ?
          new TextDecoder().decode(Uint8Array.from(atob(body.body), x => x.charCodeAt(0))) : body.body;
        const roots = captureParse(text);
        if (roots.some(captureRestriction)) this.reject();
        return roots;
      } catch { return null; }
    })();
    this.reads.set(id, task);
    void task.finally(() => this.reads.delete(id));
    return task;
  }

  activePending() {
    const ids = new Set(this.reads.keys());
    for (const requests of [this.inflight, this.pending])
      for (const [id, loader] of requests)
        if (!loader || !this.loader || loader === this.loader) ids.add(id);
    return ids.size;
  }

  async drain() {
    const deadline = Date.now() + 20000;
    while (!this.closed && !this.c.closed && !this.c.restricted &&
           this.activePending() && Date.now() < deadline)
      await captureSleep(this.c, 100);
    return !this.closed && !this.c.closed && !this.c.restricted && !this.activePending();
  }

  reset() {
    this.inflight.clear();
    this.pending.clear();
    this.frame = null;
    this.loader = null;
  }

  close() {
    this.closed = true;
    this.reset();
    chrome.debugger.onEvent.removeListener(this.event);
  }
}

class BrowserCapture {
  constructor(connection, request, identity, render) {
    this.c = connection;
    this.viewer = request.viewer;
    this.job = request.params.job;
    this.automatic = connection.automatic === true;
    this.visible = this.automatic && connection.workerVisible === true;
    this.focusEmulated = false;
    this.workerWindowId = connection.workerWindowId;
    this.highlights = new Set();
    this.coverage = {};
    this.scanMetrics = {};
    this.stopReason = "";
    this.privateUnavailable = false;
    this.navigationStatus = 0;
    this.kind = request.params.kind;
    this.value = request.params.value;
    this.detail = request.params.detail || "";
    this.identity = identity;
    this.render = render;
    this.target = {tabId: this.automatic ? connection.workerId : connection.tab};
    this.workerGeneration = connection.workerGeneration;
    this.state = "ready";
    this.reason = "";
    this.records = new Map();
    this.observations = 0;
    this.uniqueCount = 0;
    this.taggedVisible = new Set();
    this.taggedPending = new Map();
    this.taggedBytes = 0;
    this.stage = "prepare";
    this.detachReason = "";
    this.stats = {attachments: 0, leaseRecoveries: 0, parkingMs: 0, scrollProbes: 0,
      taggedUnmatched: 0, navigations: 0, navigationMs: 0, settleMs: 0, parseMs: 0,
      responses: 0, bodies: 0, roots: 0, candidates: 0, normalized: 0, bootstrap: 0};
    this.pending = new Map();
    this.inflight = new Map();
    this.pagination = new Map();
    this.paginationOrder = new Map();
    this.requestSequence = 0;
    this.awaitingNavigation = false;
    this.parking = false;
    this.tasks = new Set();
    this.user = null;
    this.bytes = 0;
    this.attached = false;
    this.closed = false;
    this.starting = false;
    this.generation = 0;
    this.activity = performance.now();
    this.frame = null;
    this.loader = null;
    this.route = null;
    this.event = (source, method, params) => {
      if (source.tabId === this.target.tabId && !source.sessionId) this.onEvent(method, params);
    };
    this.detached = (source, reason) => {
      if (source.tabId !== this.target.tabId) return;
      this.attached = false;
      this.detachReason = ["target_closed", "canceled_by_user"].includes(reason) ? reason : "unknown";
      if (["recording", "finishing"].includes(this.state))
        void this.fail(this.automatic && reason === "target_closed" || !this.ownsWorker() ?
          "worker" : reason === "canceled_by_user" ? "debugger-cancelled" : "debugger");
    };
  }

  ownsWorker() {
    return !this.automatic || (!this.c.closed && !this.c.restricted &&
      this.c.workerId === this.target.tabId &&
      this.c.workerGeneration === this.workerGeneration);
  }

  workerTabValid(tab) {
    return !this.automatic || (this.ownsWorker() && tab.id === this.target.tabId &&
      tab.windowId === this.workerWindowId && tab.active === this.visible);
  }

  async inScope() {
    try { return !!captureRoute(this, (await chrome.tabs.get(this.target.tabId)).url); }
    catch { return false; }
  }

  verify() {
    // Coalesce simultaneous response checks only within the same loader.
    if (this.checking?.generation === this.generation) return this.checking.promise;
    const check = {generation: this.generation, promise: this.verifyDocument()};
    this.checking = check;
    return check.promise.finally(() => {
      if (this.checking === check) this.checking = null;
    });
  }

  async verifyDocument() {
    try {
      if (this.closed || this.c.closed || !this.ownsWorker()) return null;
      const tab = await chrome.tabs.get(this.target.tabId);
      const route = captureRoute(this, tab.url);
      if (!route || tab.incognito || !this.workerTabValid(tab)) return null;
      const identity = await this.identity(this.c, this.viewer);
      if (this.closed || this.c.closed || !this.ownsWorker()) return null;
      if (identity && (identity.changed || identity.viewer !== this.viewer)) {
        void this.fail("account");
        return null;
      }
      const actual = identity && captureRoute(this, identity.url);
      if (!actual || actual.category !== route.category || actual.key !== route.key) return null;
      return {...identity, route: actual};
    } catch { return null; }
  }

  async start() {
    if (this.state !== "ready" || this.starting || this.closed || this.c.closed) return;
    if (!this.ownsWorker()) { await this.fail(this.c.restricted || "worker"); return; }
    this.starting = true;
    this.render(this);
    try {
      if (!this.automatic && !(await this.verify())) throw new Error("account");
      if (this.closed || this.c.closed || this.state !== "ready") return;
      chrome.debugger.onEvent.addListener(this.event);
      chrome.debugger.onDetach.addListener(this.detached);
      const previous = this.c.parked;
      let reused = false;
      if (previous) {
        previous.expiry?.();
        this.stage = "lease-drain";
        if (!this.ownsWorker()) throw new Error(this.c.restricted || "worker");
        if (this.c.guard && !await this.c.guard.drain())
          throw new Error(this.c.restricted || (!this.ownsWorker() ? "worker" : "network-busy"));
        if (this.closed || this.c.closed || this.state !== "ready") return;
        if (!this.ownsWorker()) throw new Error(this.c.restricted || "worker");
        if (["canceled_by_user", "target_closed"].includes(previous.detachReason))
          throw new Error(previous.detachReason === "target_closed" ? "worker" : "debugger-cancelled");
        if (this.c.parked === previous && previous.attached && previous.port &&
            previous.target.tabId === this.target.tabId) {
          this.stage = "lease-probe";
          try {
            await chrome.debugger.sendCommand(this.target, "Page.getFrameTree");
            reused = this.c.parked === previous && previous.attached && !!previous.port;
          } catch {
            // Recover an invalid parked lease only at a clean handoff,
            // before starting any navigation for the next detail.
            reused = false;
          }
        }
        if (this.closed || this.c.closed || this.state !== "ready") return;
        if (!this.ownsWorker()) throw new Error(this.c.restricted || "worker");
        if (["canceled_by_user", "target_closed"].includes(previous.detachReason))
          throw new Error(previous.detachReason === "target_closed" ? "worker" : "debugger-cancelled");
        if (!reused) {
          if (this.c.guard && !await this.c.guard.drain())
            throw new Error(this.c.restricted || (!this.ownsWorker() ? "worker" : "network-busy"));
          this.stats.leaseRecoveries++;
          await releaseDebugger(this.c, true);
        }
      }
      if (reused) {
        this.focusEmulated = previous.focusEmulated;
        this.stage = "lease-transfer";
        this.c.parked = null;
        this.port = previous.port;
        previous.port = null;
        const port = this.port;
        if (previous.portDisconnected) port.onDisconnect.removeListener(previous.portDisconnected);
        this.portDisconnected = () => {
          if (this.port === port && !this.closed && ["ready", "recording", "finishing"].includes(this.state))
            void this.fail(this.ownsWorker() ? "debugger" : "worker");
        };
        port.onDisconnect.addListener(this.portDisconnected);
        await previous.dispose();
      } else {
        await releaseDebugger(this.c);
        if (this.closed || this.c.closed || this.state !== "ready") return;
        if (!this.ownsWorker()) throw new Error(this.c.restricted || "worker");
        this.stage = "attach";
        this.stats.attachments++;
        this.port = chrome.runtime.connect({name: "copperminer-capture"});
        this.attachPromise = new Promise((resolve, reject) => {
          const port = this.port;
          const cancelTimeout = captureSchedule(this.c, () => reject(new Error("debugger")), 10000);
          const listener = msg => {
            if (msg.type !== "attached" && msg.type !== "failed") return;
            cancelTimeout();
            port.onMessage.removeListener(listener);
            if (msg.type === "attached") {
              this.focusEmulated = this.automatic && msg.focusEmulated === true;
              resolve();
            } else reject(new Error("debugger"));
          };
          port.onMessage.addListener(listener);
          this.portDisconnected = () => {
            cancelTimeout();
            reject(new Error("debugger"));
            if (["recording", "finishing"].includes(this.state) && this.port === port)
              void this.fail(this.ownsWorker() ? "debugger" : "worker");
          };
          port.onDisconnect.addListener(this.portDisconnected);
          port.postMessage({type: "attach", automatic: this.automatic, tabId: this.target.tabId});
        });
        await this.attachPromise;
      }
      this.attached = true;
      this.stats.focusEmulation = this.focusEmulated ? 1 : 0;
      if (this.closed || this.c.closed || this.state !== "ready") { await this.detach(); return; }
      this.stage = "page-enable";
      if (!reused) await chrome.debugger.sendCommand(this.target, "Page.enable");
      if (this.closed || this.c.closed || this.state !== "ready") { await this.detach(); return; }
      this.stage = "frame-tree";
      const tree = await chrome.debugger.sendCommand(this.target, "Page.getFrameTree");
      if (this.closed || this.c.closed || this.state !== "ready") { await this.detach(); return; }
      this.frame = tree.frameTree.frame.id;
      this.loader = tree.frameTree.frame.loaderId;
      if (this.automatic && this.c.guard) this.c.guard.setLoader(tree.frameTree.frame);
      this.route = this.automatic ? null : captureRoute(this, tree.frameTree.frame.url);
      if (!this.automatic && !this.route) throw new Error("scope");
      this.stage = "network-enable";
      if (!reused) await chrome.debugger.sendCommand(this.target, "Network.enable", {
        maxTotalBufferSize: 24 * 1024 * 1024,
        maxResourceBufferSize: CAPTURE_MAX_BODY,
      });
      if (this.closed || this.c.closed || this.state !== "ready") { await this.detach(); return; }
      if (!this.ownsWorker()) throw new Error(this.c.restricted || "worker");
      this.stage = "recording";
      this.state = "recording";
      this.render(this);
      if (this.automatic) void this.runAutomatic();
    } catch (e) {
      if (!this.closed) await this.fail(this.c.restricted || (!this.ownsWorker() ? "worker" :
        ["scope", "account", "worker", "rejected", "limit", "network-busy", "debugger-cancelled"].includes(e.message) ? e.message : "debugger"));
    } finally {
      this.starting = false;
      if (!this.closed) this.render(this);
    }
  }

  touch() {
    this.activity = performance.now();
    this.wake?.();
  }

  busy() {
    return this.inflight.size || this.pending.size || this.tasks.size;
  }

  onEvent(method, p) {
    if (!["recording", "finishing"].includes(this.state) || this.closed || this.c.closed) return;
    if (method === "Page.loadEventFired") this.touch();
    if (method === "Page.frameNavigated" && !p.frame.parentId) {
      this.touch();
      this.generation++;
      this.resetTagged();
      this.pending.clear();
      // Requests for the new loader may precede frameNavigated. Keep
      // those entries, and discard only retired loaders.
      for (const [id, request] of this.inflight)
        if (request.loader !== p.frame.loaderId) this.inflight.delete(id);
      this.frame = p.frame.id;
      this.loader = p.frame.loaderId;
      this.route = captureRoute(this, p.frame.url);
      // A previous lease's acknowledged cleanup navigation can commit
      // after the next job starts. It has no capture scope or metadata.
      if (!this.route && !(this.automatic && (this.awaitingNavigation || this.parking) &&
          p.frame.url === "about:blank")) this.leftScope(p.frame.url);
    } else if (method === "Page.navigatedWithinDocument" && p.frameId === this.frame) {
      this.touch();
      this.generation++;
      this.resetTagged();
      this.pending.clear();
      this.inflight.clear();
      this.route = captureRoute(this, p.url);
      if (!this.route) this.leftScope(p.url);
    } else if (method === "Network.requestWillBeSent") {
      if (p.frameId === this.frame && (!p.type || ["XHR", "Fetch"].includes(p.type)) &&
          captureMetadataURL(p.request?.url)) {
        if (this.inflight.size >= 256) { void this.fail("limit"); return; }
        this.inflight.set(p.requestId, {loader: p.loaderId, order: ++this.requestSequence});
        this.touch();
      }
    } else if (method === "Network.responseReceived") {
      const r = p.response;
      // A refused document navigation is also an access rejection, not an
      // empty page or a reason to try another extraction route.
      if (p.frameId === this.frame && p.type === "Document") {
        if ([401, 403, 429].includes(r.status)) {
          void this.fail("rejected"); return;
        }
        if ([404, 410].includes(r.status) && captureRoute(this, r.url))
          this.navigationStatus = r.status;
      }
      if (!this.route || p.frameId !== this.frame || p.loaderId !== this.loader ||
          !["XHR", "Fetch"].includes(p.type) || !captureMetadataURL(r.url)) return;
      this.stats.responses++;
      this.touch();
      if (r.status === 401 || r.status === 403 || r.status === 429) {
        void this.fail("rejected"); return;
      }
      if (r.status !== 200 || !/(?:json|javascript|text\/plain|multipart\/mixed)/i.test(r.mimeType || "")) return;
      if (this.pending.size >= 256) { void this.fail("limit"); return; }
      this.pending.set(p.requestId, {generation: this.generation, route: {...this.route},
        order: this.inflight.get(p.requestId)?.order || ++this.requestSequence});
    } else if (method === "Network.loadingFailed") {
      const tracked = this.pending.delete(p.requestId);
      if (this.inflight.delete(p.requestId) || tracked) this.touch();
    } else if (method === "Network.loadingFinished") {
      if (this.inflight.delete(p.requestId) || this.pending.has(p.requestId)) this.touch();
      const record = this.pending.get(p.requestId);
      this.pending.delete(p.requestId);
      if (!record || record.generation !== this.generation ||
          p.encodedDataLength > CAPTURE_MAX_BODY) return;
      if (this.tasks.size >= 32) { void this.fail("limit"); return; }
      const task = this.consume(p.requestId, record);
      this.tasks.add(task);
      void task.finally(() => {
        this.tasks.delete(task);
        this.touch();
      });
    }
  }

  leftScope(url) {
    if (/\/(?:accounts\/login|challenge|checkpoint|two_factor)(?:\/|$)/.test(url)) {
      void this.fail("rejected");
    } else if (this.visible) {
      // An active, explicitly dedicated window can be repurposed by the
      // user. Never replace an unrelated document with a cleanup page.
      relinquishVisibleWorker(this.c);
      void this.fail("worker");
    } else {
      void this.fail("scope");
    }
  }

  async consume(id, record) {
    try {
      if (this.closed || this.c.closed || record.generation !== this.generation) return;
      // Retrieve the completed body before the browser can evict it. Keep
      // it only in this bounded task until the new document is verified.
      const guard = this.automatic ? this.c.guard : null;
      const body = guard ? null :
        await chrome.debugger.sendCommand(this.target, "Network.getResponseBody", {requestId: id});
      const guardedRoots = guard ? await guard.read(id) : null;
      let identity = null;
      const deadline = Date.now() + 10000;
      do {
        if (this.closed || this.c.closed || !["recording", "finishing"].includes(this.state) ||
            record.generation !== this.generation) return;
        identity = await this.verify();
        if (identity) break;
        await captureSleep(this.c, 250);
      } while (this.automatic && Date.now() < deadline);
      if (!identity || identity.route.category !== record.route.category ||
          identity.route.key !== record.route.key) return;
      if (this.closed || this.c.closed || !["recording", "finishing"].includes(this.state) ||
          record.generation !== this.generation) return;
      if (guard ? !guardedRoots : (typeof body.body !== "string" || body.body.length > CAPTURE_MAX_BODY)) return;
      let text = body?.body;
      if (body?.base64Encoded) {
        text = new TextDecoder().decode(Uint8Array.from(atob(text), x => x.charCodeAt(0)));
      }
      // Never retain an unfiltered response body.
      const current = await this.verify();
      if (!current || identity.documentId !== current.documentId ||
          current.route.category !== record.route.category || current.route.key !== record.route.key ||
          record.generation !== this.generation || this.closed ||
          !["recording", "finishing"].includes(this.state)) return;
      const started = performance.now();
      this.stats.bodies++;
      for (const root of guard ? guardedRoots : captureParse(text)) {
        this.stats.roots++;
        if (captureRestriction(root)) { await this.fail("rejected"); return; }
        if (root?.status === "fail" || (Array.isArray(root?.errors) && root.errors.length)) continue;
        const next = capturePagination(root, record.route, this);
        const key = record.route.category + ":" + record.route.key;
        if (next !== null && record.order >= (this.paginationOrder.get(key) || 0)) {
          this.pagination.set(key, next);
          this.paginationOrder.set(key, record.order);
          if (this.scanMetrics[key]) this.scanMetrics[key].paginationSignals++;
        }
        await collectCapture(root, this, record.route,
          entry => this.accept(entry, record.generation), this.stats,
          (user, unavailable) => {
            if (this.accepting(record.generation)) this.acceptProfile(user, unavailable);
          }, record.generation);
      }
      this.stats.parseMs += Math.round(performance.now() - started);
      this.render(this);
    } catch (e) {
      if (e.message === "limit" || e.message === "conflict") void this.fail(e.message);
      // A completed body can be evicted by Chrome. It is not proof of an
      // empty collection; the snapshot is always explicitly partial.
    }
  }

  acceptProfile(user, unavailable = false) {
    if (this.closed || this.c.closed || !["recording", "finishing"].includes(this.state)) return;
    if (this.user && (this.user.pk !== user.pk || !captureSameName(this.user.username, user.username))) {
      void this.fail("account");
      return;
    }
    const before = this.user || {};
    this.user = {...before, ...user};
    this.user.hd_profile_pic_versions = captureCandidates([
      ...(before.hd_profile_pic_versions || []), ...(user.hd_profile_pic_versions || []),
    ]);
    if (unavailable) this.privateUnavailable = true;
  }

  resetTagged() {
    this.stats.taggedUnmatched += this.taggedPending.size;
    this.taggedPending.clear();
    this.taggedVisible.clear();
    this.taggedBytes = 0;
  }

  async stageTagged(media, generation) {
    if (!this.accepting(generation)) return;
    if (this.taggedVisible.has(media.code) && this.user &&
        captureSameName(this.user.username, this.value)) {
      await this.accept({category: "Tagged", key: "", item: media, target: this.user,
        tagged_target: this.user.pk}, generation);
      return;
    }
    const previous = this.taggedPending.get(media.code);
    if (previous && previous.item.pk !== media.pk) throw new Error("conflict");
    const candidate = previous ? mergeCaptureMedia(previous.item, media) : media;
    const bytes = new TextEncoder().encode(JSON.stringify(candidate)).length;
    const total = this.taggedBytes - (previous?.bytes || 0) + bytes;
    if (total > CAPTURE_MAX_SNAPSHOT || (!previous && this.taggedPending.size >= CAPTURE_MAX_ENTRIES)) {
      this.stopReason = "memory-limit";
      return;
    }
    this.taggedBytes = total;
    this.taggedPending.set(media.code, {item: candidate, bytes});
  }

  async confirmTagged(codes, generation) {
    if (!this.accepting(generation)) return;
    for (const code of codes) {
      if (this.taggedVisible.size >= 10000 && !this.taggedVisible.has(code)) {
        this.stopReason = "memory-limit";
        return;
      }
      this.taggedVisible.add(code);
    }
    if (!this.user || !captureSameName(this.user.username, this.value)) return;
    for (const [code, candidate] of this.taggedPending) {
      if (!this.taggedVisible.has(code) || !this.accepting(generation)) continue;
      this.taggedPending.delete(code);
      this.taggedBytes -= candidate.bytes;
      await this.accept({category: "Tagged", key: "", item: candidate.item,
        target: this.user, tagged_target: this.user.pk}, generation);
    }
  }

  accepting(generation) {
    return !this.closed && !this.c.closed && !this.stopReason && !this.parking &&
      generation === this.generation && ["recording", "finishing"].includes(this.state);
  }

  async accept(record, generation = this.generation) {
    if (!this.accepting(generation)) return;
    const {target, ...entry} = record;
    if (this.user && (this.user.pk !== target.pk || !captureSameName(this.user.username, target.username)))
      return;
    this.acceptProfile(target);
    const key = entry.category + ":" + entry.key + ":" + entry.item.pk;
    const size = value => new TextEncoder().encode(JSON.stringify(value)).length;
    // The local poll drains bounded batches. Wait for room instead of
    // treating a large collection or a burst of responses as a final cap.
    const deadline = Date.now() + 20000;
    while (this.accepting(generation)) {
      const previous = this.records.get(key);
      const candidate = previous ? {...entry, item: mergeCaptureMedia(previous.item, entry.item)} : entry;
      const bytes = size(candidate);
      const total = this.bytes - (previous ? size(previous) : 0) + bytes;
      if (total <= CAPTURE_MAX_SNAPSHOT && (previous || this.records.size < CAPTURE_MAX_ENTRIES)) {
        this.bytes = total;
        this.records.set(key, candidate);
        this.observations++;
        return;
      }
      if (bytes > CAPTURE_MAX_SNAPSHOT || Date.now() >= deadline) {
        this.stopReason = "memory-limit";
        return;
      }
      await captureSleep(this.c, 100);
    }
  }


  drain() {
    const records = [...this.records.values()];
    this.records.clear();
    this.bytes = 0;
    return records;
  }

  active() {
    return !this.closed && !this.c.closed && this.ownsWorker() && this.state === "recording";
  }

  async delay(ms) {
    await new Promise(resolve => {
      const wake = () => {
        cancel();
        if (this.wake === wake) this.wake = null;
        resolve();
      };
      const cancel = captureSchedule(this.c, wake, ms);
      this.wake = wake;
    });
    return this.active();
  }

  async readBootstrap(identity) {
    const generation = this.generation;
    const results = await chrome.scripting.executeScript({
      target: {tabId: this.target.tabId, documentIds: [identity.documentId]},
      func: () => {
        const values = [];
        let total = 0;
        for (const script of document.querySelectorAll('script[type="application/json"]')) {
          const text = script.textContent || "";
          if (!/(?:image_versions2|display_resources|video_versions|video_url|carousel_media|GraphImage|GraphVideo|GraphSidecar|xig_user_by_username|xdt_api__v1__users__web_profile_info)/.test(text))
            continue;
          total += text.length;
          if (total > 8 * 1024 * 1024) break;
          values.push(text);
        }
        return {url: location.href, values};
      },
    });
    const result = results[0]?.result;
    const route = result && captureRoute(this, result.url);
    if (this.closed || this.c.closed || !["recording", "finishing"].includes(this.state) ||
        results.length !== 1 || !route || results[0].documentId !== identity.documentId ||
        route.category !== identity.route.category || route.key !== identity.route.key) return null;
    const current = await this.verify();
    if (!current || current.documentId !== identity.documentId ||
        current.route.category !== route.category || current.route.key !== route.key ||
        generation !== this.generation) return null;
    for (const value of result.values) {
      for (const root of captureParse(value)) {
        this.stats.bootstrap++;
        if (captureRestriction(root)) { await this.fail("rejected"); return null; }
        if (root?.status === "fail" || (Array.isArray(root?.errors) && root.errors.length)) continue;
        const next = capturePagination(root, route, this);
        if (next !== null && !this.pagination.has(route.category + ":" + route.key))
          this.pagination.set(route.category + ":" + route.key, next);
        await collectCapture(root, this, route,
          entry => this.accept(entry, generation), this.stats,
          (user, unavailable) => {
            if (this.accepting(generation)) this.acceptProfile(user, unavailable);
          }, generation);
      }
    }
    return generation === this.generation ? route : null;
  }

  async navigate(url) {
    const expected = captureRoute(this, url);
    if (!this.active() || !expected) throw new Error("scope");
    const previous = this.generation;
    this.route = null;
    this.awaitingNavigation = true;
    this.navigationStatus = 0;
    this.pending.clear();
    this.inflight.clear();
    this.pagination.delete(expected.category + ":" + expected.key);
    this.paginationOrder.delete(expected.category + ":" + expected.key);
    this.scanMetrics[expected.category + ":" + expected.key] = {
      visibleSamples: 0, hiddenSamples: 0, maxRenderedTiles: 0, scrollMoves: 0,
      scrollAttempts: 0, maxScrollRange: 0, paginationSignals: 0,
    };
    this.resetTagged();
    if (this.c.guard && !await this.c.guard.drain())
      throw new Error(this.c.restricted || (!this.ownsWorker() ? "worker" : "network-busy"));
    if (!this.active()) throw new Error(this.c.restricted || "worker");
    this.stats.navigations++;
    await workerNavigate(this.c, this.workerGeneration, url);
    const deadline = Date.now() + 30000;
    while (this.active() && Date.now() < deadline) {
      const tab = await chrome.tabs.get(this.target.tabId);
      if (this.generation !== previous && tab.status === "complete") {
        if ([404, 410].includes(this.navigationStatus)) throw new Error("unavailable");
        const identity = await this.verify();
        if (identity) {
          if (identity.route.category !== expected.category || identity.route.key !== expected.key)
            throw new Error("scope");
          if (this.kind === "Post") {
            if (!this.active()) throw new Error(this.c.restricted || "worker");
            await chrome.scripting.executeScript({
              target: {tabId: this.target.tabId, documentIds: [identity.documentId]},
              func: () => {
                for (const media of document.querySelectorAll("video,audio")) media.pause();
              },
            });
          }
          if (!this.active()) throw new Error(this.c.restricted || "worker");
          this.awaitingNavigation = false;
          return identity;
        }
      }
      await this.delay(500);
    }
    throw new Error("navigation");
  }

  async inspectPage(identity, scroll, probe = false) {
    if (!this.active()) throw new Error("cancelled");
    if (this.automatic) {
      const tab = await chrome.tabs.get(this.target.tabId);
      if (!this.active() || !this.workerTabValid(tab)) throw new Error("worker");
    }
    const results = await chrome.scripting.executeScript({
      target: {tabId: this.target.tabId, documentIds: [identity.documentId]},
      args: [scroll, this.automatic && !this.visible && !this.focusEmulated, probe, identity.url],
      func: (move, protectFocus, reenter, expectedUrl) => {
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
      },
    });
    if (!this.ownsWorker()) throw new Error("worker");
    if (this.automatic) {
      const tab = await chrome.tabs.get(this.target.tabId);
      if (!this.workerTabValid(tab)) throw new Error("worker");
    }
    if (results[0]?.result?.revoked) {
      // The renderer refused the mutation. Do not retry it on a focused
      // document or infer that the collection has reached its end.
      throw new Error("worker");
    }
    if (results.length !== 1 || results[0].documentId !== identity.documentId ||
        results[0]?.result?.scopeChanged) throw new Error("scope");
    return results[0].result;
  }

  async timed(field, operation) {
    const start = performance.now();
    try { return await operation(); }
    finally { this.stats[field] += Math.round(performance.now() - start); }
  }

  settle(interval = 1600) {
    return this.timed("settleMs", () => this.waitQuiet(interval));
  }

  async waitQuiet(interval) {
    // Network responses remain bound to the current loader and account.
    // Wait for pending media responses before moving to another collection.
    const start = performance.now();
    const deadline = start + 20000;
    const running = () => !this.closed && !this.c.closed && this.ownsWorker() &&
      ["recording", "finishing"].includes(this.state);
    let observedBusy = false;
    let quiet = start;
    while (running() && performance.now() < deadline) {
      const now = performance.now();
      const busy = this.busy();
      // Even if a completion arrives between polls, touch() records it.
      // Busy-to-idle is also handled explicitly for asynchronous tasks.
      if (busy || observedBusy) quiet = now;
      observedBusy = !!busy;
      const remaining = interval - (now - Math.max(quiet, this.activity));
      if (!busy && remaining <= 0) return true;
      await this.delay(Math.min(deadline - now, busy ? 250 : remaining));
    }
    return false;
  }

  async scanPage(url, scrolling) {
    const before = this.observations, responses = this.stats.responses;
    this.scanning = captureRoute(this, url);
    const identity = await this.timed("navigationMs", () => this.navigate(url));
    const route = identity.route;
    const key = route.category + ":" + route.key;
    if (!await this.settle()) { this.coverage[key] = "network-busy"; return []; }
    if (!await this.timed("parseMs", () => this.readBootstrap(identity))) throw new Error("scope");
    this.bootstrapGeneration = this.generation;
    const links = new Set();
    let stable = 0, signature = "", stalled = 0, boundary = "", boundarySamples = 0;
    const probes = new Set();
    while (this.active()) {
      if (this.stopReason) {
        this.coverage[key] = this.stopReason;
        return [...links];
      }
      const current = await this.verify();
      if (!current || current.documentId !== identity.documentId ||
          current.route.category !== route.category || current.route.key !== route.key)
        throw new Error("scope");
      const generation = this.generation;
      const page = await this.inspectPage(current, scrolling);
      if (generation !== this.generation) throw new Error("scope");
      if (!page) { this.coverage[key] = "no-main"; return [...links]; }
      const metrics = this.scanMetrics[key];
      if (metrics) {
        metrics[page.hidden ? "hiddenSamples" : "visibleSamples"]++;
        metrics.maxRenderedTiles = Math.max(metrics.maxRenderedTiles, new Set(page.codes).size);
        if (page.moved) metrics.scrollMoves++;
        metrics.scrollAttempts += page.scrollAttempts;
        metrics.maxScrollRange = Math.max(metrics.maxScrollRange, page.maxScrollRange);
      }
      for (const link of page.links) {
        if (links.size >= 10000) throw new Error("limit");
        links.add(link);
      }
      if (route.category === "Tagged") await this.confirmTagged(page.codes, generation);
      const now = [page.height, page.top, links.size, page.first, page.last, this.uniqueCount].join(":");
      const content = [page.height, page.first, page.last, this.uniqueCount].join(":");
      if (content !== boundary) {
        boundary = content;
        boundarySamples = 0;
        probes.clear();
      }
      if (page.bottom) boundarySamples++;
      stalled = now === signature ? stalled + 1 : 0;
      stable = page.bottom ? stalled : 0;
      signature = now;
      this.render(this);
      const next = this.pagination.get(key);
      // Re-enter the visible boundary by ordinary scrolling. Repeated
      // writes of the same scrollTop do not produce a new scroll event.
      // Some grids do not expose recognized pagination metadata. Give a
      // scrollable nonempty grid one bounded re-entry before reporting a
      // visible end; never treat an unknown cursor as proof of exhaustion.
      const probeUnknown = next === undefined && page.codes.length && page.scrollable;
      if (scrolling && page.bottom && !this.busy() &&
          (next === true ? [3, 7].includes(boundarySamples) :
            probeUnknown && boundarySamples === 3) && !probes.has(boundarySamples)) {
        probes.add(boundarySamples);
        const moved = await this.inspectPage(current, true, true);
        if (generation !== this.generation) throw new Error("scope");
        if (metrics && moved) {
          metrics.scrollAttempts += moved.scrollAttempts;
          metrics.maxScrollRange = Math.max(metrics.maxScrollRange, moved.maxScrollRange);
        }
        if (moved?.moved) {
          this.stats.scrollProbes++;
          if (metrics) metrics.scrollMoves++;
          if (!await this.settle(500)) { this.coverage[key] = "network-busy"; return [...links]; }
          continue;
        }
      }
      if ((!scrolling || this.privateUnavailable || (stable >= 1 && next === false) ||
          (next === true ? boundarySamples >= 12 : stable >= (probeUnknown ? 6 : 3)) ||
          (stalled >= 10 && !page.bottom)) && !this.busy()) {
        this.coverage[key] = this.privateUnavailable ? "access-limited" : scrolling ?
          (stalled >= 10 && !page.bottom ? "scroll-stalled" : next === true ? "pagination-stalled" :
            next === false ? "pagination-end" : "visible-end") : "page-observed";
        if (route.category === "Tagged" && this.taggedPending.size &&
            ["pagination-end", "visible-end"].includes(this.coverage[key]))
          this.coverage[key] = "unmatched-metadata";
        if (this.observations === before && !this.privateUnavailable &&
            !this.pagination.has(key) && this.coverage[key] !== "scroll-stalled" &&
            this.coverage[key] !== "unmatched-metadata")
          this.coverage[key] = this.stats.responses > responses ? "no-matching-metadata" : "no-response";
        return [...links];
      }
      // Intermediate scrolls need layout time. Keep the full quiet
      // interval at a possible boundary and always drain tracked work.
      if (!await this.settle(page.bottom || stalled ? 1600 : 500)) {
        this.coverage[key] = "network-busy";
        return [...links];
      }
    }
    return [...links];
  }

  async scanSafely(url, scrolling) {
    try {
      return await this.scanPage(url, scrolling);
    } catch (e) {
      const route = captureRoute(this, url);
      if (route && this.kind === "Profile" && !this.detail &&
          route.category !== "Posts" && ["scope", "navigation"].includes(e.message) && this.active()) {
        // A missing secondary tab can redirect to the profile. Never
        // continue through login, challenge or an unrelated document.
        const current = await this.verify();
        if (current &&
            (current.route.category === "Posts" || current.route.category === route.category) &&
            await this.settle()) {
          const verified = await this.verify();
          if (!verified || verified.documentId !== current.documentId ||
              verified.route.category !== current.route.category ||
              verified.route.key !== current.route.key) throw e;
          this.coverage[route.category + ":" + route.key] =
            e.message === "scope" ? "redirected" : "navigation-timeout";
          return [];
        }
      }
      if (e.message !== "unavailable") {
        if (route && ["scope", "navigation"].includes(e.message))
          this.coverage[route.category + ":" + route.key] = e.message;
        throw e;
      }
      if (route) this.coverage[route.category + ":" + route.key] = "unavailable";
      // Continue only if this ordinary 404/410 document still identifies
      // the same viewer. Otherwise stop and retain earlier verified rows.
      const current = await this.identity(this.c, this.viewer);
      if (current?.changed) throw new Error("account");
      if (!current || current.viewer !== this.viewer) {
        this.stopReason = "unavailable";
        await this.finishPartial("unavailable", true);
      }
      return [];
    }
  }

  async runAutomatic() {
    const base = "https://www.instagram.com/";
    const name = this.value;
    const more = () => this.active() && !this.privateUnavailable && !this.stopReason;
    try {
      if (this.kind === "Profile") {
        const route = this.detail || "posts";
        const path = ["posts", "avatar"].includes(route) ? name + "/" : name + "/" + route + "/";
        const links = await this.scanSafely(base + path, route !== "avatar");
        if (!this.detail && more()) {
          // Follow only first-party story/highlight links actually present
          // on the target profile. Never guess highlight IDs.
          let story = null;
          for (const link of links) {
            let url;
            try { url = new URL(link); } catch { continue; }
            if (url.origin !== base.slice(0, -1)) continue;
            const parts = url.pathname.split("/").filter(Boolean);
            if (parts[0] === "stories" && parts[1] === "highlights" &&
                parts.length === 3 && /^[1-9][0-9]{0,29}$/.test(parts[2])) {
              if (this.highlights.size < 100) this.highlights.add(parts[2]);
            } else if (parts[0] === "stories" && captureSameName(parts[1], name) &&
                parts.length >= 2 && parts.length <= 3) story = base + "stories/" + name + "/";
          }
          for (const sub of ["reels", "tagged"]) {
            if (!more()) break;
            await this.scanSafely(base + name + "/" + sub + "/", true);
          }
          if (story && more()) await this.scanSafely(story, false);
          for (const id of this.highlights) {
            if (!more()) break;
            await this.scanSafely(base + "stories/highlights/" + id + "/", false);
          }
        }
      } else {
        const path = this.kind === "Stories" ? "stories/" + name + "/" + (this.detail ? this.detail + "/" : "") :
          this.kind === "Highlights" ? "stories/highlights/" + name + "/" :
          (this.detail === "reel" ? "reel/" : "p/") + name + "/";
        await this.scanSafely(base + path, false);
      }
      if (this.active()) {
        if (this.navigationStatus === 404 || this.navigationStatus === 410)
          await this.finishPartial("unavailable", false);
        else await this.finish();
      }
    } catch (e) {
      if (this.active()) await this.fail(["scope", "account", "limit", "conflict", "navigation", "unavailable", "worker", "rejected", "network-busy"].includes(e.message) ?
        e.message : "debugger");
    }
  }

  async parkOnBlank() {
    this.parking = true;
    this.route = null;
    // Retain the debugger and the restriction guard, not the live site
    // document. No new metadata is accepted after the verified snapshot.
    await workerNavigate(this.c, this.workerGeneration, "about:blank");
    const deadline = Date.now() + 10000;
    while (!this.closed && this.state === "finishing" && this.ownsWorker() &&
           Date.now() < deadline) {
      const tree = await chrome.debugger.sendCommand(this.target, "Page.getFrameTree");
      const frame = tree.frameTree.frame;
      if (frame.url === "about:blank") {
        this.c.guard?.setLoader(frame);
        if (this.c.guard && !await this.c.guard.drain())
          throw new Error(this.c.restricted || (!this.ownsWorker() ? "worker" : "network-busy"));
        if (!this.closed && this.state === "finishing" && this.ownsWorker()) return;
        break;
      }
      await captureSleep(this.c, 100);
    }
    throw new Error(this.c.restricted || (!this.ownsWorker() ? "worker" : "navigation"));
  }

  async finish() {
    if (this.state !== "recording" || this.closed) return;
    this.state = "finishing";
    this.render(this);
    try {
      if (this.busy() && !await this.settle()) {
        this.stopReason ||= "network-busy";
        if (this.closed || this.state !== "finishing") return;
        // An unsettled capture must not authorize complete detail metadata.
      }
      if (this.closed || this.state !== "finishing") return;
      const identity = await this.verify();
      if (!identity) { await this.fail("account"); return; }
      const generation = this.generation;
      // Document identity does not imply immutable bootstrap metadata.
      const route = await this.timed("parseMs", () => this.readBootstrap(identity));
      if (!route) { await this.fail("scope"); return; }
      if (this.busy() && !await this.settle()) this.stopReason ||= "network-busy";
      const final = await this.verify();
      if (!final || final.documentId !== identity.documentId) { await this.fail("account"); return; }
      if (generation !== this.generation || route.category !== final.route.category ||
          route.key !== final.route.key || identity.route.category !== route.category ||
          identity.route.key !== route.key) { await this.fail("scope"); return; }
      if (this.closed || this.state !== "finishing") return;
      if (this.busy()) this.stopReason ||= "network-busy";
      if (!this.user || (!this.observations && !this.hasAvatar())) {
        await this.fail("empty"); return;
      }
      if (!this.automatic) this.c.documentId = final.documentId;
      if (this.automatic && this.kind === "Post" && this.attached && !this.stopReason && !this.c.restricted) {
        // No unresolved access check or old document may authorize the
        // next detail job. Reverify after the asynchronous drain.
        this.stage = "lease-park";
        if (this.c.guard && !await this.c.guard.drain()) {
          await this.fail(this.c.restricted || (!this.ownsWorker() ? "worker" : "network-busy"));
          return;
        }
        if (this.closed || this.c.closed || this.state !== "finishing") return;
        const verified = await this.verify();
        if (!verified || verified.documentId !== final.documentId || generation !== this.generation ||
            verified.route.category !== route.category || verified.route.key !== route.key) {
          await this.fail(this.c.restricted || (!this.ownsWorker() ? "worker" : "account"));
          return;
        }
        if (this.closed || this.c.closed || this.state !== "finishing") return;
        if (this.busy() || this.c.guard?.activePending()) {
          await this.fail("network-busy");
          return;
        }
        await this.timed("parkingMs", () => this.parkOnBlank());
        if (this.closed || this.c.closed || this.state !== "finishing" || !this.ownsWorker()) return;
        this.c.parked = this;
        this.expiry = captureSchedule(this.c, () => {
          if (this.c.parked === this) void releaseDebugger(this.c);
        }, 15000);
      } else await this.detach();
      if (this.closed || this.c.closed || this.state !== "finishing") return;
      this.snapshot = {state: "finished", viewer: this.viewer, user: this.user,
        automatic: this.automatic, visible: this.visible, stats: {...this.stats,
          taggedUnmatched: this.stats.taggedUnmatched + this.taggedPending.size}, coverage: {...this.coverage},
        scanMetrics: this.scanMetrics,
        stopReason: this.stopReason, records: this.drain()};
      this.state = "finished";
      this.render(this);
    } catch (e) {
      if (!this.closed) await this.fail(this.c.restricted || (!this.ownsWorker() ? "worker" :
        ["limit", "conflict", "network-busy", "navigation"].includes(e.message) ? e.message : "debugger"));
    }
  }

  detach(keepPage = false) {
    if (!this.detachPromise) this.detachPromise = this.detachImpl(keepPage);
    return this.detachPromise;
  }

  async detachImpl(keepPage) {
    chrome.debugger.onEvent.removeListener(this.event);
    chrome.debugger.onDetach.removeListener(this.detached);
    this.wake?.();
    this.pending.clear();
    this.inflight.clear();
    this.attached = false;
    const port = this.port;
    this.port = null;
    if (port) {
      if (this.portDisconnected) port.onDisconnect.removeListener(this.portDisconnected);
      // Wait for the worker's detach acknowledgement. If the connection
      // disappears first, its disconnect handler releases the lease.
      await new Promise(resolve => {
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          cancelTimeout();
          try { port.onMessage.removeListener(listener); } catch {}
          try { port.disconnect(); } catch {}
          resolve();
        };
        const listener = msg => { if (msg.type === "detached") finish(); };
        const cancelTimeout = captureSchedule(this.c, finish, 3000);
        port.onMessage.addListener(listener);
        port.onDisconnect.addListener(finish);
        try { port.postMessage({type: "detach"}); } catch { finish(); }
      });
      if (this.automatic) this.c.guard?.reset();
      // Release the renderer, decoders and any pending site requests
      // between jobs without closing and recreating the worker tab.
      if (!keepPage && !this.parking && this.automatic && this.ownsWorker()) {
        try { await workerNavigate(this.c, this.workerGeneration, "about:blank"); } catch {}
      }
    }
  }

  hasAvatar() {
    return this.kind === "Profile" && ["", "avatar"].includes(this.detail) &&
      !!(this.user?.profile_pic_url || this.user?.profile_pic_url_hd ||
        this.user?.hd_profile_pic_versions?.length);
  }

  async finishPartial(reason, knownUnavailable) {
    if (this.closed || this.c.closed || !["recording", "finishing"].includes(this.state)) return;
    this.state = "stopping";
    this.stopReason ||= reason;
    if (this.scanning) this.coverage[this.scanning.category + ":" + this.scanning.key] ||= reason;
    // Do not read the new document or start more navigation. Earlier
    // records were already bound to the verified account and target.
    let identity = null;
    try {
      // A revoked worker may be closed or now user-owned. Verify the
      // original consent document, never touch the revoked worker.
      identity = reason === "worker" ? await currentCaptureIdentity(this.c, this.viewer) :
        await this.identity(this.c, this.viewer);
    } catch {}
    if (this.closed || this.c.closed) return;
    if (this.c.restricted || identity?.changed || (identity && identity.viewer !== this.viewer) ||
        (!identity && !knownUnavailable)) {
      this.state = "failed";
      this.reason = "account";
      this.records.clear();
      await this.detach();
      this.render(this);
      return;
    }
    if (!this.user || (!this.observations && !this.hasAvatar())) {
      this.state = "failed";
      this.reason = "empty";
      await this.detach();
      this.render(this);
      return;
    }
    if (!this.automatic && identity?.documentId) this.c.documentId = identity.documentId;
    await this.detach();
    if (this.closed || this.c.closed || this.state !== "stopping") return;
    this.snapshot = {state: "finished", viewer: this.viewer, user: this.user,
      automatic: this.automatic, visible: this.visible, records: this.drain(), stats: {...this.stats},
      coverage: {...this.coverage}, scanMetrics: this.scanMetrics, stopReason: this.stopReason};
    this.state = "finished";
    this.render(this);
  }

  async fail(reason) {
    if (this.closed || this.c.closed || ["failed", "finished", "stopping"].includes(this.state)) return;
    if (this.automatic && (["scope", "navigation", "unavailable"].includes(reason) ||
        (reason === "worker" && this.kind === "Profile" && !this.c.restricted)) &&
        ["recording", "finishing"].includes(this.state) &&
        (this.observations || this.hasAvatar())) {
      await this.finishPartial(reason, reason === "unavailable");
      return;
    }
    this.state = "failed";
    this.reason = reason;
    this.stats.guardPending = this.c.guard?.activePending() || 0;
    this.records.clear();
    this.snapshot = null;
    await this.detach();
    this.render(this);
  }

  async dispose() {
    this.closed = true;
    this.records.clear();
    this.snapshot = null;
    await this.detach();
    // Attachment may have been awaiting a Chrome permission response.
    if (this.attachPromise) {
      try { await this.attachPromise; } catch {}
      await this.detach();
    }
  }
}
