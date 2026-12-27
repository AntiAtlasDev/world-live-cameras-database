
#!/usr/bin/env python3
"""Collect and validate official Transport for NSW traffic cameras."""

import os

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

API_URL = "https://api.transport.nsw.gov.au/v1/live/cameras"
SOURCE_URL = "https://api.transport.nsw.gov.au/"

MAX_WORKERS = 20


def collect_nsw():
    token = os.getenv("NSW_API_TOKEN", "").strip()

    if not token:
        raise RuntimeError("NSW_API_TOKEN secret is missing")

    payload = fetch_json(
        API_URL,
        {
            "Authorization": "apikey " + token,
            "Accept": "application/geo+json,application/json",
        },
    )

    if not isinstance(payload, dict):
        raise ValueError("Invalid Transport for NSW API response")

    if payload.get("error"):
        raise ValueError(
            "Transport for NSW API error: "
            + text(payload.get("message"), "Unknown API error")
        )

    features = payload.get("features")

    if not isinstance(features, list):
        raise ValueError(
            "Transport for NSW response has no valid features array"
        )

    candidates = []

    for feature in features:
        if not isinstance(feature, dict):
            continue

        props = feature.get("properties")
        geometry = feature.get("geometry")

        if not isinstance(props, dict):
            continue

        if not isinstance(geometry, dict):
            continue

        coords = geometry.get("coordinates")

        if (
            not isinstance(coords, (list, tuple))
            or len(coords) < 2
        ):
            continue

        # GeoJSON coordinate order is longitude, latitude.
        lon, lat = coords[0], coords[1]

        camera_id = text(
            feature.get("id")
            or props.get("id")
        )

        stream_url = text(props.get("href"))

        if not camera_id or not stream_url:
            continue

        candidates.append({
            "id": camera_id,
            "name": text(
                props.get("title")
                or props.get("view"),
                f"NSW Camera {camera_id}"
            ),
            "city": text(
                props.get("region"),
                "New South Wales"
            ),
            "url": stream_url,
            "lat": lat,
            "lon": lon,
        })

    log(
        f"Transport for NSW: "
        f"{len(candidates)} camera candidates received"
    )

    def validate(candidate):
        return make_camera(
            source="nsw",
            camera_id=candidate["id"],
            name=candidate["name"],
            country="Australia",
            city=candidate["city"],
            category="Traffic",
            url=candidate["url"],
            lat=candidate["lat"],
            lon=candidate["lon"],
            source_url=SOURCE_URL,
            declared="IMAGE",
            interval=1,
        )

    cameras = run_parallel(
        candidates,
        validate,
        max_workers=MAX_WORKERS,
    )

    cameras = [
        camera
        for camera in cameras
        if camera is not None
    ]

    log(
        f"Transport for NSW: "
        f"{len(cameras)} cameras validated "
        f"from {len(candidates)} candidates"
    )

    return cameras


def main():
    try:
        cameras = collect_nsw()

        publish_sources({
            "nsw": cameras,
        })

        return 0

    except Exception as exc:
        log(
            "Transport for NSW collection failed; "
            f"previous records preserved: {exc}"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
