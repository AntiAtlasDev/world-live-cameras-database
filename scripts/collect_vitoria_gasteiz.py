
#!/usr/bin/env python3
"""Collect verified real-time traffic cameras from Vitoria-Gasteiz."""

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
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

TIMEOUT = 45
CATALOG_RETRIES = 4
IMAGE_WORKERS = 8

# Increased because the image server may ignore the HTTP Range header.
IMAGE_READ_SIZE = 2 * 1024 * 1024

MIN_REPLACEMENT_RATIO = 0.50
USER_AGENT = "WorldLiveCamerasDatabase/1.4"

MAX_DETAILED_FAILURES = 40

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [VITORIA] %(levelname)s: %(message)s",
)
log = logging.getLogger("vitoria_gasteiz")


def get_value(data, *names):
    """Read a dictionary field without case sensitivity."""
    if not isinstance(data, dict):
        return None

    normalized = {
        str(key).casefold(): value
        for key, value in data.items()
    }

    for name in names:
        value = normalized.get(name.casefold())
        if value is not None and str(value).strip():
            return value

    return None


def valid_image_url(url):
    try:
        parsed = urlparse(str(url).strip())
        host = (parsed.hostname or "").lower()

        return (
            parsed.scheme.lower() == "https"
            and host == "www.vitoria-gasteiz.org"
            and parsed.port in (None, 443)
            and not parsed.username
            and not parsed.password
            and is_public_https(url)
        )
    except Exception:
        return False


def fetch_catalog():
    log.info("Downloading official Vitoria-Gasteiz GeoJSON catalog")

    last_error = None

    for attempt in range(1, CATALOG_RETRIES + 1):
        try:
            body, headers, final_url = fetch(
                CATALOG_URL,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": (
                        "application/geo+json,"
                        "application/json,*/*"
                    ),
                    "Cache-Control": "no-cache",
                    "Connection": "close",
                },
                timeout=TIMEOUT,
                limit=10 * 1024 * 1024,
            )

            parsed_url = urlparse(final_url)

            if (
                parsed_url.scheme.lower() != "https"
                or (parsed_url.hostname or "").lower()
                != "www.vitoria-gasteiz.org"
            ):
                raise RuntimeError(
                    "Unexpected catalog redirect: "
                    + str(final_url)[:250]
                )

            content_type = str(
                headers.get("Content-Type", "")
            ).lower()

            if "text/html" in content_type:
                raise RuntimeError(
                    "Catalog returned HTML instead of GeoJSON"
                )

            try:
                data = json.loads(body.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    "Catalog response is not valid JSON"
                ) from exc

            if not isinstance(data, dict):
                raise RuntimeError("GeoJSON root is not an object")

            if data.get("type") != "FeatureCollection":
                raise RuntimeError(
                    "Unexpected GeoJSON structure: "
                    + str(data.get("type"))
                )

            features = data.get("features")

            if not isinstance(features, list):
                raise RuntimeError(
                    "GeoJSON features field is missing or invalid"
                )

            if not features:
                raise RuntimeError("GeoJSON catalog contains no features")

            log.info(
                "Catalog downloaded successfully: %d features",
                len(features),
            )

            return data

        except Exception as exc:
            last_error = exc

            log.warning(
                "Catalog attempt %d/%d failed: %s",
                attempt,
                CATALOG_RETRIES,
                str(exc)[:250],
            )

            if attempt < CATALOG_RETRIES:
                time.sleep(min(5 * attempt, 20))

    raise RuntimeError(
        "Unable to download Vitoria-Gasteiz catalog"
    ) from last_error


def is_disconnected(status):
    """Reject explicitly disconnected cameras, not unknown status values."""
    if status is None:
        return False

    value = str(status).strip().casefold()

    if not value:
        return False

    disconnected_values = {
        "0",
        "false",
        "offline",
        "disconnected",
        "desconectado",
        "desconectada",
        "no conectado",
        "no conectada",
        "inactivo",
        "inactiva",
        "inactive",
        "down",
        "error",
    }

    return value in disconnected_values


def parse_catalog(data):
    cameras = []
    seen = set()

    stats = {
        "features": 0,
        "invalid_feature": 0,
        "missing_id": 0,
        "missing_name": 0,
        "missing_geometry": 0,
        "invalid_coordinates": 0,
        "disconnected": 0,
        "invalid_image_url": 0,
        "duplicates": 0,
    }

    for feature in data.get("features", []):
        stats["features"] += 1

        if not isinstance(feature, dict):
            stats["invalid_feature"] += 1
            continue

        properties = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}

        if not isinstance(properties, dict):
            properties = {}

        if not isinstance(geometry, dict):
            stats["missing_geometry"] += 1
            continue

        geometry_type = str(
            geometry.get("type") or ""
        ).strip().casefold()

        if geometry_type and geometry_type != "point":
            stats["missing_geometry"] += 1
            continue

        coordinates = geometry.get("coordinates")

        if (
            not isinstance(coordinates, (list, tuple))
            or len(coordinates) < 2
        ):
            stats["missing_geometry"] += 1
            continue

        native_id = (
            feature.get("id")
            or get_value(
                properties,
                "id",
                "idCamara",
                "id_camara",
                "codigo",
                "codigoCamara",
                "cameraId",
            )
        )

        if native_id is None:
            stats["missing_id"] += 1
            continue

        native_id = str(native_id).strip()

        name = get_value(
            properties,
            "nombre",
            "name",
            "denominacion",
            "descripcion",
            "description",
        )

        if name is None:
            stats["missing_name"] += 1
            continue

        name = str(name).strip()

        image_url = get_value(
            properties,
            "imagen",
            "image",
            "urlImagen",
            "url_imagen",
            "imageUrl",
            "image_url",
            "url",
            "fichero",
            "snapshot",
            "stillImageUrl",
        )

        if image_url is None:
            stats["invalid_image_url"] += 1
            continue

        image_url = str(image_url).strip()

        communication = get_value(
            properties,
            "commStatusCode",
            "comm_status_code",
            "communicationStatus",
            "communication_status",
            "estado",
            "status",
            "estadoConexion",
            "estado_conexion",
        )

        if is_disconnected(communication):
            stats["disconnected"] += 1
            continue

        try:
            longitude = float(coordinates[0])
            latitude = float(coordinates[1])
        except (TypeError, ValueError, OverflowError):
            stats["invalid_coordinates"] += 1
            continue

        if not (
            35.0 <= latitude <= 45.0
            and -10.0 <= longitude <= 5.0
        ):
            stats["invalid_coordinates"] += 1
            continue

        if not valid_image_url(image_url):
            stats["invalid_image_url"] += 1
            continue

        if native_id in seen:
            stats["duplicates"] += 1
            continue

        seen.add(native_id)

        safe_id = re.sub(
            r"[^A-Za-z0-9_-]+",
            "_",
            native_id,
        ).strip("_")

        if not safe_id:
            stats["missing_id"] += 1
            continue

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

    log.info(
        "Catalog parsing statistics: %s",
        json.dumps(stats, ensure_ascii=False, sort_keys=True),
    )

    return cameras


def log_image_failure(camera, reason, details=None):
    """Log image validation failures with enough context to diagnose them."""
    camera_id = camera.get("id", "unknown")
    url = str(camera.get("streamUrl", ""))

    message = (
        "Image rejected: id=%s reason=%s url=%s"
        % (camera_id, reason, url[:350])
    )

    if details:
        message += " details=" + str(details)[:500]

    log.warning("%s", message)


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
            log_image_failure(
                camera,
                "unsafe_or_unexpected_final_url",
                {"final_url": str(final_url)[:350]},
            )
            return None

        content_type = str(
            headers.get("Content-Type", "")
        ).lower().split(";", 1)[0].strip()

        if (
            "text/html" in content_type
            or "application/json" in content_type
            or "application/xml" in content_type
        ):
            log_image_failure(
                camera,
                "server_returned_document_instead_of_image",
                {
                    "content_type": content_type,
                    "final_url": str(final_url)[:350],
                    "body_preview": repr(body[:100])[:250],
                },
            )
            return None

        if content_type and not content_type.startswith("image/"):
            log_image_failure(
                camera,
                "unexpected_content_type",
                {
                    "content_type": content_type,
                    "final_url": str(final_url)[:350],
                    "body_preview": repr(body[:100])[:250],
                },
            )
            return None

        if not image_magic(body):
            log_image_failure(
                camera,
                "image_magic_validation_failed",
                {
                    "content_type": content_type,
                    "body_length": len(body),
                    "first_bytes": body[:24].hex(),
                    "final_url": str(final_url)[:350],
                },
            )
            return None

        return camera

    except HTTPError as exc:
        log_image_failure(
            camera,
            "http_error",
            {
                "status": exc.code,
                "reason": str(exc.reason)[:200],
                "url": str(exc.url)[:350],
                "headers": str(exc.headers)[:350],
            },
        )
        return None

    except Exception as exc:
        log_image_failure(
            camera,
            "request_exception",
            {
                "exception_type": type(exc).__name__,
                "error": str(exc)[:300],
            },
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
        raise RuntimeError(
            "No valid camera candidates found; previous records preserved"
        )

    with ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as executor:
        results = list(executor.map(verify_image, candidates))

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
            "Vitoria-Gasteiz collection failed; "
            "previous records were preserved"
        )
        raise
