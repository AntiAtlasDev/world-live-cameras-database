
#!/usr/bin/env python3
"""Collect official Québec 511 traffic camera streams."""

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

ALLOWED_HOSTS = {
    "www.quebec511.info",
    "quebec511.info",
    "ws.mapserver.transports.gouv.qc.ca",
}

MAX_WORKERS = 12
MIN_REPLACEMENT_RATIO = 0.50
STREAM_INTERVAL = 2


def normalize_key(value):
    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower()
    )


def safe_id(value):
    value = text(value).lower()

    value = re.sub(
        r"[^a-z0-9_.-]+",
        "_",
        value
    ).strip("_")

    return value[:100]


def get_property(properties, *names):
    normalized = {
        normalize_key(key): value
        for key, value in properties.items()
    }

    for name in names:
        value = normalized.get(normalize_key(name))

        if value is not None and text(value):
            return value

    return None


def find_camera_url(properties):
    """Find a published URL field without constructing a URL."""

    preferred_names = (
        "url-image-en-direct",
        "url_video",
        "url-video",
        "url_flux",
        "url-camera",
        "url",
        "image_url",
        "video_url",
        "stream_url",
        "flux_video",
    )

    value = get_property(properties, *preferred_names)

    if value:
        parsed = urlparse(text(value))

        if parsed.scheme.lower() in ("http", "https"):
            return text(value)

    # Fallback: inspect URL-like values in fields whose names
    # indicate a camera, image, video, stream, or feed.
    for key, raw_value in properties.items():
        key_name = normalize_key(key)

        if not any(
            marker in key_name
            for marker in (
                "url",
                "image",
                "video",
                "flux",
                "camera",
                "stream",
            )
        ):
            continue

        value = text(raw_value)

        if not value:
            continue

        parsed = urlparse(value)

        if parsed.scheme.lower() in ("http", "https"):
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
        longitude = float(coordinates[0])
        latitude = float(coordinates[1])
    except (TypeError, ValueError):
        return None

    if not (
        44.0 <= latitude <= 63.0
        and -80.0 <= longitude <= -57.0
    ):
        return None

    raw_id = get_property(
        properties,
        "NumeroCamera",
        "IDEcamera",
        "id",
        "ID",
        "OBJECTID",
        "objectid",
    )

    if raw_id is None:
        raw_id = feature.get("id")

    camera_id = safe_id(raw_id)

    name = text(
        get_property(
            properties,
            "titre",
            "DescriptionLocalisationFr",
            "DescriptionLocalisationEn",
            "nom",
            "name",
            "description",
        )
    )

    if not name:
        name = "Québec Traffic Camera " + camera_id

    image_url = find_camera_url(properties)

    if not camera_id or not image_url:
        return None

    parsed = urlparse(image_url)

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.hostname.lower() not in ALLOWED_HOSTS
    ):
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
            "route",
        ),
        "Québec",
    )

    return {
        "id": camera_id,
        "name": name,
        "city": city,
        "url": image_url,
        "lat": latitude,
        "lon": longitude,
    }


def collect_catalog():
    log("Québec: downloading official 511 camera catalog")

    payload = fetch_json(
        CATALOG_URL,
        timeout=90,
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

    if not features:
        raise RuntimeError(
            "Québec: official catalog returned no features"
        )

    # Diagnostic: print actual field names once, without
    # dumping all camera records or their full URLs.
    first_properties = (
        features[0].get("properties")
        if isinstance(features[0], dict)
        else {}
    ) or {}

    log(
        "Québec: catalog property fields: "
        + ", ".join(str(key) for key in first_properties.keys())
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

        if camera_id in seen_ids or image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)
        candidates.append(camera)

    log(
        "Québec: found {} URL candidates from {} features".format(
            len(candidates),
            len(features),
        )
    )

    if not candidates:
        raise RuntimeError(
            "Québec: no supported HTTPS camera URLs found; "
            "check the logged property field names"
        )

    return candidates


def validate_camera(item):
    # Empty declared type lets camera_common identify the
    # actual response as IMAGE, HLS, MJPEG, or MP4.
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
        declared="",
        interval=STREAM_INTERVAL,
    )


def collect_cameras():
    candidates = collect_catalog()

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    if not cameras:
        raise RuntimeError(
            "Québec: no camera URLs passed stream validation"
        )

    log(
        "Québec: validated {} working streams from {} candidates".format(
            len(cameras),
            len(candidates),
        )
    )

    return cameras


def main():
    try:
        cameras = collect_cameras()

        result = publish_sources(
            {"quebec": cameras},
            replacement_ratios={
                "quebec": MIN_REPLACEMENT_RATIO,
            },
        )

        log(
            "Québec: publishing completed; "
            "database contains {} cameras".format(
                result["cameraCount"]
            )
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
