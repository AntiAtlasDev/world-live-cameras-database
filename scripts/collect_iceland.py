
#!/usr/bin/env python3
"""Collect official Iceland road cameras from Vegagerðin."""

import hashlib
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


SOURCE = "iceland"

API_URL = (
    "https://gagnaveita.vegagerdin.is/"
    "api/vefmyndavelar2014_1"
)

SOURCE_URL = (
    "https://www.vegagerdin.is/vegagerdin/"
    "gagnasafn/vefthjonustur/vefmyndavelar"
)

MAX_WORKERS = 20
MIN_REPLACEMENT_RATIO = 0.50
IMAGE_INTERVAL = 1


def safe_id(value):
    value = text(value)

    return "".join(
        char if char.isalnum() or char in "-_"
        else "_"
        for char in value
    ).strip("_")


def parse_candidate(item):
    if not isinstance(item, dict):
        return None

    station_id = safe_id(item.get("Maelist_nr"))
    camera_name = text(item.get("Myndavel"))
    road_name = text(item.get("Vegheiti"))
    description = text(item.get("Skyring"))

    image_url = text(item.get("Slod"))

    lat = as_float(item.get("Breidd"))
    lon = as_float(item.get("Lengd"))

    if not station_id or not camera_name or not image_url:
        return None

    if not valid_point(lat, lon):
        return None

    # Restrict coordinates to Iceland.
    if not (63.0 <= lat <= 67.5):
        return None

    if not (-25.5 <= lon <= -12.0):
        return None

    # The shared validator requires public HTTPS URLs.
    parsed = urlparse(image_url)

    if parsed.scheme.lower() != "https":
        return None

    if not parsed.hostname:
        return None

    if parsed.hostname.lower() in (
        "localhost",
        "127.0.0.1",
    ):
        return None

    identity = (
        station_id + "|" + image_url
    ).encode("utf-8")

    suffix = hashlib.sha1(identity).hexdigest()[:10]

    camera_id = station_id + "_" + suffix

    name = camera_name

    if description and description.lower() not in name.lower():
        name += " - " + description

    return {
        "id": camera_id,
        "name": name,
        "city": road_name or "Iceland",
        "url": image_url,
        "lat": lat,
        "lon": lon,
    }


def collect_catalog():
    log("Iceland: downloading official camera catalog")

    payload = fetch_json(API_URL)

    if not isinstance(payload, list):
        raise ValueError(
            "Iceland: API returned an unexpected catalog format"
        )

    candidates = []
    seen = set()

    rejected = 0

    for item in payload:
        camera = parse_candidate(item)

        if not camera:
            rejected += 1
            continue

        key = camera["url"].lower()

        if key in seen:
            continue

        seen.add(key)
        candidates.append(camera)

    log(
        f"Iceland: received {len(payload)} records; "
        f"{len(candidates)} eligible candidates; "
        f"{rejected} rejected"
    )

    return candidates


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Iceland",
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

    if not candidates:
        raise RuntimeError(
            "Iceland: no eligible HTTPS camera images found"
        )

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    if not cameras:
        raise RuntimeError(
            "Iceland: no working camera images were validated"
        )

    log(
        f"Iceland: validated {len(cameras)} "
        f"working images from {len(candidates)} candidates"
    )

    return cameras


def main():
    try:
        cameras = collect_cameras()

        result = publish_sources(
            {"iceland": cameras},
            replacement_ratios={
                "iceland": MIN_REPLACEMENT_RATIO
            },
        )

        log(
            "Iceland: publishing completed; "
            f"database contains {result['cameraCount']} cameras"
        )

        return 0

    except Exception as exc:
        log(
            "Iceland: collection failed; "
            f"previous records preserved: {str(exc)[:300]}"
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
