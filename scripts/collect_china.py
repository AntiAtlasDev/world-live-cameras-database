
#!/usr/bin/env python3
"""Collect verified official iPanda live cameras in China."""

import concurrent.futures
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
DATABASE_FILE = ROOT / "data" / "cameras.json"

PREFIX = "cn_ipanda_"
TIMEOUT = 20
PLAYLIST_LIMIT = 1024 * 1024
SEGMENT_LIMIT = 65536
WORKERS = 4
MIN_REPLACEMENT_RATIO = 0.50

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

CAMERAS = (
    {
        "id": "chengdu_panda_base",
        "name": "Chengdu Panda Base - Live Camera",
        "city": "Chengdu",
        "lat": 30.7350,
        "lon": 104.1450,
        "stream": "https://gcalic.v.myalicdn.com/gc/ipanda_1/index.m3u8",
        "source": "https://en.ipanda.com/live/chengdu/01/",
    },
    {
        "id": "dujiangyan_panda_base",
        "name": "Dujiangyan Panda Base - Live Camera",
        "city": "Dujiangyan",
        "lat": 31.0070,
        "lon": 103.6100,
        "stream": "https://gcalic.v.myalicdn.com/gc/ipanda1000_1/index.m3u8",
        "source": "https://en.ipanda.com/live/wolong/01/",
    },
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [CHINA] %(levelname)s: %(message)s",
)
log = logging.getLogger("china")


def public_url(value):
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
        )
    except Exception:
        return False


def get_bytes(url, limit, extra_headers=None, referer=None):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
    }

    if referer:
        headers["Referer"] = referer

        parsed_referer = urlparse(referer)
        if parsed_referer.scheme and parsed_referer.netloc:
            headers["Origin"] = (
                parsed_referer.scheme + "://" + parsed_referer.netloc
            )

    if extra_headers:
        headers.update(extra_headers)

    request = Request(url, headers=headers)

    with urlopen(request, timeout=TIMEOUT) as response:
        status = response.status
        data = response.read(limit + 1)

    if len(data) > limit:
        raise RuntimeError("Response exceeded size limit")

    if status not in (200, 206):
        raise RuntimeError("HTTP status {}".format(status))

    return data


def validate_hls(url, referer=None):
    if not public_url(url):
        raise ValueError("Invalid stream URL")

    playlist_headers = {
        "Accept": (
            "application/vnd.apple.mpegurl,"
            "application/x-mpegURL,*/*"
        ),
        "Cache-Control": "no-cache",
    }

    raw = get_bytes(
        url,
        PLAYLIST_LIMIT,
        playlist_headers,
        referer,
    )

    text = raw.decode("utf-8-sig", "replace").strip()

    if not text.startswith("#EXTM3U"):
        raise RuntimeError("Endpoint did not return an HLS playlist")

    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip()
    ]

    if not any(line.startswith("#EXT-X-") for line in lines):
        raise RuntimeError("Playlist has no HLS media tags")

    base_url = url
    variant = None

    for index, line in enumerate(lines[:-1]):
        if line.startswith("#EXT-X-STREAM-INF:"):
            next_line = lines[index + 1]

            if not next_line.startswith("#"):
                variant = urljoin(url, next_line)
                break

    if variant:
        variant_raw = get_bytes(
            variant,
            PLAYLIST_LIMIT,
            playlist_headers,
            referer,
        )

        variant_text = variant_raw.decode(
            "utf-8-sig", "replace"
        ).strip()

        if not variant_text.startswith("#EXTM3U"):
            raise RuntimeError("Variant playlist is invalid")

        lines = [
            line.strip()
            for line in variant_text.splitlines()
            if line.strip()
        ]

        base_url = variant

    segment_url = None

    for line in lines:
        if line.startswith("#"):
            continue

        if re.search(
            r"\.(?:ts|m4s|mp4|aac)(?:\?|$)",
            line,
            re.I,
        ):
            segment_url = urljoin(base_url, line)
            break

    if not segment_url:
        raise RuntimeError(
            "No recognizable media segment in playlist"
        )

    segment = get_bytes(
        segment_url,
        SEGMENT_LIMIT,
        {
            "Range": "bytes=0-65535",
            "Cache-Control": "no-cache",
        },
        referer,
    )

    ts = segment.startswith(b"\x47")

    fmp4 = any(
        tag in segment[:64]
        for tag in (b"ftyp", b"styp", b"moof")
    )

    aac = segment.startswith((b"\xff\xf1", b"\xff\xf9"))

    if not (ts or fmp4 or aac):
        raise RuntimeError(
            "Segment does not contain recognizable media data"
        )


def make_record(item):
    return {
        "id": PREFIX + item["id"],
        "name": item["name"],
        "country": "China",
        "city": item["city"],
        "category": "Wildlife",
        "streamUrl": item["stream"],
        "latitude": item["lat"],
        "longitude": item["lon"],
        "streamType": "HLS",
        "attribution": "iPanda / China Central Television (CCTV)",
        "sourceUrl": item["source"],
    }


def collect_verified():
    candidates = [
        make_record(item)
        for item in CAMERAS
    ]

    def check(camera):
        try:
            validate_hls(
                camera["streamUrl"],
                camera["sourceUrl"],
            )

            log.info(
                "Verified HLS camera: %s",
                camera["name"],
            )

            return camera

        except Exception as exc:
            log.warning(
                "Rejected %s: %s",
                camera["name"],
                exc,
            )
            return None

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=WORKERS
    ) as pool:
        return [
            item
            for item in pool.map(check, candidates)
            if item
        ]


def load_database():
    if not DATABASE_FILE.exists():
        raise FileNotFoundError(str(DATABASE_FILE))

    with DATABASE_FILE.open(encoding="utf-8") as handle:
        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Invalid camera database; refusing to overwrite"
        )

    return data


def save_database(data):
    DATABASE_FILE.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    fd, temp_name = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DATABASE_FILE.parent),
    )

    try:
        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as handle:
            json.dump(
                data,
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.write("\n")

        os.replace(temp_name, DATABASE_FILE)

    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass

        raise


def main():
    log.info("Starting China iPanda collection")

    database = load_database()
    verified = collect_verified()

    if not verified:
        raise RuntimeError(
            "No China HLS streams passed validation; "
            "old records retained"
        )

    old = database["cameras"]

    old_count = sum(
        1
        for camera in old
        if isinstance(camera, dict)
        and str(camera.get("id", "")).startswith(PREFIX)
    )

    if (
        old_count
        and len(verified) < old_count * MIN_REPLACEMENT_RATIO
    ):
        raise RuntimeError(
            "Replacement safety check failed "
            "({} verified / {} existing); "
            "old China records retained".format(
                len(verified),
                old_count,
            )
        )

    retained = [
        camera
        for camera in old
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    ]

    used_urls = {
        str(camera.get("streamUrl", "")).strip().lower()
        for camera in retained
        if isinstance(camera, dict)
    }

    additions = []

    for camera in verified:
        url = camera["streamUrl"].strip().lower()

        if url in used_urls:
            log.warning(
                "Skipping duplicate stream URL: %s",
                camera["name"],
            )
            continue

        additions.append(camera)
        used_urls.add(url)

    if not additions:
        raise RuntimeError(
            "All verified China streams duplicate existing records"
        )

    merged = retained + additions

    database["cameras"] = merged
    database["cameraCount"] = len(merged)
    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_database(database)

    log.info(
        "China update complete: %s verified cameras",
        len(additions),
    )

    log.info(
        "Total database cameras: %s",
        len(merged),
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "China collection failed; existing database was not replaced"
        )
        raise
