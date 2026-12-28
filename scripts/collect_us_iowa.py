
#!/usr/bin/env python3
"""Collect official Iowa DOT traffic cameras."""

from urllib.parse import urlencode

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

SOURCE = "us_iowa"

LAYER_URL = (
    "https://services.arcgis.com/8lRhdTsQyJpO52F1/"
    "arcgis/rest/services/Traffic_Cameras_View/"
    "FeatureServer/0/query"
)

SOURCE_URL = (
    "https://services.arcgis.com/8lRhdTsQyJpO52F1/"
    "arcgis/rest/services/Traffic_Cameras_View/FeatureServer/0"
)

PAGE_SIZE = 1800
IMAGE_WORKERS = 16
MIN_REPLACEMENT_RATIO = 0.50


def download_cameras():
    """Download the complete public Iowa DOT camera catalog."""

    candidates = []
    offset = 0

    while True:
        params = {
            "where": "1=1",
            "outFields": (
                "FID,device_id,Desc_,Route,ImageName,"
                "ImageURL,VideoURL,latitude,longitude,REGION"
            ),
            "returnGeometry": "false",
            "orderByFields": "FID ASC",
            "resultOffset": offset,
            "resultRecordCount": PAGE_SIZE,
            "f": "json",
        }

        request_url = (
            LAYER_URL + "?" + urlencode(params)
        )

        payload = fetch_json(request_url)

        if not isinstance(payload, dict):
            raise RuntimeError(
                "Iowa DOT returned an invalid API response"
            )

        if payload.get("error"):
            raise RuntimeError(
                "Iowa DOT ArcGIS API error: "
                + str(payload["error"])[:300]
            )

        features = payload.get("features")

        if not isinstance(features, list):
            raise RuntimeError(
                "Iowa DOT response has no features array"
            )

        log(
            f"[{SOURCE}] Downloaded "
            f"{len(features)} records at offset {offset}"
        )

        if not features:
            break

        candidates.extend(features)
        offset += len(features)

        if len(features) < PAGE_SIZE:
            break

    if not candidates:
        raise RuntimeError(
            "Iowa DOT returned zero camera records"
        )

    return candidates


def parse_camera(feature):
    """Validate one camera and prefer its live video when available."""

    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes") or {}

    if not isinstance(attributes, dict):
        return None

    camera_id = text(
        attributes.get("device_id")
        or attributes.get("FID")
    )

    if not camera_id:
        return None

    latitude = attributes.get("latitude")
    longitude = attributes.get("longitude")

    name = text(
        attributes.get("Desc_"),
        f"Iowa DOT Camera {camera_id}"
    )

    route = text(attributes.get("Route"))

    if route and route.casefold() not in name.casefold():
        name = f"{name} ({route})"

    region = text(
        attributes.get("REGION"),
        "Iowa"
    )

    # Prefer live video, then fall back to the still image.
    # camera_common validates the actual response before accepting it.
    camera_urls = [
        attributes.get("VideoURL"),
        attributes.get("ImageURL"),
    ]

    checked_urls = set()

    for raw_url in camera_urls:
        camera_url = text(raw_url)

        if not camera_url or camera_url in checked_urls:
            continue

        checked_urls.add(camera_url)

        camera = make_camera(
            source=SOURCE,
            camera_id=camera_id,
            name=name,
            country="United States",
            city=region,
            category="Traffic",
            url=camera_url,
            lat=latitude,
            lon=longitude,
            source_url=SOURCE_URL,
            declared="",
            interval=5,
        )

        if camera:
            return camera

    return None


def main():
    log(
        f"[{SOURCE}] Starting Iowa DOT camera collection"
    )

    features = download_cameras()

    log(
        f"[{SOURCE}] Received "
        f"{len(features)} catalog records"
    )

    cameras = run_parallel(
        features,
        parse_camera,
        max_workers=IMAGE_WORKERS,
    )

    log(
        f"[{SOURCE}] Validated "
        f"{len(cameras)} usable camera streams"
    )

    if not cameras:
        raise RuntimeError(
            "No usable Iowa camera streams found. "
            "Previous database records are preserved."
        )

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO
        },
    )

    log(
        f"[{SOURCE}] Collection completed"
    )


if __name__ == "__main__":
    main()
