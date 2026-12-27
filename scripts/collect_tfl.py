
#!/usr/bin/env python3
"""Collect and validate official Transport for London JamCam cameras."""

import os
from urllib.parse import quote

from camera_common import (
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text
)


API_URL = "https://api.tfl.gov.uk/Place/Type/JamCam"
SOURCE_URL = "https://api.tfl.gov.uk/"

IMAGE_WORKERS = 20
SOURCE = "tfl"


def collect_tfl():
    url = API_URL

    key = os.getenv("TFL_APP_KEY", "").strip()

    if key:
        url += "?app_key=" + quote(key)

    payload = fetch_json(url)

    if not isinstance(payload, list):
        raise ValueError(
            "Unexpected TfL response format"
        )

    candidates = []

    for camera in payload:
        if not isinstance(camera, dict):
            continue

        properties = {}

        for prop in camera.get("additionalProperties") or []:
            if isinstance(prop, dict):
                properties[
                    text(prop.get("key")).lower()
                ] = prop.get("value")

        image_url = text(properties.get("imageurl"))
        video_url = text(properties.get("videourl"))

        stream = (
            image_url
            if image_url.startswith("https://")
            else video_url
        )

        if not stream:
            continue

        camera_id = text(camera.get("id"))

        if not camera_id:
            continue

        candidates.append({
            "id": camera_id,
            "name": camera.get("commonName"),
            "url": stream,
            "lat": camera.get("lat"),
            "lon": camera.get("lon"),
            "declared": (
                "IMAGE"
                if stream == image_url
                else ""
            )
        })

    log(
        f"TfL: {len(candidates)} camera candidates; "
        f"validating with {IMAGE_WORKERS} workers"
    )

    def validate(candidate):
        return make_camera(
            SOURCE,
            candidate["id"],
            candidate["name"],
            "United Kingdom",
            "London",
            "Traffic",
            candidate["url"],
            candidate["lat"],
            candidate["lon"],
            SOURCE_URL,
            declared=candidate["declared"],
            interval=3
        )

    result = run_parallel(
        candidates,
        validate,
        max_workers=IMAGE_WORKERS
    )

    log(
        f"TfL JamCams: {len(result)} validated "
        f"from {len(candidates)} candidates"
    )

    return result


def main():
    try:
        cameras = collect_tfl()

        publish_sources({
            SOURCE: cameras
        })

        return 0

    except Exception as exc:
        log(
            "TfL collection failed; "
            f"previous records preserved: {exc}"
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
