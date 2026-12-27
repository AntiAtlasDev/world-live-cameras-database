
#!/usr/bin/env python3
"""Collect verified real-time traffic cameras from Vitoria-Gasteiz."""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from camera_common import (
    fetch,
    image_magic,
    is_public_https,
    publish_sources,
)

CATALOG_URL = (
    "https://www.vitoria-gasteiz.org/"
    "c11-01w/cameras?action=list&format=GEOJSON"
)

SOURCE = "vitoria_gasteiz"
PREFIX = "es_vitoria_"
ATTRIBUTION = "Ayuntamiento de Vitoria-Gasteiz"

TIMEOUT = 20
IMAGE_WORKERS = 10
IMAGE_READ_SIZE = 65536
MIN_REPLACEMENT_RATIO = 0.50
USER_AGENT = "WorldLiveCamerasDatabase/1.3"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [VITORIA] %(levelname)s: %(message)s",
)
log = logging.getLogger("vitoria_gasteiz")


def valid_image_url(url):
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()

        return (
            parsed.scheme.lower() == "https"
            and host == "www.vitoria-gasteiz.org"
            and not parsed.username
            and not parsed.password
            and is_public_https(url)
        )
    except Exception:
        return False


def fetch_catalog():
    log.info("Downloading official Vitoria-Gasteiz GeoJSON catalog")

    body, headers, final_url = fetch(
        CATALOG_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/geo+json,application/json,*/*",
            "Cache-Control": "no-cache",
        },
        timeout=TIMEOUT,
    )

    if not final_url.startswith("https://www.vitoria-gasteiz.org/"):
        raise RuntimeError("Unexpected catalog redirect")

    content_type = str(headers.get("Content-Type", "")).lower()
    if "html" in content_type:
        raise RuntimeError("Catalog returned HTML instead of GeoJSON")

    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Catalog response is not valid JSON") from exc

    if data.get("type") != "FeatureCollection":
        raise RuntimeError("Unexpected GeoJSON structure")

    return data


def parse_catalog(data):
    cameras = []
    seen = set()

    for feature in data.get("features", []):
        if not isinstance(feature, dict):
            continue

        properties = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates") or []

        native_id = str(feature.get("id") or "").strip()
        name = str(properties.get("nombre") or "").strip()
        image_url = str(properties.get("imagen") or "").strip()

        if not native_id or not name or len(coordinates) < 2:
            continue

        communication = str(
            properties.get("commStatusCode") or ""
        ).strip().casefold()

        if communication and communication not in {
            "conectado",
            "connected",
        }:
            continue

        try:
            longitude = float(coordinates[0])
            latitude = float(coordinates[1])
        except (TypeError, ValueError):
            continue

        if not (
            -90 <= latitude <= 90
            and -180 <= longitude <= 180
        ):
            continue

        if not valid_image_url(image_url):
            continue

        if native_id in seen:
            continue
        seen.add(native_id)

        safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", native_id)
        camera_id = PREFIX + safe_id

        display_name = name.split("#", 1)[0].strip() or name

        cameras.append({
            "id": camera_id,
            "name": display_name[:180],
            "country": "Spain",
            "city": "Vitoria-Gasteiz",
            "category": "Traffic",
            "streamUrl": image_url,
            "latitude": latitude,
            "longitude": longitude,
            "streamType": "IMAGE",
            "attribution": ATTRIBUTION,
            "sourceUrl": CATALOG_URL,
            "imageUpdateIntervalMinutes": 1,
        })

    return cameras


def verify_image(camera):
    try:
        body, headers, final_url = fetch(
            camera["streamUrl"],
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

        content_type = str(headers.get("Content-Type", "")).lower()

        if (
            "text/html" in content_type
            or "application/json" in content_type
        ):
            return None

        if content_type and not content_type.startswith("image/"):
            return None

        if not image_magic(body):
            return None

        return camera

    except Exception as exc:
        log.debug(
            "Image probe failed for %s: %s",
            camera.get("id", "unknown"),
            str(exc)[:150],
        )
        return None


def main():
    log.info("Starting Vitoria-Gasteiz collection")

    catalog = fetch_catalog()
    candidates = parse_catalog(catalog)

    log.info(
        "Camera candidates with valid coordinates and image URLs: %d",
        len(candidates),
    )

    if not candidates:
        raise RuntimeError("No valid camera candidates found")

    with ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as executor:
        results = list(executor.map(verify_image, candidates))

    verified = [camera for camera in results if camera is not None]

    log.info(
        "Verified camera images: %d / %d",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise RuntimeError(
            "No camera image passed validation; previous records preserved"
        )

    result = publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log.info("Collection result: %s", result)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Vitoria-Gasteiz collection failed; previous records were preserved"
        )
        raise
