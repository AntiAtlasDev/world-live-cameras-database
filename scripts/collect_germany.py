
#!/usr/bin/env python3
"""
Collect German webcams from the public Webcams_DACH ArcGIS service.

- Germany only, using geographical filtering.
- Downloads records through ArcGIS pagination.
- Verifies that camera URLs return actual image data.
- Preserves records from other countries and sources.
- Keeps previous German records if collection fails or is unsafe.
"""

import concurrent.futures
import json
import logging
import math
import os
import re
import tempfile
import time

from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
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
MAX_RESPONSE_SIZE = 20 * 1024 * 1024

REQUEST_TIMEOUT = 25
IMAGE_TIMEOUT = 15
IMAGE_READ_LIMIT = 65536
IMAGE_WORKERS = 12

MINIMUM_REPLACEMENT_RATIO = 0.50

USER_AGENT = (
    "Mozilla/5.0 (compatible; "
    "WorldLiveCamerasDatabase/1.0)"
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
    return re.sub(r"\s+", " ", value)[:max_length]


def safe_id(value):
    value = clean_text(value, 80)
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", value)
    return value.strip("_")


def point_in_polygon(longitude, latitude, polygon):
    """Ray-casting point-in-polygon test."""

    if len(polygon) < 3:
        return False

    inside = False
    j = len(polygon) - 1

    for i in range(len(polygon)):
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


def classify_camera(name, hint):
    text_value = (name + " " + hint).lower()

    traffic_words = (
        "autobahn", "straße", "strasse", "road",
        "verkehr", "highway", "traffic", "brücke",
        "brucke", "bridge", "kreuz", "junction"
    )

    if any(word in text_value for word in traffic_words):
        return "Traffic"

    return "Scenic"


# --------------------------------------------------
# HTTP helpers
# --------------------------------------------------

def fetch_json(url, params=None):
    if params:
        url += "?" + urlencode(params)

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )

    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        if response.status != 200:
            raise RuntimeError(
                "ArcGIS HTTP status {}".format(response.status)
            )

        content = response.read(MAX_RESPONSE_SIZE + 1)

    if len(content) > MAX_RESPONSE_SIZE:
        raise RuntimeError("ArcGIS response exceeded size limit")

    try:
        return json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "Invalid ArcGIS JSON response: {}".format(exc)
        ) from exc


# --------------------------------------------------
# Image validation
# --------------------------------------------------

def valid_image_magic(data):
    if not data:
        return False

    signatures = (
        b"\xff\xd8\xff",              # JPEG
        b"\x89PNG\r\n\x1a\n",         # PNG
        b"GIF87a",                    # GIF
        b"GIF89a",                    # GIF
        b"BM",                        # BMP
        b"II*\x00",                   # TIFF
        b"MM\x00*",                   # TIFF
    )

    if any(data.startswith(sig) for sig in signatures):
        return True

    return (
        len(data) >= 12
        and data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
    )


def image_is_live(url):
    """Return True only when the URL returns recognizable image bytes."""

    if not is_public_http_url(url):
        return False

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
            "Range": "bytes=0-65535",
            "Cache-Control": "no-cache",
        },
    )

    try:
        with urlopen(request, timeout=IMAGE_TIMEOUT) as response:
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

    except (
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        ValueError,
    ):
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
    page_number = 0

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

        log.info("Downloading ArcGIS page at offset=%s", offset)

        data = fetch_json(QUERY_URL, params)

        if not isinstance(data, dict):
            raise RuntimeError("Invalid ArcGIS response")

        if data.get("error"):
            raise RuntimeError(
                "ArcGIS error: {}".format(data["error"])
            )

        features = data.get("features")

        if not isinstance(features, list):
            raise RuntimeError("Missing ArcGIS features array")

        if not features:
            if page_number == 0:
                raise RuntimeError("ArcGIS returned no records")
            break

        all_features.extend(features)
        page_number += 1

        log.info(
            "Downloaded %s records; total=%s",
            len(features),
            len(all_features),
        )

        if len(all_features) >= MAX_FEATURES:
            raise RuntimeError(
                "Maximum feature limit reached. "
                "Refusing to use a potentially incomplete result."
            )

        if data.get("exceededTransferLimit"):
            offset += len(features)
            time.sleep(0.2)
            continue

        if len(features) < PAGE_SIZE:
            break

        offset += len(features)
        time.sleep(0.2)

    if not all_features:
        raise RuntimeError("ArcGIS returned no records")

    return all_features


# --------------------------------------------------
# Convert ArcGIS feature to camera
# --------------------------------------------------

def make_camera(feature):
    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    if not isinstance(attributes, dict):
        return None

    if not isinstance(geometry, dict):
        return None

    object_id = attributes.get("OBJECTID")
    name = clean_text(attributes.get("Lage"), 120)
    hint = clean_text(attributes.get("Hinweis"), 250)
    image_url = clean_text(attributes.get("URL"), 1500)

    longitude = geometry.get("x")
    latitude = geometry.get("y")

    if object_id is None or not name or not image_url:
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

    if not point_in_polygon(
        longitude,
        latitude,
        GERMANY_POLYGON,
    ):
        return None

    if not is_public_http_url(image_url):
        return None

    camera_id = SOURCE_PREFIX + safe_id(object_id)

    return {
        "id": camera_id,
        "name": name,
        "country": COUNTRY_NAME,
        "city": hint or "Germany",
        "category": classify_camera(name, hint),
        "streamUrl": image_url,
        "latitude": latitude,
        "longitude": longitude,
        "streamType": "IMAGE",
        "attribution": "Webcams_DACH",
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

    if not isinstance(database.get("cameras"), list):
        raise RuntimeError("Database cameras field is not a list")

    return database


def merge_cameras(database, new_cameras):
    old_cameras = database["cameras"]

    old_germany = [
        camera
        for camera in old_cameras
        if isinstance(camera, dict)
        and str(camera.get("id", "")).startswith(SOURCE_PREFIX)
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
            math.ceil(
                len(old_germany) * MINIMUM_REPLACEMENT_RATIO
            ),
        )

        if len(new_cameras) < minimum_allowed:
            raise RuntimeError(
                "Unsafe update: received {} cameras; "
                "minimum required {}. Previous German records preserved."
                .format(len(new_cameras), minimum_allowed)
            )

    preserved = [
        camera
        for camera in old_cameras
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(SOURCE_PREFIX)
        )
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
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(
                database,
                file,
                ensure_ascii=False,
                indent=2,
            )
            file.write("\n")

        os.replace(temporary_path, DATABASE_FILE)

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

    log.info("Total ArcGIS records downloaded: %s", len(features))

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for feature in features:
        camera = make_camera(feature)

        if not camera:
            continue

        camera_id = camera["id"]
        image_url = camera["streamUrl"].strip().lower()

        if camera_id in seen_ids or image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)
        candidates.append(camera)

    log.info("German image candidates: %s", len(candidates))

    if not candidates:
        raise RuntimeError(
            "No German camera candidates found. "
            "Database was not modified."
        )

    log.info(
        "Checking image URLs using %s workers",
        IMAGE_WORKERS,
    )

    def validate(camera):
        if image_is_live(camera["streamUrl"]):
            return camera

        log.warning(
            "Rejected unavailable/non-image URL: %s",
            camera["name"],
        )
        return None

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:
        checked = list(executor.map(validate, candidates))

    new_cameras = [
        camera for camera in checked if camera is not None
    ]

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
    log.info(
        "Total database cameras: %s",
        len(updated_database["cameras"]),
    )
    log.info("-----------------------------------")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Germany collection failed. "
            "Existing database was not replaced."
        )
        raise
