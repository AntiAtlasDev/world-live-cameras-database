
#!/usr/bin/env python3
"""Collect public Polish road cameras from ZDW Krakow."""

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import re

from camera_common import (
    log,
    text,
    as_float,
    valid_point,
    fetch_json,
    make_camera,
    run_parallel,
    publish_sources,
)


SOURCE = "poland"

CATALOG_URL = (
    "https://app.qoe.agh.edu.pl/public/kamery/catalog.json"
)

SOURCE_URL = (
    "https://www.zdw.krakow.pl/kamery-na-drogach/"
)

PROVIDER = "Zarząd Dróg Wojewódzkich w Krakowie"

IMAGE_PREFIX = (
    "https://www.zdw.krakow.pl/kamery/swarco/"
)

MAX_WORKERS = 16
MIN_REPLACEMENT_RATIO = 0.50
IMAGE_INTERVAL = 1


def safe_id(value):
    value = text(value).lower()

    value = re.sub(
        r"[^a-z0-9_.-]+",
        "_",
        value
    ).strip("_")

    return value


def extract_city(name):
    name = text(name)

    if " - " in name:
        return name.split(" - ", 1)[0].strip()

    return "Małopolskie"


def parse_candidate(item):
    """Convert one verified ZDW periodic image into a candidate."""

    if not isinstance(item, dict):
        return None

    if text(item.get("provider")) != PROVIDER:
        return None

    if item.get("periodic_snapshot") is not True:
        return None

    if text(item.get("snapshot_kind")) != "periodic-image":
        return None

    camera_id = safe_id(item.get("id"))
    name = text(item.get("name"))
    image_url = text(item.get("snapshot"))

    location = item.get("location")

    if (
        not camera_id
        or not name
        or not image_url
        or not isinstance(location, (list, tuple))
        or len(location) < 2
    ):
        return None

    parsed = urlparse(image_url)

    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != "www.zdw.krakow.pl"
        or not parsed.path.startswith("/kamery/swarco/")
    ):
        return None

    lat = as_float(location[0])
    lon = as_float(location[1])

    if not valid_point(lat, lon):
        return None

    return {
        "id": camera_id,
        "name": name,
        "city": extract_city(name),
        "url": image_url,
        "lat": lat,
        "lon": lon,
    }


def collect_catalog():
    log("Poland: downloading public camera catalog")

    payload = fetch_json(CATALOG_URL)

    if not isinstance(payload, list):
        raise ValueError(
            "Poland: camera catalog returned invalid data"
        )

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for item in payload:
        camera = parse_candidate(item)

        if not camera:
            continue

        camera_id = camera["id"]
        image_url = camera["url"].lower()

        if camera_id in seen_ids or image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)

        candidates.append(camera)

    log(
        f"Poland: found {len(candidates)} unique "
        "ZDW road camera images"
    )

    return candidates


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Poland",
        city=item["city"],
        category="Traffic",
        url=item["url"],
        lat=item["lat"],
        lon=item["lon"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def collect_cameras():
    candidates = collect_catalog()

    if not candidates:
        raise RuntimeError(
            "Poland: no eligible ZDW camera candidates found"
        )

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    if not cameras:
        raise RuntimeError(
            "Poland: no working camera images were validated"
        )

    log(
        f"Poland: validated {len(cameras)} "
        f"working images from {len(candidates)} candidates"
    )

    return cameras


def main():
    try:
        cameras = collect_cameras()

        result = publish_sources(
            {"poland": cameras},
            replacement_ratios={
                "poland": MIN_REPLACEMENT_RATIO
            },
        )

        log(
            "Poland: publishing completed; "
            f"database contains {result['cameraCount']} cameras"
        )

        return 0

    except Exception as exc:
        log(
            "Poland: collection failed; "
            f"previous records preserved: {str(exc)[:300]}"
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
