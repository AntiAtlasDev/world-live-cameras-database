
#!/usr/bin/env python3
"""Collect and validate official Caltrans traffic cameras."""

from camera_common import (
    as_float,
    fetch_json,
    log,
    make_camera,
    publish_sources,
    run_parallel,
    text,
    valid_point,
)

SOURCE_URL = (
    "https://cwwp2.dot.ca.gov/documentation/cctv/cctv.htm"
)

DISTRICTS = range(1, 13)
IMAGE_WORKERS = 24
MIN_REPLACEMENT_RATIO = 0.50


def collect_caltrans():
    """Collect all district metadata, then validate images concurrently."""

    candidates = []
    failed_districts = []

    # Metadata requests must remain sequential.
    for district in DISTRICTS:
        url = (
            "https://cwwp2.dot.ca.gov/data/"
            f"d{district}/cctv/"
            f"cctvStatusD{district:02d}.json"
        )

        try:
            payload = fetch_json(url)

            if not isinstance(payload, dict):
                raise ValueError("Invalid district metadata response")

            rows = payload.get("data")

            if not isinstance(rows, list):
                raise ValueError(
                    "District response has no valid data array"
                )

        except Exception as exc:
            failed_districts.append(district)
            log(
                f"Caltrans district {district}: "
                f"metadata request failed: {str(exc)[:160]}"
            )
            continue

        district_candidates = 0

        for row in rows:
            if not isinstance(row, dict):
                continue

            camera = row.get("cctv")

            if not isinstance(camera, dict):
                continue

            location = camera.get("location") or {}
            image_data = camera.get("imageData") or {}

            if not isinstance(location, dict):
                location = {}

            if not isinstance(image_data, dict):
                image_data = {}

            static_data = camera.get("static") or {}

            if not isinstance(static_data, dict):
                static_data = {}

            nested_static = image_data.get("static") or {}

            if not isinstance(nested_static, dict):
                nested_static = {}

            image_url = (
                static_data.get("currentImageURL")
                or nested_static.get("currentImageURL")
                or image_data.get("streamingVideoURL")
                or camera.get("streamingVideoURL")
            )

            camera_id = text(
                camera.get("index")
                or camera.get("cctvId")
                or camera.get("id")
            )

            image_url = text(image_url)

            if not camera_id or not image_url:
                continue

            lat = as_float(location.get("latitude"))
            lon = as_float(location.get("longitude"))

            if not valid_point(lat, lon):
                continue

            name = text(
                camera.get("locationName")
                or location.get("nearbyPlace"),
                f"Caltrans District {district} Camera {camera_id}"
            )

            city = text(
                location.get("nearbyPlace")
                or location.get("city")
                or location.get("county"),
                f"California District {district}"
            )

            candidates.append({
                "district": district,
                "camera_id": f"d{district}_{camera_id}",
                "name": name,
                "city": city,
                "url": image_url,
                "lat": lat,
                "lon": lon,
            })

            district_candidates += 1

        log(
            f"Caltrans district {district}: "
            f"{district_candidates} candidates queued"
        )

    # Never partially replace the Caltrans catalog.
    if failed_districts:
        failed_text = ", ".join(
            str(value) for value in failed_districts
        )

        raise RuntimeError(
            "Caltrans metadata failed for district(s) "
            + failed_text
            + "; preserving the previous complete Caltrans catalog"
        )

    if not candidates:
        log("Caltrans: no valid camera candidates received")
        return []

    def validate_candidate(candidate):
        camera = make_camera(
            source="caltrans",
            camera_id=candidate["camera_id"],
            name=candidate["name"],
            country="United States",
            city=candidate["city"],
            category="Traffic",
            url=candidate["url"],
            lat=candidate["lat"],
            lon=candidate["lon"],
            source_url=SOURCE_URL,
            declared="IMAGE",
            interval=5,
        )

        return candidate["district"], camera

    validated = run_parallel(
        candidates,
        validate_candidate,
        max_workers=IMAGE_WORKERS,
    )

    result = []
    validated_by_district = {}

    for district, camera in validated:
        if camera is None:
            continue

        result.append(camera)

        validated_by_district[district] = (
            validated_by_district.get(district, 0) + 1
        )

    for district in DISTRICTS:
        log(
            f"Caltrans district {district}: "
            f"{validated_by_district.get(district, 0)} validated"
        )

    log(
        f"Caltrans: {len(result)} images validated from "
        f"{len(candidates)} candidates using "
        f"{IMAGE_WORKERS} workers"
    )

    return result


def main():
    try:
        cameras = collect_caltrans()

        publish_sources(
            {"caltrans": cameras},
            replacement_ratios={
                "caltrans": MIN_REPLACEMENT_RATIO
            },
        )

        return 0

    except Exception as exc:
        log(
            "Caltrans collection failed; "
            f"previous records preserved: {exc}"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
