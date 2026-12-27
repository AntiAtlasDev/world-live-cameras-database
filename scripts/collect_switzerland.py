
#!/usr/bin/env python3
"""Collect Geneva traffic cameras from the official SITG ArcGIS service."""

import logging
import time
from urllib.parse import urlencode, urlparse

from camera_common import (
    fetch_json,
    make_camera,
    publish_sources,
)


SOURCE = "switzerland"

API_URL = (
    "https://vector.sitg.ge.ch/arcgis/rest/services/"
    "Hosted/INFOMOB_CAMERA/FeatureServer/0/query"
)

SOURCE_URL = (
    "https://vector.sitg.ge.ch/arcgis/rest/services/"
    "Hosted/INFOMOB_CAMERA/FeatureServer/0"
)

TIMEOUT = 45
PAGE_SIZE = 1000
MAX_PAGES = 10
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


def normalize_image_url(value):
    """Accept only direct HTTPS image URLs."""

    value = clean(value)

    if not value:
        return None

    parsed = urlparse(value)

    if parsed.scheme != "https":
        return None

    if not parsed.hostname:
        return None

    if parsed.username or parsed.password:
        return None

    if parsed.port not in (None, 443):
        return None

    if parsed.query or parsed.fragment:
        return None

    if not parsed.path.lower().endswith(
        (".jpg", ".jpeg", ".png", ".webp")
    ):
        return None

    return value


def fetch_page(offset):
    params = {
        "where": "1=1",
        "outFields": (
            "OBJECTID,nom,direction_aller,direction_retour,"
            "image_aller,image_retour"
        ),
        "returnGeometry": "true",
        "outSR": "4326",
        "resultOffset": offset,
        "resultRecordCount": PAGE_SIZE,
        "orderByFields": "OBJECTID ASC",
        "f": "json",
    }

    url = API_URL + "?" + urlencode(params)

    result = fetch_json(
        url,
        timeout=TIMEOUT,
    )

    if not isinstance(result, dict):
        raise RuntimeError("Invalid SITG ArcGIS response")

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
    log.info("Fetching Geneva traffic camera catalog")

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
            "SITG returned no camera records"
        )

    log.info(
        "Total SITG camera records: %d",
        len(all_features),
    )

    return all_features


def parse_feature(feature):
    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    object_id = attributes.get("OBJECTID")

    if object_id is None:
        return []

    name = clean(
        attributes.get("nom"),
        "Geneva Traffic Camera",
    )

    try:
        latitude = float(geometry["y"])
        longitude = float(geometry["x"])

    except (KeyError, TypeError, ValueError):
        return []

    # Geneva geographic bounds.
    if not (
        5.9 <= longitude <= 6.6
        and 46.0 <= latitude <= 46.5
    ):
        return []

    views = []

    directions = (
        (
            "aller",
            attributes.get("direction_aller"),
            attributes.get("image_aller"),
        ),
        (
            "retour",
            attributes.get("direction_retour"),
            attributes.get("image_retour"),
        ),
    )

    for suffix, direction, raw_url in directions:

        image_url = normalize_image_url(raw_url)

        if not image_url:
            continue

        direction = clean(direction)

        camera_name = name

        if direction:
            camera_name += " - " + direction
        else:
            camera_name += " - " + suffix.capitalize()

        views.append({
            "id": "{}_{}".format(object_id, suffix),
            "name": camera_name,
            "url": image_url,
            "latitude": latitude,
            "longitude": longitude,
        })

    return views


def build_candidates(features):
    candidates = []

    for feature in features:

        try:
            candidates.extend(
                parse_feature(feature)
            )

        except Exception as exc:
            log.warning(
                "Could not parse SITG camera: %s",
                str(exc)[:150],
            )

    # Avoid duplicate image URLs.
    unique = {}
    for item in candidates:
        unique[item["url"]] = item

    candidates = list(unique.values())

    log.info(
        "Valid camera image candidates: %d",
        len(candidates),
    )

    return candidates


def validate_camera(item):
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
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def validate_all(candidates):
    verified = []

    # Keep concurrency moderate for the image host.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=8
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
        "Starting Switzerland / Geneva SITG collection"
    )

    features = fetch_catalog()

    candidates = build_candidates(features)

    if not candidates:
        raise RuntimeError(
            "SITG returned no usable direct image URLs"
        )

    verified = validate_all(candidates)

    log.info(
        "Verified camera images: %d / %d",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise RuntimeError(
            "No Geneva camera image passed validation; "
            "existing records should be preserved"
        )

    publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log.info(
        "Switzerland collection completed: %d cameras",
        len(verified),
    )


if __name__ == "__main__":

    try:
        main()

    except Exception:

        log.exception(
            "Switzerland collection failed; "
            "existing records should be preserved"
        )

        raise
