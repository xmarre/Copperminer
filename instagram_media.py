"""Representation selection and local, lossless Instagram media transfers."""

import importlib.util
import json
import os
import shutil
import struct
import subprocess
import time
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

import requests
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from PIL import Image

from instagram_api import Error, Expired, Intervention, PacingCancelled, cdn, check


def fps(row):
    try:
        rate = float(
            Fraction(
                str(
                    row.get("frameRate") or row.get("fps") or row.get("frame_rate") or 0
                )
            )
        )
        return round(rate, 3) if 0 < rate < 1000 else 0
    except (ValueError, ZeroDivisionError, OverflowError):
        return 0


def codec(row):
    name = str(row.get("codec") or row.get("codecs") or "").lower().split(".")[0]
    return {
        "avc1": "h264",
        "hev1": "hevc",
        "hvc1": "hevc",
        "vp09": "vp9",
        "av01": "av1",
    }.get(name, name)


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
        fps(row),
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
        if any(
            group.find("{*}" + tag) is not None
            for tag in ("SegmentTemplate", "SegmentList")
        ):
            continue
        for rep in group.findall("{*}Representation"):
            url = rep.findtext("{*}BaseURL")
            if (
                not url
                or not cdn(url)
                or any(
                    rep.find("{*}" + tag) is not None
                    for tag in ("SegmentTemplate", "SegmentList")
                )
            ):
                continue
            row = {**group.attrib, **rep.attrib, "url": url}
            kind = row.get("mimeType", "").split("/")[0] or row.get("contentType")
            if kind in ("audio", "video"):
                try:
                    for field in ("width", "height", "FBContentLength"):
                        if field in row and int(row[field]) <= 0:
                            raise ValueError
                except ValueError:
                    continue
                yield kind, row


def bitrate(row):
    try:
        return int(row.get("bandwidth") or row.get("bitrate") or 0)
    except (ValueError, TypeError, OverflowError):
        return 0


def ordered(rows):
    # Compare bitrate only within a known codec family. Prefer a specified
    # codec to an unknown one, then retain source order across families.
    families = {}
    for i, row in enumerate(rows):
        family = codec(row) or i
        families.setdefault(family, i)
    return sorted(
        enumerate(rows),
        key=lambda pair: (
            *score(pair[1])[:4],
            bool(codec(pair[1])),
            -families[codec(pair[1]) or pair[0]],
            bitrate(pair[1]) if codec(pair[1]) else 0,
            score(pair[1])[4],
        ),
        reverse=True,
    )


def video_options(item):
    videos = [
        dict(v, dash=False)
        for v in (item.get("video_versions") or [])
        if v.get("url") and cdn(v["url"])
    ]
    if item.get("video_url") and cdn(item["video_url"]):
        videos.append({"url": item["video_url"], "dash": False})
    audio = []
    if item.get("video_dash_manifest"):
        try:
            rows = list(dash(item["video_dash_manifest"]))
        except (Error, ValueError, TypeError):
            if not videos:
                raise Error("Unsupported DASH and no progressive video.") from None
            rows = []
        for kind, row in rows:
            if kind == "audio":
                audio.append(row)
            else:
                videos.append(dict(row, dash=True))
    sound = ordered(audio)[0][1] if audio else None
    required = bool(
        sound
        or item.get("has_audio")
        or any(v.get("has_audio") is True for v in videos)
    )
    usable = []
    for row in videos:
        if (
            row["dash"]
            and not sound
            and (required or item.get("has_audio") is not False)
        ):
            continue
        if not row.get("width"):
            row = dict(
                row,
                width=item.get("original_width"),
                height=item.get("original_height"),
            )
        usable.append(dict(row, requires_audio=required))
    if not usable:
        raise Error("No usable video and audio representation.")
    return [v for _, v in ordered(usable)], sound


def choose(item):
    if item.get("direct"):
        return {"url": item["direct"]}, None
    if (
        item.get("media_type") == 2
        or item.get("video_versions")
        or item.get("video_dash_manifest")
        or item.get("video_url")
    ):
        rows, audio = video_options(item)
        return dict(rows[0], selection=selection_signature(rows, audio)), audio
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


def inspection_environment():
    if shutil.which("ffprobe"):
        return "ffprobe"
    return "pyav" if importlib.util.find_spec("av") else "none"


def video_measurements(path):
    """Use ffprobe when available, otherwise inspect the local MOV with PyAV."""
    binary = shutil.which("ffprobe")
    if binary:
        args = [
            binary, "-v", "error", "-protocol_whitelist", "file",
            "-f", "mov", "-select_streams", "v:0", "-show_entries",
            "stream=codec_name,width,height,avg_frame_rate,color_transfer,bit_rate",
            "-of", "json", str(path),
        ]
        try:
            result = subprocess.run(
                args, timeout=10, check=True, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stream = json.loads(result.stdout)["streams"][0]
            transfer = stream.get("color_transfer")
            return dict(
                inspector="ffprobe",
                width=stream["width"], height=stream["height"],
                codec=stream["codec_name"],
                fps=fps(dict(fps=stream.get("avg_frame_rate"))) or None,
                hdr=None if transfer in (None, "unknown", "unspecified")
                else transfer in ("smpte2084", "arib-std-b67"),
                bitrate=bitrate({"bitrate": stream.get("bit_rate")}) or None,
            )
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, IndexError):
            pass
    try:
        import av
    except ImportError:
        return {}
    try:
        with path.open("rb") as source, av.open(
            source, format="mov", options={"protocol_whitelist": "file"}
        ) as container:
            stream = container.streams.video[0]
            context = stream.codec_context
            transfer = int(context.color_trc)
            return dict(
                inspector="pyav",
                width=context.width or None, height=context.height or None,
                codec=context.name,
                fps=fps(dict(fps=stream.average_rate)) or None,
                hdr=None if transfer in (0, 2) else transfer in (16, 18),
                bitrate=context.bit_rate or None,
            )
    except (av.error.FFmpegError, OSError, ValueError, TypeError, AttributeError, IndexError):
        return {}


def file_generation(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def characteristics(path):
    """Read the actual file. Never fill missing measurements from the API."""
    if path.suffix != ".mp4":
        with Image.open(path) as im:
            info = dict(
                width=im.width,
                height=im.height,
                mpf=bool(im.info.get("mp")),
                icc=bool(im.info.get("icc_profile")),
            )
            # Ultra HDR marks the primary XMP. Apple identifies its gain map
            # in the auxiliary frame. MPF alone can also mean a stereo pair.
            gainmap = info["mpf"] and b"hdrgm:Version" in im.info.get("xmp", b"")
            if im.format == "MPO":
                for index in range(1, im.n_frames):
                    im.seek(index)
                    xmp = im.info.get("xmp", b"")
                    if (
                        b"urn:com:apple:photo:2020:aux:hdrgainmap" in xmp
                        or b"hdrgm:Version" in xmp
                    ):
                        gainmap = True
                        break
            info["hdr"] = gainmap
            return info
    kinds = tracks(path)
    info = dict(video=b"vide" in kinds, audio=b"soun" in kinds)
    info["inspection_environment"] = inspection_environment()
    info.update(video_measurements(path))
    return info


def measured_rank(info):
    return (
        bool(info.get("hdr")),
        (info.get("width") or 0) * (info.get("height") or 0),
        fps(info),
    )


def compare_quality(candidate, previous):
    """Return -1/0/1 for comparable measurements, None for unknown quality.

    HDR, pixel count and frame rate follow the candidate ranking. Bitrate is
    comparable only within one codec family and is a tie-breaker, not a
    cross-codec quality metric. Missing values cannot authorize replacement.
    """
    if bool(candidate.get("video")) != bool(previous.get("video")):
        return None

    def pixels(info):
        w, h = info.get("width"), info.get("height")
        return w * h if w and h else None

    fields = ["hdr", "pixels"]
    if candidate.get("video"):
        fields.append("fps")
    for field in fields:
        a = pixels(candidate) if field == "pixels" else candidate.get(field)
        b = pixels(previous) if field == "pixels" else previous.get(field)
        if a is None or b is None:
            return None
        if a != b:
            return 1 if a > b else -1
    if candidate.get("video"):
        if not codec(candidate) or codec(candidate) != codec(previous):
            return None
        a, b = bitrate(candidate), bitrate(previous)
        if not a or not b:
            return None
        return (a > b) - (a < b)
    return 0


def incomplete_video(info):
    return info.get("video") and any(
        info.get(key) is None for key in ("width", "height", "fps", "hdr", "codec", "bitrate")
    )


def file_digest(path, stop=None):
    with path.open("rb") as source:
        digest = sha256()
        while block := source.read(1024 * 1024):
            check(stop)
            digest.update(block)
    return digest.hexdigest()


def belongs(path, base):
    return path.parent == base.parent and (
        path.stem == base.name or path.stem.startswith(base.name + "_variant_")
    )


def destination(base, ext, source, info, stop=None):
    """Keep incomparable representations and audio recovery beside the original."""
    dest = base.with_suffix(ext)
    if not dest.exists() or dest.samefile(source):
        return dest
    # Compare against the actual destination, not a potentially different
    # representation chosen from another collection.
    try:
        previous = characteristics(dest)
    except (Error, OSError, ValueError, SyntaxError):
        previous = {}
    comparison = compare_quality(info, previous) if previous else None
    if comparison == 1 and not (previous.get("audio") and not info.get("audio")):
        return dest
    if comparison == 0 and info.get("audio") and not previous.get("audio"):
        return dest
    digest = file_digest(source, stop)
    if file_digest(dest, stop) == digest:
        return dest
    variant = base.with_name(base.name + "_variant_" + digest[:16]).with_suffix(ext)
    if os.name == "nt" and len(str(variant)) > 259:
        raise Error("Select a shorter Instagram output path for media variants.")
    if variant.exists() and file_digest(variant, stop) != digest:
        raise Error("Instagram variant filename collision. Existing file retained.")
    return variant


def signature(row):
    # Ignore rotating query strings. This only identifies a previous attempt.
    key = [urlsplit(row["url"]).path, score(row), codec(row), bitrate(row)]
    return sha256(json.dumps(key).encode()).hexdigest()


def selection_signature(rows, audio):
    key = [
        [(signature(row), row["dash"], row["requires_audio"]) for row in rows],
        signature(audio) if audio else None,
    ]
    return sha256(json.dumps(key).encode()).hexdigest()


def matches_attempt(row, info, quick=True):
    return bool(
        quick and row.get("selection")
        and info.get("fallback_selection") == row["selection"]
    )


def needs_upgrade(row, info, quick=True):
    if row.get("requires_audio") and not info.get("audio"):
        return True
    if info.get("source") == signature(row):
        return False
    if row.get("selection") and info.get("fallback_selection"):
        # A full scan can retry even an unchanged fallback; a changed set
        # must not inherit the old failure decision.
        return not matches_attempt(row, info, quick)
    hdr, pixels, rate = score(row)[1:4]
    if hdr and info.get("hdr") is not True:
        return True
    if not hdr and info.get("hdr") is True:
        return False
    # Missing candidate dimensions or frame rate are not evidence of lower
    # quality. Compare declared values only; the final guard checks the file.
    measured_pixels = (info.get("width") or 0) * (info.get("height") or 0)
    if pixels and pixels != measured_pixels:
        return pixels > measured_pixels
    measured_rate = fps(info)
    if rate and rate != measured_rate:
        return rate > measured_rate
    return bool(
        codec(row)
        and codec(row) == codec(info)
        and bitrate(row)
        and (not bitrate(info) or bitrate(row) > bitrate(info))
    )


def fetch_video(client, item, tmp):
    rows, audio = video_options(item)
    path = tmp / "video"
    sound = tmp / "audio"
    last_error = None
    selection = selection_signature(rows, audio)
    for index, row in enumerate(rows):
        if index:
            row = dict(row, fallback_selection=selection)
        try:
            if row["dash"] and audio and not ffmpeg():
                raise Error("FFmpeg is required for separate audio.")
            fetch(client, row, path)
            kinds = tracks(path)
            if b"vide" not in kinds:
                raise Error("Missing video track.")
            if row["requires_audio"] and b"soun" not in kinds:
                if not audio or not ffmpeg():
                    raise Error("Missing audio track or FFmpeg.")
                fetch(client, audio, sound)
                if b"soun" not in tracks(sound):
                    raise Error("Invalid DASH audio.")
                joined = tmp / "joined.mp4"
                joined.unlink(missing_ok=True)
                mux(path, sound, joined, client.stop)
                if not {b"vide", b"soun"} <= tracks(joined):
                    raise Error("Incomplete muxed video.")
                return joined, row
            return path, row
        except (Intervention, Expired):
            raise
        except Error as exc:
            last_error = exc
    raise last_error


def transfer(client, item, base, minimum, *, verified=None, previous=None):
    with TemporaryDirectory(dir=base.parent, prefix=".ig-") as tmp:
        tmp = Path(tmp)
        video = bool(
            item.get("media_type") == 2
            or item.get("video_versions")
            or item.get("video_dash_manifest")
            or item.get("video_url")
        )
        started = time.monotonic()
        if video:
            path, row = fetch_video(client, item, tmp)
        else:
            row, _ = choose(item)
            path = tmp / "media"
            fetch(client, row, path)
        measuring = getattr(client, "capture_mode", False) is True
        if measuring:
            client.transfer_seconds += time.monotonic() - started
            started = time.monotonic()
        try:
            ext = inspect_file(path, video, row.get("requires_audio"), minimum)
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            raise Error("Invalid or truncated Instagram media.") from None
        if not ext:
            return None
        dest = base.with_suffix(ext)
        if verified is not None:
            candidate = tmp / ("verified" + ext)
            path.rename(candidate)
            path = candidate
            info = characteristics(path)
            info["source"] = signature(row)
            if row.get("fallback_selection"):
                info["fallback_selection"] = row["fallback_selection"]
            if previous:
                comparison = compare_quality(info, previous)
                audio_gain = info.get("audio") and not previous.get("audio")
                if comparison == -1 and not audio_gain:
                    raise Error(
                        "Replacement would lose verified quality. Existing file retained."
                    )
                if previous.get("audio") and not info.get("audio"):
                    raise Error("Replacement would lose audio. Existing file retained.")
            dest = destination(base, ext, path, info, client.stop)
            if dest != base.with_suffix(ext):
                client.log("Keeping an additional Instagram representation.")
            verified.update(info)
        if measuring:
            client.verify_seconds += time.monotonic() - started
        check(client.stop)
        generation = file_generation(path) if verified is not None else None
        os.replace(path, dest)
        if verified is not None:
            published = file_generation(dest)
            if published[:4] != generation[:4]:
                raise Error("Instagram archive file changed during publication.")
            verified["file_generation"] = published
        return dest
