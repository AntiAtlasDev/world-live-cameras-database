
#!/usr/bin/env python3
"""Collect verified Madrid Calle 30 traffic cameras."""

import hashlib
import logging
import math
import re
import time
import xml.etree.ElementTree as ET

from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, urlunparse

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

TIMEOUT = 45
MAX_ATTEMPTS = 4
RETRY_BASE_DELAY = 5

IMAGE_WORKERS = 12
IMAGE_READ_SIZE = 65536
MIN_REPLACEMENT_RATIO = 0.50

USER_AGENT = "WorldLiveCamerasDatabase/1.4"

ALLOWED_IMAGE_HOSTS = {
    "mc30.es",
    "www.mc30.es",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [MADRID-M30] %(levelname)s: %(message)s",
)

log = logging.getLogger("madrid_m30")


def local_name(tag):
    """Normalize an XML tag, including namespace-qualified tags."""
    return tag.rsplit("}", 1)[-1].split(":")[-1].lower()


def normalize_text(value):
    if value is None:
        return ""

    return re.sub(r"\s+", " ", str(value)).strip()


def get_text(element, *tags):
    """Find the first non-empty matching descendant element."""
    wanted = {
        str(tag).lower()
        for tag in tags
    }

    for node in element.iter():
        if local_name(node.tag) not in wanted:
            continue

        value = normalize_text(node.text)

        if value:
            return value

        for attribute_value in node.attrib.values():
            value = normalize_text(attribute_value)

            if value:
                return value

    return ""


def find_descendant(element, *tags):
    """Find a descendant element by its local tag name."""
    wanted = {
        str(tag).lower()
        for tag in tags
    }

    for node in element.iter():
        if node is element:
            continue

        if local_name(node.tag) in wanted:
            return node

    return None


def normalize_image_url(url):
    """
    Normalize official Madrid image URLs.

    The XML supplies URLs without a scheme, for example:
    www.mc30.es/xml-data/imagenes_camaras/camera.jpg
    """
    value = normalize_text(url)

    if not value:
        return ""

    if value.startswith("//"):
        value = "https:" + value

    elif value.lower().startswith("www.mc30.es/"):
        value = "https://" + value

    elif value.lower().startswith("mc30.es/"):
        value = "https://" + value

    try:
        parsed = urlparse(value)

        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return ""

        hostname = parsed.hostname.lower()

        if hostname not in ALLOWED_IMAGE_HOSTS:
            return ""

        if not parsed.path.lower().endswith((".jpg", ".jpeg")):
            return ""

        normalized = urlunparse(parsed._replace(
            scheme="https",
            netloc=hostname,
        ))

        return normalized

    except Exception:
        return ""


def valid_image_url(url):
    try:
        normalized = normalize_image_url(url)

        if not normalized:
            return False

        return is_public_https(normalized)

    except Exception:
        return False


def make_camera_id(name, image_url):
    """
    Generate a stable camera ID.

    The URL hash prevents collisions when different cameras
    have identical display names.
    """
    safe_name = re.sub(
        r"[^A-Za-z0-9_-]+",
        "_",
        name.strip(),
    ).strip("_")[:55]

    if not safe_name:
        safe_name = "camera"

    url_hash = hashlib.sha256(
        image_url.strip().encode("utf-8")
    ).hexdigest()[:12]

    return PREFIX + safe_name + "_" + url_hash


def fetch_catalog():
    """Download the official XML catalog with retries."""
    log.info("Downloading official Madrid XML catalog")

    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            body, headers, final_url = fetch(
                CATALOG_URL,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/xml,text/xml,*/*",
                    "Cache-Control": "no-cache",
                    "Connection": "close",
                },
                limit=10 * 1024 * 1024,
                timeout=TIMEOUT,
            )

            parsed_final_url = urlparse(final_url)

            if (
                parsed_final_url.scheme.lower() != "https"
                or not parsed_final_url.hostname
                or parsed_final_url.hostname.lower() not in ALLOWED_IMAGE_HOSTS
            ):
                raise RuntimeError(
                    "Unexpected catalog redirect: {}".format(
                        final_url
                    )
                )

            content_type = str(
                headers.get("Content-Type", "")
            ).lower()

            if "html" in content_type:
                raise RuntimeError(
                    "Catalog returned HTML instead of XML"
                )

            if not body or not body.lstrip().startswith(b"<"):
                raise RuntimeError(
                    "Catalog response is empty or not XML"
                )

            try:
                root = ET.fromstring(body)
            except ET.ParseError as exc:
                raise RuntimeError(
                    "Invalid Madrid XML: {}".format(exc)
                ) from exc

            log.info(
                "Madrid catalog downloaded: %d bytes; content-type=%s",
                len(body),
                content_type or "unknown",
            )

            log.info(
                "XML root element: %s",
                local_name(root.tag),
            )

            return root

        except Exception as exc:
            last_error = exc

            log.warning(
                "Catalog attempt %d/%d failed: %s",
                attempt,
                MAX_ATTEMPTS,
                str(exc)[:200],
            )

            if attempt < MAX_ATTEMPTS:
                delay = min(
                    RETRY_BASE_DELAY * (2 ** (attempt - 1)),
                    30,
                )

                log.info(
                    "Retrying Madrid catalog in %d seconds",
                    delay,
                )

                time.sleep(delay)

    raise RuntimeError(
        "Madrid catalog download failed after {} attempts: {}".format(
            MAX_ATTEMPTS,
            str(last_error)[:250],
        )
    )


def parse_coordinates(element):
    """Extract and validate camera coordinates."""
    position = find_descendant(
        element,
        "Posicion",
        "Position",
    )

    coordinate_root = position if position is not None else element

    latitude_text = get_text(
        coordinate_root,
        "Latitud",
        "Latitude",
    )

    longitude_text = get_text(
        coordinate_root,
        "Longitud",
        "Longitude",
    )

    try:
        latitude = float(
            latitude_text.replace(",", ".")
        )

        longitude = float(
            longitude_text.replace(",", ".")
        )

    except (TypeError, ValueError):
        return None, None

    if not (
        math.isfinite(latitude)
        and math.isfinite(longitude)
    ):
        return None, None

    if not (
        40.0 <= latitude <= 40.8
        and -4.2 <= longitude <= -3.2
    ):
        return None, None

    return latitude, longitude


def parse_catalog(root):
    """Parse camera records from the official Madrid XML."""
    cameras = []
    seen_urls = set()
    seen_ids = set()

    camera_elements = [
        element
        for element in root.iter()
        if local_name(element.tag) == "camara"
    ]

    log.info(
        "XML camera elements found: %d",
        len(camera_elements),
    )

    if not camera_elements:
        root_children = [
            local_name(child.tag)
            for child in list(root)[:20]
        ]

        log.warning(
            "No Camara elements found. Root tag: %s; "
            "first child tags: %s",
            local_name(root.tag),
            root_children,
        )

        return cameras

    missing_coordinates = 0
    missing_names = 0
    missing_urls = 0
    invalid_urls = 0
    duplicate_urls = 0

    for element in camera_elements:
        latitude, longitude = parse_coordinates(element)

        if latitude is None or longitude is None:
            missing_coordinates += 1
            continue

        name = get_text(
            element,
            "Nombre",
            "Name",
            "Descripcion",
            "DescripcionCamara",
        )

        if not name:
            missing_names += 1
            continue

        image_url = get_text(
            element,
            "URL",
            "ImageUrl",
            "StillImageUrl",
        )

        if not image_url:
            missing_urls += 1
            continue

        image_url = normalize_image_url(image_url)

        if not image_url or not valid_image_url(image_url):
            invalid_urls += 1
            continue

        normalized_url = image_url.rstrip("/").lower()

        if normalized_url in seen_urls:
            duplicate_urls += 1
            continue

        camera_id = make_camera_id(
            name,
            image_url,
        )

        if camera_id in seen_ids:
            log.warning(
                "Duplicate generated camera ID: %s",
                camera_id,
            )
            continue

        seen_urls.add(normalized_url)
        seen_ids.add(camera_id)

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

    log.info(
        "Madrid parsing summary: total=%d, valid=%d, "
        "missing_coordinates=%d, missing_names=%d, "
        "missing_urls=%d, invalid_urls=%d, "
        "duplicate_urls=%d",
        len(camera_elements),
        len(cameras),
        missing_coordinates,
        missing_names,
        missing_urls,
        invalid_urls,
        duplicate_urls,
    )

    return cameras


def verify_image(camera):
    """Verify that the endpoint returns actual image data."""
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

        if (
            "text/html" in content_type
            or "application/json" in content_type
        ):
            return None

        if (
            content_type
            and not content_type.startswith("image/")
            and "octet-stream" not in content_type
        ):
            return None

        if not image_magic(body):
            return None

        return camera

    except Exception as exc:
        log.debug(
            "Image probe failed for %s: %s",
            camera["id"],
            str(exc)[:150],
        )

        return None


def main():
    log.info("Starting Madrid Calle 30 collection")

    root = fetch_catalog()

    candidates = parse_catalog(root)

    log.info(
        "Camera records with valid coordinates and image URLs: %d",
        len(candidates),
    )

    if not candidates:
        raise RuntimeError(
            "No valid Madrid camera candidates found. "
            "Check the XML parsing summary above."
        )

    with ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:

        results = list(
            executor.map(
                verify_image,
                candidates,
            )
        )

    verified = [
        camera
        for camera in results
        if camera is not None
    ]

    log.info(
        "Verified camera images: %d / %d",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise RuntimeError(
            "No camera image passed validation; "
            "old records preserved"
        )

    result = publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log.info(
        "Madrid Calle 30 collection completed: %s",
        result,
    )


if __name__ == "__main__":
    try:
        main()

    except Exception:
        log.exception(
            "Madrid collection failed; "
            "previous records were preserved"
        )

        raise
