#!/usr/bin/env python3
"""Collect official Maryland CHART traffic cameras."""

from urllib.parse import urlencode

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

SOURCE = "us_maryland"

LAYER_URL = (
    "https://mdgeodata.md.gov/imap/rest/services/"
    "Transportation/MD_TrafficCameras/"
    "FeatureServer/0/query"
)

SOURCE_URL = (
    "https://mdgeodata.md.gov/imap/rest/services/"
    "Transportation/MD_TrafficCameras/FeatureServer/0"
)

CHART_SOURCE_URL = (
    "https://m.chart.maryland.gov/DataFeeds/GetDataFeeds"
)

PAGE_SIZE = 500
IMAGE_WORKERS = 16
MIN_REPLACEMENT_RATIO = 0.50


def download_cameras():
    """Download all Maryland camera records from the ArcGIS layer."""

    candidates = []
    offset = 0

    while True:
        params = {
            "where": "1=1",
            "outFields": (
                "OBJECTID,location,county,feedID,"
                "url,iframe,lat,long"
            ),
            "returnGeometry": "false",
            "orderByFields": "OBJECTID ASC",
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
                "Maryland returned an invalid API response"
            )

        if payload.get("error"):
            raise RuntimeError(
                "Maryland ArcGIS API error: "
                + str(payload["error"])[:300]
            )

        features = payload.get("features")

        if not isinstance(features, list):
            raise RuntimeError(
                "Maryland response has no features array"
            )

        log(
            f"[{SOURCE}] Downloaded "
            f"{len(features)} records at offset {offset}"
        )

        candidates.extend(features)

        if len(features) < PAGE_SIZE:
            break

        offset += len(features)

    if not candidates:
        raise RuntimeError(
            "Maryland returned zero camera records"
        )

    return candidates


def parse_camera(feature):
    """Parse and validate one Maryland camera."""

    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes") or {}

    if not isinstance(attributes, dict):
        return None

    camera_id = text(
        attributes.get("feedID")
        or attributes.get("OBJECTID")
    )

    camera_url = text(
        attributes.get("url")
    )

    if not camera_id or not camera_url:
        return None

    latitude = attributes.get("lat")
    longitude = attributes.get("long")

    county = text(
        attributes.get("county"),
        "Maryland"
    )

    name = text(
        attributes.get("location"),
        f"Maryland Camera {camera_id}"
    )

    # Do not assume the URL is an image or a video stream.
    # camera_common validates the actual response type.
    return make_camera(
        source=SOURCE,
        camera_id=camera_id,
        name=name,
        country="United States",
        city=county,
        category="Traffic",
        url=camera_url,
        lat=latitude,
        lon=longitude,
        source_url=SOURCE_URL,
        declared="",
        interval=5,
    )


def main():
    log(
        f"[{SOURCE}] Starting Maryland CHART collection"
    )

    features = download_cameras()

    log(
        f"[{SOURCE}] Received "
        f"{len(features)} camera records"
    )

    cameras = run_parallel(
        features,
        parse_camera,
        max_workers=IMAGE_WORKERS,
    )

    log(
        f"[{SOURCE}] Validated "
        f"{len(cameras)} usable cameras"
    )

    if not cameras:
        raise RuntimeError(
            "No usable Maryland camera streams found. "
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
