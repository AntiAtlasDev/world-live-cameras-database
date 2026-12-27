
#!/usr/bin/env python3
"""Collect official Hong Kong Transport Department traffic cameras."""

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
MAX_WORKERS = 16
REPLACEMENT_RATIO = 0.50


def local_name(tag):
    return tag.rsplit("}", 1)[-1].lower()


def normalize_key(value):
    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower(),
    )


def read_fields(element):
    result = {}

    # XML attributes.
    for key, value in element.attrib.items():
        result[normalize_key(local_name(key))] = text(value)

    # Direct child elements.
    for child in element:
        key = normalize_key(local_name(child.tag))

        if child.text and text(child.text):
            result[key] = text(child.text)

    return result


def field(fields, *names):
    for name in names:
        value = fields.get(normalize_key(name))

        if value:
            return value

    return ""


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

    if supplied_url:
        parsed = urlparse(text(supplied_url))

        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != IMAGE_HOST
            or parsed.query
            or parsed.fragment
            or parsed.path.strip("/").lower()
            != (key + ".jpg").lower()
        ):
            return None

        return text(supplied_url)

    # Official camera image host and key-based image path.
    return "https://{}/{}.JPG".format(
        IMAGE_HOST,
        key,
    )


def parse_catalog(xml_data):
    root = ET.fromstring(xml_data)

    records = []
    seen = set()

    for element in root.iter():
        fields = read_fields(element)

        key = field(
            fields,
            "key",
            "camera_key",
            "camera_id",
        )

        if not key:
            continue

        latitude = as_float(
            field(
                fields,
                "latitude",
                "lat",
            )
        )

        longitude = as_float(
            field(
                fields,
                "longitude",
                "lon",
                "lng",
            )
        )

        if not valid_hong_kong_point(
            latitude,
            longitude,
        ):
            continue

        supplied_url = field(
            fields,
            "url",
            "image_url",
            "image",
        )

        image_url = camera_image_url(
            key,
            supplied_url,
        )

        if not image_url:
            continue

        description = field(
            fields,
            "description",
            "name",
            "camera_name",
        )

        district = field(
            fields,
            "district",
        )

        region = field(
            fields,
            "region",
        )

        name = description or "Traffic Camera " + key
        city = district or region or "Hong Kong"

        if key in seen:
            continue

        seen.add(key)

        records.append({
            "id": key,
            "name": name,
            "city": city,
            "url": image_url,
            "lat": latitude,
            "lon": longitude,
        })

    return records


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
    log("Downloading Hong Kong official camera catalog")

    body, _, _ = fetch(
        CATALOG_URL,
        headers={
            "Accept": "application/xml,text/xml,*/*",
        },
        limit=8 * 1024 * 1024,
        timeout=60,
    )

    records = parse_catalog(body)

    log(
        "Hong Kong: catalog records with valid coordinates: "
        + str(len(records))
    )

    if not records:
        raise RuntimeError(
            "Hong Kong catalog contains no usable camera records; "
            "XML structure or field names need inspection"
        )

    if len(records) < MIN_CAMERAS:
        raise RuntimeError(
            "Hong Kong returned only {} usable records".format(
                len(records)
            )
        )

    cameras = run_parallel(
        records,
        collect_one,
        max_workers=MAX_WORKERS,
    )

    log(
        "Hong Kong: verified images: {} / {}".format(
            len(cameras),
            len(records),
        )
    )

    if len(cameras) < MIN_CAMERAS:
        raise RuntimeError(
            "Too few verified Hong Kong cameras; "
            "previous records preserved"
        )

    result = publish_sources(
        {SOURCE: cameras},
        replacement_ratios={
            SOURCE: REPLACEMENT_RATIO,
        },
    )

    log(
        "Hong Kong collection completed; database contains {} cameras".format(
            result["cameraCount"]
        )
    )


if __name__ == "__main__":
    main()
