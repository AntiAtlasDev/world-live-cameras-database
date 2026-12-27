
#!/usr/bin/env python3
"""Collect and validate official Ontario 511 traffic cameras."""

import os
from urllib.parse import quote

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    text,
    run_parallel
)


API_URL = "https://511on.ca/api/v2/get/cameras"
SOURCE_URL = "https://511on.ca/developers/doc"

IMAGE_WORKERS = 20

SOURCE = "ontario"


def collect_ontario():
    key = os.getenv("ONTARIO_API_KEY", "").strip()

    if not key:
        raise RuntimeError(
            "ONTARIO_API_KEY secret is missing"
        )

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

        view = next(
            (
                item for item in views
                if (
                    isinstance(item, dict)
                    and text(item.get("Url")).startswith("https://")
                    and text(
                        item.get("Status"),
                        "enabled"
                    ).lower() not in (
                        "disabled",
                        "offline"
                    )
                )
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
            "name": (
                camera.get("Location")
                or camera.get("Roadway")
                or f"Ontario Camera {camera_id}"
            ),
            "city": camera.get("Roadway") or "Ontario",
            "url": view.get("Url"),
            "lat": camera.get("Latitude"),
            "lon": camera.get("Longitude")
        })

    log(
        f"Ontario 511: {len(candidates)} camera candidates; "
        f"validating with {IMAGE_WORKERS} workers"
    )

    def validate(candidate):
        return make_camera(
            SOURCE,
            candidate["id"],
            candidate["name"],
            "Canada",
            candidate["city"],
            "Traffic",
            candidate["url"],
            candidate["lat"],
            candidate["lon"],
            SOURCE_URL,
            declared="IMAGE",
            interval=2,
            allow_403=True
        )

    result = run_parallel(
        candidates,
        validate,
        max_workers=IMAGE_WORKERS
    )

    unverified = sum(
        1
        for camera in result
        if camera.get("validationStatus") == "unverified_403"
    )

    verified = len(result) - unverified

    log(
        f"Ontario 511: {verified} verified; "
        f"{unverified} retained but unverified after HTTP 403; "
        f"{len(result)} total accepted"
    )

    return result


def main():
    try:
        cameras = collect_ontario()

        publish_sources({
            SOURCE: cameras
        })

        return 0

    except Exception as exc:
        log(
            "Ontario collection failed; "
            f"previous records preserved: {exc}"
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
