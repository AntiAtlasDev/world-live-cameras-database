#!/usr/bin/env python3
"""Collect official WSDOT traffic cameras."""

from urllib.parse import urlencode

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

SOURCE = "us_washington"

LAYER_URL = (
    "https://data.wsdot.wa.gov/arcgis/rest/services/"
    "TravelInformation/TravelInfoCamerasWeather/"
    "FeatureServer/0/query"
)

SOURCE_URL = (
    "https://wsdot.wa.gov/Traffic/api/"
)

MIN_REPLACEMENT_RATIO = 0.50
PAGE_SIZE = 1500
IMAGE_WORKERS = 12


def download_cameras():
    candidates = []
    offset = 0

    while True:
        params = {
            "where": "1=1",
            "outFields": (
                "OBJECTID,CameraTitle,ImageURL,CompassDirection"
            ),
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "json",
            "resultOffset": offset,
            "resultRecordCount": PAGE_SIZE,
        }

        url = LAYER_URL + "?" + urlencode(params)

        payload = fetch_json(url)

        if not isinstance(payload, dict):
            raise RuntimeError("Invalid WSDOT response")

        if payload.get("error"):
            raise RuntimeError(
                f"WSDOT API error: {payload['error']}"
            )

        features = payload.get("features")

        if not isinstance(features, list):
            raise RuntimeError(
                "WSDOT response has no features array"
            )

        log(
            f"[{SOURCE}] Downloaded "
            f"{len(features)} records at offset {offset}"
        )

        candidates.extend(features)

        if (
            len(features) < PAGE_SIZE
            or not payload.get("exceededTransferLimit", False)
        ):
            break

        offset += len(features)

    return candidates


def parse_item(feature):
    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    if not isinstance(attributes, dict):
        return None

    if not isinstance(geometry, dict):
        return None

    camera_id = text(attributes.get("OBJECTID"))

    image_url = text(attributes.get("ImageURL"))

    if not camera_id or not image_url:
        return None

    lat = geometry.get("y")
    lon = geometry.get("x")

    direction = text(
        attributes.get("CompassDirection")
    )

    name = text(
        attributes.get("CameraTitle"),
        f"Washington Camera {camera_id}",
    )

    if direction:
        name = f"{name} ({direction})"

    return make_camera(
        source=SOURCE,
        camera_id=camera_id,
        name=name,
        country="United States",
        city="Washington",
        category="Traffic",
        url=image_url,
        lat=lat,
        lon=lon,
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=5,
    )


def main():
    log(f"[{SOURCE}] Starting WSDOT collection")

    items = download_cameras()

    if not items:
        raise RuntimeError(
            "WSDOT returned zero cameras; preserving previous data"
        )

    cameras = run_parallel(
        items,
        parse_item,
        max_workers=IMAGE_WORKERS,
    )

    log(
        f"[{SOURCE}] Validated "
        f"{len(cameras)} cameras from {len(items)} records"
    )

    if not cameras:
        raise RuntimeError(
            "No valid WSDOT images; preserving previous data"
        )

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO
        },
    )


if __name__ == "__main__":
    main()
