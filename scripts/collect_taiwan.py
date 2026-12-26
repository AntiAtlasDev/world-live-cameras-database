
#!/usr/bin/env python3
"""Collect verified Taiwan freeway cameras from the official Freeway Bureau."""

import concurrent.futures
import json
import logging
import os
import re
import socket
import tempfile
import time
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

CATALOG_URL = (
    "https://tisvcloud.freeway.gov.tw/history/motc20/CCTV.xml"
)

PREFIX = "tw_freeway_"
COUNTRY = "Taiwan"
PROVIDER = "Freeway Bureau, Ministry of Transportation and Communications"
SOURCE_URL = "https://data.gov.tw/dataset/37665"

# Network settings
TIMEOUT = 35
CAMERA_TIMEOUT = 15
MAX_RETRIES = 4
RETRY_BASE_DELAY = 4

MAX_XML_SIZE = 32 * 1024 * 1024
IMAGE_WORKERS = 20

MIN_CAMERAS = 5
MIN_REPLACEMENT_RATIO = 0.50

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; WorldLiveCamerasDatabase/1.0)",
    "Accept": "application/xml,text/xml,*/*",
    "Connection": "close",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [TAIWAN] %(levelname)s: %(message)s",
)

log = logging.getLogger("taiwan")


def local_name(tag):
    return str(tag).split("}")[-1].lower()


def clean(value, default=""):
    if value is None:
        return default

    value = re.sub(r"\s+", " ", str(value)).strip()
    return value or default


def number(value):
    try:
        result = float(value)

        if result != result or abs(result) == float("inf"):
            return None

        return result

    except (TypeError, ValueError):
        return None


def allowed_host(url):
    try:
        parsed = urlparse(url)

        if parsed.scheme.lower() != "https":
            return False

        host = (parsed.hostname or "").lower()

        return (
            host == "freeway.gov.tw"
            or host.endswith(".freeway.gov.tw")
        )

    except Exception:
        return False


def fetch_catalog():
    if not allowed_host(CATALOG_URL):
        raise RuntimeError("Invalid official catalog URL")

    last_error = None

    for attempt in range(MAX_RETRIES):

        try:
            log.info(
                "Downloading Taiwan catalog (attempt %s/%s)",
                attempt + 1,
                MAX_RETRIES,
            )

            request = Request(
                CATALOG_URL,
                headers=HEADERS,
            )

            with urlopen(
                request,
                timeout=TIMEOUT,
            ) as response:

                if not allowed_host(response.geturl()):
                    raise RuntimeError(
                        "Catalog redirected outside official domain"
                    )

                body = response.read(MAX_XML_SIZE + 1)

            if not body:
                raise RuntimeError("Empty Taiwan catalog")

            if len(body) > MAX_XML_SIZE:
                raise RuntimeError(
                    "Catalog exceeded maximum allowed size"
                )

            root = ET.fromstring(body)

            log.info(
                "Taiwan catalog downloaded successfully (%s bytes)",
                len(body),
            )

            return root

        except HTTPError as exc:

            last_error = exc

            # Permanent HTTP errors should not be retried.
            if exc.code in (400, 401, 403, 404, 410):
                log.error(
                    "Permanent catalog HTTP error: %s",
                    exc.code,
                )
                raise

            log.warning(
                "Catalog HTTP error on attempt %s/%s: %s",
                attempt + 1,
                MAX_RETRIES,
                exc,
            )

        except (
            URLError,
            TimeoutError,
            socket.timeout,
            ConnectionError,
            OSError,
            ET.ParseError,
            RuntimeError,
        ) as exc:

            last_error = exc

            log.warning(
                "Catalog attempt %s/%s failed: %s",
                attempt + 1,
                MAX_RETRIES,
                str(exc)[:180],
            )

        if attempt < MAX_RETRIES - 1:

            delay = RETRY_BASE_DELAY * (2 ** attempt)

            log.info(
                "Retrying Taiwan catalog in %s seconds",
                delay,
            )

            time.sleep(delay)

    raise RuntimeError(
        "Taiwan catalog unavailable after {} attempts: {}".format(
            MAX_RETRIES,
            last_error,
        )
    )


def extract_fields(element):
    fields = {}

    for child in element.iter():

        key = local_name(child.tag)

        if child.text and key not in fields:
            fields[key] = child.text.strip()

    return fields


def find_field(fields, *names):
    for name in names:

        value = fields.get(name.lower())

        if value:
            return value.strip()

    return ""


def extract_candidates(root):
    candidates = []
    seen_ids = set()

    for element in root.iter():

        fields = extract_fields(element)

        camera_id = find_field(
            fields,
            "CCTVID",
        )

        stream_url = find_field(
            fields,
            "VideoStreamURL",
        )

        latitude = number(
            find_field(fields, "PositionLat")
        )

        longitude = number(
            find_field(fields, "PositionLon")
        )

        if not all([
            camera_id,
            stream_url,
            latitude is not None,
            longitude is not None,
        ]):
            continue

        if not re.fullmatch(r"[A-Za-z0-9_-]+", camera_id):
            continue

        if camera_id in seen_ids:
            continue

        if not (
            21.5 <= latitude <= 26.5
            and 119.0 <= longitude <= 122.5
        ):
            continue

        if not allowed_host(stream_url):
            continue

        seen_ids.add(camera_id)

        road = find_field(
            fields,
            "RoadName",
            "RoadID",
        )

        direction = find_field(
            fields,
            "RoadDirection",
        )

        mile = find_field(
            fields,
            "LocationMile",
        )

        location = " ".join(
            item
            for item in [road, direction, mile]
            if item
        )

        name = location or (
            "Taiwan Freeway Camera " + camera_id
        )

        candidates.append({
            "source_id": camera_id,
            "name": name,
            "latitude": latitude,
            "longitude": longitude,
            "stream_url": stream_url,
        })

    return candidates


def validate_camera(candidate):
    """Accept actual JPEG images or HLS playlists only."""

    url = candidate["stream_url"]

    if not allowed_host(url):
        return None

    headers = dict(HEADERS)

    headers.update({
        "Range": "bytes=0-8191",
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache",
    })

    try:

        request = Request(
            url,
            headers=headers,
        )

        with urlopen(
            request,
            timeout=CAMERA_TIMEOUT,
        ) as response:

            if not allowed_host(response.geturl()):
                return None

            content_type = (
                response.headers.get("Content-Type") or ""
            ).lower()

            body = response.read(8192)

        if not body:
            return None

        # HLS playlist.
        if b"#EXTM3U" in body[:2048]:

            stream_type = "HLS"
            interval = None

        # Direct JPEG image.
        elif (
            body.startswith(b"\xff\xd8\xff")
            and (
                not content_type
                or "image/" in content_type
            )
        ):

            stream_type = "IMAGE"
            interval = 1

        else:

            # Exclude MJPEG, HTML error pages and unsupported formats.
            return None

        record = {
            "id": PREFIX + candidate["source_id"],
            "name": candidate["name"],
            "country": COUNTRY,
            "city": "Taiwan",
            "category": "Traffic",
            "streamUrl": url,
            "latitude": candidate["latitude"],
            "longitude": candidate["longitude"],
            "streamType": stream_type,
            "attribution": PROVIDER,
            "sourceUrl": SOURCE_URL,
        }

        if interval is not None:
            record["imageUpdateIntervalMinutes"] = interval

        return record

    except (
        HTTPError,
        URLError,
        TimeoutError,
        socket.timeout,
        OSError,
        ValueError,
    ) as exc:

        log.debug(
            "Camera rejected %s: %s",
            candidate["source_id"],
            str(exc)[:120],
        )

        return None


def collect_verified():

    root = fetch_catalog()

    candidates = extract_candidates(root)

    log.info(
        "Found %s Taiwan camera candidates",
        len(candidates),
    )

    if not candidates:
        raise RuntimeError(
            "No Taiwan camera candidates found"
        )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:

        results = list(
            executor.map(
                validate_camera,
                candidates,
            )
        )

    verified = [
        item
        for item in results
        if item
    ]

    log.info(
        "Verified Taiwan cameras: %s / %s",
        len(verified),
        len(candidates),
    )

    return verified


def load_database():

    if not DB_PATH.exists():
        raise FileNotFoundError(str(DB_PATH))

    with DB_PATH.open(
        encoding="utf-8"
    ) as handle:

        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):

        raise ValueError(
            "Invalid cameras.json; refusing to overwrite"
        )

    return data


def save_database(data):

    fd, temp_path = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DB_PATH.parent),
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

        os.replace(
            temp_path,
            DB_PATH,
        )

    except Exception:

        try:
            os.unlink(temp_path)

        except OSError:
            pass

        raise


def update_database(database, verified):

    if len(verified) < MIN_CAMERAS:

        raise RuntimeError(
            "Only {} cameras verified. "
            "Existing records preserved.".format(
                len(verified)
            )
        )

    old = database["cameras"]

    old_count = sum(
        1
        for camera in old
        if (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    )

    if (
        old_count
        and len(verified) < old_count * MIN_REPLACEMENT_RATIO
    ):

        raise RuntimeError(
            "Replacement safety check failed. "
            "Existing Taiwan records preserved."
        )

    retained = [
        camera
        for camera in old
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    ]

    used_ids = {
        camera.get("id")
        for camera in retained
        if isinstance(camera, dict)
    }

    used_urls = {
        str(camera.get("streamUrl", "")).lower()
        for camera in retained
        if isinstance(camera, dict)
    }

    additions = []

    for camera in verified:

        if camera["id"] in used_ids:
            continue

        url = camera["streamUrl"].lower()

        if url in used_urls:
            continue

        additions.append(camera)

        used_ids.add(camera["id"])
        used_urls.add(url)

    if not additions:

        raise RuntimeError(
            "No new Taiwan cameras after duplicate checks"
        )

    database["cameras"] = retained + additions

    database["cameraCount"] = len(
        database["cameras"]
    )

    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_database(database)

    log.info(
        "Taiwan collection complete: %s cameras added",
        len(additions),
    )

    log.info(
        "Total database cameras: %s",
        len(database["cameras"]),
    )


def main():

    log.info("Starting Taiwan camera collection")

    # Database must be valid before any update.
    database = load_database()

    try:

        verified = collect_verified()

    except Exception as exc:

        # Important:
        # A temporary Taiwan source failure must not
        # stop the complete multi-country workflow.
        #
        # No database changes are made here.

        log.warning(
            "SKIPPING TAIWAN: collection unavailable: %s",
            str(exc)[:250],
        )

        log.warning(
            "Existing Taiwan records remain unchanged."
        )

        return

    try:

        update_database(
            database,
            verified,
        )

    except Exception as exc:

        log.warning(
            "Taiwan database update skipped: %s",
            str(exc)[:250],
        )

        log.warning(
            "Existing Taiwan records remain unchanged."
        )

        return


if __name__ == "__main__":

    try:

        main()

    except Exception:

        log.exception(
            "Taiwan script encountered a database or configuration error"
        )

        raise
