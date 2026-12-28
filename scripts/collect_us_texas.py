#!/usr/bin/env python3
"""Collect public City of Austin traffic cameras."""

from urllib.parse import urlencode

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

SOURCE = "us_texas"
API_URL = "https://data.austintexas.gov/resource/b4k4-adkb.json"
SOURCE_URL = "https://data.austintexas.gov/Transportation-and-Mobility/Traffic-Cameras/b4k4-adkb"
MIN_REPLACEMENT_RATIO = 0.50


def get_value(item, *names):
    normalized = {
        str(key).lower().replace("_", "").replace("-", ""): value
        for key, value in item.items()
    }

    for name in names:
        value = normalized.get(
            name.lower().replace("_", "").replace("-", "")
        )

        if value is not None and str(value).strip():
            return value

    return None


def parse_item(item):
    if not isinstance(item, dict):
        return None

    status = text(
        get_value(item, "status", "camera_status")
    ).lower()

    if status in ("removed", "offline", "inactive", "turned_off"):
        return None

    camera_id = text(
        get_value(item, "camera_id", "cameraid", "id")
    )

    if not camera_id:
        return None

    image_url = text(
        get_value(
            item,
            "image_url",
            "camera_image_url",
            "camera_url",
            "snapshot_url",
            "imageurl",
            "url",
        )
    )

    if not image_url:
        return None

    location = (
        item.get("location")
        or item.get("point")
        or item.get("coordinates")
        or {}
    )

    if not isinstance(location, dict):
        location = {}

    lat = (
        location.get("latitude")
        or location.get("lat")
        or get_value(item, "latitude", "lat")
    )

    lon = (
        location.get("longitude")
        or location.get("lon")
        or location.get("lng")
        or get_value(item, "longitude", "lon", "lng")
    )

    name = text(
        get_value(
            item,
            "location_name",
            "camera_location",
            "intersection",
            "description",
            "name",
        ),
        f"Austin Camera {camera_id}",
    )

    return make_camera(
        source=SOURCE,
        camera_id=camera_id,
        name=name,
        country="United States",
        city="Austin",
        category="Traffic",
        url=image_url,
        lat=lat,
        lon=lon,
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=5,
    )


def main():
    log(f"[{SOURCE}] Downloading public Austin camera catalog")

    url = API_URL + "?" + urlencode({
        "$limit": 10000
    })

    payload = fetch_json(url)

    if not isinstance(payload, list):
        raise RuntimeError("Austin API returned an invalid response")

    log(f"[{SOURCE}] Received {len(payload)} camera records")

    cameras = run_parallel(
        payload,
        parse_item,
        max_workers=12,
    )

    log(f"[{SOURCE}] Validated {len(cameras)} camera images")

    if not cameras:
        raise RuntimeError(
            "No valid Austin cameras found; preserving previous data"
        )

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO
        },
    )


if __name__ == "__main__":
    main()
