
#!/usr/bin/env python3
"""Collect Estonian road cameras from the official Tark Tee ArcGIS service."""

import logging
import re
from pathlib import Path
from urllib.parse import urlencode, urlparse, quote, unquote

from camera_common import (
    fetch_json,
    make_camera,
    run_parallel,
    publish_sources,
)


ROOT = Path(__file__).resolve().parents[1]

SOURCE = "estonia"
PREFIX = "estonia_"

API_URL = (
    "https://tarktee.transpordiamet.ee/"
    "tarktee/rest/services/road_cameras/MapServer/0/query"
)

IMAGE_BASE = "https://tarktee.transpordiamet.ee/images/"

SOURCE_URL = "https://tarktee.transpordiamet.ee/"

ATTRIBUTION = "Transpordiamet – Tark Tee"

TIMEOUT = 30
MAX_PAGES = 20
PAGE_SIZE = 1000
IMAGE_INTERVAL = 10

MIN_REPLACEMENT_RATIO = 0.50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [ESTONIA] %(levelname)s: %(message)s",
)

log = logging.getLogger("estonia")


def clean(value, fallback=""):
    if value is None:
        return fallback

    value = re.sub(r"\s+", " ", str(value)).strip()

    return value or fallback


def build_image_url(value):
    """Build a URL only from a relative path on the official image host."""

    raw = clean(value)

    if not raw:
        return None

    parsed = urlparse(raw)

    if parsed.scheme or parsed.netloc:
        return None

    if parsed.query or parsed.fragment:
        return None

    path = unquote(parsed.path).replace("\\", "/").lstrip("/")

    if path.lower().startswith("images/"):
        path = path[7:]

    parts = path.split("/")

    if (
        not path
        or any(part in ("", ".", "..") for part in parts)
        or not path.lower().endswith((".jpg", ".jpeg"))
    ):
        return None

    safe_path = quote(path, safe="/._-")

    return IMAGE_BASE + safe_path


def fetch_page(offset):
    params = {
        "where": "1=1",
        "outFields": "objectid,site_name,image_path,image_time",
        "returnGeometry": "true",
        "outSR": "4326",
        "orderByFields": "objectid ASC",
        "resultOffset": offset,
        "resultRecordCount": PAGE_SIZE,
        "f": "json",
    }

    url = API_URL + "?" + urlencode(params)

    result = fetch_json(url, timeout=TIMEOUT)

    if not isinstance(result, dict):
        raise RuntimeError("Invalid Tark Tee ArcGIS response")

    if result.get("error"):
        raise RuntimeError(
            "Tark Tee API error: {}".format(result["error"])
        )

    features = result.get("features")

    if not isinstance(features, list):
        raise RuntimeError(
            "Tark Tee response has no features array"
        )

    return result


def fetch_catalog():
    log.info("Fetching Estonian road camera catalog")

    all_features = []
    seen = set()

    for page_number in range(MAX_PAGES):

        offset = page_number * PAGE_SIZE

        result = fetch_page(offset)
        features = result["features"]

        log.info(
            "Page %d: received %d camera records",
            page_number + 1,
            len(features),
        )

        for feature in features:

            if not isinstance(feature, dict):
                continue

            attributes = feature.get("attributes") or {}
            object_id = attributes.get("objectid")

            if object_id is None:
                continue

            object_id = str(object_id)

            if object_id in seen:
                continue

            seen.add(object_id)
            all_features.append(feature)

        if len(features) < PAGE_SIZE:
            break

        if not result.get("features"):
            break

    if not all_features:
        raise RuntimeError(
            "Tark Tee returned no camera records"
        )

    log.info(
        "Total catalog records received: %d",
        len(all_features),
    )

    return all_features


def parse_camera(feature):
    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    object_id = attributes.get("objectid")
    name = clean(attributes.get("site_name"))

    image_url = build_image_url(
        attributes.get("image_path")
    )

    if object_id is None or not name or not image_url:
        return None

    try:
        longitude = float(geometry["x"])
        latitude = float(geometry["y"])

    except (KeyError, TypeError, ValueError):
        return None

    # Estonia geographic bounds.
    if not (
        21.0 <= longitude <= 28.5
        and 57.0 <= latitude <= 60.0
    ):
        return None

    camera_id = PREFIX + str(object_id)

    return {
        "id": camera_id,
        "name": name,
        "image_url": image_url,
        "latitude": latitude,
        "longitude": longitude,
    }


def validate_camera(item):
    if not item:
        return None

    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Estonia",
        city="Estonia",
        category="Traffic",
        url=item["image_url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def main():
    log.info("Starting Estonia / Tark Tee camera collection")

    features = fetch_catalog()

    parsed = [
        item
        for item in (
            parse_camera(feature)
            for feature in features
        )
        if item
    ]

    if not parsed:
        raise RuntimeError(
            "No valid Estonian camera candidates found"
        )

    log.info(
        "Valid camera candidates: %d",
        len(parsed),
    )

    verified = run_parallel(
        parsed,
        validate_camera,
        max_workers=20,
    )

    verified = [
        camera for camera in verified if camera
    ]

    log.info(
        "Verified camera images: %d / %d",
        len(verified),
        len(parsed),
    )

    if not verified:
        raise RuntimeError(
            "No Estonian camera image passed validation"
        )

    publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log.info(
        "Estonia collection completed successfully: %d cameras",
        len(verified),
    )


if __name__ == "__main__":
    try:
        main()

    except Exception:
        log.exception(
            "Estonia collection failed; existing records should be preserved"
        )
        raise
