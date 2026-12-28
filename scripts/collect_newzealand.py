
#!/usr/bin/env python3
"""Collect verified New Zealand traffic cameras from NZTA TrafficNZ."""

import concurrent.futures
import logging
from urllib.parse import urljoin, urlparse

from camera_common import (
    PREFIX,
    ATTRIBUTION,
    fetch_json,
    make_camera,
    publish_sources,
    run_parallel,
)


SOURCE = "nzta"

# Register this collector with the shared camera utilities.
PREFIX[SOURCE] = "nzta_"
ATTRIBUTION[SOURCE] = "NZ Transport Agency Waka Kotahi"

API_URL = (
    "https://trafficnz.info/service/traffic/rest/4/cameras/all"
)

SOURCE_URL = "https://trafficnz.info/service/"

COUNTRY = "New Zealand"

TIMEOUT = 20
MAX_WORKERS = 10
MIN_REPLACEMENT_RATIO = 0.50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [NEW ZEALAND] %(levelname)s: %(message)s",
)

log = logging.getLogger("newzealand")


def get_value(item, *keys, default=None):
    """Return the first non-empty value from possible API field names."""

    for key in keys:
        value = item.get(key)

        if value is not None and str(value).strip():
            return value

    return default


def extract_camera_list(payload):
    """
    Extract cameras from the expected TrafficNZ JSON response.

    Accepts the documented integration response shape:
        response.camera

    Also accepts a direct camera list.
    """

    if isinstance(payload, list):
        cameras = payload

    elif isinstance(payload, dict):
        response = payload.get("response", payload)

        if isinstance(response, dict):
            cameras = response.get("camera")

            if cameras is None:
                cameras = response.get("cameras")

        elif isinstance(response, list):
            cameras = response

        else:
            cameras = None

    else:
        cameras = None

    if not isinstance(cameras, list):
        raise ValueError(
            "Unexpected NZTA API response: "
            "camera list was not found"
        )

    if not cameras:
        raise RuntimeError(
            "NZTA returned zero cameras; "
            "existing database records will be preserved"
        )

    return [
        item
        for item in cameras
        if isinstance(item, dict)
    ]


def fetch_cameras():
    log("Downloading NZTA TrafficNZ camera directory...")

    payload = fetch_json(
        API_URL,
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
        timeout=TIMEOUT,
    )

    cameras = extract_camera_list(payload)

    log(
        f"Downloaded {len(cameras)} NZTA camera records"
    )

    return cameras


def normalize_candidate(item):
    camera_id = get_value(
        item,
        "id",
        "cameraId",
        "camera_id",
    )

    name = get_value(
        item,
        "name",
        "description",
        "title",
        default="New Zealand Traffic Camera",
    )

    latitude = get_value(
        item,
        "latitude",
        "lat",
    )

    longitude = get_value(
        item,
        "longitude",
        "lon",
        "lng",
    )

    image_url = get_value(
        item,
        "imageUrl",
        "imageURL",
        "image_url",
    )

    city = get_value(
        item,
        "city",
        "region",
        "area",
        "location",
        default="New Zealand",
    )

    if camera_id is None:
        return None

    if latitude is None or longitude is None:
        return None

    if not image_url:
        return None

    image_url = urljoin(
        "https://trafficnz.info/",
        str(image_url).strip(),
    )

    parsed = urlparse(image_url)

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
    ):
        return None

    return {
        "camera_id": str(camera_id).strip(),
        "name": str(name).strip(),
        "city": str(city).strip(),
        "latitude": latitude,
        "longitude": longitude,
        "image_url": image_url,
    }


def validate_camera(candidate):
    try:
        normalized = normalize_candidate(candidate)

        if normalized is None:
            return None

        camera = make_camera(
            source=SOURCE,
            camera_id=normalized["camera_id"],
            name=normalized["name"],
            country=COUNTRY,
            city=normalized["city"],
            category="Traffic",
            url=normalized["image_url"],
            lat=normalized["latitude"],
            lon=normalized["longitude"],
            source_url=SOURCE_URL,
            declared="IMAGE",
            interval=5,
        )

        if camera is None:
            return None

        return camera

    except Exception as exc:
        log.warning(
            "Camera validation failed: %s",
            str(exc)[:180],
        )

        return None


def main():
    log("Starting New Zealand camera collection")

    candidates = fetch_cameras()

    log(
        f"Validating {len(candidates)} NZTA image URLs..."
    )

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    log(
        "Verified NZTA camera images: "
        f"{len(cameras)} / {len(candidates)}"
    )

    if not cameras:
        raise RuntimeError(
            "No verified New Zealand cameras. "
            "Existing database records were preserved."
        )

    unique = {}

    for camera in cameras:
        unique[camera["id"]] = camera

    cameras = list(unique.values())

    log(
        f"Unique verified New Zealand cameras: {len(cameras)}"
    )

    result = publish_sources(
        {
            SOURCE: cameras,
        },
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log(f"New Zealand update result: {result}")
    log("New Zealand collection complete")


if __name__ == "__main__":
    main()
