
#!/usr/bin/env python3
"""Collect verified public CRITER traffic cameras from Lyon, France."""

import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from camera_common import (
    log,
    text,
    as_float,
    valid_point,
    fetch_json,
    make_camera,
    run_parallel,
    publish_sources,
)


SOURCE = "france"

CATALOG_URL = (
    "https://data.grandlyon.com/geoserver/"
    "metropole-de-lyon/ows"
    "?SERVICE=WFS"
    "&VERSION=2.0.0"
    "&REQUEST=GetFeature"
    "&TYPENAME=metropole-de-lyon:"
    "pvo_patrimoine_voirie.pvocameracriter"
    "&OUTPUTFORMAT=application/json"
    "&SRSNAME=EPSG:4326"
)

SOURCE_URL = (
    "https://data.grandlyon.com/portail/fr/jeux-de-donnees/"
    "cameras-web-criter-metropole-lyon/donnees"
)

PROVIDER = "CRITER"

MAX_WORKERS = 12
MIN_VERIFIED_CAMERAS = 5
MIN_REPLACEMENT_RATIO = 0.50
IMAGE_INTERVAL = 1

CATALOG_TIMEOUT = 90
CATALOG_ATTEMPTS = 4
CATALOG_RETRY_DELAYS = (5, 15, 30)

RETRYABLE_HTTP_CODES = {
    408,
    425,
    429,
    500,
    502,
    503,
    504,
}


def safe_id(value):
    value = text(value).lower()

    value = re.sub(
        r"[^a-z0-9_.-]+",
        "_",
        value
    ).strip("_")

    return value


def extract_city(item):
    properties = item.get("properties", {})

    observation = text(properties.get("observation"))

    if observation.lower().startswith("direction :"):
        direction = observation.split(":", 1)[1].strip()

        if direction:
            return direction

    return "Lyon"


def parse_candidate(feature):
    if not isinstance(feature, dict):
        return None

    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}

    if not isinstance(properties, dict):
        return None

    if text(properties.get("fournisseur")).upper() != PROVIDER:
        return None

    camera_id = safe_id(properties.get("identifiant"))
    name = text(properties.get("nom"))
    image_url = text(properties.get("url"))

    coordinates = geometry.get("coordinates")

    if (
        not camera_id
        or not name
        or not image_url
        or not isinstance(coordinates, (list, tuple))
        or len(coordinates) < 2
    ):
        return None

    # GeoJSON coordinates use longitude, latitude order.
    lon = as_float(coordinates[0])
    lat = as_float(coordinates[1])

    if not valid_point(lat, lon):
        return None

    parsed = urlparse(image_url)

    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower()
        != "download.data.grandlyon.com"
        or not parsed.path.lower().endswith((".jpg", ".jpeg"))
    ):
        return None

    return {
        "id": camera_id,
        "name": name,
        "city": extract_city({
            "properties": properties
        }),
        "url": image_url,
        "lat": lat,
        "lon": lon,
    }


def download_catalog():
    last_error = None

    for attempt in range(1, CATALOG_ATTEMPTS + 1):
        try:
            log(
                "France: downloading Lyon CRITER catalog "
                f"(attempt {attempt}/{CATALOG_ATTEMPTS}, "
                f"timeout={CATALOG_TIMEOUT}s)"
            )

            return fetch_json(
                CATALOG_URL,
                timeout=CATALOG_TIMEOUT,
            )

        except HTTPError as exc:
            last_error = exc

            if exc.code not in RETRYABLE_HTTP_CODES:
                raise

            log(
                "France: temporary catalog HTTP error "
                f"{exc.code} on attempt {attempt}"
            )

        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc

            log(
                "France: catalog connection failed "
                f"on attempt {attempt}: {str(exc)[:200]}"
            )

        if attempt < CATALOG_ATTEMPTS:
            delay = CATALOG_RETRY_DELAYS[attempt - 1]

            log(
                f"France: retrying catalog download in {delay}s"
            )

            time.sleep(delay)

    raise RuntimeError(
        "France: Lyon CRITER catalog download failed "
        f"after {CATALOG_ATTEMPTS} attempts: "
        f"{str(last_error)[:250]}"
    )


def collect_catalog():
    payload = download_catalog()

    if not isinstance(payload, dict):
        raise ValueError(
            "France: invalid GeoJSON response"
        )

    features = payload.get("features")

    if not isinstance(features, list):
        raise ValueError(
            "France: GeoJSON features array is missing"
        )

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for feature in features:
        camera = parse_candidate(feature)

        if not camera:
            continue

        camera_id = camera["id"]
        image_url = camera["url"].lower()

        if camera_id in seen_ids or image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)

        candidates.append(camera)

    log(
        f"France: found {len(candidates)} "
        "unique CRITER camera candidates"
    )

    return candidates


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="France",
        city=item["city"],
        category="Traffic",
        url=item["url"],
        lat=item["lat"],
        lon=item["lon"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def collect_cameras():
    candidates = collect_catalog()

    if len(candidates) < MIN_VERIFIED_CAMERAS:
        raise RuntimeError(
            "France: insufficient camera candidates: "
            f"{len(candidates)}"
        )

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    log(
        f"France: verified {len(cameras)} "
        f"working images out of {len(candidates)} candidates"
    )

    if len(cameras) < MIN_VERIFIED_CAMERAS:
        raise RuntimeError(
            "France: fewer than "
            f"{MIN_VERIFIED_CAMERAS} working cameras"
        )

    return cameras


def main():
    try:
        cameras = collect_cameras()

        result = publish_sources(
            {"france": cameras},
            replacement_ratios={
                "france": MIN_REPLACEMENT_RATIO
            },
        )

        log(
            "France: collection completed; "
            f"database contains {result['cameraCount']} cameras"
        )

        return 0

    except Exception as exc:
        log(
            "France: collection failed; "
            f"previous records preserved: {str(exc)[:300]}"
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
