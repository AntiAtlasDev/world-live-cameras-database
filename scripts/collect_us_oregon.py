
#!/usr/bin/env python3
"""Collect official Oregon TripCheck traffic cameras."""

from urllib.parse import urlencode
from datetime import datetime, timezone

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
    as_float,
    valid_point,
)

SOURCE = "us_oregon"

INVENTORY_URL = (
    "https://www.tripcheck.com/"
    "Scripts/map/data/cctvinventory.js"
)

IMAGE_BASE = (
    "https://tripcheck.com/RoadCams/cams/"
)

SOURCE_URL = "https://www.tripcheck.com/"

MIN_REPLACEMENT_RATIO = 0.50
IMAGE_WORKERS = 16


def download_inventory():
    params = {
        "dt": str(
            int(datetime.now(timezone.utc).timestamp() * 1000)
        )
    }

    url = INVENTORY_URL + "?" + urlencode(params)

    headers = {
        "Accept": "application/json,*/*",
        "Referer": "https://tripcheck.com/",
        "X-Requested-With": "XMLHttpRequest",
        "Cache-Control": "no-cache",
    }

    payload = fetch_json(url, headers=headers)

    if not isinstance(payload, dict):
        raise RuntimeError("Invalid TripCheck inventory response")

    features = payload.get("features")

    if not isinstance(features, list):
        raise RuntimeError(
            "TripCheck response has no features array"
        )

    if not features:
        raise RuntimeError(
            "TripCheck returned zero camera records"
        )

    log(
        f"[{SOURCE}] Received {len(features)} inventory records"
    )

    return features


def parse_feature(feature):
    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes")

    if not isinstance(attributes, dict):
        return None

    camera_id = text(
        attributes.get("OBJECTID")
        or attributes.get("objectid")
        or attributes.get("filename")
    )

    filename = text(attributes.get("filename"))

    lat = as_float(attributes.get("latitude"))
    lon = as_float(attributes.get("longitude"))

    name = text(attributes.get("title"))

    if not camera_id or not filename:
        return None

    if not valid_point(lat, lon):
        return None

    # Reject unexpected paths and filenames.
    if (
        "/" in filename
        or "\\" in filename
        or not filename.lower().endswith(
            (".jpg", ".jpeg")
        )
    ):
        return None

    image_url = IMAGE_BASE + filename

    return make_camera(
        source=SOURCE,
        camera_id=camera_id,
        name=name or f"Oregon Camera {camera_id}",
        country="United States",
        city="Oregon",
        category="Traffic",
        url=image_url,
        lat=lat,
        lon=lon,
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=5,
    )


def main():
    log(f"[{SOURCE}] Starting Oregon TripCheck collection")

    features = download_inventory()

    cameras = run_parallel(
        features,
        parse_feature,
        max_workers=IMAGE_WORKERS,
    )

    log(
        f"[{SOURCE}] Validated {len(cameras)} images "
        f"from {len(features)} records"
    )

    if not cameras:
        raise RuntimeError(
            "No valid Oregon camera images; "
            "previous records will be preserved"
        )

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO
        },
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log(
            f"[{SOURCE}] Collection failed; "
            f"previous records preserved: {exc}"
        )
        raise
