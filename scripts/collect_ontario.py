
#!/usr/bin/env python3
"""Collect and validate official Ontario 511 traffic cameras."""

import os
from urllib.parse import quote

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
)

API_URL = "https://511on.ca/api/v2/get/cameras"
SOURCE_URL = "https://511on.ca/developers/doc"

MAX_WORKERS = 20


def collect_ontario():
    key = os.getenv("ONTARIO_API_KEY", "").strip()

    if not key:
        raise RuntimeError("ONTARIO_API_KEY secret is missing")

    url = (
        API_URL
        + "?key="
        + quote(key)
        + "&format=json&lang=en"
    )

    payload = fetch_json(url)

    if not isinstance(payload, list):
        raise ValueError(
            "Unexpected Ontario 511 response format"
        )

    candidates = []

    for camera in payload:
        if not isinstance(camera, dict):
            continue

        views = camera.get("Views") or []

        if not isinstance(views, list):
            continue

        view = next(
            (
                item
                for item in views
                if isinstance(item, dict)
                and text(item.get("Url")).startswith("https://")
                and text(
                    item.get("Status"),
                    "enabled"
                ).lower() not in ("disabled", "offline")
            ),
            None
        )

        if not view:
            continue

        camera_id = text(camera.get("Id"))

        if not camera_id:
            continue

        candidates.append({
            "id": camera_id,
            "name": text(
                camera.get("Location")
                or camera.get("Roadway"),
                f"Ontario Camera {camera_id}"
            ),
            "city": text(
                camera.get("Roadway"),
                "Ontario"
            ),
            "url": text(view.get("Url")),
            "latitude": camera.get("Latitude"),
            "longitude": camera.get("Longitude")
        })

    log(
        f"Ontario 511: {len(candidates)} camera candidates received"
    )

    def validate(candidate):
        return make_camera(
            source="ontario",
            camera_id=candidate["id"],
            name=candidate["name"],
            country="Canada",
            city=candidate["city"],
            category="Traffic",
            url=candidate["url"],
            lat=candidate["latitude"],
            lon=candidate["longitude"],
            source_url=SOURCE_URL,
            declared="IMAGE",
            interval=2,
            allow_403=True
        )

    cameras = run_parallel(
        candidates,
        validate,
        max_workers=MAX_WORKERS
    )

    cameras = [
        camera for camera in cameras
        if camera is not None
    ]

    unverified_count = sum(
        1
        for camera in cameras
        if camera.get("validationStatus") == "unverified_403"
    )

    verified_count = len(cameras) - unverified_count

    log(
        f"Ontario 511: {verified_count} verified; "
        f"{unverified_count} retained but unverified after HTTP 403; "
        f"{len(cameras)} total accepted"
    )

    return cameras


def main():
    try:
        cameras = collect_ontario()

        publish_sources({
            "ontario": cameras
        })

        return 0

    except Exception as exc:
        log(
            f"Ontario collection failed; "
            f"previous records preserved: {exc}"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
