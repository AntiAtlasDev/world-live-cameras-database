
#!/usr/bin/env python3
"""Collect verified Madrid Calle 30 traffic cameras."""

import logging
import re
import xml.etree.ElementTree as ET

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from camera_common import (
    fetch,
    image_magic,
    is_public_https,
    publish_sources,
)

CATALOG_URL = "https://mc30.es/xml-data/camaras.xml"

SOURCE = "madrid_m30"
PREFIX = "es_madrid_m30_"
ATTRIBUTION = "Madrid Calle 30, S.A. / Ayuntamiento de Madrid"

TIMEOUT = 20
IMAGE_WORKERS = 12
IMAGE_READ_SIZE = 65536
MIN_REPLACEMENT_RATIO = 0.50

USER_AGENT = "WorldLiveCamerasDatabase/1.3"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [MADRID-M30] %(levelname)s: %(message)s",
)
log = logging.getLogger("madrid_m30")


def local_name(tag):
    return tag.rsplit("}", 1)[-1].split(":")[-1].lower()


def get_text(element, tag):
    wanted = tag.lower()

    for node in element.iter():
        if local_name(node.tag) == wanted and node.text:
            value = re.sub(r"\s+", " ", node.text).strip()
            if value:
                return value

    return ""


def valid_image_url(url):
    try:
        parsed = urlparse(url)

        return (
            parsed.scheme.lower() == "https"
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and is_public_https(url)
        )
    except Exception:
        return False


def fetch_catalog():
    log.info("Downloading official Madrid XML catalog")

    body, headers, final_url = fetch(
        CATALOG_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/xml,text/xml,*/*",
            "Cache-Control": "no-cache",
        },
        timeout=TIMEOUT,
    )

    if not final_url.startswith("https://mc30.es/"):
        raise RuntimeError("Unexpected catalog redirect")

    content_type = str(
        headers.get("Content-Type", "")
    ).lower()

    if "html" in content_type:
        raise RuntimeError("Catalog returned HTML instead of XML")

    if not body.lstrip().startswith(b"<"):
        raise RuntimeError("Catalog response is not XML")

    return ET.fromstring(body)


def parse_catalog(root):
    cameras = []
    seen = set()

    for element in root.iter():
        if local_name(element.tag) != "camara":
            continue

        position = None

        for child in element:
            if local_name(child.tag) == "posicion":
                position = child
                break

        if position is None:
            continue

        latitude_text = get_text(position, "Latitud")
        longitude_text = get_text(position, "Longitud")

        name = get_text(element, "Nombre")
        image_url = get_text(element, "URL")

        try:
            latitude = float(latitude_text)
            longitude = float(longitude_text)
        except (TypeError, ValueError):
            continue

        if not (
            -90 <= latitude <= 90
            and -180 <= longitude <= 180
        ):
            continue

        if not name or not valid_image_url(image_url):
            continue

        identity = (name.lower(), image_url.lower())

        if identity in seen:
            continue

        seen.add(identity)

        safe_name = re.sub(
            r"[^A-Za-z0-9_-]+",
            "_",
            name.strip()
        ).strip("_")[:65]

        if not safe_name:
            continue

        camera_id = PREFIX + safe_name

        cameras.append({
            "id": camera_id,
            "name": name[:180],
            "country": "Spain",
            "city": "Madrid",
            "category": "Traffic",
            "streamUrl": image_url,
            "latitude": latitude,
            "longitude": longitude,
            "streamType": "IMAGE",
            "attribution": ATTRIBUTION,
            "sourceUrl": CATALOG_URL,
            "imageUpdateIntervalMinutes": 15,
        })

    return cameras


def verify_image(camera):
    url = camera["streamUrl"]

    try:
        body, headers, final_url = fetch(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "image/jpeg,image/*,*/*;q=0.5",
                "Range": "bytes=0-65535",
                "Cache-Control": "no-cache",
            },
            limit=IMAGE_READ_SIZE,
            timeout=TIMEOUT,
        )

        if not valid_image_url(final_url):
            return None

        content_type = str(
            headers.get("Content-Type", "")
        ).lower()

        if "text/html" in content_type:
            return None

        if "application/json" in content_type:
            return None

        if content_type and not content_type.startswith("image/"):
            return None

        if not image_magic(body):
            return None

        return camera

    except Exception as exc:
        log.debug(
            "Image probe failed: %s",
            str(exc)[:150]
        )
        return None


def main():
    log.info("Starting Madrid Calle 30 collection")

    root = fetch_catalog()
    candidates = parse_catalog(root)

    log.info(
        "Camera records with coordinates and image URLs: %d",
        len(candidates)
    )

    if not candidates:
        raise RuntimeError(
            "No valid Madrid camera candidates found"
        )

    with ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:
        results = list(
            executor.map(verify_image, candidates)
        )

    verified = [
        camera for camera in results
        if camera is not None
    ]

    log.info(
        "Verified camera images: %d / %d",
        len(verified),
        len(candidates)
    )

    if not verified:
        raise RuntimeError(
            "No camera image passed validation; old records preserved"
        )

    result = publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO
        },
    )

    log.info("Collection result: %s", result)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Madrid collection failed; previous records were preserved"
        )
        raise
