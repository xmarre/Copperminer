"""Representation selection and local, lossless Instagram media transfers."""

import os
import shutil
import struct
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

import requests
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from PIL import Image

from instagram_api import Error, PacingCancelled, cdn, check


def score(row):
    tags = " ".join(
        str(row.get(k, ""))
        for k in (
            "dynamic_range",
            "video_dynamic_range",
            "FBEncodingTag",
            "color_transfer",
            "codecs",
            "quality",
        )
    )
    hdr = any(
        row.get(k) is True for k in ("is_hdr", "is_hdr_video", "has_gain_map")
    ) or any(
        tag in tags.lower()
        for tag in ("hdr", "hlg", "pq10", "smpte2084", "dvh1", "arib-std-b67")
    )
    return (
        not row.get("is_preview"),
        hdr,
        int(row.get("width") or 0) * int(row.get("height") or 0),
        int(row.get("bandwidth") or row.get("bitrate") or 0),
        int(row.get("type") or 0) if str(row.get("type")).isdigit() else 0,
    )


def dash(manifest):
    try:
        root = fromstring(manifest, forbid_dtd=True)
    except (ParseError, DefusedXmlException):
        raise Error("Invalid DASH manifest.") from None
    if (
        len(root.findall("{*}Period")) != 1
        or root.find(".//{*}ContentProtection") is not None
    ):
        raise Error("Unsupported multi-period or protected video.")
    for group in root.findall(".//{*}AdaptationSet"):
        if group.find("{*}SegmentTemplate") is not None:
            continue
        for rep in group.findall("{*}Representation"):
            url = rep.findtext("{*}BaseURL")
            if not url or not cdn(url) or rep.find("{*}SegmentTemplate") is not None:
                continue
            row = {**group.attrib, **rep.attrib, "url": url}
            kind = row.get("mimeType", "").split("/")[0] or row.get("contentType")
            if kind in ("audio", "video"):
                yield kind, row


def choose(item):
    if item.get("direct"):
        return {"url": item["direct"]}, None
    videos = list(item.get("video_versions") or [])
    if item.get("media_type") == 2 or videos or item.get("video_dash_manifest"):
        if item.get("video_url"):
            videos.append({"url": item["video_url"]})
        audio = []
        if item.get("video_dash_manifest"):
            for kind, row in dash(item["video_dash_manifest"]):
                if kind == "audio":
                    audio.append(row)
                else:
                    videos.append(dict(row, dash=True))
        audio = max(audio, key=score, default=None)
        usable = [
            v
            for v in videos
            if cdn(v["url"])
            and (not v.get("dash") or audio or item.get("has_audio") is False)
        ]
        if not usable:
            raise Error("No usable video and audio representation.")

        def quality(v):
            if not v.get("dash") and not v.get("width"):
                v = dict(
                    v,
                    width=item.get("original_width"),
                    height=item.get("original_height"),
                )
            return (*score(v)[:4], not v.get("dash"), score(v)[4])

        best = max(usable, key=quality)
        return best, audio if best.get("dash") else None
    photos = list((item.get("image_versions2") or {}).get("candidates") or [])
    photos.extend(item.get("display_resources") or [])
    if item.get("display_url"):
        photos.append({"url": item["display_url"]})
    rows = [
        dict(
            v,
            url=v.get("url") or v.get("src"),
            width=v.get("width") or v.get("config_width"),
            height=v.get("height") or v.get("config_height"),
        )
        for v in photos
    ]
    rows = [v for v in rows if v.get("url") and cdn(v["url"])]
    if not rows:
        raise Error("No full Instagram image representation.")
    return max(rows, key=score), None


def fetch(client, row, path):
    for attempt in range(2):
        try:
            with (
                client.request(
                    row["url"],
                    media=True,
                    headers={"Accept-Encoding": "identity", "Accept": "*/*"},
                ) as r,
                path.open("wb") as out,
            ):
                for block in r.iter_content(256 * 1024):
                    check(client.stop)
                    out.write(block)
                lengths = (row.get("FBContentLength"), r.headers.get("Content-Length"))
                if not out.tell() or any(n and int(n) != out.tell() for n in lengths):
                    raise requests.ConnectionError()
            return
        except PacingCancelled:
            raise
        except requests.RequestException:
            if attempt:
                raise Error("Incomplete Instagram transfer.") from None
            client.log("Interrupted media stream. Restarting transfer.")


def boxes(f, start, end):
    while start < end:
        f.seek(start)
        if end - start < 8:
            raise Error("Truncated MP4 header.")
        size, kind = struct.unpack(">I4s", f.read(8))
        if size == 1:
            if end - start < 16:
                raise Error("Truncated extended MP4 header.")
            size = int.from_bytes(f.read(8), "big")
        elif size == 0:
            size = end - start
        if start + size < f.tell() or start + size > end:
            raise Error("Incomplete MP4 box.")
        yield kind, f.tell(), start + size
        start += size


def tracks(path):
    kinds = set()
    payload = False
    with path.open("rb") as f:
        for kind, start, end in boxes(f, 0, path.stat().st_size):
            if kind == b"mdat" and end > start:
                payload = True
            if kind != b"moov":
                continue
            for k, a, b in boxes(f, start, end):
                if k != b"trak":
                    continue
                for field, c, d in boxes(f, a, b):
                    if field != b"mdia":
                        continue
                    for entry, x, y in boxes(f, c, d):
                        if entry == b"hdlr" and y - x >= 12:
                            f.seek(x + 8)
                            kinds.add(f.read(4))
    if not payload or not kinds:
        raise Error("Incomplete MP4 container.")
    return kinds


def ffmpeg():
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return get_ffmpeg_exe()
    except (ImportError, RuntimeError, OSError):
        return None


def mux(video, audio, target, stop):
    binary = ffmpeg()
    if not binary:
        raise Error(
            "FFmpeg is required to combine separate Instagram video and audio tracks."
        )
    args = [binary, "-nostdin", "-v", "error"]
    for path in (video, audio):
        args.extend(["-protocol_whitelist", "file", "-f", "mov", "-i", str(path)])
    args.extend(["-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(target)])
    with subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        try:
            while proc.poll() is None:
                check(stop)
                try:
                    proc.wait(0.2)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                proc.kill()
        if proc.returncode:
            raise Error("FFmpeg could not combine Instagram tracks.")


def validate_auxiliary(image, path):
    # Pillow treats an Ultra HDR file as a single JPEG. A successful base
    # decode alone cannot detect a truncated second image.
    if image.format == "MPO":
        for index in range(1, image.n_frames):
            image.seek(index)
            image.load()
    elif image.format == "JPEG" and "mpoffset" in image.info:
        offset = image.info["mpoffset"]
        metadata = image._getmp()
        if not metadata:
            raise Error("Invalid JPEG multi-picture index.")
        with path.open("rb") as f:
            for entry in metadata[45058][1:]:
                start = offset + entry["DataOffset"]
                end = start + entry["Size"]
                if start < offset or end > path.stat().st_size or end - start < 4:
                    raise Error("Incomplete auxiliary JPEG.")
                f.seek(start)
                if f.read(2) != b"\xff\xd8":
                    raise Error("Invalid auxiliary JPEG.")
                f.seek(end - 2)
                if f.read(2) != b"\xff\xd9":
                    raise Error("Incomplete auxiliary JPEG.")


def inspect_file(path, video, has_audio, minimum):
    with path.open("rb") as f:
        header = f.read(12)
    if header[4:8] == b"ftyp" and header[8:12] not in (b"avif", b"avis"):
        kinds = tracks(path)
        if b"vide" not in kinds or (has_audio and b"soun" not in kinds):
            raise Error("Missing required MP4 track.")
        return ".mp4"
    if video:
        raise Error("Expected video. Received a preview or invalid file.")
    with Image.open(path) as image:
        ext = {
            "MPO": ".jpg",
            "JPEG": ".jpg",
            "PNG": ".png",
            "WEBP": ".webp",
            "AVIF": ".avif",
            "GIF": ".gif",
        }.get(image.format)
        if not ext:
            raise Error("Unknown Instagram image type.")
        w, h = image.size
        image.verify()
    with Image.open(path) as image:
        image.load()
        validate_auxiliary(image, path)
    return ext if w >= minimum[0] and h >= minimum[1] else None


def transfer(client, item, base, minimum):
    row, audio = choose(item)
    if audio and not ffmpeg():
        raise Error(
            "Install FFmpeg to preserve separate Instagram video and audio tracks."
        )
    with TemporaryDirectory(dir=base.parent, prefix=".ig-") as tmp:
        path = Path(tmp) / "media"
        fetch(client, row, path)
        if audio:
            sound = Path(tmp) / "audio"
            fetch(client, audio, sound)
            if b"vide" not in tracks(path) or b"soun" not in tracks(sound):
                raise Error("Invalid DASH tracks.")
            target = Path(tmp) / "joined.mp4"
            mux(path, sound, target, client.stop)
            path = target
        try:
            ext = inspect_file(
                path,
                item.get("media_type") == 2 or bool(item.get("video_versions")),
                audio or item.get("has_audio"),
                minimum,
            )
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            raise Error("Invalid or truncated Instagram media.") from None
        if not ext:
            return None
        check(client.stop)
        dest = base.with_suffix(ext)
        os.replace(path, dest)
        return dest
