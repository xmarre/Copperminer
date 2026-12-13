"""Disk-backed, job-local index for captured Instagram media representations."""

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from instagram_api import Error, pk


def merge_candidates(old, new):
    rows = {}
    for row in [*(old or []), *(new or [])]:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            raise Error("Invalid captured representation.")
        before = rows.get(row["url"], {})
        merged = {**before, **row}
        for key in ("is_hdr", "is_hdr_video", "has_gain_map", "has_audio"):
            if before.get(key) is True or row.get(key) is True:
                merged[key] = True
        old_area = (before.get("width") or 0) * (before.get("height") or 0)
        new_area = (row.get("width") or 0) * (row.get("height") or 0)
        if old_area > new_area:
            for key in ("width", "height"):
                merged[key] = before[key]
        rows[row["url"]] = merged
    return list(rows.values())


def merge_media(old, new):
    if (pk(old) != pk(new) or pk(old["user"]) != pk(new["user"])
            or old["user"]["username"].lower() != new["user"]["username"].lower()
            or (old.get("code") and new.get("code") and old["code"] != new["code"])):
        raise Error("Conflicting captured media identity.")

    def reconcile():
        if new.get("_capture_detail") and not old.get("_capture_detail"):
            return new
        if old.get("_capture_detail") and not new.get("_capture_detail"):
            return old
        if old.get("_capture_detail") and new.get("_capture_detail"):
            raise Error("Conflicting detail media metadata.")
        return dict(old, _capture_incomplete=True)

    if old.get("media_type") != new.get("media_type"):
        return reconcile()
    if new.get("_capture_incomplete") is True and old.get("_capture_incomplete") is not True:
        return old
    if old.get("_capture_incomplete") is True and new.get("_capture_incomplete") is not True:
        result = {**old, **new}
        result.pop("_capture_incomplete", None)
        return result
    result = {**old, **new}
    if old.get("has_audio") is True or new.get("has_audio") is True:
        result["has_audio"] = True
    if old.get("_capture_detail") or new.get("_capture_detail"):
        result["_capture_detail"] = True
    if old.get("media_type") == 8:
        a, b = old.get("carousel_media"), new.get("carousel_media")
        if a and b:
            if [pk(x) for x in a] != [pk(x) for x in b]:
                return reconcile()
            result["carousel_media"] = [merge_media(x, y) for x, y in zip(a, b)]
        elif a:
            result["carousel_media"] = a
            result["carousel_media_count"] = old.get("carousel_media_count", len(a))
    elif old.get("media_type") == 1:
        result["image_versions2"] = {"candidates": merge_candidates(
            (old.get("image_versions2") or {}).get("candidates"),
            (new.get("image_versions2") or {}).get("candidates"))}
        result["display_resources"] = merge_candidates(old.get("display_resources"), new.get("display_resources"))
    elif old.get("media_type") == 2:
        result["video_versions"] = merge_candidates(old.get("video_versions"), new.get("video_versions"))
    return result


class CaptureIndex(Mapping):
    """Owns its temporary storage for the lifetime of the discovery plan."""

    def __init__(self):
        self.temp = TemporaryDirectory(prefix="copperminer-instagram-")
        self.path = Path(self.temp.name) / "capture.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("pragma journal_mode=WAL")
            db.execute("create table media (handle text, pid text, payload text, "
                       "unique(handle, pid))")
            db.commit()

    def close(self):
        self.temp.cleanup()

    def add(self, records):
        inserted = 0
        with closing(sqlite3.connect(self.path)) as db, db:
            for record in records:
                if not isinstance(record, dict) or not isinstance(record.get("item"), dict):
                    raise Error("Invalid captured record.")
                category, key = record.get("category"), record.get("key", "")
                if not isinstance(category, str) or not isinstance(key, str):
                    raise Error("Invalid captured collection.")
                handle = category + ":" + key
                item = record["item"]
                pid = pk(item)
                previous = db.execute("select payload from media where handle=? and pid=?",
                                      (handle, pid)).fetchone()
                if previous:
                    prior = json.loads(previous[0])
                    if prior.get("tagged_target") != record.get("tagged_target"):
                        raise Error("Conflicting captured collection membership.")
                    record = dict(record, item=merge_media(prior["item"], item))
                    db.execute("update media set payload=? where handle=? and pid=?",
                               (json.dumps(record, ensure_ascii=False), handle, pid))
                else:
                    db.execute("insert into media values(?,?,?)",
                               (handle, pid, json.dumps(record, ensure_ascii=False)))
                    inserted += 1
        return inserted

    def update_detail(self, handle, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("select payload from media where handle=? and pid=?",
                             (handle, pk(item))).fetchone()
            if row:
                record = json.loads(row[0])
                record["item"] = merge_media(record["item"], item)
                db.execute("update media set payload=? where handle=? and pid=?",
                           (json.dumps(record, ensure_ascii=False), handle, pk(item)))

    def records(self):
        with closing(sqlite3.connect(self.path)) as db:
            for (payload,) in db.execute("select payload from media order by rowid"):
                yield json.loads(payload)

    def counts(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("select handle,count(*) from media group by handle order by min(rowid)"))

    def batches(self, handle, size=64):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("select payload from media where handle=? order by rowid", (handle,))
            while batch := rows.fetchmany(size):
                yield [json.loads(payload)["item"] for (payload,) in batch]

    def __iter__(self):
        return iter(self.counts())

    def __len__(self):
        return len(self.counts())

    def __getitem__(self, handle):
        if handle not in self.counts():
            raise KeyError(handle)
        return [item for batch in self.batches(handle) for item in batch]
