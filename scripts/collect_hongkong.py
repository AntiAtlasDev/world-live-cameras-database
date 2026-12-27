
#!/usr/bin/env python3

import re
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

from camera_common import (
    fetch,
    make_camera,
    run_parallel,
    publish_sources,
    text,
    as_float,
    valid_point,
    log,
)


SOURCE = "hong_kong"

CATALOG_URL = (
    "https://static.data.gov.hk/td/"
    "traffic-snapshot-images/code/"
    "Traffic_Camera_Locations_En.xml"
)

SOURCE_URL = (
    "https://data.gov.hk/en-data/dataset/"
    "hk-td-tis_2-traffic-snapshot-images"
)

IMAGE_HOST = "tdcctv.data.one.gov.hk"

MIN_CAMERAS = 10
MAX_WORKERS = 24
REPLACEMENT_RATIO = 0.50


def local_name(tag):
    return tag.rsplit("}", 1)[-1].lower()


def read_fields(element):
    result = {}

    for child in element:
        result[local_name(child.tag)] = text(child.text)

    return result


def valid_hong_kong_point(lat, lon):
    return (
        valid_point(lat, lon)
        and 22.10 <= lat <= 22.60
        and 113.80 <= lon <= 114.50
    )


def camera_image_url(key, supplied_url):
    key = text(key)

    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return None

    expected_path = f"/{key}.jpg"

    if supplied_url:
        parsed = urlparse(supplied_url)

        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != IMAGE_HOST
            or parsed.path.lower() != expected_path
            or parsed.query
            or parsed.fragment
        ):
            return None

        return supplied_url

    return f"https://{IMAGE_HOST}/{key}.JPG"


def parse_catalog(xml_data):
    root = ET.fromstring(xml_data)
    records = []

    for element in root.iter():
        if local_name(element.tag) != "image":
            continue

        fields = read_fields(element)

        key = fields.get("key", "")
        description = fields.get("description", "")
        district = fields.get("district", "")
        region = fields.get("region", "")

        lat = as_float(fields.get("latitude"))
        lon = as_float(fields.get("longitude"))

        if not key or not valid_hong_kong_point(lat, lon):
            continue

        image_url = camera_image_url(
            key,
            fields.get("url", "")
        )

        if not image_url:
            continue

        name = description or f"Traffic Camera {key}"

        city = district or region or "Hong Kong"

        records.append({
            "id": key,
            "name": name,
            "city": city,
            "url": image_url,
            "lat": lat,
            "lon": lon,
        })

    unique = {}

    for item in records:
        unique[item["id"]] = item

    return list(unique.values())


def collect_one(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Hong Kong",
        city=item["city"],
        category="Road",
        url=item["url"],
        lat=item["lat"],
        lon=item["lon"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=2,
    )


def main():
    log("Downloading Hong Kong camera catalog...")

    body, _, _ = fetch(
        CATALOG_URL,
        headers={
            "Accept": "application/xml,text/xml,*/*"
        },
        timeout=45,
    )

    records = parse_catalog(body)

    log(f"Catalog cameras with valid coordinates: {len(records)}")

    if len(records) < MIN_CAMERAS:
        raise RuntimeError(
            f"Catalog returned only {len(records)} usable records"
        )

    cameras = run_parallel(
        records,
        collect_one,
        max_workers=MAX_WORKERS,
    )

    log(
        f"Verified Hong Kong camera images: "
        f"{len(cameras)} / {len(records)}"
    )

    if len(cameras) < MIN_CAMERAS:
        raise RuntimeError(
            "Too few verified Hong Kong cameras; "
            "previous database records will be preserved"
        )

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={
            SOURCE: REPLACEMENT_RATIO
        },
    )


if __name__ == "__main__":
    main()
