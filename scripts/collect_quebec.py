
#!/usr/bin/env python3
"""Collect official Québec 511 traffic camera streams."""

import re
from urllib.error import HTTPError
from urllib.parse import urlparse

from camera_common import (
    fetch,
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

MAX_WORKERS = 10
MIN_REPLACEMENT_RATIO = 0.50

# Québec 511 indicates that camera images are refreshed
# approximately every 2 to 4 minutes.
STREAM_INTERVAL = 120

CATALOG_TIMEOUT = 90
DIAGNOSTIC_TIMEOUT = 25
DIAGNOSTIC_SAMPLE_SIZE = 5


def normalize_key(value):
    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower(),
    )


def safe_id(value):
    value = text(value).lower()

    value = re.sub(
        r"[^a-z0-9_.-]+",
        "_",
        value,
    ).strip("_")

    return value[:100]


def get_property(properties, *names):
    if not isinstance(properties, dict):
        return None

    normalized = {
        normalize_key(key): value
        for key, value in properties.items()
    }

    for name in names:
        value = normalized.get(normalize_key(name))

        if value is not None and text(value):
            return value

    return None


def normalize_camera_url(value):
    value = text(value)

    if not value:
        return None

    parsed = urlparse(value)

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.hostname.lower() not in ALLOWED_HOSTS
    ):
        return None

    try:
        if parsed.port not in (None, 443):
            return None
    except ValueError:
        return None

    return value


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

    if not (
        44.0 <= lat <= 63.0
        and -80.0 <= lon <= -57.0
    ):
        return None

    raw_id = get_property(
        properties,
        "IDEcamera",
        "NumeroCamera",
    )

    camera_id = safe_id(raw_id)

    if not camera_id:
        return None

    name = text(
        get_property(
            properties,
            "DescriptionLocalisationFr",
            "DescriptionLocalisationEn",
            "titre",
            "nom",
        ),
        "Québec Traffic Camera " + camera_id,
    )

    raw_url = get_property(
        properties,
        "URL_FLUX_DONNEE",
        "url-image-en-direct",
        "url_video",
        "url",
    )

    url = normalize_camera_url(raw_url)

    if not url:
        return None

    city = text(
        get_property(
            properties,
            "NomRegionDiffusion",
            "Municipalite",
            "Municipalité",
            "Ville",
            "NumeroRoute",
        ),
        "Québec",
    )

    return {
        "id": camera_id,
        "name": name,
        "city": city,
        "url": url,
        "lat": lat,
        "lon": lon,
    }


def describe_http_error(exc):
    """Extract useful HTTP diagnostic information."""
    if isinstance(exc, HTTPError):
        status = exc.code
        reason = exc.reason

        return "HTTP {} {}".format(
            status,
            reason or "",
        ).strip()

    status = getattr(exc, "code", None)

    if status is not None:
        return "HTTP {}".format(status)

    return "{}: {}".format(
        type(exc).__name__,
        str(exc)[:180],
    )


def inspect_url(item):
    """
    Inspect an official URL without treating diagnostic success
    as proof that the stream is valid.
    """
    try:
        body, headers, final_url = fetch(
            item["url"],
            headers={
                "Range": "bytes=0-2047",
                "Accept": (
                    "application/vnd.apple.mpegurl,"
                    "application/x-mpegURL,"
                    "video/mp4,image/*,*/*"
                ),
            },
            limit=4096,
            timeout=DIAGNOSTIC_TIMEOUT,
        )

        content_type = text(
            headers.get("Content-Type")
            or headers.get("content-type")
        ).lower()

        signature = body[:16].hex()

        host = urlparse(final_url).hostname or ""

        log(
            "Québec diagnostic: camera={}, host={}, "
            "content-type={}, signature={}".format(
                item["id"],
                host,
                content_type or "missing",
                signature or "empty",
            )
        )

        if "text/html" in content_type:
            log(
                "Québec diagnostic: camera {} returned HTML, "
                "not a direct stream".format(item["id"])
            )

        elif "application/json" in content_type:
            log(
                "Québec diagnostic: camera {} returned JSON, "
                "not a direct stream".format(item["id"])
            )

        elif not body:
            log(
                "Québec diagnostic: camera {} returned "
                "an empty response".format(item["id"])
            )

    except Exception as exc:
        description = describe_http_error(exc)

        log(
            "Québec diagnostic: camera {} request failed: {}".format(
                item["id"],
                description,
            )
        )

        if "403" in description:
            log(
                "Québec diagnostic: access forbidden by the "
                "remote server; this URL will not be accepted "
                "unless normal stream validation succeeds"
            )

        elif "404" in description:
            log(
                "Québec diagnostic: camera URL not found"
            )

        elif "429" in description:
            log(
                "Québec diagnostic: remote server rate limited "
                "the request"
            )

        elif "5" in description[:5]:
            log(
                "Québec diagnostic: remote server error"
            )


def collect_catalog():
    log("Québec: downloading official 511 camera catalog")

    payload = fetch_json(
        CATALOG_URL,
        timeout=CATALOG_TIMEOUT,
    )

    if not isinstance(payload, dict):
        raise RuntimeError(
            "Québec: invalid GeoJSON response"
        )

    features = payload.get("features")

    if not isinstance(features, list) or not features:
        raise RuntimeError(
            "Québec: missing GeoJSON features"
        )

    first_properties = (
        features[0].get("properties")
        if isinstance(features[0], dict)
        else {}
    ) or {}

    log(
        "Québec: catalog fields: "
        + ", ".join(str(key) for key in first_properties)
    )

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for feature in features:
        camera = parse_candidate(feature)

        if not camera:
            continue

        if camera["id"] in seen_ids:
            continue

        if camera["url"] in seen_urls:
            continue

        seen_ids.add(camera["id"])
        seen_urls.add(camera["url"])

        candidates.append(camera)

    log(
        "Québec: {} URL candidates from {} features".format(
            len(candidates),
            len(features),
        )
    )

    if not candidates:
        raise RuntimeError(
            "Québec: no valid camera URLs found"
        )

    sample = candidates[:DIAGNOSTIC_SAMPLE_SIZE]

    log(
        "Québec: inspecting {} sample URLs".format(
            len(sample)
        )
    )

    for item in sample:
        inspect_url(item)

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

    log(
        "Québec: validated {} / {} streams".format(
            len(cameras),
            len(candidates),
        )
    )

    if not cameras:
        raise RuntimeError(
            "Québec: no URL passed stream validation. "
            "Check diagnostic HTTP statuses. "
            "HTTP 403 means the remote server denied access."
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
            "Québec: completed; database contains {} cameras".format(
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
