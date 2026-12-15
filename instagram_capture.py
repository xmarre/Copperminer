"""Validate and index a bounded snapshot of explicitly captured Instagram media."""

import re
from urllib.parse import urlsplit

from instagram_api import Error, Intervention, Unavailable, pk, cdn, normalize
from instagram_archive import digest, avatar, parts
from instagram_capture_index import CaptureIndex

CATEGORIES = ("Posts", "Reels", "Tagged", "Stories", "Highlights", "Profile Pictures")


def owner(row):
    user = row.get("user")
    if not isinstance(user, dict):
        raise Error("Captured media has no verified owner.")
    if not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", str(user.get("username", ""))):
        raise Error("Captured media has no verified username.")
    pk(user)
    return user


def discover_capture(c, url, kind, value, detail):
    # Preserve the browser's reel route for individual media URLs.
    capture_detail = detail
    if kind == "Post":
        segments = urlsplit(normalize(url)).path.strip("/").split("/")
        if segments[-1] == "embed":
            segments.pop()
        if len(segments) < 2 or segments[-1] != value:
            raise Error("Capture URL does not match the requested post.")
        capture_detail = "reel" if segments[-2] in ("reel", "reels", "tv") else ""
    snapshot = c.capture(kind, value, capture_detail)
    index = snapshot.get("index")
    if not isinstance(index, CaptureIndex):
        index = CaptureIndex()
        records = snapshot.get("records")
        if not isinstance(records, list):
            raise Error("Invalid browser capture result.")
        index.add(records)
    try:
        if snapshot.get("viewer") != c.viewer:
            raise Intervention("Capture account changed. Discover again.")
        user = snapshot.get("user")
        if not isinstance(user, dict):
            raise Error("Capture has no verified target account.")
        uid = pk(user)
        name = str(user.get("username", ""))
        if not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", name):
            raise Error("Invalid capture target account.")
        if kind in ("Profile", "Stories") and name.lower() != value.lower():
            raise Error("Captured profile does not match the requested target.")
        labels = {}
        for record in index.records():
            if not isinstance(record, dict):
                raise Error("Invalid capture record.")
            category, key, item = record.get("category"), record.get("key", ""), record.get("item")
            if category not in CATEGORIES[:-1] or not isinstance(key, str) or not isinstance(item, dict):
                raise Error("Invalid capture collection.")
            if ((category == "Highlights" and not re.fullmatch(r"[0-9]{1,30}", key))
                    or (category != "Highlights" and key)):
                raise Error("Invalid capture collection identifier.")
            author = owner(item)
            if category == "Tagged" and record.get("tagged_target") != uid:
                raise Error("Captured tagged post has no matching target.")
            if category != "Tagged" and (pk(author) != uid or author["username"].lower() != name.lower()):
                raise Error("Captured media belongs to a different account.")
            if kind == "Post" and (item.get("code") != value or category not in ("Posts", "Reels")):
                raise Error("Captured post does not match the requested post.")
            if kind == "Stories" and (category != "Stories" or (detail and pk(item) != detail)):
                raise Error("Captured story does not match the requested story.")
            if kind == "Highlights" and (category != "Highlights" or key != value):
                raise Error("Captured highlight does not match the requested highlight.")
            if kind == "Profile" and detail:
                required = {"posts": "Posts", "reels": "Reels", "tagged": "Tagged"}[detail]
                if category != required:
                    raise Error("Captured collection does not match the requested profile tab.")
            handle = category + ":" + key
            labels[handle] = category if not key else "Highlight " + key
        # A profile picture is a separate representation of the target profile,
        # never an arbitrary image URL from the response.
        if kind == "Profile" and not detail and (
                any(cdn(str(user.get(k, ""))) for k in ("profile_pic_url", "profile_pic_url_hd"))
                or user.get("hd_profile_pic_versions")):
            picture = avatar(user)
            index.add([{"category": "Profile Pictures", "key": "", "item": picture}])
            labels["Profile Pictures:"] = "Profile Pictures"
        counts = index.counts()
        if not counts:
            raise Intervention("No supported media metadata captured. Browse the target and capture again.")

        plan = dict(kind=kind, value=value, detail=detail, scope=c.scope, root=digest(url),
                    user=user, albums={}, captured=index, capture=True, incomplete=True,
                    automatic=snapshot.get("automatic") is True)
        tree = dict(name="@" + name + " (captured)", type="category", url="ig:root",
                    adapter="instagram", albums=[], children=[], incomplete=True, _instagram=plan)
        for handle, count in counts.items():
            category, key = handle.split(":", 1)
            album = "ig:" + handle
            plan["albums"][album] = (category, key, labels[handle])
            tree["albums"].append(dict(name=labels[handle] + " (" + str(count) + " captured)", url=album))
        coverage = snapshot.get("coverage", {})
        metrics = snapshot.get("scanMetrics", {})
        hidden_stall = False
        if isinstance(coverage, dict):
            for handle, status in coverage.items():
                if isinstance(handle, str) and re.fullmatch(r"(?:Posts|Reels|Tagged|Stories|Highlights):[0-9]*", handle) and status in (
                        "scope", "navigation", "cancelled", "redirected", "navigation-timeout", "no-response", "no-matching-metadata",
                        "visible-end", "pagination-end", "pagination-stalled", "page-observed", "no-main", "network-busy", "scroll-stalled", "memory-limit", "time-limit", "unavailable", "access-limited", "unmatched-metadata", "worker"):
                    row = metrics.get(handle) if isinstance(metrics, dict) else None
                    fields = ("visibleSamples", "hiddenSamples", "maxRenderedTiles",
                              "scrollMoves", "scrollAttempts", "maxScrollRange", "paginationSignals")
                    suffix = ""
                    if isinstance(row, dict) and all(type(row.get(k)) is int and
                            0 <= row[k] <= 10**9 for k in fields):
                        suffix = " " + ", ".join(f"{k}={row[k]}" for k in fields) + "."
                        if (row["hiddenSamples"] and not row["visibleSamples"] and
                                status in ("pagination-stalled", "visible-end", "scroll-stalled")):
                            hidden_stall = True
                    c.log(f"Browser scan {handle.rstrip(':')}: {status}. "
                          f"{counts.get(handle, 0)} indexed entries." + suffix)
        if hidden_stall:
            c.log("The collection stopped while Chrome reported its renderer hidden. "
                  "Background pagination is incomplete; the diagnostics distinguish renderer visibility "
                  "from actual scroll progress.")
        if snapshot.get("stopReason") in ("memory-limit", "time-limit", "scope", "navigation", "unavailable", "cancelled", "worker"):
            c.log("Browser scan stopped before all collections were acquired. Retaining verified entries.")
        c.log(f"Captured {sum(counts.values())} entries in {len(counts)} albums. "
              "Only media delivered during this browsing session is included.")
        return tree
    except BaseException:
        index.close()
        raise



def refresh_captured(c, plan, category, key, post):
    """Acquire detail through ordinary browser navigation, never API replay."""
    if not plan.get("automatic"):
        raise Unavailable("Automatic navigation is required for targeted media refresh.")
    author = owner(post)
    if category in ("Posts", "Reels", "Tagged"):
        code = post.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", code):
            raise Unavailable("Captured post has no supported detail link.")
        args = ("Post", code, "reel" if category == "Reels" or post.get("product_type") == "clips" else "")
    elif category == "Stories":
        args = ("Stories", author["username"], pk(post))
    elif category == "Highlights":
        args = ("Highlights", key, "")
    elif category == "Profile Pictures":
        args = ("Profile", author["username"], "avatar")
    else:
        raise Unavailable("Captured media has no supported refresh route.")
    c.log("Acquiring media details in the visible capture window." if
          getattr(c, "capture_visible", False) is True else
          "Acquiring media details in the background tab.")
    result = c.capture(*args)
    index = result.get("index")
    try:
        if result.get("viewer") != c.viewer:
            raise Intervention("Capture account changed. Discover again.")
        if result.get("stopReason") or "network-busy" in result.get("coverage", {}).values():
            raise Unavailable("Detail acquisition stopped before metadata settled.")
        user = result.get("user")
        if (not isinstance(user, dict) or pk(user) != pk(author)
                or str(user.get("username", "")).lower() != author["username"].lower()):
            raise Error("Captured media owner changed.")
        if category == "Profile Pictures":
            fresh = avatar(user)
            if pk(fresh) != pk(post):
                raise Error("Profile picture changed. Discover again.")
            return fresh
        records = index.records() if isinstance(index, CaptureIndex) else iter(result.get("records", []))
        for record in records:
            fresh = record.get("item")
            if not isinstance(fresh, dict) or pk(fresh) != pk(post):
                continue
            fresh_owner = owner(fresh)
            if (pk(fresh_owner) != pk(author) or fresh_owner["username"].lower() != author["username"].lower()):
                raise Error("Captured media owner changed.")
            if category in ("Posts", "Reels", "Tagged"):
                if fresh.get("code") != post.get("code") or record.get("category") not in ("Posts", "Reels"):
                    raise Error("Captured post identity changed.")
            elif record.get("category") != category or record.get("key", "") != key:
                raise Error("Captured collection identity changed.")
            if fresh.get("_capture_incomplete"):
                raise Unavailable("Detail page returned incomplete media.")
            parts(fresh)
            # Do not keep expired signed URLs as preferred candidates when
            # this is a refresh. Merge at the caller only for enrichment.
            return fresh
        raise Unavailable("No matching media representation on the detail page.")
    finally:
        if isinstance(index, CaptureIndex):
            if "records" in locals():
                records.close()
            index.close()
