#!/usr/bin/env python3
"""Collect verified German webcams from Webcams_DACH and official DWD snapshots.

DWD cameras are periodically refreshed JPEG images, not video streams.
Existing German records are retained when a source fails or returns no
verified replacements. Other countries and sources are never modified.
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
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent.parent
DATABASE_FILE = ROOT / "data" / "cameras.json"

LAYER_URL = (
    "https://services.arcgis.com/OLiydejKCZTGhvWg/"
    "ArcGIS/rest/services/Webcams_DACH/FeatureServer/0"
)
QUERY_URL = LAYER_URL + "/query"

SOURCE_PREFIX = "de_dach_"
COUNTRY_NAME = "Germany"

DWD_WEBCAM_ROOT = "https://opendata.dwd.de/weather/webcam/"
DWD_STATIONS = (
    # Station folder, display name, latitude, longitude
    ("Hamburg-SO", "Hamburg Southeast", 53.545, 9.995),
    ("Hamburg-SW", "Hamburg Southwest", 53.545, 9.985),
    ("Hohenpeissenberg-S", "Hohenpeissenberg", 47.801, 11.012),
    ("Lindenberg-NNE", "Lindenberg", 52.216, 14.122),
    ("Offenbach-O", "Offenbach East", 50.095, 8.765),
    ("Offenbach-W", "Offenbach West", 50.095, 8.755),
    ("Schmuecke-SW", "Schmuecke", 50.657, 10.766),
    ("Warnemuende-NW", "Warnemuende", 54.181, 12.085),
    ("Wasserkuppe-SW", "Wasserkuppe", 50.498, 9.940),
)

PAGE_SIZE = 1000
MAX_FEATURES = 20000
MAX_RESPONSE_SIZE = 20 * 1024 * 1024
REQUEST_TIMEOUT = 25
IMAGE_TIMEOUT = 15
IMAGE_READ_LIMIT = 65536
IMAGE_WORKERS = 12
MINIMUM_REPLACEMENT_RATIO = 0.50

USER_AGENT = "Mozilla/5.0 (compatible; WorldLiveCamerasDatabase/1.1)"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [GERMANY] %(levelname)s: %(message)s",
)
log = logging.getLogger("germany")


# Approximate Germany boundary; coordinates are longitude, latitude.
GERMANY_POLYGON = [
    (5.85, 55.05), (7.00, 55.05), (8.00, 54.95), (9.00, 54.95),
    (10.00, 54.95), (11.00, 54.95), (12.00, 54.95), (13.00, 54.95),
    (14.00, 54.95), (14.75, 54.80), (14.75, 54.20), (14.60, 53.80),
    (14.40, 53.30), (14.30, 52.80), (14.70, 52.40), (14.90, 52.00),
    (14.80, 51.70), (14.95, 51.30), (14.70, 50.90), (14.60, 50.50),
    (14.40, 50.10), (14.20, 49.80), (13.80, 49.50), (13.50, 49.10),
    (13.40, 48.80), (13.00, 48.60), (13.00, 48.30), (12.80, 48.00),
    (13.00, 47.70), (12.80, 47.50), (12.20, 47.50), (11.80, 47.60),
    (11.40, 47.50), (10.80, 47.50), (10.30, 47.60), (9.80, 47.60),
    (9.50, 47.50), (9.00, 47.50), (8.50, 47.60), (8.00, 47.60),
    (7.60, 47.60), (7.50, 47.80), (7.60, 48.10), (7.70, 48.40),
    (7.60, 48.70), (7.50, 49.00), (7.40, 49.30), (7.30, 49.60),
    (7.00, 49.80), (6.80, 50.10), (6.50, 50.30), (6.20, 50.60),
    (6.10, 50.90), (6.00, 51.20), (5.90, 51.50), (6.00, 51.80),
    (6.10, 52.10), (6.20, 52.50), (6.10, 52.80), (6.20, 53.10),
    (6.10, 53.40), (6.20, 53.70), (6.40, 54.00), (6.30, 54.30),
    (6.10, 54.60), (5.85, 55.05),
]


def clean_text(value, max_length=250):
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).strip())[:max_length]


def safe_id(value):
    value = clean_text(value, 80)
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", value).strip("_")


def point_in_polygon(longitude, latitude, polygon):
    if len(polygon) < 3:
        return False
    inside = False
    j = len(polygon) - 1
    for i in range(len(polygon)):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        intersects = (
            (yi > latitude) != (yj > latitude)
            and longitude < (xj - xi) * (latitude - yi)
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
        "autobahn", "straße", "strasse", "road", "verkehr", "highway",
        "traffic", "brücke", "brucke", "bridge", "kreuz", "junction",
    )
    return "Traffic" if any(w in text_value for w in traffic_words) else "Scenic"


def http_get(url, headers=None, timeout=REQUEST_TIMEOUT, limit=None):
    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = Request(url, headers=request_headers)
    with urlopen(request, timeout=timeout) as response:
        status = response.status
        data = response.read(limit + 1 if limit else -1)
        content_type = response.headers.get("Content-Type", "")
    if limit and len(data) > limit:
        raise RuntimeError("HTTP response exceeded configured size limit")
    return status, content_type, data


def fetch_json(url, params=None):
    if params:
        url += "?" + urlencode(params)
    _, _, content = http_get(
        url, {"Accept": "application/json"}, limit=MAX_RESPONSE_SIZE
    )
    try:
        result = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Invalid JSON response: {}".format(exc)) from exc
    if not isinstance(result, dict):
        raise RuntimeError("Invalid JSON object")
    if result.get("error"):
        raise RuntimeError("Remote service error: {}".format(result["error"]))
    return result


def valid_image_magic(data):
    signatures = (
        b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a",
        b"BM", b"II*\x00", b"MM\x00*",
    )
    return bool(data) and (
        any(data.startswith(sig) for sig in signatures)
        or (
            len(data) >= 12
            and data[:4] == b"RIFF"
            and data[8:12] == b"WEBP"
        )
    )


def image_is_live(url):
    """Check that the endpoint returns actual recognizable image bytes."""
    if not is_public_http_url(url):
        return False
    try:
        status, content_type, data = http_get(
            url,
            {
                "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                "Range": "bytes=0-65535",
                "Cache-Control": "no-cache",
            },
            timeout=IMAGE_TIMEOUT,
            limit=IMAGE_READ_LIMIT,
        )
        mime = content_type.split(";")[0].strip().lower()
        return status in (200, 206) and mime.startswith("image/") and valid_image_magic(data)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError):
        return False
    except Exception as exc:
        log.debug("Image validation error for %s: %s", url, exc)
        return False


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
        log.info("Downloading ArcGIS records at offset=%s", offset)
        data = fetch_json(QUERY_URL, params)
        features = data.get("features")
        if not isinstance(features, list):
            raise RuntimeError("ArcGIS response has no features array")
        if not features:
            if offset == 0:
                raise RuntimeError("ArcGIS returned no records")
            break
        all_features.extend(features)
        log.info("ArcGIS downloaded total=%s", len(all_features))
        if len(all_features) >= MAX_FEATURES:
            raise RuntimeError("ArcGIS maximum feature limit reached; result may be incomplete")
        if not data.get("exceededTransferLimit") and len(features) < PAGE_SIZE:
            break
        offset += len(features)
        time.sleep(0.2)
    if not all_features:
        raise RuntimeError("ArcGIS returned no records")
    return all_features


def make_arcgis_camera(feature):
    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}
    if not isinstance(attributes, dict) or not isinstance(geometry, dict):
        return None
    object_id = attributes.get("OBJECTID")
    name = clean_text(attributes.get("Lage"), 120)
    hint = clean_text(attributes.get("Hinweis"), 250)
    image_url = clean_text(attributes.get("URL"), 1500)
    try:
        longitude = float(geometry.get("x"))
        latitude = float(geometry.get("y"))
    except (TypeError, ValueError):
        return None
    if object_id is None or not name or not is_public_http_url(image_url):
        return None
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        return None
    if not point_in_polygon(longitude, latitude, GERMANY_POLYGON):
        return None
    return {
        "id": SOURCE_PREFIX + safe_id(object_id),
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


def collect_dwd_cameras():
    """Discover DWD's current latest JPEG in each configured station folder."""
    cameras = []
    for station_id, station_name, latitude, longitude in DWD_STATIONS:
        folder_url = DWD_WEBCAM_ROOT + station_id + "/"
        filename = station_id + "_latest_1200.jpg"
        image_url = folder_url + filename
        try:
            _, _, listing_bytes = http_get(
                folder_url, {"Accept": "text/html"}, timeout=REQUEST_TIMEOUT,
                limit=2 * 1024 * 1024,
            )
            listing = unescape(listing_bytes.decode("utf-8", "replace"))
            # Require the advertised latest-image file to exist in the official listing.
            if not re.search(r'href=["\']?' + re.escape(filename) + r'["\'>\s]', listing, re.I):
                log.warning("DWD latest image not listed for %s", station_id)
                continue
            cameras.append({
                "id": SOURCE_PREFIX + "dwd_" + safe_id(station_id),
                "name": station_name + " Weather Webcam",
                "country": COUNTRY_NAME,
                "city": station_name,
                "category": "Scenic",
                "streamUrl": image_url,
                "latitude": latitude,
                "longitude": longitude,
                "streamType": "IMAGE",
                "attribution": "Deutscher Wetterdienst (DWD)",
                "sourceUrl": folder_url,
                "imageUpdateIntervalMinutes": 10,
            })
        except Exception as exc:
            log.warning("DWD station discovery failed for %s: %s", station_id, exc)
    log.info("DWD listed station candidates: %s", len(cameras))
    return cameras


def deduplicate(cameras):
    result = []
    seen_ids = set()
    seen_urls = set()
    for camera in cameras:
        camera_id = camera.get("id")
        url = camera.get("streamUrl", "").strip().lower()
        if not camera_id or not url or camera_id in seen_ids or url in seen_urls:
            continue
        seen_ids.add(camera_id)
        seen_urls.add(url)
        result.append(camera)
    return result


def load_database():
    if not DATABASE_FILE.exists():
        raise FileNotFoundError("Camera database not found: {}".format(DATABASE_FILE))
    with DATABASE_FILE.open("r", encoding="utf-8") as file:
        database = json.load(file)
    if not isinstance(database, dict) or not isinstance(database.get("cameras"), list):
        raise RuntimeError("Invalid camera database structure")
    return database


def merge_cameras(database, verified_cameras, successful_sources):
    """Update only sources that completed successfully; preserve other records."""
    old_cameras = database["cameras"]
    verified_by_id = {c["id"]: c for c in verified_cameras}
    verified_urls = {c["streamUrl"].strip().lower() for c in verified_cameras}

    # Replace records only for a source whose collection completed successfully.
    replace_prefixes = []
    if "arcgis" in successful_sources:
        replace_prefixes.append(SOURCE_PREFIX)
    if "dwd" in successful_sources:
        replace_prefixes.append(SOURCE_PREFIX + "dwd_")

    # ArcGIS prefix also matches DWD IDs, so retain DWD records unless DWD succeeded.
    retained = []
    for camera in old_cameras:
        if not isinstance(camera, dict):
            retained.append(camera)
            continue
        camera_id = str(camera.get("id", ""))
        remove = False
        if "dwd" in successful_sources and camera_id.startswith(SOURCE_PREFIX + "dwd_"):
            remove = True
        elif "arcgis" in successful_sources and camera_id.startswith(SOURCE_PREFIX) and not camera_id.startswith(SOURCE_PREFIX + "dwd_"):
            remove = True
        if not remove:
            retained.append(camera)

    # Prevent URL duplicates across retained and newly verified entries.
    retained_urls = {
        str(c.get("streamUrl", "")).strip().lower()
        for c in retained if isinstance(c, dict)
    }
    additions = [
        c for c in verified_cameras
        if c["streamUrl"].strip().lower() not in retained_urls
    ]
    merged = retained + additions

    database["cameras"] = merged
    database["cameraCount"] = len(merged)
    database["generatedAt"] = datetime.now(timezone.utc).isoformat()
    return database


def save_database(database):
    DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix="cameras_", suffix=".json", dir=str(DATABASE_FILE.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(database, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary_path, DATABASE_FILE)
    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


def verify_candidates(candidates):
    candidates = deduplicate(candidates)
    log.info("Unique German image candidates: %s", len(candidates))

    def validate(camera):
        if image_is_live(camera["streamUrl"]):
            return camera
        log.warning("Rejected unavailable/non-image URL: %s", camera["streamUrl"])
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as executor:
        checked = list(executor.map(validate, candidates))
    return [camera for camera in checked if camera is not None]


def main():
    log.info("Starting Germany webcam collection")
    database = load_database()
    verified = []
    successful_sources = set()

    # A source is marked successful only after its collection and validation finish.
    try:
        arcgis_features = collect_arcgis_features()
        arcgis_candidates = [
            camera for camera in
            (make_arcgis_camera(feature) for feature in arcgis_features)
            if camera is not None
        ]
        arcgis_verified = verify_candidates(arcgis_candidates)
        if arcgis_verified:
            verified.extend(arcgis_verified)
            successful_sources.add("arcgis")
            log.info("Verified ArcGIS cameras: %s", len(arcgis_verified))
        else:
            log.warning("ArcGIS produced no verified images; old ArcGIS records retained")
    except Exception as exc:
        log.exception("ArcGIS collection failed; retaining previous ArcGIS records: %s", exc)

    try:
        dwd_candidates = collect_dwd_cameras()
        dwd_verified = verify_candidates(dwd_candidates)
        if dwd_verified:
            verified.extend(dwd_verified)
            successful_sources.add("dwd")
            log.info("Verified DWD cameras: %s", len(dwd_verified))
        else:
            log.warning("DWD produced no verified images; old DWD records retained")
    except Exception as exc:
        log.exception("DWD collection failed; retaining previous DWD records: %s", exc)

    if not successful_sources:
        raise RuntimeError("All German sources failed verification; database was not modified")

    updated = merge_cameras(database, verified, successful_sources)
    save_database(updated)

    log.info("-----------------------------------")
    log.info("Germany update complete")
    log.info("Successful sources: %s", ", ".join(sorted(successful_sources)))
    log.info("Verified new/updated German cameras: %s", len(verified))
    log.info("Total database cameras: %s", len(updated["cameras"]))
    log.info("-----------------------------------")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("Germany collection failed. Existing database was not replaced.")
        raise
