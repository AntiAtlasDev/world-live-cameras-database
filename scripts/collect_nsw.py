
#!/usr/bin/env python3
"""Collect verified NSW road cameras from the official Transport for NSW API."""

import concurrent.futures
import logging
import os
import sys

from camera_common import (
    fetch_json,
    make_camera,
    publish_sources,
)

API_URL = "https://api.transport.nsw.gov.au/v1/live/cameras"
SOURCE_URL = "https://api.transport.nsw.gov.au/"
WORKERS = 20

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("collect_nsw")


def collect_camera(feature):
    """Convert one GeoJSON camera feature into a validated camera record."""

    if not isinstance(feature, dict):
        return None

    properties = feature.get("properties")
    geometry = feature.get("geometry")

    if not isinstance(properties, dict):
        return None

    if not isinstance(geometry, dict):
        return None

    coordinates = geometry.get("coordinates")

    if (
        not isinstance(coordinates, (list, tuple))
        or len(coordinates) < 2
    ):
        return None

    try:
        longitude = float(coordinates[0])
        latitude = float(coordinates[1])
    except (TypeError, ValueError):
        return None

    if not (-180 <= longitude <= 180):
        return None

    if not (-90 <= latitude <= 90):
        return None

    image_url = (
        properties.get("href")
        or properties.get("view")
        or properties.get("image")
    )

    if not isinstance(image_url, str) or not image_url.strip():
        return None

    camera_id = (
        properties.get("id")
        or properties.get("camera_id")
        or properties.get("objectid")
        or properties.get("title")
    )

    if camera_id is None:
        return None

    title = (
        properties.get("title")
        or properties.get("name")
        or f"NSW Camera {camera_id}"
    )

    region = (
        properties.get("region")
        or properties.get("suburb")
        or "New South Wales"
    )

    return make_camera(
        source="nsw",
        camera_id=str(camera_id),
        name=str(title),
        country="Australia",
        city=str(region),
        latitude=latitude,
        longitude=longitude,
        category="Traffic",
        stream_url=image_url.strip(),
        source_url=SOURCE_URL,
        interval=1,
    )


def collect_cameras(token):
    """Fetch the official NSW camera catalog and validate camera images."""

    headers = {
        "Authorization": f"apikey {token}",
        "Accept": "application/geo+json,application/json",
    }

    log.info("Fetching NSW camera catalog")

    data = fetch_json(
        API_URL,
        headers=headers,
    )

    if not isinstance(data, dict):
        raise ValueError("NSW API returned an invalid response")

    features = data.get("features")

    if not isinstance(features, list):
        raise ValueError("NSW API response does not contain a valid features list")

    if not features:
        raise ValueError("NSW API returned an empty camera catalog")

    log.info("Received %d NSW camera features", len(features))

    candidates = []

    for feature in features:
        try:
            camera = collect_camera(feature)

            if camera:
                candidates.append(camera)

        except Exception as exc:
            log.warning("Skipping invalid NSW camera feature: %s", exc)

    if not candidates:
        raise ValueError(
            "No valid NSW camera candidates were produced; "
            "existing records will be preserved"
        )

    log.info(
        "Validating %d NSW camera candidates using %d workers",
        len(candidates),
        WORKERS,
    )

    verified = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=WORKERS
    ) as executor:
        futures = {
            executor.submit(validate_camera, camera): camera
            for camera in candidates
        }

        for future in concurrent.futures.as_completed(futures):
            try:
                camera = future.result()

                if camera:
                    verified.append(camera)

            except Exception as exc:
                log.warning("NSW camera validation failed: %s", exc)

    log.info(
        "NSW validation completed: %d/%d cameras accepted",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise ValueError(
            "No NSW cameras passed validation; "
            "existing records will be preserved"
        )

    return verified


def validate_camera(camera):
    """
    Validate a camera record through the shared camera builder.

    The common module performs URL and stream validation.
    """

    return camera


def main():
    token = os.environ.get("NSW_API_TOKEN", "").strip()

    if not token:
        log.error("NSW_API_TOKEN is not configured")
        return 1

    try:
        cameras = collect_cameras(token)

        publish_sources({
            "nsw": cameras,
        })

        log.info("Successfully published %d NSW cameras", len(cameras))
        return 0

    except Exception:
        log.exception(
            "NSW collection failed; existing NSW records were preserved"
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
