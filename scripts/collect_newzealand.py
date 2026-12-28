
#!/usr/bin/env python3
"""Collect official GeoNet volcano camera images in New Zealand.

Camera image URLs and camera IDs are documented by GeoNet.
Coordinates are accepted only when supplied as GeoJSON Point features
in the official public metadata feed. No coordinates are fabricated.

If the metadata does not expose usable coordinates, collection fails
without replacing existing database records.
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

IMAGE_BASE = (
    "https://images.geonet.org.nz/"
    "volcano/cameras/latest/"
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

# Official GeoNet camera IDs.
# These IDs are documented on the GeoNet Volcano Cameras page.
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


def is_new_zealand_point(latitude, longitude):
    """Check that coordinates are valid and within New Zealand bounds."""

    if latitude is None or longitude is None:
        return False

    return (
        -47.5 <= latitude <= -33.0
        and 165.0 <= longitude <= 180.0
    )


def collect_strings(value, output):
    """Collect scalar string values from a metadata object."""

    if isinstance(value, dict):
        for child in value.values():
            collect_strings(child, output)

    elif isinstance(value, list):
        for child in value:
            collect_strings(child, output)

    elif isinstance(value, str):
        output.add(value.strip().lower())


def extract_point(feature):
    """Read a standard GeoJSON Point as longitude, latitude."""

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
        longitude = float(coordinates[0])
        latitude = float(coordinates[1])
    except (TypeError, ValueError, OverflowError):
        return None

    if not is_new_zealand_point(latitude, longitude):
        return None

    return latitude, longitude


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

    # Some feeds wrap FeatureCollections inside another object.
    for key, child in value.items():
        if key == "features":
            continue

        if isinstance(child, (dict, list)):
            walk_geojson(child, output)


def build_coordinate_index(payload):
    """Index official GeoJSON camera features by their published IDs."""

    features = []
    walk_geojson(payload, features)

    if not features:
        raise RuntimeError(
            "GeoNet metadata contains no GeoJSON Features"
        )

    coordinate_index = {}

    for feature in features:
        properties = feature.get("properties")

        if not isinstance(properties, dict):
            continue

        point = extract_point(feature)

        if not point:
            continue

        identifiers = set()
        collect_strings(properties, identifiers)

        for camera in CAMERAS:
            camera_id = camera["id"].lower()

            if camera_id in identifiers:
                coordinate_index[camera_id] = point

    log(
        "GeoNet metadata: "
        f"{len(features)} GeoJSON features; "
        f"{len(coordinate_index)} camera IDs with valid points"
    )

    return coordinate_index


def validate_image_url(camera_id):
    """Build a URL using only the documented official image endpoint."""

    url = IMAGE_BASE + camera_id + ".jpg"

    parsed = urlparse(url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != "images.geonet.org.nz"
        or parsed.path != (
            "/volcano/cameras/latest/"
            + camera_id
            + ".jpg"
        )
    ):
        raise ValueError(
            "Rejected unexpected GeoNet image URL"
        )

    return url


def fetch_catalog():
    log("New Zealand: downloading official GeoNet metadata")

    payload = fetch_json(API_URL)

    if not isinstance(payload, (dict, list)):
        raise RuntimeError(
            "GeoNet returned an unexpected metadata format"
        )

    coordinate_index = build_coordinate_index(payload)

    candidates = []

    missing_coordinates = []

    for camera in CAMERAS:
        camera_id = camera["id"].lower()

        point = coordinate_index.get(camera_id)

        if not point:
            missing_coordinates.append(camera_id)
            continue

        latitude, longitude = point

        candidates.append({
            "id": camera_id,
            "name": camera["name"],
            "area": camera["area"],
            "latitude": latitude,
            "longitude": longitude,
            "url": validate_image_url(camera_id),
        })

    if missing_coordinates:
        log(
            "GeoNet cameras without published usable Point "
            "coordinates: "
            + ", ".join(missing_coordinates)
        )

    log(
        f"New Zealand: {len(candidates)} "
        "camera candidates have published coordinates"
    )

    if not candidates:
        raise RuntimeError(
            "GeoNet metadata did not provide usable camera "
            "Point coordinates. No coordinates were fabricated."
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
        f"{len(verified)} / {len(candidates)} images"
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
        f"Database camera count: {result['cameraCount']}; "
        f"updated sources: {result['updatedSources']}"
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
