#!/usr/bin/env python3
"""Collect verified Taiwan cameras from official Freeway Bureau and THB sources."""

import concurrent.futures
import json
import logging
import math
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

# ---------------------------------------------------------------------
# Official sources
# ---------------------------------------------------------------------

FREEWAY_CATALOG_URL = (
    "https://tisvcloud.freeway.gov.tw/history/motc20/CCTV.xml"
)

THB_CATALOG_URL = (
    "https://cctv-maintain.thb.gov.tw/opendataCCTVs.xml"
)

FREEWAY_PREFIX = "tw_freeway_"
THB_PREFIX = "tw_thb_"

COUNTRY = "Taiwan"

FREEWAY_PROVIDER = (
    "Freeway Bureau, Ministry of Transportation and Communications"
)

THB_PROVIDER = (
    "Highway Bureau, Ministry of Transportation and Communications"
)

FREEWAY_SOURCE_URL = "https://data.gov.tw/dataset/37665"
THB_SOURCE_URL = "https://cctv-maintain.thb.gov.tw/opendataCCTVs.xml"

# ---------------------------------------------------------------------
# Network settings
# ---------------------------------------------------------------------

TIMEOUT = 35
CAMERA_TIMEOUT = 15

MAX_RETRIES = 4
RETRY_BASE_DELAY = 4

MAX_XML_SIZE = 32 * 1024 * 1024
MAX_CAMERA_BYTES = 8192

IMAGE_WORKERS = 20

MIN_CAMERAS = 5
MIN_REPLACEMENT_RATIO = 0.50

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 "
        "(compatible; WorldLiveCamerasDatabase/1.0)"
    ),
    "Accept": "application/xml,text/xml,*/*",
    "Connection": "close",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [TAIWAN] %(levelname)s: %(message)s",
)

log = logging.getLogger("taiwan")


# ---------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------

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

        if not math.isfinite(result):
            return None

        return result

    except (TypeError, ValueError):
        return None


def allowed_host(url, source):
    """Only allow HTTPS URLs belonging to the relevant official domain."""

    try:
        parsed = urlparse(url)

        if parsed.scheme.lower() != "https":
            return False

        host = (parsed.hostname or "").lower()

        if source == "freeway":
            return (
                host == "freeway.gov.tw"
                or host.endswith(".freeway.gov.tw")
            )

        if source == "thb":
            return (
                host == "thb.gov.tw"
                or host.endswith(".thb.gov.tw")
            )

        return False

    except Exception:
        return False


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
            return clean(value)

    return ""


def valid_coordinates(latitude, longitude):
    return (
        latitude is not None
        and longitude is not None
        and 21.5 <= latitude <= 26.5
        and 119.0 <= longitude <= 122.5
    )


# ---------------------------------------------------------------------
# XML download
# ---------------------------------------------------------------------

def fetch_xml(url, source):
    if not allowed_host(url, source):
        raise RuntimeError(
            "Invalid official {} catalog URL".format(source)
        )

    last_error = None

    for attempt in range(MAX_RETRIES):

        try:
            log.info(
                "[%s] Downloading catalog (attempt %s/%s)",
                source.upper(),
                attempt + 1,
                MAX_RETRIES,
            )

            request = Request(
                url,
                headers=HEADERS,
            )

            with urlopen(
                request,
                timeout=TIMEOUT,
            ) as response:

                final_url = response.geturl()

                if not allowed_host(final_url, source):
                    raise RuntimeError(
                        "Catalog redirected outside official domain"
                    )

                body = response.read(MAX_XML_SIZE + 1)

            if not body:
                raise RuntimeError("Empty XML catalog")

            if len(body) > MAX_XML_SIZE:
                raise RuntimeError(
                    "Catalog exceeded maximum allowed size"
                )

            root = ET.fromstring(body)

            log.info(
                "[%s] Catalog downloaded successfully (%s bytes)",
                source.upper(),
                len(body),
            )

            return root

        except HTTPError as exc:

            last_error = exc

            if exc.code in (400, 401, 403, 404, 410):
                log.error(
                    "[%s] Permanent HTTP error: %s",
                    source.upper(),
                    exc.code,
                )
                raise

            log.warning(
                "[%s] HTTP error on attempt %s/%s: %s",
                source.upper(),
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
                "[%s] Catalog attempt %s/%s failed: %s",
                source.upper(),
                attempt + 1,
                MAX_RETRIES,
                str(exc)[:180],
            )

        if attempt < MAX_RETRIES - 1:

            delay = RETRY_BASE_DELAY * (2 ** attempt)

            log.info(
                "[%s] Retrying in %s seconds",
                source.upper(),
                delay,
            )

            time.sleep(delay)

    raise RuntimeError(
        "{} catalog unavailable after {} attempts: {}".format(
            source.upper(),
            MAX_RETRIES,
            last_error,
        )
    )


# ---------------------------------------------------------------------
# Freeway Bureau candidates
# ---------------------------------------------------------------------

def extract_freeway_candidates(root):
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
            valid_coordinates(latitude, longitude),
        ]):
            continue

        if not re.fullmatch(
            r"[A-Za-z0-9_-]+",
            camera_id,
        ):
            continue

        if camera_id in seen_ids:
            continue

        if not allowed_host(stream_url, "freeway"):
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

        name = clean(
            " ".join(
                item
                for item in [road, direction, mile]
                if item
            ),
            "Taiwan Freeway Camera " + camera_id,
        )

        candidates.append({
            "source": "freeway",
            "source_id": camera_id,
            "name": name,
            "latitude": latitude,
            "longitude": longitude,
            "stream_url": stream_url,
        })

    return candidates


# ---------------------------------------------------------------------
# Highway Bureau (THB) candidates
# ---------------------------------------------------------------------

def extract_thb_candidates(root):
    candidates = []
    seen_ids = set()

    for element in root.iter():

        if local_name(element.tag) != "cctv":
            continue

        fields = extract_fields(element)

        camera_id = find_field(
            fields,
            "CCTVID",
        )

        stream_url = find_field(
            fields,
            "VideoStreamURL",
        )

        image_url = find_field(
            fields,
            "VideoImageURL",
        )

        latitude = number(
            find_field(fields, "PositionLat")
        )

        longitude = number(
            find_field(fields, "PositionLon")
        )

        if not all([
            camera_id,
            valid_coordinates(latitude, longitude),
        ]):
            continue

        if not re.fullmatch(
            r"[A-Za-z0-9_-]+",
            camera_id,
        ):
            continue

        if camera_id in seen_ids:
            continue

        if stream_url and not allowed_host(stream_url, "thb"):
            stream_url = ""

        if image_url and not allowed_host(image_url, "thb"):
            image_url = ""

        # A camera must have at least one usable official URL.
        if not stream_url and not image_url:
            continue

        seen_ids.add(camera_id)

        description = find_field(
            fields,
            "SurveillanceDescription",
        )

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

        name = clean(
            description,
            clean(
                " ".join(
                    item
                    for item in [road, direction, mile]
                    if item
                ),
                "Taiwan Highway Camera " + camera_id,
            ),
        )

        candidates.append({
            "source": "thb",
            "source_id": camera_id,
            "name": name,
            "latitude": latitude,
            "longitude": longitude,
            "stream_url": stream_url,
            "image_url": image_url,
        })

    return candidates


# ---------------------------------------------------------------------
# Camera response validation
# ---------------------------------------------------------------------

def check_camera_url(url, source):
    """Return IMAGE or HLS only after checking the actual response."""

    if not url or not allowed_host(url, source):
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

            final_url = response.geturl()

            if not allowed_host(final_url, source):
                return None

            content_type = (
                response.headers.get("Content-Type") or ""
            ).lower()

            body = response.read(MAX_CAMERA_BYTES)

        if not body:
            return None

        # HLS playlist.
        if b"#EXTM3U" in body[:2048]:
            return "HLS"

        # JPEG image.
        if (
            body.startswith(b"\xff\xd8\xff")
            and (
                not content_type
                or "image/" in content_type
                or "application/octet-stream" in content_type
            )
        ):
            return "IMAGE"

        return None

    except (
        HTTPError,
        URLError,
        TimeoutError,
        socket.timeout,
        OSError,
        ValueError,
    ) as exc:

        log.debug(
            "URL rejected: %s - %s",
            url[:100],
            str(exc)[:100],
        )

        return None


def validate_freeway_camera(candidate):
    url = candidate["stream_url"]

    stream_type = check_camera_url(
        url,
        "freeway",
    )

    if stream_type not in ("IMAGE", "HLS"):
        return None

    record = {
        "id": FREEWAY_PREFIX + candidate["source_id"],
        "name": candidate["name"],
        "country": COUNTRY,
        "city": "Taiwan",
        "category": "Traffic",
        "streamUrl": url,
        "latitude": candidate["latitude"],
        "longitude": candidate["longitude"],
        "streamType": stream_type,
        "attribution": FREEWAY_PROVIDER,
        "sourceUrl": FREEWAY_SOURCE_URL,
    }

    if stream_type == "IMAGE":
        record["imageUpdateIntervalMinutes"] = 1

    return record


def validate_thb_camera(candidate):
    """Prefer the snapshot image, then fall back to a valid HLS stream."""

    image_url = candidate.get("image_url", "")
    stream_url = candidate.get("stream_url", "")

    # First choice: official snapshot URL.
    if image_url:

        image_type = check_camera_url(
            image_url,
            "thb",
        )

        if image_type == "IMAGE":

            return {
                "id": THB_PREFIX + candidate["source_id"],
                "name": candidate["name"],
                "country": COUNTRY,
                "city": "Taiwan",
                "category": "Traffic",
                "streamUrl": image_url,
                "latitude": candidate["latitude"],
                "longitude": candidate["longitude"],
                "streamType": "IMAGE",
                "attribution": THB_PROVIDER,
                "sourceUrl": THB_SOURCE_URL,
                "imageUpdateIntervalMinutes": 1,
            }

    # Second choice: accept only an actual HLS playlist.
    if stream_url:

        stream_type = check_camera_url(
            stream_url,
            "thb",
        )

        if stream_type == "HLS":

            return {
                "id": THB_PREFIX + candidate["source_id"],
                "name": candidate["name"],
                "country": COUNTRY,
                "city": "Taiwan",
                "category": "Traffic",
                "streamUrl": stream_url,
                "latitude": candidate["latitude"],
                "longitude": candidate["longitude"],
                "streamType": "HLS",
                "attribution": THB_PROVIDER,
                "sourceUrl": THB_SOURCE_URL,
            }

    return None


# ---------------------------------------------------------------------
# Collect and verify each source independently
# ---------------------------------------------------------------------

def verify_candidates(candidates, validator, source):
    if not candidates:
        raise RuntimeError(
            "No {} camera candidates found".format(source.upper())
        )

    log.info(
        "[%s] Found %s camera candidates",
        source.upper(),
        len(candidates),
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:

        results = list(
            executor.map(
                validator,
                candidates,
            )
        )

    verified = [
        item
        for item in results
        if item is not None
    ]

    log.info(
        "[%s] Verified cameras: %s / %s",
        source.upper(),
        len(verified),
        len(candidates),
    )

    return verified


def collect_freeway():
    root = fetch_xml(
        FREEWAY_CATALOG_URL,
        "freeway",
    )

    candidates = extract_freeway_candidates(root)

    return verify_candidates(
        candidates,
        validate_freeway_camera,
        "freeway",
    )


def collect_thb():
    root = fetch_xml(
        THB_CATALOG_URL,
        "thb",
    )

    candidates = extract_thb_candidates(root)

    return verify_candidates(
        candidates,
        validate_thb_camera,
        "thb",
    )


# ---------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------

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


def replace_source_records(cameras, verified, prefix, source):
    """
    Replace only one source's records.

    Records belonging to the other source and all other countries
    remain untouched.
    """

    if len(verified) < MIN_CAMERAS:
        log.warning(
            "[%s] Only %s cameras verified; minimum is %s. "
            "Existing records preserved.",
            source.upper(),
            len(verified),
            MIN_CAMERAS,
        )
        return cameras, False

    old_count = sum(
        1
        for camera in cameras
        if (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(prefix)
        )
    )

    if (
        old_count
        and len(verified) < old_count * MIN_REPLACEMENT_RATIO
    ):
        log.warning(
            "[%s] Replacement safety check failed "
            "(old=%s, verified=%s). Existing records preserved.",
            source.upper(),
            old_count,
            len(verified),
        )
        return cameras, False

    retained = [
        camera
        for camera in cameras
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(prefix)
        )
    ]

    used_ids = {
        camera.get("id")
        for camera in retained
        if isinstance(camera, dict)
    }

    used_urls = {
        str(camera.get("streamUrl", "")).strip().lower()
        for camera in retained
        if isinstance(camera, dict)
    }

    additions = []
    source_ids = set()
    source_urls = set()

    for camera in verified:

        camera_id = camera.get("id")
        camera_url = str(
            camera.get("streamUrl", "")
        ).strip().lower()

        if not camera_id or not camera_url:
            continue

        # Avoid duplicates within this source and across the database.
        if camera_id in used_ids or camera_id in source_ids:
            continue

        if camera_url in used_urls or camera_url in source_urls:
            continue

        additions.append(camera)

        source_ids.add(camera_id)
        source_urls.add(camera_url)

    if len(additions) < MIN_CAMERAS:
        log.warning(
            "[%s] Only %s unique cameras remain after duplicate checks. "
            "Existing records preserved.",
            source.upper(),
            len(additions),
        )
        return cameras, False

    updated = retained + additions

    log.info(
        "[%s] Source replacement successful: %s records",
        source.upper(),
        len(additions),
    )

    return updated, True


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

def main():
    log.info("Starting Taiwan camera collection")

    database = load_database()

    original_cameras = database["cameras"]
    working_cameras = list(original_cameras)

    successful_sources = 0
    failed_sources = 0
    changed_sources = 0

    # -------------------------------------------------------------
    # Source 1: Freeway Bureau
    # -------------------------------------------------------------

    try:
        freeway_verified = collect_freeway()

        working_cameras, changed = replace_source_records(
            working_cameras,
            freeway_verified,
            FREEWAY_PREFIX,
            "freeway",
        )

        successful_sources += 1

        if changed:
            changed_sources += 1

    except Exception as exc:
        failed_sources += 1

        log.warning(
            "[FREEWAY] Source unavailable: %s",
            str(exc)[:250],
        )

        log.warning(
            "[FREEWAY] Existing Freeway records remain unchanged."
        )

    # -------------------------------------------------------------
    # Source 2: Highway Bureau (THB)
    # -------------------------------------------------------------

    try:
        thb_verified = collect_thb()

        working_cameras, changed = replace_source_records(
            working_cameras,
            thb_verified,
            THB_PREFIX,
            "thb",
        )

        successful_sources += 1

        if changed:
            changed_sources += 1

    except Exception as exc:
        failed_sources += 1

        log.warning(
            "[THB] Source unavailable: %s",
            str(exc)[:250],
        )

        log.warning(
            "[THB] Existing THB records remain unchanged."
        )

    # -------------------------------------------------------------
    # Save only if at least one source changed successfully.
    # -------------------------------------------------------------

    if changed_sources == 0:
        log.warning(
            "No Taiwan source produced a database update."
        )

        log.warning(
            "The existing Taiwan and other-country records "
            "remain unchanged."
        )

        log.info(
            "Taiwan collection finished: %s successful source(s), "
            "%s failed source(s).",
            successful_sources,
            failed_sources,
        )

        return

    database["cameras"] = working_cameras

    database["cameraCount"] = len(working_cameras)

    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_database(database)

    log.info(
        "Taiwan database update completed."
    )

    log.info(
        "Successful sources: %s",
        successful_sources,
    )

    log.info(
        "Failed sources: %s",
        failed_sources,
    )

    log.info(
        "Total Taiwan database records: %s",
        sum(
            1
            for camera in working_cameras
            if (
                isinstance(camera, dict)
                and camera.get("country") == COUNTRY
            )
        ),
    )

    log.info(
        "Total database cameras: %s",
        len(working_cameras),
    )


if __name__ == "__main__":
    try:
        main()

    except Exception:
        log.exception(
            "Taiwan script encountered a database or configuration error"
        )
        raise
