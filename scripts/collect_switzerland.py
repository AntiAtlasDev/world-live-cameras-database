
#!/usr/bin/env python3
"""Collect Geneva real-time traffic cameras from the official SITG service."""

import concurrent.futures
import logging
import time
from urllib.parse import urlencode, urlparse

from camera_common import (
    fetch_json,
    make_camera,
    publish_sources,
)


SOURCE = "switzerland"

# Current official real-time SITG camera layer.
API_URL = (
    "https://ge.ch/terags/rest/services/"
    "SITG/INFOMOB_CAMERA_TEMPS_REEL/MapServer/0/query"
)

SOURCE_URL = (
    "https://ge.ch/terags/rest/services/"
    "SITG/INFOMOB_CAMERA_TEMPS_REEL/MapServer/0"
)

TIMEOUT = 90
MAX_ATTEMPTS = 4
RETRY_DELAYS = (5, 15, 30)

PAGE_SIZE = 1000
MAX_PAGES = 10
MAX_WORKERS = 6

IMAGE_INTERVAL = 1
MIN_REPLACEMENT_RATIO = 0.50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SWITZERLAND] %(levelname)s: %(message)s",
)

log = logging.getLogger("switzerland")


def clean(value, fallback=""):
    if value is None:
        return fallback

    value = " ".join(str(value).split())

    return value or fallback


def fetch_json_retry(url):
    """Retry temporary SITG network errors with increasing delays."""

    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return fetch_json(
                url,
                timeout=TIMEOUT,
            )

        except Exception as exc:
            last_error = exc

            log.warning(
                "SITG request attempt %d/%d failed: %s",
                attempt,
                MAX_ATTEMPTS,
                str(exc)[:180],
            )

            if attempt < MAX_ATTEMPTS:
                delay = RETRY_DELAYS[attempt - 1]

                log.info(
                    "Retrying SITG request in %d seconds",
                    delay,
                )

                time.sleep(delay)

    raise RuntimeError(
        "SITG request failed after {} attempts: {}".format(
            MAX_ATTEMPTS,
            str(last_error)[:200],
        )
    )


def normalize_image_url(value):
    """Accept only absolute HTTPS camera image URLs."""

    value = clean(value)

    if not value:
        return None

    parsed = urlparse(value)

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return None

    try:
        if parsed.port not in (None, 443):
            return None
    except ValueError:
        return None

    return value


def fetch_page(offset):
    params = {
        "where": "1=1",
        "outFields": "OBJECTID,NOM,DIRECTION,IMAGE",
        "returnGeometry": "true",
        "outSR": "4326",
        "resultOffset": offset,
        "resultRecordCount": PAGE_SIZE,
        "orderByFields": "OBJECTID ASC",
        "f": "json",
    }

    url = API_URL + "?" + urlencode(params)

    result = fetch_json_retry(url)

    if not isinstance(result, dict):
        raise RuntimeError(
            "Invalid SITG ArcGIS response"
        )

    if result.get("error"):
        raise RuntimeError(
            "SITG API error: {}".format(result["error"])
        )

    features = result.get("features")

    if not isinstance(features, list):
        raise RuntimeError(
            "SITG response does not contain a features array"
        )

    return features


def fetch_catalog():
    log.info(
        "Fetching official Geneva real-time camera catalog"
    )

    all_features = []
    seen = set()

    for page in range(MAX_PAGES):
        offset = page * PAGE_SIZE

        features = fetch_page(offset)

        log.info(
            "Page %d: received %d records",
            page + 1,
            len(features),
        )

        for feature in features:
            if not isinstance(feature, dict):
                continue

            attributes = feature.get("attributes") or {}

            object_id = attributes.get("OBJECTID")

            if object_id is None:
                continue

            object_id = str(object_id)

            if object_id in seen:
                continue

            seen.add(object_id)
            all_features.append(feature)

        if len(features) < PAGE_SIZE:
            break

        time.sleep(1)

    if not all_features:
        raise RuntimeError(
            "SITG returned no real-time camera records"
        )

    log.info(
        "Total SITG real-time camera records: %d",
        len(all_features),
    )

    return all_features


def parse_feature(feature):
    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    object_id = attributes.get("OBJECTID")

    if object_id is None:
        return None

    name = clean(
        attributes.get("NOM"),
        "Geneva Traffic Camera",
    )

    direction = clean(
        attributes.get("DIRECTION")
    )

    raw_image = attributes.get("IMAGE")
    image_url = normalize_image_url(raw_image)

    if not image_url:
        return None

    try:
        latitude = float(geometry["y"])
        longitude = float(geometry["x"])
    except (KeyError, TypeError, ValueError):
        return None

    # Geneva geographic bounds.
    if not (
        5.9 <= longitude <= 6.6
        and 46.0 <= latitude <= 46.5
    ):
        return None

    if direction:
        name += " - " + direction

    return {
        "id": str(object_id),
        "name": name,
        "url": image_url,
        "latitude": latitude,
        "longitude": longitude,
    }


def build_candidates(features):
    candidates = []
    seen_urls = set()
    non_url_values = 0

    for feature in features:
        try:
            attributes = (
                feature.get("attributes") or {}
                if isinstance(feature, dict)
                else {}
            )

            raw_image = attributes.get("IMAGE")

            camera = parse_feature(feature)

            if not camera:
                if raw_image and not normalize_image_url(raw_image):
                    non_url_values += 1
                continue

            if camera["url"] in seen_urls:
                continue

            seen_urls.add(camera["url"])
            candidates.append(camera)

        except Exception as exc:
            log.warning(
                "Could not parse SITG camera: %s",
                str(exc)[:150],
            )

    log.info(
        "SITG direct HTTPS image candidates: %d",
        len(candidates),
    )

    if non_url_values:
        log.warning(
            "%d IMAGE values were not absolute HTTPS URLs "
            "and were skipped",
            non_url_values,
        )

    return candidates


def validate_camera(item):
    # Let camera_common detect the actual response type.
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Switzerland",
        city="Geneva",
        category="Traffic",
        url=item["url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="",
        interval=IMAGE_INTERVAL,
    )


def validate_all(candidates):
    verified = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = [
            executor.submit(validate_camera, item)
            for item in candidates
        ]

        for future in concurrent.futures.as_completed(futures):
            try:
                camera = future.result()

                if camera:
                    verified.append(camera)

            except Exception as exc:
                log.warning(
                    "Image validation failed: %s",
                    str(exc)[:150],
                )

    return verified


def main():
    log.info(
        "Starting Switzerland / Geneva SITG real-time collection"
    )

    features = fetch_catalog()
    candidates = build_candidates(features)

    if not candidates:
        raise RuntimeError(
            "SITG returned no absolute HTTPS image URLs; "
            "check the IMAGE field format"
        )

    verified = validate_all(candidates)

    log.info(
        "Verified camera streams: %d / %d",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise RuntimeError(
            "No Geneva camera image passed validation; "
            "previous records preserved"
        )

    result = publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log.info(
        "Switzerland collection completed: %d cameras; "
        "database contains %d cameras",
        len(verified),
        result["cameraCount"],
    )


if __name__ == "__main__":
    try:
        main()

    except Exception:
        log.exception(
            "Switzerland collection failed; "
            "previous records preserved"
        )

        raise
