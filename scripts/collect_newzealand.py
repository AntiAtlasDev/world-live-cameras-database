#!/usr/bin/env python3
"""Collect official GeoNet volcano camera images in New Zealand.

Uses camera IDs, image paths and coordinates published by GeoNet.

GeoNet's supplied camera metadata uses coordinates in the order:
[latitude, longitude], despite declaring GeoJSON Point geometry.

No coordinates are fabricated.
Existing database records are preserved if validation fails.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
)


SOURCE = "nz_geonet"

API_URL = (
    "https://images.geonet.org.nz/"
    "volcano/cameras/all.json"
)

IMAGE_ROOT = (
    "https://images.geonet.org.nz/"
    "volcano/cameras/"
)

SOURCE_URL = (
    "https://www.geonet.org.nz/"
    "volcano/cameras"
)

COUNTRY = "New Zealand"
CATEGORY = "Volcano"

IMAGE_INTERVAL = 10
MAX_WORKERS = 8

MIN_REPLACEMENT_RATIO = 0.50

# Official GeoNet camera IDs and display names.
CAMERAS = [
    {
        "id": "raoulisland",
        "name": "Raoul Island Volcano",
        "area": "Rangitāhua / Raoul Island",
    },
    {
        "id": "ngauruhoe",
        "name": "Ngauruhoe Volcano - West",
        "area": "Tongariro National Park",
    },
    {
        "id": "ruapehunorth",
        "name": "Ruapehu Volcano - North",
        "area": "Ruapehu",
    },
    {
        "id": "ruapehusouth",
        "name": "Ruapehu Volcano - South",
        "area": "Ruapehu",
    },
    {
        "id": "ruapehueast",
        "name": "Ruapehu Volcano - East",
        "area": "Ruapehu",
    },
    {
        "id": "taranaki",
        "name": "Taranaki Maunga",
        "area": "Taranaki",
    },
    {
        "id": "tongariro",
        "name": "Tongariro Volcano - North",
        "area": "Tongariro National Park",
    },
    {
        "id": "tongarirotemaaricrater",
        "name": "Te Maari Crater",
        "area": "Tongariro National Park",
    },
    {
        "id": "ngauruhoetongariro",
        "name": "Ngauruhoe and Tongariro - East",
        "area": "Tongariro National Park",
    },
    {
        "id": "tekaha",
        "name": "Whakaari / White Island - Te Kaha",
        "area": "Bay of Plenty",
    },
    {
        "id": "whakatane",
        "name": "Whakaari / White Island - Whakatāne",
        "area": "Bay of Plenty",
    },
]


CAMERA_INDEX = {
    camera["id"]: camera
    for camera in CAMERAS
}


def is_new_zealand_point(latitude, longitude):
    """Validate New Zealand and Kermadec Islands coordinates."""

    if latitude is None or longitude is None:
        return False

    if not (-47.5 <= latitude <= -29.0):
        return False

    # Main New Zealand islands.
    if 165.0 <= longitude <= 180.0:
        return True

    # Kermadec Islands, including Raoul Island.
    if -180.0 <= longitude <= -176.0:
        return True

    return False


def walk_geojson(value, output):
    """Find GeoJSON Features in nested FeatureCollections."""

    if isinstance(value, list):
        for item in value:
            walk_geojson(item, output)

        return

    if not isinstance(value, dict):
        return

    if value.get("type") == "Feature":
        output.append(value)
        return

    features = value.get("features")

    if isinstance(features, list):
        for feature in features:
            walk_geojson(feature, output)

    for key, child in value.items():
        if key == "features":
            continue

        if isinstance(child, (dict, list)):
            walk_geojson(child, output)


def extract_geonet_point(feature):
    """Extract coordinates using GeoNet's published axis order."""

    if not isinstance(feature, dict):
        return None

    geometry = feature.get("geometry")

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
        # GeoNet metadata supplied in this feed:
        # [latitude, longitude]
        latitude = float(coordinates[0])
        longitude = float(coordinates[1])

    except (TypeError, ValueError, OverflowError):
        return None

    if not is_new_zealand_point(latitude, longitude):
        return None

    return latitude, longitude


def validate_image_path(camera_id, properties):
    """Validate the official large-image path published by GeoNet."""

    if not isinstance(properties, dict):
        raise ValueError("Missing camera properties")

    image_path = properties.get("latest-image-large")

    if not isinstance(image_path, str):
        raise ValueError("Missing latest-image-large")

    image_path = image_path.strip()

    expected_path = "latest/" + camera_id + ".jpg"

    if image_path != expected_path:
        raise ValueError(
            "Unexpected GeoNet image path for "
            + camera_id
        )

    url = IMAGE_ROOT + image_path

    parsed = urlparse(url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != "images.geonet.org.nz"
        or parsed.path != (
            "/volcano/cameras/" + expected_path
        )
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Rejected unexpected image URL")

    return url


def build_camera_index(payload):
    """Index official GeoNet features by their published feature IDs."""

    features = []
    walk_geojson(payload, features)

    if not features:
        raise RuntimeError(
            "GeoNet metadata contains no GeoJSON Features"
        )

    camera_index = {}

    for feature in features:
        if not isinstance(feature, dict):
            continue

        # GeoNet publishes the camera ID directly in feature.id.
        camera_id = feature.get("id")

        if not isinstance(camera_id, str):
            continue

        camera_id = camera_id.strip().lower()

        if camera_id not in CAMERA_INDEX:
            continue

        point = extract_geonet_point(feature)

        if not point:
            log(
                "Invalid or unsupported coordinates: "
                + camera_id
            )
            continue

        properties = feature.get("properties")

        try:
            image_url = validate_image_path(
                camera_id,
                properties,
            )

        except Exception as exc:
            log(
                "Invalid image metadata "
                + camera_id
                + ": "
                + str(exc)[:150]
            )
            continue

        latitude, longitude = point

        camera_index[camera_id] = {
            "id": camera_id,
            "name": CAMERA_INDEX[camera_id]["name"],
            "area": CAMERA_INDEX[camera_id]["area"],
            "latitude": latitude,
            "longitude": longitude,
            "url": image_url,
        }

    log(
        "GeoNet metadata: "
        + str(len(features))
        + " GeoJSON features; "
        + str(len(camera_index))
        + " recognized cameras with valid coordinates"
    )

    return camera_index


def fetch_catalog():
    log("New Zealand: downloading official GeoNet metadata")

    payload = fetch_json(API_URL)

    if not isinstance(payload, (dict, list)):
        raise RuntimeError(
            "GeoNet returned an unexpected metadata format"
        )

    camera_index = build_camera_index(payload)

    candidates = []
    missing = []

    for camera in CAMERAS:
        camera_id = camera["id"]

        item = camera_index.get(camera_id)

        if item is None:
            missing.append(camera_id)
            continue

        candidates.append(item)

    if missing:
        log(
            "GeoNet cameras missing from usable metadata: "
            + ", ".join(missing)
        )

    log(
        "New Zealand: "
        + str(len(candidates))
        + " camera candidates with published coordinates"
    )

    if not candidates:
        raise RuntimeError(
            "GeoNet metadata did not provide usable camera "
            "features. Existing records are preserved."
        )

    return candidates


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country=COUNTRY,
        city=item["area"],
        category=CATEGORY,
        url=item["url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def validate_all(candidates):
    verified = []

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(validate_camera, item): item
            for item in candidates
        }

        for future in as_completed(futures):
            item = futures[future]

            try:
                result = future.result()

                if result:
                    verified.append(result)

                    log(
                        "Verified GeoNet image: "
                        + item["id"]
                    )

                else:
                    log(
                        "Image validation failed: "
                        + item["id"]
                    )

            except Exception as exc:
                log(
                    "Camera validation error "
                    + item["id"]
                    + ": "
                    + str(exc)[:180]
                )

    return verified


def main():
    log(
        "Starting New Zealand / GeoNet volcano "
        "camera collection"
    )

    candidates = fetch_catalog()

    verified = validate_all(candidates)

    log(
        "New Zealand: verified "
        + str(len(verified))
        + " / "
        + str(len(candidates))
        + " images"
    )

    if not verified:
        raise RuntimeError(
            "No GeoNet camera images passed validation. "
            "Existing database records are preserved."
        )

    result = publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log(
        "New Zealand collection completed. "
        + "Database camera count: "
        + str(result["cameraCount"])
        + "; updated sources: "
        + str(result["updatedSources"])
    )


if __name__ == "__main__":
    try:
        main()

    except Exception as exc:
        log(
            "New Zealand collection failed; "
            "previous records preserved: "
            + str(exc)[:300]
        )

        raise
