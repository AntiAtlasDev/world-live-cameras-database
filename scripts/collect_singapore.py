
#!/usr/bin/env python3
"""Collect official Singapore LTA traffic camera images."""

import re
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


SOURCE = "singapore"

CATALOG_URL = (
    "https://api.data.gov.sg/v1/transport/traffic-images"
)

SOURCE_URL = (
    "https://data.gov.sg/datasets/"
    "d_6cdb6b405b25aaaacbaf7689bcc6fae0/view"
)

IMAGE_HOST = "images.data.gov.sg"

MAX_WORKERS = 12
MIN_CAMERAS = 3
MIN_REPLACEMENT_RATIO = 0.50
IMAGE_INTERVAL = 1


def safe_id(value):
    value = text(value)

    if not value:
        return None

    value = re.sub(
        r"[^a-zA-Z0-9_.-]+",
        "_",
        value
    ).strip("_")

    return value or None


def parse_camera(item):
    """Parse one official LTA traffic camera record."""

    if not isinstance(item, dict):
        return None

    camera_id = safe_id(item.get("camera_id"))

    location = item.get("location")

    if not isinstance(location, dict):
        return None

    latitude = as_float(
        location.get("latitude")
    )

    longitude = as_float(
        location.get("longitude")
    )

    image_url = text(item.get("image"))

    if not camera_id or not image_url:
        return None

    if not valid_point(latitude, longitude):
        return None

    # Singapore geographic bounds.
    if not (
        1.10 <= latitude <= 1.50
        and 103.50 <= longitude <= 104.10
    ):
        return None

    parsed = urlparse(image_url)

    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != IMAGE_HOST
        or not parsed.path.startswith(
            "/api/traffic-images/"
        )
        or not parsed.path.lower().endswith(
            (".jpg", ".jpeg")
        )
        or parsed.username
        or parsed.password
    ):
        return None

    return {
        "id": camera_id,
        "name": "LTA Traffic Camera " + camera_id,
        "url": image_url,
        "latitude": latitude,
        "longitude": longitude,
    }


def fetch_catalog():
    log("Singapore: downloading official LTA camera catalog")

    payload = fetch_json(CATALOG_URL)

    if not isinstance(payload, dict):
        raise RuntimeError(
            "Singapore: invalid API response"
        )

    api_info = payload.get("api_info")

    if isinstance(api_info, dict):
        status = text(api_info.get("status")).lower()

        if status and status != "healthy":
            raise RuntimeError(
                "Singapore: data.gov.sg API is not healthy"
            )

    items = payload.get("items")

    if not isinstance(items, list) or not items:
        raise RuntimeError(
            "Singapore: API returned no camera items"
        )

    # Use the latest available catalog item.
    latest = max(
        (
            item
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("cameras"), list)
        ),
        key=lambda item: text(item.get("timestamp")),
        default=None,
    )

    if latest is None:
        raise RuntimeError(
            "Singapore: no valid camera collection found"
        )

    raw_cameras = latest["cameras"]

    candidates_by_id = {}

    for record in raw_cameras:
        camera = parse_camera(record)

        if not camera:
            continue

        candidates_by_id[camera["id"]] = camera

    candidates = list(candidates_by_id.values())

    log(
        "Singapore: found {} valid camera candidates "
        "from {} API records".format(
            len(candidates),
            len(raw_cameras),
        )
    )

    if len(candidates) < MIN_CAMERAS:
        raise RuntimeError(
            "Singapore: too few valid cameras; "
            "preserving existing records"
        )

    return candidates


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Singapore",
        city="Singapore",
        category="Traffic",
        url=item["url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def collect_cameras():
    candidates = fetch_catalog()

    log(
        "Singapore: validating {} camera images".format(
            len(candidates)
        )
    )

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    cameras = [
        camera
        for camera in cameras
        if camera
    ]

    log(
        "Singapore: verified {} working images "
        "out of {} candidates".format(
            len(cameras),
            len(candidates),
        )
    )

    if len(cameras) < MIN_CAMERAS:
        raise RuntimeError(
            "Singapore: insufficient working images; "
            "existing records will be preserved"
        )

    return cameras


def main():
    try:
        cameras = collect_cameras()

        result = publish_sources(
            {SOURCE: cameras},
            replacement_ratios={
                SOURCE: MIN_REPLACEMENT_RATIO,
            },
        )

        log(
            "Singapore: collection completed; "
            "database contains {} cameras".format(
                result["cameraCount"]
            )
        )

        return 0

    except Exception as exc:
        log(
            "Singapore: collection failed; "
            "previous records preserved: {}".format(
                str(exc)[:300]
            )
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
