
#!/usr/bin/env python3
"""Collect verified Caltrans road cameras from all 12 California districts."""

import concurrent.futures
import logging
import sys

from camera_common import (
    fetch_json,
    make_camera,
    publish_sources,
)

SOURCE_URL = (
    "https://cwwp2.dot.ca.gov/documentation/cctv/cctv.htm"
)

API_URL = (
    "https://cwwp2.dot.ca.gov/data/d{district}/cctv/"
    "cctvStatusD{district:02d}.json"
)

DISTRICTS = range(1, 13)
WORKERS = 24

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

log = logging.getLogger("collect_caltrans")


def get_camera_image_url(camera):
    """Return the best available Caltrans camera image or stream URL."""

    image_data = camera.get("imageData") or {}
    static_data = camera.get("static") or {}

    if not isinstance(image_data, dict):
        image_data = {}

    if not isinstance(static_data, dict):
        static_data = {}

    nested_static = image_data.get("static") or {}

    if not isinstance(nested_static, dict):
        nested_static = {}

    candidates = [
        static_data.get("currentImageURL"),
        nested_static.get("currentImageURL"),
        image_data.get("streamingVideoURL"),
        camera.get("streamingVideoURL"),
    ]

    for url in candidates:
        if isinstance(url, str) and url.strip():
            return url.strip()

    return None


def parse_district(district, response):
    """Extract camera candidates from one district response."""

    if not isinstance(response, dict):
        raise ValueError(
            f"District {district}: invalid JSON response"
        )

    rows = response.get("data")

    if not isinstance(rows, list):
        raise ValueError(
            f"District {district}: missing data list"
        )

    candidates = []

    for row in rows:
        if not isinstance(row, dict):
            continue

        camera = row.get("cctv")

        if not isinstance(camera, dict):
            continue

        location = camera.get("location") or {}

        if not isinstance(location, dict):
            continue

        try:
            latitude = float(location.get("latitude"))
            longitude = float(location.get("longitude"))
        except (TypeError, ValueError):
            continue

        if not (-90 <= latitude <= 90):
            continue

        if not (-180 <= longitude <= 180):
            continue

        camera_id = (
            camera.get("index")
            or camera.get("cctvId")
            or camera.get("id")
        )

        if camera_id is None:
            continue

        image_url = get_camera_image_url(camera)

        if not image_url:
            continue

        name = (
            camera.get("locationName")
            or camera.get("nearbyPlace")
            or f"Caltrans Camera {camera_id}"
        )

        candidates.append({
            "camera_id": f"d{district}_{camera_id}",
            "name": str(name),
            "latitude": latitude,
            "longitude": longitude,
            "image_url": image_url,
            "district": district,
        })

    return candidates


def collect_district_metadata():
    """
    Fetch metadata for all districts.

    Any district request failure aborts the collection to protect
    the existing complete Caltrans catalog.
    """

    all_candidates = []

    for district in DISTRICTS:
        url = API_URL.format(
            district=district,
        )

        log.info(
            "Fetching Caltrans district %02d metadata",
            district,
        )

        response = fetch_json(url)

        candidates = parse_district(
            district,
            response,
        )

        log.info(
            "District %02d: found %d camera candidates",
            district,
            len(candidates),
        )

        all_candidates.extend(candidates)

    if not all_candidates:
        raise ValueError(
            "No Caltrans camera candidates found; "
            "existing records will be preserved"
        )

    return all_candidates


def validate_candidate(candidate):
    """Build and validate one Caltrans camera record."""

    return make_camera(
        source="caltrans",
        camera_id=candidate["camera_id"],
        name=candidate["name"],
        country="United States",
        city=f"California District {candidate['district']}",
        latitude=candidate["latitude"],
        longitude=candidate["longitude"],
        category="Traffic",
        stream_url=candidate["image_url"],
        source_url=SOURCE_URL,
        interval=5,
    )


def validate_cameras(candidates):
    """Validate camera images concurrently."""

    verified = []

    log.info(
        "Validating %d Caltrans cameras with %d workers",
        len(candidates),
        WORKERS,
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=WORKERS
    ) as executor:

        futures = [
            executor.submit(
                validate_candidate,
                candidate,
            )
            for candidate in candidates
        ]

        for future in concurrent.futures.as_completed(futures):
            try:
                camera = future.result()

                if camera:
                    verified.append(camera)

            except Exception as exc:
                log.warning(
                    "Caltrans camera validation error: %s",
                    exc,
                )

    log.info(
        "Caltrans validation completed: %d/%d cameras accepted",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise ValueError(
            "No Caltrans cameras passed validation; "
            "existing records will be preserved"
        )

    return verified


def main():
    try:
        candidates = collect_district_metadata()

        cameras = validate_cameras(candidates)

        publish_sources(
            {"caltrans": cameras},
            replacement_ratios={
                "caltrans": 0.50,
            },
        )

        log.info(
            "Successfully published %d Caltrans cameras",
            len(cameras),
        )

        return 0

    except Exception:
        log.exception(
            "Caltrans collection failed; "
            "existing Caltrans records were preserved"
        )

        return 1


if __name__ == "__main__":
    sys.exit(main())
