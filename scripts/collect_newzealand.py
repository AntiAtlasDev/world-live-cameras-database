
#!/usr/bin/env python3
"""Collect GeoNet volcano cameras from New Zealand."""

import logging
import re

from camera_common import (
    fetch_json,
    make_camera,
    publish_sources,
    run_parallel,
)


SOURCE = "nz_geonet"

API_URL = (
    "https://images.geonet.org.nz/"
    "volcano/cameras/all.json"
)

IMAGE_BASE = (
    "https://images.geonet.org.nz/"
    "volcano/cameras/latest/"
)

SOURCE_URL = (
    "https://www.geonet.org.nz/data/types/camera"
)

PROVIDER = (
    "GeoNet / Earth Sciences New Zealand "
    "(CC BY 3.0 NZ)"
)

IMAGE_INTERVAL = 10
MAX_WORKERS = 8

# GeoNet's official camera ID list.
# Names and volcano associations are taken from its camera documentation.
CAMERAS = {
    "raoulisland": {
        "name": "Raoul Island",
        "city": "Kermadec Islands",
    },
    "ngauruhoe": {
        "name": "Ngauruhoe from West",
        "city": "Tongariro National Park",
    },
    "ruapehunorth": {
        "name": "Ruapehu from North",
        "city": "Ruapehu",
    },
    "ruapehusouth": {
        "name": "Ruapehu from South",
        "city": "Ruapehu",
    },
    "ruapehueast": {
        "name": "Ruapehu from East",
        "city": "Ruapehu",
    },
    "taranaki": {
        "name": "Taranaki Maunga",
        "city": "New Plymouth",
    },
    "tongariro": {
        "name": "Tongariro from North",
        "city": "Tongariro National Park",
    },
    "tongarirotemaaricrater": {
        "name": "Te Maari Crater",
        "city": "Tongariro National Park",
    },
    "ngauruhoetongariro": {
        "name": "Ngauruhoe and Tongariro from East",
        "city": "Tongariro National Park",
    },
    "tekaha": {
        "name": "Whakaari from Te Kaha",
        "city": "Te Kaha",
    },
    "whakatane": {
        "name": "Whakaari from Whakatane",
        "city": "Whakatane",
    },
}


# Register this source with the shared camera utilities.
# This avoids changing any existing source configuration.
from camera_common import PREFIX, ATTRIBUTION

PREFIX[SOURCE] = "nz_geonet_"
ATTRIBUTION[SOURCE] = PROVIDER


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [NEW ZEALAND] %(levelname)s: %(message)s",
)

log = logging.getLogger("newzealand")


def walk(value):
    """Yield every dictionary nested in a JSON structure."""

    if isinstance(value, dict):
        yield value

        for child in value.values():
            yield from walk(child)

    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def find_camera_metadata(data, camera_id):
    """
    Find a GeoJSON feature containing the official camera ID.

    The metadata feed is documented as GeoJSON, but its property
    naming can evolve. Match the known camera ID without assuming
    one fixed property name.
    """

    for item in walk(data):
        geometry = item.get("geometry")

        if not isinstance(geometry, dict):
            continue

        serialized = str(item).lower()

        if camera_id.lower() not in serialized:
            continue

        return item

    return None


def extract_point(feature):
    """Extract a valid GeoJSON Point as latitude and longitude."""

    geometry = feature.get("geometry") or {}

    if not isinstance(geometry, dict):
        return None

    if geometry.get("type") != "Point":
        return None

    coordinates = geometry.get("coordinates")

    if (
        not isinstance(coordinates, (list, tuple))
        or len(coordinates) < 2
    ):
        return None

    try:
        longitude = float(coordinates[0])
        latitude = float(coordinates[1])
    except (TypeError, ValueError, OverflowError):
        return None

    if not (
        -90 <= latitude <= 90
        and -180 <= longitude <= 180
    ):
        return None

    return latitude, longitude


def collect_candidates():
    log.info("Downloading official GeoNet camera metadata")

    data = fetch_json(API_URL)

    if not isinstance(data, (dict, list)):
        raise ValueError(
            "Unexpected GeoNet metadata response"
        )

    candidates = []

    for camera_id, details in CAMERAS.items():
        feature = find_camera_metadata(
            data,
            camera_id,
        )

        if not feature:
            log.warning(
                "%s: camera metadata not found",
                camera_id,
            )
            continue

        point = extract_point(feature)

        if not point:
            log.warning(
                "%s: valid GeoJSON Point not found",
                camera_id,
            )
            continue

        latitude, longitude = point

        candidates.append({
            "id": camera_id,
            "name": details["name"],
            "city": details["city"],
            "latitude": latitude,
            "longitude": longitude,
            "url": IMAGE_BASE + camera_id + ".jpg",
        })

    return candidates


def validate_camera(candidate):
    """Verify the latest image before creating a database record."""

    return make_camera(
        source=SOURCE,
        camera_id=candidate["id"],
        name=candidate["name"],
        country="New Zealand",
        city=candidate["city"],
        category="Volcano",
        url=candidate["url"],
        lat=candidate["latitude"],
        lon=candidate["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def main():
    log.info("Starting New Zealand / GeoNet collection")

    candidates = collect_candidates()

    log.info(
        "Official camera candidates with coordinates: %d",
        len(candidates),
    )

    if not candidates:
        raise RuntimeError(
            "No valid GeoNet camera metadata found; "
            "existing records preserved"
        )

    verified = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    log.info(
        "Verified GeoNet camera images: %d / %d",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise RuntimeError(
            "No GeoNet camera images passed validation; "
            "database unchanged"
        )

    result = publish_sources({
        SOURCE: verified,
    })

    log.info(
        "New Zealand update complete: %d verified cameras",
        len(verified),
    )

    log.info(
        "Database camera count: %d",
        result["cameraCount"],
    )

    log.info(
        "Updated sources: %s",
        ", ".join(result["updatedSources"])
        or "none",
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "New Zealand collection failed; "
            "previous records were preserved"
        )
        raise
