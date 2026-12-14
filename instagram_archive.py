"""Lazy album discovery and per-output Instagram archive index."""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from instagram_api import (
    WEB,
    Client,
    CaptureTransportLost,
    Error,
    Expired,
    Intervention,
    PacingCancelled,
    check,
    normalize,
    parse,
    pk,
    sequence,
)
from instagram_media import (
    belongs,
    characteristics,
    choose,
    compare_quality,
    destination,
    incomplete_video,
    inspection_environment,
    measured_rank,
    matches_attempt,
    needs_upgrade,
    signature,
    transfer,
    file_generation,
    inspect_file,
)

LOCK = threading.Lock()
PRIORITY = [
    "Stories",
    "Highlights",
    "Profile Pictures",
    "Posts",
    "Reels",
    "Tagged",
    "Direct",
]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


@contextmanager
def job(source, log, stop, polite):
    while not LOCK.acquire(timeout=0.2):
        check(stop)
    try:
        check(stop)
        started = time.monotonic()
        client = Client(source, log, stop, polite)
        try:
            client.validate()
            if client.capture_mode is True:
                log(f"Browser connection and account check: {time.monotonic() - started:.3f}s")
            yield client
        finally:
            client.close()
    except (Error, PacingCancelled):
        raise
    except (OSError, sqlite3.Error):
        raise Error(
            "Instagram archive I/O failed. Check output path, space and permissions."
        ) from None
    except Exception:
        raise Error(
            "Unexpected Instagram response or invalid media. The job is incomplete."
        ) from None
    finally:
        LOCK.release()


def label(name):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:36].strip(". ") or "Untitled"
    if re.match(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\.", value, re.I):
        return "_" + value
    return value


def highlight_id(row):
    return pk({"pk": str(row.get("id") or row.get("pk")).split(":")[-1]})


def check_access(c, user):
    uid = pk(user)
    if (
        user.get("is_private")
        and uid != c.viewer
        and not (
            user.get("followed_by_viewer")
            or (user.get("friendship_status") or {}).get("following")
        )
    ):
        if not c.viewer:
            raise Intervention("Private profile. Sign in with an authorized account.")
        if (
            user.get("followed_by_viewer") is False
            or (user.get("friendship_status") or {}).get("following") is False
        ):
            raise Error("Private profile. This account does not follow it.")


def discover(url, log, stop=None, source="", polite=False):
    kind, value, detail = parse(url)
    with job("" if kind == "Direct" else source, log, stop, polite) as c:
        if getattr(c, "capture_mode", False) is True:
            from instagram_capture import discover_capture
            return discover_capture(c, url, kind, value, detail)
        if kind == "Share":
            kind, value, detail = parse(c.share(url))
        if not c.viewer and (
            kind in ("Stories", "Highlights")
            or (kind == "Profile" and detail in ("reels", "tagged"))
        ):
            raise Intervention("Sign in to retrieve this Instagram collection.")
        plan = {
            "kind": kind,
            "value": value,
            "detail": detail,
            "scope": c.scope,
            "root": digest(url),
            "albums": {},
        }
        tree = dict(
            name="Instagram",
            type="category",
            url="ig:root",
            adapter="instagram",
            albums=[],
            children=[],
            _instagram=plan,
        )

        def add(category, key="", name="", node=None):
            handle = "ig:" + category + ":" + key
            plan["albums"][handle] = (category, key, name)
            (node or tree)["albums"].append(dict(name=name or category, url=handle))

        if kind == "Direct":
            plan["value"] = normalize(value)
            add("Direct")
        elif kind == "Post":
            item = c.post(value)
            plan["item"] = item
            add("Reels" if item.get("product_type") == "clips" else "Posts", pk(item))
        elif kind == "Highlights":
            add("Highlights", value, "Highlight " + value)
        else:
            user = c.profile(value)
            uid = pk(user)
            plan["user"] = {"pk": uid, "username": user["username"]}
            tree["name"] = "@" + user["username"]
            check_access(c, user)
            if not c.viewer and kind == "Profile":
                log(
                    "Public session uses unauthenticated HTTP requests. Older posts may be unavailable. "
                    "Select Browser capture for signed-in Chrome acquisition, including stories, highlights, "
                    "tagged posts and the separate Reels feed."
                )
            if kind == "Stories":
                add("Stories", detail)
            elif detail:
                add(detail.title())
            else:
                for category in (
                    ("Stories", "Posts", "Reels", "Tagged", "Profile Pictures")
                    if c.viewer else ("Posts", "Profile Pictures")
                ):
                    add(category)
                if not c.viewer:
                    plan["incomplete"] = False
                    return tree
                group = dict(
                    name="Highlights", type="category", url="ig:highlights", albums=[]
                )

                def add_highlight(row):
                    if not isinstance(row, dict) or not isinstance(
                        row.get("title") or "", str
                    ):
                        raise Error("Invalid highlight metadata.")
                    key = highlight_id(row)
                    if "ig:Highlights:" + key not in plan["albums"]:
                        add(
                            "Highlights",
                            key,
                            row.get("title") or "Highlight " + key,
                            group,
                        )

                try:
                    cursors = set()
                    cursor = None
                    while True:
                        data = c.api(
                            f"highlights/{uid}/highlights_tray/", max_id=cursor
                        )
                        for row in sequence(data, "tray"):
                            add_highlight(row)
                        more = data.get("more_available", False)
                        if not isinstance(more, bool):
                            raise Error("Malformed Instagram highlight pagination.")
                        if not more:
                            break
                        cursor = data.get("next_max_id")
                        if not isinstance(cursor, (str, int)) or not cursor or str(cursor) in cursors:
                            raise Error("Partial Instagram highlight list.")
                        cursors.add(str(cursor))
                    if not group["albums"]:
                        log("No highlights listed.")
                except Error as exc:
                    tree["incomplete"] = True
                    if isinstance(exc, Intervention):
                        plan["blocked"] = str(exc)
                        log(
                            f"Instagram requests stopped. {exc} Resolve this and run Discover Galleries again."
                        )
                    else:
                        log(
                            f"Highlights incomplete. {exc} Run Discover Galleries to retry. Other albums remain available."
                        )
                if group["albums"]:
                    tree["children"].append(group)
        plan["incomplete"] = tree.get("incomplete", False)
        return tree


def avatar(user):
    photos = list(user.get("hd_profile_pic_versions") or [])
    if user.get("hd_profile_pic_url_info"):
        photos.append(user["hd_profile_pic_url_info"])
    url = user.get("profile_pic_url_hd") or user.get("profile_pic_url")
    if url:
        photos.append({"url": url})
    if not photos:
        raise Error("No profile picture available.")
    key = user.get("profile_pic_id") or urlsplit(photos[0]["url"]).path.split("/")[-1]
    return {
        "pk": str(int(digest(str(key)), 16)),
        "user": user,
        "image_versions2": {"candidates": photos},
    }


def parts(post):
    if post.get("media_type") == 8 or post.get("carousel_media"):
        items = sequence(post, "carousel_media")
        if (
            not items
            or len(items) != int(post.get("carousel_media_count") or len(items))
            or len({pk(i) for i in items}) != len(items)
        ):
            raise Error("Incomplete Instagram carousel.")
        return items
    return [post]


def offer_digest(post):
    # Owner avatars are not representations of the post. Keep its identity,
    # sidecar fields, exact media URLs and candidate order (ties are ordered).
    def offer(item):
        out = {k: v for k, v in item.items() if k != "_capture_detail"}
        if "user" in out:
            out["user"] = {k: out["user"].get(k) for k in ("pk", "username")}
        if "carousel_media" in out:
            out["carousel_media"] = [offer(v) for v in out["carousel_media"]]
        return out

    return digest("capture-offer-v2:" + json.dumps(
        offer(post), sort_keys=True, separators=(",", ":")))


def selection_digest(post):
    return digest(json.dumps([(pk(item), choose(item)) for item in parts(post)], sort_keys=True))


def database(root):
    root.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(root / ".instagram.sqlite3")
    version = db.execute("pragma user_version").fetchone()[0]
    if version not in (0, 1, 2, 3):
        db.close()
        raise Error("Unsupported Instagram index version. Update Copperminer.")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS folders(id TEXT PRIMARY KEY, name TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS files(id TEXT, path TEXT PRIMARY KEY, size INTEGER);
      CREATE INDEX IF NOT EXISTS by_media ON files(id);
      CREATE TABLE IF NOT EXISTS scans(id TEXT PRIMARY KEY, head TEXT);
      CREATE TABLE IF NOT EXISTS posts(scope TEXT, pid TEXT, members TEXT, PRIMARY KEY(scope,pid));
      CREATE TABLE IF NOT EXISTS capture_proofs(scope TEXT, pid TEXT, offer TEXT, files TEXT,
        PRIMARY KEY(scope,pid));
      CREATE TABLE IF NOT EXISTS verified(path TEXT PRIMARY KEY, facts TEXT NOT NULL);

    """)
    if version < 3:
        # Legacy ranks were API predictions. Reinspect local files on demand.
        with db:
            db.execute("begin immediate")
            db.execute("drop table if exists quality")
            db.execute("delete from scans")
            db.execute("delete from posts")
            db.execute("pragma user_version=3")
    return db


class Archive:
    def __init__(self, client, db, root, plan, minimum, sidecars, quick):
        self.c, self.db, self.root, self.plan = client, db, root, plan
        self.minimum, self.sidecars, self.quick = minimum, sidecars, quick
        self.saved = self.reused = self.skipped = 0
        self.detail_hits = self.detail_requests = 0
        self.proof_misses = {}
        self.changed_offers = self.selection_changes = 0
        self.detail_seconds = 0.0
        self.browser_lock = threading.Lock()
        self.blocked = None

    def folder(self, user, category, key, name):
        def stable(identity, suggested):
            self.db.execute(
                "insert or ignore into folders values(?,?)", (identity, suggested)
            )
            return self.db.execute(
                "select name from folders where id=?", (identity,)
            ).fetchone()[0]

        path = self.root
        if user:
            uid = pk(user)
            path /= stable(
                "u" + uid, label(user.get("username") or "Account") + "_" + uid
            )
        path /= category
        if category == "Highlights":
            path /= stable("h" + key, label(name) + "_" + key)
        if not path.resolve().is_relative_to(self.root):
            raise Error("Unsafe Instagram folder.")
        path.mkdir(parents=True, exist_ok=True)
        return path

    def existing(self, identity, preferred, row=None, local_only=False):
        matches = []
        for path, size, stored in self.db.execute(
            "select path,size,facts from files left join verified using(path) where id=?",
            (identity,),
        ):
            file = self.root / path
            if not (
                file.resolve().is_relative_to(self.root)
                and file.is_file()
                and file.stat().st_size == size
            ):
                continue
            if local_only and not belongs(file, preferred):
                continue
            info = json.loads(stored) if stored else {}
            try:
                generation = file_generation(file)
            except OSError:
                continue
            changed = info.get("file_generation") != generation
            refresh = info.get("video") and (
                not info.get("inspection_environment")
                or (incomplete_video(info) and (
                    info.get("inspection_environment") != inspection_environment()
                    or (not info.get("inspector") and inspection_environment() != "none")
                ))
            )
            if changed or refresh:
                try:
                    if changed:
                        # Old facts cannot identify the bytes now at this path.
                        inspect_file(file, file.suffix == ".mp4", False, (0, 0))
                    current = characteristics(file)
                    if file_generation(file) != generation:
                        continue
                except (Error, OSError, ValueError, SyntaxError):
                    continue
                updated = {} if changed else dict(info)
                updated.update({k: v for k, v in current.items() if v is not None})
                updated["file_generation"] = generation
                if updated != info or not stored:
                    self.db.execute(
                        "insert or replace into verified values(?,?)",
                        (path, json.dumps(updated)),
                    )
                info = updated
            matches.append((file, info))
        eligible = [pair for pair in matches if not self.filtered(pair[1])]
        offered_filtered = bool(
            row and eligible and any(
                self.filtered(info) and info.get("source") == signature(row)
                for _, info in matches
            )
        )
        if eligible:
            matches = eligible
        if row and row.get("requires_audio"):
            complete = [pair for pair in matches if pair[1].get("audio")]
            if complete:
                matches = complete
        best = max(
            matches,
            key=lambda pair: (
                measured_rank(pair[1]),
                bool(pair[1].get("audio")),
                belongs(pair[0], preferred),
                pair[0].with_suffix("") == preferred,
            ),
            default=(None, None),
        )
        if best[0]:
            # Only compare bitrate between otherwise equivalent video
            # representations of the same codec, and never lose audio.
            for pair in matches:
                if (
                    measured_rank(pair[1]) == measured_rank(best[1])
                    and bool(pair[1].get("audio")) == bool(best[1].get("audio"))
                    and compare_quality(pair[1], best[1]) == 1
                ):
                    best = pair
        if row and best[0]:
            # A previously attempted representation can be incomparable with
            # the canonical file. Reuse it instead of repeatedly downloading it.
            exact = [
                pair for pair in matches
                if (
                    pair[1].get("source") == signature(row)
                    or matches_attempt(row, pair[1], self.quick)
                )
                and (pair[1].get("audio") or not best[1].get("audio"))
            ]
            if exact:
                match = max(exact, key=lambda pair: belongs(pair[0], preferred))
                if compare_quality(best[1], match[1]) != 1:
                    best = match
        return (*best, offered_filtered)

    def filtered(self, info):
        return not info.get("video") and (
            info["width"] < self.minimum[0] or info["height"] < self.minimum[1]
        )

    def reuse(self, existing, base, previous, folder):
        generation = file_generation(existing)
        if previous.get("file_generation") != generation:
            raise Error("Instagram archive file changed during verification.")
        dest = existing if belongs(existing, base) else destination(
            base, existing.suffix, existing, previous, self.c.stop
        )
        if dest != existing and (not dest.exists() or not dest.samefile(existing)):
            # A higher quality copy may have superseded this album's link.
            with NamedTemporaryFile(dir=folder, delete=False) as copy:
                tmp = Path(copy.name)
            tmp.unlink()
            try:
                try:
                    os.link(existing, tmp)
                except OSError:
                    with tmp.open("xb") as target, existing.open("rb") as source:
                        while block := source.read(1024 * 1024):
                            check(self.c.stop)
                            target.write(block)
                check(self.c.stop)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        current = file_generation(existing)
        target = file_generation(dest)
        if current[:4] != generation[:4] or target[2] != current[2]:
            raise Error("Instagram archive file changed during reuse.")
        previous["file_generation"] = target
        return dest

    def store(self, folder, category, key, name, post, item, index):
        pid, mid = pk(post), pk(item)
        identity = (
            "avatar:"
            if category == "Profile Pictures"
            else "direct:"
            if category == "Direct"
            else "media:"
        ) + mid
        base = folder / f"{pid}_{index:02}_{mid}"
        if os.name == "nt" and len(str(base)) > 245:
            raise Error("Select a shorter Instagram output path.")
        row, _ = choose(item)
        existing, previous, offered_filtered = self.existing(identity, base, row)
        # An undersized archived HDR copy must not prevent a new eligible
        # SDR copy from being downloaded. Only skip an already measured
        # undersized source when it is the same offered representation.
        reuse = existing and (
            offered_filtered
            or (
                not needs_upgrade(row, previous, self.quick)
                and (not self.filtered(previous) or previous.get("source") == signature(row))
            )
        )
        if reuse:
            if self.filtered(previous):
                self.skipped += 1
                return
            verified = previous
            dest = self.reuse(existing, base, previous, folder)
            self.reused += 1
        else:
            verified = {}
            try:
                dest = transfer(
                    self.c,
                    item,
                    base,
                    self.minimum,
                    verified=verified,
                    previous=previous if previous and not self.filtered(previous) else None,
                )
            except Expired:
                self.c.log("Refreshing expired media URL.")
                if self.plan.get("capture"):
                    if not self.plan.get("automatic"):
                        raise Error("Captured media URL expired. Enable automatic navigation or capture the target again.") from None
                    fresh = self.acquire(category, key, post)
                elif category in ("Stories", "Highlights"):
                    reel = (
                        "highlight:" + key
                        if category == "Highlights"
                        else pk(self.plan["user"])
                    )
                    fresh = self.c.stories(reel, pid)[0]
                elif category == "Profile Pictures":
                    if not self.c.viewer:
                        user = self.plan["user"]
                        updated = self.c.profile(user["username"])
                        if pk(updated) != pk(user):
                            raise Error("Profile changed.")
                        self.plan["user"] = updated
                    fresh = self.picture()
                elif post.get("code"):
                    fresh = self.c.post(post["code"])
                else:
                    raise
                replacement = next((x for x in parts(fresh) if pk(x) == mid), None)
                if not replacement or pk(fresh) != pid:
                    raise Error("Media changed during URL refresh.")
                dest = transfer(
                    self.c,
                    replacement,
                    base,
                    self.minimum,
                    verified=verified,
                    previous=previous if previous and not self.filtered(previous) else None,
                )
            if not dest:
                if not existing or self.filtered(previous):
                    self.skipped += 1
                    return
                verified = previous
                dest = self.reuse(existing, base, previous, folder)
                self.reused += 1
            else:
                self.saved += 1
        if verified.get("file_generation") != file_generation(dest):
            raise Error("Instagram archive file changed during verification.")
        self.db.execute(
            "insert or replace into files values(?,?,?)",
            (identity, str(dest.relative_to(self.root)), dest.stat().st_size),
        )
        self.db.execute(
            "insert or replace into verified values(?,?)",
            (str(dest.relative_to(self.root)), json.dumps(verified)),
        )
        self.db.commit()
        if self.sidecars:
            code = post.get("code")
            info = dict(
                media_id=mid,
                post_id=pid,
                position=index,
                taken_at=post.get("taken_at"),
                author=(post.get("user") or {}).get("username"),
                caption=(post.get("caption") or {}).get("text"),
                description=item.get("accessibility_caption"),
                shortcode=code,
                url=WEB + "p/" + code + "/"
                if code and category in ("Posts", "Reels", "Tagged")
                else None,
                highlight=name if category == "Highlights" else None,
                width=verified.get("width"),
                height=verified.get("height"),
            )
            with NamedTemporaryFile(dir=folder, delete=False) as sidecar:
                tmp = Path(sidecar.name)
            try:
                tmp.write_text(
                    json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                os.replace(tmp, dest.with_suffix(".json"))
            finally:
                tmp.unlink(missing_ok=True)

        return dest

    def picture(self):
        user = self.plan["user"]
        if self.c.viewer:
            full = self.c.api(f"users/{pk(user)}/info/")["user"]
            if pk(full) != pk(user):
                raise Error("Profile changed.")
            return avatar(full)
        return avatar(user)

    def batches(self, category, key):
        p = self.plan
        if p.get("capture"):
            from instagram_capture_index import CaptureIndex
            if isinstance(p["captured"], CaptureIndex):
                yield from p["captured"].batches(category + ":" + key)
            else:
                yield p["captured"][category + ":" + key]
        elif category == "Direct":
            url = p["value"]
            yield [dict(pk=str(int(digest(urlsplit(url).path), 16)), direct=url)]
        elif p["kind"] == "Post":
            item = p["item"] if self.quick else self.c.post(p["value"])
            if pk(item) != key:
                raise Error("Instagram post identity changed. Discover again.")
            yield [item]
        elif category == "Profile Pictures":
            yield [self.picture()]
        elif category == "Stories":
            yield self.c.stories(pk(p["user"]), key)
        elif category == "Highlights":
            yield self.c.stories("highlight:" + key)
        else:
            yield from self.c.pages(p["user"], category)

    def acquire(self, category, key, post):
        from instagram_capture import refresh_captured
        # A foreground expired-URL refresh shares the single bridge with
        # lookahead. A rejected request invalidates queued browser work.
        with self.browser_lock:
            if self.blocked:
                raise self.blocked
            check(self.c.stop)
            start = time.monotonic()
            self.detail_requests += 1
            try:
                return refresh_captured(self.c, self.plan, category, key, post)
            except Intervention as exc:
                self.blocked = exc
                raise
            finally:
                self.detail_seconds += time.monotonic() - start

    def proof(self, post, folder):
        # Only a previous successful detail pass for this viewer, exact
        # normalized offer and local file generation can satisfy quick mode.
        # Keep signed URLs and raw document data out of the archive database.
        def miss(reason):
            self.proof_misses[reason] = self.proof_misses.get(reason, 0) + 1
            return False
        if not self.quick:
            return miss("disabled")
        if post.get("_capture_incomplete") or not post.get("code"):
            return miss("incomplete-offer")
        row = self.db.execute("select offer,files from capture_proofs where scope=? and pid=?",
                              (self.c.scope, pk(post))).fetchone()
        if not row:
            return miss("no-proof")
        if row[0] != offer_digest(post):
            return miss("offer-changed")
        members = json.loads(row[1])
        if [m[0] for m in members] != [pk(i) for i in parts(post)]:
            return miss("members-changed")
        for i, (mid, path, size, stamp, facts) in enumerate(members, 1):
            file = self.root / path
            base = folder / f"{pk(post)}_{i:02}_{mid}"
            if (not file.resolve().is_relative_to(self.root) or not belongs(file, base)
                    or not file.is_file() or file.stat().st_size != size
                    or file.stat().st_mtime_ns != stamp
                    or (self.sidecars and not file.with_suffix(".json").is_file())):
                return miss("file-changed")
            verified = self.db.execute(
                "select facts from files join verified using(path) where id=? and path=? and size=?",
                ("media:" + mid, path, size)).fetchone()
            if not verified or digest(verified[0]) != facts:
                return miss("facts-changed")
            info = json.loads(verified[0])
            if (info.get("file_generation") != file_generation(file) or
                    not info.get("source") or self.filtered(info) or info.get("fallback_selection")
                    or (info.get("video") and (incomplete_video(info)
                        or info.get("inspection_environment") != inspection_environment()))):
                return miss("verification-ineligible")
        return len(members)

    def prepared(self, batch, category, key, name, user):
        if not (self.plan.get("capture") and self.plan.get("automatic")
                and category in ("Posts", "Reels", "Tagged")):
            for post in batch:
                yield post, None
            return
        folder = self.folder(user, category, key, name)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ig-detail") as pool:
            def submit(post):
                check(self.c.stop)
                if post.get("_capture_detail") and not post.get("_capture_incomplete"):
                    return None
                archived = self.proof(post, folder)
                if archived:
                    return archived
                return pool.submit(self.acquire, category, key, post)

            try:
                pending = None
                for post in batch:
                    if pending:
                        previous, task = pending
                        if task is not None and not isinstance(task, int):
                            # Do not schedule past an account or service rejection.
                            error = task.exception()
                            if isinstance(error, (Intervention, PacingCancelled)):
                                raise error
                        # Start lookahead before writing the previous item, but
                        # do not discard a completed result if setup fails.
                        try:
                            pending = post, submit(post)
                        except (Error, OSError):
                            yield previous, task
                            raise
                        yield previous, task
                    else:
                        pending = post, submit(post)
                if pending:
                    yield pending
            except BaseException:
                # The writer can fail while a detail request is in flight.
                # Stop that request before the pool joins and the client closes.
                if isinstance(self.c, Client):
                    self.c.abort_capture = True
                raise

    def entry(self, post, category, key, name, user, sync, task=None):
        pid = pk(post)
        folder = self.folder(user or post.get("user"), category, key, name)
        public = sync and not self.c.viewer
        if public and self.quick:
            cached = self.db.execute(
                "select members from posts where scope=? and pid=?", (pk(user), pid)
            ).fetchone()
            if cached:
                members = json.loads(cached[0])
                for i, mid in enumerate(members, 1):
                    base = folder / f"{pid}_{i:02}_{mid}"
                    file, info, _ = self.existing("media:" + mid, base, local_only=True)
                    if (
                        not file
                        or self.filtered(info)
                        or (self.sidecars and not file.with_suffix(".json").is_file())
                    ):
                        break
                else:
                    self.reused += len(members)
                    return
        if public:
            if not post.get("code"):
                raise Error("Missing public post code.")
            post = self.c.post(post["code"])
        elif (not self.plan.get("capture")
              and category in ("Posts", "Reels", "Tagged") and post.get("code")):
            # Some feed responses contain only the cover or a partial carousel.
            children = post.get("carousel_media") or [post]
            if (
                post.get("media_type") == 8
                and (
                    not post.get("carousel_media")
                    or len(children)
                    != int(post.get("carousel_media_count") or len(children))
                )
            ) or any(
                (
                    i.get("media_type") == 2
                    and not (i.get("video_versions") or i.get("video_dash_manifest"))
                )
                or (
                    i.get("media_type") == 1
                    and not (i.get("image_versions2") or {}).get("candidates")
                )
                for i in children
            ):
                post = self.c.post(post["code"])
        detail_failure = False
        original = post
        if task is not None:
            from instagram_capture_index import merge_media
            from instagram_api import Unavailable
            try:
                fresh = task.result()
                post = merge_media(post, fresh)
                self.changed_offers += int(offer_digest(post) != offer_digest(original))
                if not original.get("_capture_incomplete"):
                    try:
                        self.selection_changes += int(selection_digest(post) != selection_digest(original))
                    except Error:
                        # An unusable collection offer must not block a usable detail.
                        self.selection_changes += 1
                from instagram_capture_index import CaptureIndex
                index_store = self.plan["captured"]
                if isinstance(index_store, CaptureIndex) and post.get("_capture_detail"):
                    index_store.update_detail(category + ":" + key, post)
            except Unavailable:
                if post.get("_capture_incomplete"):
                    raise Error("Incomplete media could not be resolved on its detail page.") from None
                detail_failure = True
                self.c.log("Detail metadata unavailable. Retaining offered collection representation; quality is unverified.")
        if pk(post) != pid:
            raise Error("Instagram post changed.")
        if post.get("_capture_incomplete"):
            raise Error("Incomplete captured media. Enable automatic navigation to resolve it.")
        items = parts(post)
        before = self.skipped
        proof = []
        record = (task is not None and not detail_failure and post.get("_capture_detail")
                  and not original.get("_capture_incomplete")
                  and [pk(i) for i in parts(original)] == [pk(i) for i in items])
        for i, item in enumerate(items, 1):
            check(self.c.stop)
            dest = self.store(folder, category, key, name, post, item, i)
            if record and dest:
                path = str(dest.relative_to(self.root))
                facts = self.db.execute("select facts from verified where path=?", (path,)).fetchone()
                stat = dest.stat()
                info = json.loads(facts[0])
                if (info.get("source") and not info.get("fallback_selection") and
                        info.get("file_generation") == file_generation(dest)):
                    proof.append([pk(item), path, stat.st_size, stat.st_mtime_ns, digest(facts[0])])
        if record and len(proof) == len(items):
            with self.db:
                self.db.execute("insert or replace into capture_proofs values(?,?,?,?)",
                                (self.c.scope, pid, offer_digest(original), json.dumps(proof)))
        if detail_failure:
            raise Error("Detail acquisition incomplete; available representation retained.")
        if public and before == self.skipped:
            self.db.execute(
                "insert or replace into posts values(?,?,?)",
                (pk(user), pid, json.dumps([pk(x) for x in items])),
            )
            self.db.commit()

    def collection(self, category, key, name):
        c, p = self.c, self.plan
        user = p.get("user")
        c.log("Instagram · " + (name or category))
        sync = category == "Posts" and p["kind"] == "Profile" and not p.get("capture")
        prior = []
        if sync:
            scan = f"{c.scope}:{pk(user)}:{self.minimum}:{self.sidecars}"
            row = self.db.execute(
                "select head from scans where id=?", (scan,)
            ).fetchone()
            if self.quick and row:
                prior = json.loads(row[0])
                # A history shortcut must not hide missing files in the local archive.
                folder = self.folder(user, category, key, name)
                prefix = str(folder.relative_to(self.root)) + os.sep
                for path, size in self.db.execute(
                    "select path,size from files where substr(path,1,?)=?",
                    (len(prefix), prefix),
                ):
                    check(c.stop)
                    file = self.root / path
                    if (
                        not file.is_file()
                        or file.stat().st_size != size
                        or (self.sidecars and not file.with_suffix(".json").is_file())
                    ):
                        prior = []
                        c.log("Local archive incomplete. Rescanning post history.")
                        break
            self.db.execute("delete from scans where id=?", (scan,))
            self.db.commit()
        head, window, seen = [], [], set()
        captured_index = p.get("capture") and hasattr(p.get("captured"), "batches")
        count = 0
        failures = 0
        initial = self.saved, self.reused, self.skipped
        last_report = None
        last_report_time = time.monotonic()

        def report():
            nonlocal last_report, last_report_time
            saved, reused, skipped = (n - previous for n, previous in
                                      zip((self.saved, self.reused, self.skipped), initial))
            current = count, saved, reused, skipped, failures
            if current == last_report:
                return
            last_report, last_report_time = current, time.monotonic()
            c.log(f"{category} · {count} entries · {saved} saved, {reused} reused, {skipped} filtered"
                  + (f", {failures} incomplete" if failures else ""))

        try:
            for batch in self.batches(category, key):
                with closing(self.prepared(batch, category, key, name, user)) as prepared:
                    for post, task in prepared:
                        check(c.stop)
                        pid = pk(post)
                        if not captured_index:
                            if pid in seen:
                                continue
                            seen.add(pid)
                        try:
                            if isinstance(task, int):
                                self.reused += task
                                self.detail_hits += 1
                            else:
                                self.entry(post, category, key, name, user, sync, task)
                        except Intervention:
                            raise
                        except Error as exc:
                            count += 1
                            failures += 1
                            c.log(f"{category} entry {pid} incomplete. {exc}")
                            continue
                        count += 1
                        if p.get("capture") and time.monotonic() - last_report_time >= 10:
                            report()
                        if sync and not (post.get("pinned_for_users") or post.get("is_pinned")):
                            if len(head) < 12:
                                head.append(pid)
                            window = (window + [pid])[-12:]
                            if prior and window == prior and len(prior) == 12:
                                c.log(
                                    "Reached the previous 12-post boundary. Older posts were not rescanned."
                                )
                                break
                report()
                if prior and window == prior and len(prior) == 12:
                    break
        except Intervention:
            report()
            raise
        if failures:
            raise Error(f"{failures} incomplete entries.")
        if not count:
            c.log("Empty collection.")
        if sync and len(head) == 12:
            self.db.execute(
                "insert or replace into scans values(?,?)", (scan, json.dumps(head))
            )
            self.db.commit()


def download(
    url,
    selected,
    output,
    log,
    plan,
    source="",
    sidecars=False,
    quick=True,
    minimum=(0, 0),
    stop=None,
    polite=False,
):
    if not plan or plan["root"] != digest(url):
        raise Error("Instagram URL changed. Discover again.")
    if plan.get("blocked"):
        raise Intervention(
            plan["blocked"] + " Run Discover Galleries again before downloading."
        )
    original_plan = plan
    try:
        with job("" if plan["kind"] == "Direct" else source, log, stop, polite) as c:
            if c.scope != plan["scope"]:
                raise Error("Instagram account changed. Discover again.")
            if plan.get("capture"):
                if getattr(c, "capture_mode", False) is not True:
                    raise Error("Select Browser capture to download captured media.")
                if plan.get("automatic") and getattr(c, "automatic_capture", None) is False:
                    raise Error("Reconnect Chrome with automatic navigation enabled to resume these captured collections.")
            elif "user" in plan:
                current = c.profile(plan["user"]["username"])
                if pk(current) != pk(plan["user"]):
                    raise Error("Instagram profile identity changed. Discover again.")
                check_access(c, current)
                plan = dict(plan, user=current)
            root = (Path(output) / "Instagram").resolve()
            with closing(database(root)) as db:
                archive = Archive(c, db, root, plan, minimum, sidecars, quick)
                jobs = [plan["albums"][handle] for _, handle, _ in selected]
                failed = 0
                for args in sorted(jobs, key=lambda a: (PRIORITY.index(a[0]), a[1])):
                    check(stop)
                    try:
                        archive.collection(*args)
                    except Intervention:
                        raise
                    except Error as e:
                        log(f"{args[0]} incomplete. {e}")
                        failed += 1
                if plan.get("capture"):
                    log(f"Detail and refresh requests={archive.detail_requests}, "
                        f"changed metadata={archive.changed_offers}, changed selections={archive.selection_changes}, "
                        f"archive hits={archive.detail_hits}, "
                        f"archive misses={json.dumps(archive.proof_misses, sort_keys=True)}, "
                        f"browser={archive.detail_seconds:.3f}s, transfer={c.transfer_seconds:.3f}s, "
                        f"verification={c.verify_seconds:.3f}s.")
                if failed:
                    raise Error(
                        f"{failed} Instagram collections incomplete. Completed files retained."
                    )
                if plan.get("capture"):
                    log(f"Captured media processed. {archive.saved} saved, {archive.reused} reused, "
                        f"{archive.skipped} filtered. Full collection coverage is not established.")
                    return
                if plan.get("incomplete"):
                    log("Selected albums processed. Profile discovery remains incomplete.")
                    return
                log(
                    f"Instagram finished. {archive.saved} saved, {archive.reused} reused, {archive.skipped} filtered."
                )
    except CaptureTransportLost:
        log("Instagram download interrupted by the local browser connection. Completed files remain "
            "in the archive. Start Download again and pair Chrome with the same account to resume "
            "the existing captured collections.")
        raise
    except Intervention as exc:
        original_plan["blocked"] = str(exc)
        log("Instagram download incomplete. Any completed files remain in the archive.")
        raise
