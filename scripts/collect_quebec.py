
#!/usr/bin/env python3
"""Collect official Québec 511 traffic camera images."""

import re
from urllib.parse import urlparse

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

SOURCE = "quebec"

CATALOG_URL = (
    "https://ws.mapserver.transports.gouv.qc.ca/swtq"
    "?service=wfs"
    "&version=2.0.0"
    "&request=getfeature"
    "&typename=ms:infos_cameras"
    "&outfile=Camera"
    "&srsname=EPSG:4326"
    "&outputformat=geojson"
)

SOURCE_URL = (
    "https://www.donneesquebec.ca/"
    "recherche/dataset/camera-de-circulation"
)

MAX_WORKERS = 16
MIN_REPLACEMENT_RATIO = 0.50
IMAGE_INTERVAL = 1


def safe_id(value):
    value = text(value).lower()

    value = re.sub(
        r"[^a-z0-9_.-]+",
        "_",
        value
    ).strip("_")

    return value


def get_property(properties, *names):
    for name in names:
        value = properties.get(name)

        if value is not None and text(value):
            return value

    return None


def parse_candidate(feature):
    if not isinstance(feature, dict):
        return None

    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}

    if not isinstance(properties, dict):
        return None

    if not isinstance(geometry, dict):
        return None

    coordinates = geometry.get("coordinates")

    if (
        not isinstance(coordinates, (list, tuple))
        or len(coordinates) < 2
    ):
        return None

    try:
        lon = float(coordinates[0])
        lat = float(coordinates[1])
    except (TypeError, ValueError):
        return None

    # GeoJSON coordinates must be longitude, latitude.
    if not (
        44.0 <= lat <= 63.0
        and -80.0 <= lon <= -57.0
    ):
        return None

    camera_id = safe_id(
        get_property(
            properties,
            "NumeroCamera",
            "IDEcamera",
            "id",
            "ID"
        )
    )

    name = text(
        get_property(
            properties,
            "titre",
            "DescriptionLocalisationFr",
            "DescriptionLocalisationEn",
            "nom"
        )
    )

    image_url = text(
        get_property(
            properties,
            "url-image-en-direct"
        )
    )

    # Only accept a published direct image URL.
    # Do not construct video URLs from camera IDs.
    if not camera_id or not image_url or not name:
        return None

    parsed = urlparse(image_url)

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return None

    # Avoid unexpected hosts and unrelated external URLs.
    allowed_hosts = {
        "www.quebec511.info",
        "quebec511.info",
        "ws.mapserver.transports.gouv.qc.ca",
    }

    if parsed.hostname.lower() not in allowed_hosts:
        return None

    city = text(
        get_property(
            properties,
            "Municipalite",
            "Municipalité",
            "municipalite",
            "Ville",
            "ville",
            "Route",
            "route"
        ),
        "Québec"
    )

    return {
        "id": camera_id,
        "name": name,
        "city": city,
        "url": image_url,
        "lat": lat,
        "lon": lon,
    }


def collect_catalog():
    log("Québec: downloading official 511 camera catalog")

    payload = fetch_json(
        CATALOG_URL,
        timeout=60
    )

    if not isinstance(payload, dict):
        raise ValueError(
            "Québec: invalid GeoJSON response"
        )

    features = payload.get("features")

    if not isinstance(features, list):
        raise ValueError(
            "Québec: GeoJSON features are missing"
        )

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for feature in features:
        camera = parse_candidate(feature)

        if not camera:
            continue

        camera_id = camera["id"]
        image_url = camera["url"]

        if camera_id in seen_ids:
            continue

        if image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)

        candidates.append(camera)

    log(
        f"Québec: {len(candidates)} direct-image "
        f"camera candidates from {len(features)} features"
    )

    if not candidates:
        raise RuntimeError(
            "Québec: no direct image camera URLs found"
        )

    return candidates


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Canada",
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

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS
    )

    if not cameras:
        raise RuntimeError(
            "Québec: no camera images passed validation"
        )

    log(
        f"Québec: validated {len(cameras)} "
        f"working images from {len(candidates)} candidates"
    )

    return cameras


def main():
    try:
        cameras = collect_cameras()

        result = publish_sources(
            {"quebec": cameras},
            replacement_ratios={
                "quebec": MIN_REPLACEMENT_RATIO
            }
        )

        log(
            "Québec: publishing completed; "
            f"database contains {result['cameraCount']} cameras"
        )

        return 0

    except Exception as exc:
        log(
            "Québec: collection failed; "
            "previous records preserved: "
            + str(exc)[:300]
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
