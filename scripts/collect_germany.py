
#!/usr/bin/env python3
"""
Collect German webcams from the public Webcams_DACH ArcGIS service.

- Germany only (geographical filtering).
- Downloads records using ArcGIS pagination.
- Verifies that camera URLs return actual image data.
- Preserves all records from other countries and sources.
- Keeps previous German records if collection fails or is unsafe.
"""

import json
import logging
import os
import re
import tempfile
import time

from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


# --------------------------------------------------
# Configuration
# --------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
DATABASE_FILE = ROOT / "data" / "cameras.json"

LAYER_URL = (
    "https://services.arcgis.com/OLiydejKCZTGhvWg/"
    "ArcGIS/rest/services/Webcams_DACH/FeatureServer/0"
)

QUERY_URL = LAYER_URL + "/query"

SOURCE_PREFIX = "de_dach_"
COUNTRY_NAME = "Germany"

PAGE_SIZE = 1000
MAX_FEATURES = 20000

REQUEST_TIMEOUT = 25
IMAGE_TIMEOUT = 15
IMAGE_READ_LIMIT = 64

MINIMUM_REPLACEMENT_RATIO = 0.50

USER_AGENT = (
    "WorldLiveCamerasDatabase/1.0 "
    "(public webcam catalog collector)"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [GERMANY] %(levelname)s: %(message)s",
)

log = logging.getLogger("germany")


# --------------------------------------------------
# Approximate Germany boundary
# Coordinates are longitude, latitude.
# --------------------------------------------------

GERMANY_POLYGON = [
    (5.85, 55.05),
    (7.00, 55.05),
    (8.00, 54.95),
    (9.00, 54.95),
    (10.00, 54.95),
    (11.00, 54.95),
    (12.00, 54.95),
    (13.00, 54.95),
    (14.00, 54.95),
    (14.75, 54.80),
    (14.75, 54.20),
    (14.60, 53.80),
    (14.40, 53.30),
    (14.30, 52.80),
    (14.70, 52.40),
    (14.90, 52.00),
    (14.80, 51.70),
    (14.95, 51.30),
    (14.70, 50.90),
    (14.60, 50.50),
    (14.40, 50.10),
    (14.20, 49.80),
    (13.80, 49.50),
    (13.50, 49.10),
    (13.40, 48.80),
    (13.00, 48.60),
    (13.00, 48.30),
    (12.80, 48.00),
    (13.00, 47.70),
    (12.80, 47.50),
    (12.20, 47.50),
    (11.80, 47.60),
    (11.40, 47.50),
    (10.80, 47.50),
    (10.30, 47.60),
    (9.80, 47.60),
    (9.50, 47.50),
    (9.00, 47.50),
    (8.50, 47.60),
    (8.00, 47.60),
    (7.60, 47.60),
    (7.50, 47.80),
    (7.60, 48.10),
    (7.70, 48.40),
    (7.60, 48.70),
    (7.50, 49.00),
    (7.40, 49.30),
    (7.30, 49.60),
    (7.00, 49.80),
    (6.80, 50.10),
    (6.50, 50.30),
    (6.20, 50.60),
    (6.10, 50.90),
    (6.00, 51.20),
    (5.90, 51.50),
    (6.00, 51.80),
    (6.10, 52.10),
    (6.20, 52.50),
    (6.10, 52.80),
    (6.20, 53.10),
    (6.10, 53.40),
    (6.20, 53.70),
    (6.40, 54.00),
    (6.30, 54.30),
    (6.10, 54.60),
    (5.85, 55.05),
]


# --------------------------------------------------
# General helpers
# --------------------------------------------------

def clean_text(value, max_length=250):
    if value is None:
        return ""

    value = str(value).strip()
    value = re.sub(r"\s+", " ", value)

    return value[:max_length]


def safe_id(value):
    value = clean_text(value, 80)
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", value)

    return value.strip("_")


def point_in_polygon(longitude, latitude, polygon):
    """
    Ray-casting point-in-polygon test.
    """

    inside = False
    count = len(polygon)

    if count < 3:
        return False

    j = count - 1

    for i in range(count):
        xi, yi = polygon[i]
        xj, yj = polygon[j]

        intersects = (
            (yi > latitude) != (yj > latitude)
            and longitude
            < (xj - xi) * (latitude - yi)
            / ((yj - yi) or 0.0000001) + xi
        )

        if intersects:
            inside = not inside

        j = i

    return inside


def is_public_http_url(value):
    if not value:
        return False

    try:
        parsed = urlparse(value.strip())

        return (
            parsed.scheme.lower() in ("http", "https")
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
        )

    except Exception:
        return False


# --------------------------------------------------
# HTTP helpers
# --------------------------------------------------

def fetch_json(url, params=None):
    from urllib.parse import urlencode

    if params:
        url += "?" + urlencode(params)

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )

    with urlopen(
        request,
        timeout=REQUEST_TIMEOUT,
    ) as response:

        if response.status != 200:
            raise RuntimeError(
                "HTTP status {}".format(response.status)
            )

        content = response.read(20 * 1024 * 1024)

    return json.loads(content.decode("utf-8"))


# --------------------------------------------------
# Image validation
# --------------------------------------------------

def valid_image_magic(data):
    if not data:
        return False

    signatures = (
        b"\xff\xd8\xff",                 # JPEG
        b"\x89PNG\r\n\x1a\n",            # PNG
        b"GIF87a",                       # GIF
        b"GIF89a",                       # GIF
        b"BM",                            # BMP
        b"II*\x00",                       # TIFF little endian
        b"MM\x00*",                       # TIFF big endian
    )

    if any(data.startswith(sig) for sig in signatures):
        return True

    if len(data) >= 12:
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return True

    return False


def image_is_live(url):
    """
    Verify that the URL returns recognizable image bytes.
    """

    if not is_public_http_url(url):
        return False

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
            "Range": "bytes=0-1023",
            "Cache-Control": "no-cache",
        },
    )

    try:
        with urlopen(
            request,
            timeout=IMAGE_TIMEOUT,
        ) as response:

            if response.status not in (200, 206):
                return False

            content_type = (
                response.headers.get("Content-Type", "")
                .split(";")[0]
                .strip()
                .lower()
            )

            if not content_type.startswith("image/"):
                return False

            data = response.read(IMAGE_READ_LIMIT)

            return valid_image_magic(data)

    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return False

    except Exception as exc:
        log.debug("Image validation error: %s", exc)
        return False


# --------------------------------------------------
# ArcGIS collection
# --------------------------------------------------

def collect_arcgis_features():
    all_features = []
    offset = 0

    while offset < MAX_FEATURES:

        params = {
            "where": "1=1",
            "outFields": "OBJECTID,Lage,Hinweis,URL",
            "returnGeometry": "true",
            "outSR": "4326",
            "orderByFields": "OBJECTID ASC",
            "resultOffset": offset,
            "resultRecordCount": PAGE_SIZE,
            "f": "json",
        }

        log.info(
            "Downloading ArcGIS records: offset=%s",
            offset,
        )

        data = fetch_json(QUERY_URL, params)

        if "error" in data:
            raise RuntimeError(
                "ArcGIS error: {}".format(data["error"])
            )

        features = data.get("features", [])

        if not isinstance(features, list):
            raise RuntimeError("Invalid ArcGIS features response")

        if not features:
            break

        all_features.extend(features)

        log.info(
            "Downloaded %s records (total=%s)",
            len(features),
            len(all_features),
        )

        offset += len(features)

        if len(features) < PAGE_SIZE:
            break

        time.sleep(0.2)

    if not all_features:
        raise RuntimeError("ArcGIS returned no records")

    if len(all_features) >= MAX_FEATURES:
        log.warning(
            "Maximum record limit reached; results may be incomplete"
        )

    return all_features


# --------------------------------------------------
# Convert ArcGIS feature to application camera
# --------------------------------------------------

def make_camera(feature):
    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    object_id = attributes.get("OBJECTID")
    name = clean_text(attributes.get("Lage"), 100)
    hint = clean_text(attributes.get("Hinweis"), 250)
    image_url = clean_text(attributes.get("URL"), 1000)

    longitude = geometry.get("x")
    latitude = geometry.get("y")

    if object_id is None:
        return None

    if not name or not image_url:
        return None

    try:
        longitude = float(longitude)
        latitude = float(latitude)
    except (TypeError, ValueError):
        return None

    if not (-180 <= longitude <= 180):
        return None

    if not (-90 <= latitude <= 90):
        return None

    # Restrict records to Germany.
    if not point_in_polygon(
        longitude,
        latitude,
        GERMANY_POLYGON,
    ):
        return None

    # Only direct image URLs are accepted.
    if not image_is_live(image_url):
        log.info("Rejected unavailable/non-image URL: %s", name)
        return None

    camera_id = SOURCE_PREFIX + safe_id(object_id)

    return {
        "id": camera_id,
        "name": name,
        "country": COUNTRY_NAME,
        "city": name,
        "category": "webcam",
        "streamUrl": image_url,
        "latitude": latitude,
        "longitude": longitude,
        "streamType": "image",
        "attribution": hint or "Webcams_DACH",
        "sourceUrl": LAYER_URL,
        "imageUpdateIntervalMinutes": 5,
    }


# --------------------------------------------------
# Database handling
# --------------------------------------------------

def load_database():
    if not DATABASE_FILE.exists():
        raise FileNotFoundError(
            "Camera database not found: {}".format(DATABASE_FILE)
        )

    with DATABASE_FILE.open("r", encoding="utf-8") as file:
        database = json.load(file)

    if not isinstance(database, dict):
        raise RuntimeError("Invalid camera database structure")

    cameras = database.get("cameras")

    if not isinstance(cameras, list):
        raise RuntimeError("Database cameras field is not a list")

    return database


def merge_cameras(database, new_cameras):
    old_cameras = database["cameras"]

    old_germany = [
        camera
        for camera in old_cameras
        if str(camera.get("id", "")).startswith(SOURCE_PREFIX)
    ]

    log.info("Previous Germany records: %s", len(old_germany))
    log.info("New verified Germany records: %s", len(new_cameras))

    if not new_cameras:
        raise RuntimeError(
            "No verified German cameras. Existing records preserved."
        )

    if old_germany:
        minimum_allowed = max(
            1,
            int(len(old_germany) * MINIMUM_REPLACEMENT_RATIO),
        )

        if len(new_cameras) < minimum_allowed:
            raise RuntimeError(
                "Unsafe update: received {} cameras, minimum required {}. "
                "Existing German records preserved.".format(
                    len(new_cameras),
                    minimum_allowed,
                )
            )

    # Remove only records belonging to this collector.
    preserved = [
        camera
        for camera in old_cameras
        if not str(camera.get("id", "")).startswith(SOURCE_PREFIX)
    ]

    merged = preserved + new_cameras

    database["cameras"] = merged
    database["cameraCount"] = len(merged)
    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    return database


def save_database(database):
    DATABASE_FILE.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    fd, temporary_path = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DATABASE_FILE.parent),
    )

    try:
        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as file:

            json.dump(
                database,
                file,
                ensure_ascii=False,
                indent=2,
            )

            file.write("\n")

        os.replace(
            temporary_path,
            DATABASE_FILE,
        )

    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass

        raise


# --------------------------------------------------
# Main
# --------------------------------------------------

def main():
    log.info("Starting Germany webcam collection")

    database = load_database()

    features = collect_arcgis_features()

    log.info("Total ArcGIS records: %s", len(features))

    new_cameras = []
    seen_ids = set()
    seen_urls = set()

    for feature in features:
        camera = make_camera(feature)

        if not camera:
            continue

        camera_id = camera["id"]
        image_url = camera["streamUrl"]

        if camera_id in seen_ids:
            continue

        if image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)

        new_cameras.append(camera)

    if not new_cameras:
        raise RuntimeError(
            "No valid German image cameras found. "
            "Database was not modified."
        )

    updated_database = merge_cameras(
        database,
        new_cameras,
    )

    save_database(updated_database)

    log.info("-----------------------------------")
    log.info("Germany update complete")
    log.info("Verified German cameras: %s", len(new_cameras))
    log.info("Total database cameras: %s", len(updated_database["cameras"]))
    log.info("-----------------------------------")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Germany collection failed. Existing database was not replaced."
        )
        raise
