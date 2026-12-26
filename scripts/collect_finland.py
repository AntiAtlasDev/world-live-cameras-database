
#!/usr/bin/env python3
"""Collect verified Finnish road-weather cameras from Fintraffic Digitraffic."""

import concurrent.futures
import gzip
import ipaddress
import json
import logging
import os
import re
import socket
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

API_URL = "https://tie.digitraffic.fi/api/weathercam/v1/stations"
IMAGE_BASE = "https://weathercam.digitraffic.fi/"
SOURCE_PREFIX = "fintraffic_"
PROVIDER = "Fintraffic / Digitraffic"

TIMEOUT = 18
MAX_API_SIZE = 32 * 1024 * 1024
IMAGE_READ_SIZE = 65536
IMAGE_WORKERS = 24
MIN_REPLACEMENT_RATIO = 0.50

HEADERS = {
    "Digitraffic-User": "WorldLiveCamerasDatabase/1.0",
    "User-Agent": "WorldLiveCamerasDatabase/1.0",
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [FINLAND] %(levelname)s: %(message)s",
)
log = logging.getLogger("finland")


def public_https(url, expected_host=None):
    try:
        parsed = urlparse(url)

        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
        ):
            return False

        host = parsed.hostname.lower()

        if expected_host and host != expected_host:
            return False

        if host == "localhost" or host.endswith(
            (".localhost", ".local")
        ):
            return False

        addresses = {
            ipaddress.ip_address(
                item[4][0].split("%", 1)[0]
            )
            for item in socket.getaddrinfo(
                host,
                parsed.port or 443,
                type=socket.SOCK_STREAM,
            )
        }

        return bool(addresses) and all(
            address.is_global
            for address in addresses
        )

    except Exception:
        return False


def fetch_json():
    if not public_https(
        API_URL,
        "tie.digitraffic.fi",
    ):
        raise RuntimeError(
            "Digitraffic API URL failed public-host validation"
        )

    request = Request(
        API_URL,
        headers=HEADERS,
    )

    with urlopen(
        request,
        timeout=TIMEOUT,
    ) as response:

        if not public_https(
            response.geturl(),
            "tie.digitraffic.fi",
        ):
            raise RuntimeError(
                "Digitraffic API redirected to an unexpected host"
            )

        body = response.read(MAX_API_SIZE + 1)

        content_encoding = (
            response.headers.get("Content-Encoding") or ""
        ).lower()

    if len(body) > MAX_API_SIZE:
        raise RuntimeError(
            "Digitraffic API response exceeded size limit"
        )

    if "gzip" in content_encoding:
        body = gzip.decompress(body)

    if len(body) > MAX_API_SIZE:
        raise RuntimeError(
            "Decompressed Digitraffic API response exceeded size limit"
        )

    payload = json.loads(
        body.decode("utf-8-sig")
    )

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("features"), list)
    ):
        raise ValueError(
            "Digitraffic returned an invalid FeatureCollection"
        )

    return payload["features"]


def image_is_live(preset_id):
    """Accept only actual JPEG image bytes from the official image host."""

    url = IMAGE_BASE + preset_id + ".jpg"

    if not public_https(
        url,
        "weathercam.digitraffic.fi",
    ):
        return False

    headers = dict(HEADERS)

    headers.update({
        "Accept": (
            "image/avif,image/webp,image/apng,"
            "image/*,*/*;q=0.8"
        ),
        "Accept-Encoding": "identity",
        "Range": "bytes=0-65535",
        "Cache-Control": "no-cache",
        "Referer": "https://www.digitraffic.fi/",
    })

    try:
        request = Request(
            url,
            headers=headers,
        )

        with urlopen(
            request,
            timeout=TIMEOUT,
        ) as response:

            if not public_https(
                response.geturl(),
                "weathercam.digitraffic.fi",
            ):
                return False

            content_type = (
                response.headers.get("Content-Type") or ""
            ).lower()

            if (
                "text/html" in content_type
                or "application/json" in content_type
            ):
                return False

            body = response.read(IMAGE_READ_SIZE)

        return (
            bool(body)
            and body.startswith(b"\xff\xd8\xff")
            and (
                not content_type
                or "image/" in content_type
            )
        )

    except (
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        ValueError,
    ):
        return False


def clean(value, default=""):
    if value is None:
        return default

    result = re.sub(
        r"\s+",
        " ",
        str(value),
    ).strip()

    return result or default


def make_candidates(features):
    candidates = []
    seen_ids = set()

    for feature in features:
        if not isinstance(feature, dict):
            continue

        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates") or []
        properties = feature.get("properties") or {}

        if (
            not isinstance(properties, dict)
            or len(coordinates) < 2
        ):
            continue

        station_id = clean(
            properties.get("id") or feature.get("id")
        )

        station_name = clean(
            properties.get("name"),
            "Finnish Road",
        )

        collection_status = clean(
            properties.get("collectionStatus")
        ).upper()

        if (
            not station_id
            or collection_status != "GATHERING"
        ):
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

        presets = properties.get("presets") or []

        for preset in presets:
            if (
                not isinstance(preset, dict)
                or preset.get("inCollection") is not True
            ):
                continue

            preset_id = clean(preset.get("id"))

            if (
                not preset_id
                or not re.fullmatch(
                    r"[A-Za-z0-9_-]+",
                    preset_id,
                )
            ):
                continue

            if preset_id in seen_ids:
                continue

            seen_ids.add(preset_id)

            location = (
                station_name
                .replace("_", " ")
                .replace("-", " ")
                .strip()
            )

            candidates.append({
                "id": SOURCE_PREFIX + preset_id.lower(),
                "name": "{} - {}".format(
                    location,
                    preset_id,
                ),
                "country": "Finland",
                "city": location,
                "category": "Traffic",
                "streamUrl": IMAGE_BASE + preset_id + ".jpg",
                "latitude": latitude,
                "longitude": longitude,
                "streamType": "IMAGE",
                "attribution": PROVIDER,
                "sourceUrl": (
                    "https://tie.digitraffic.fi/api/"
                    "weathercam/v1/stations/"
                    + station_id
                ),
                "imageUpdateIntervalMinutes": 10,
            })

    return candidates


def validate_candidates(candidates):
    log.info(
        "Eligible Finnish camera presets: %d",
        len(candidates),
    )

    def check(camera):
        preset_id = (
            camera["streamUrl"]
            .rsplit("/", 1)[-1][:-4]
        )

        if image_is_live(preset_id):
            return camera

        return None

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:

        validated = [
            item
            for item in executor.map(check, candidates)
            if item
        ]

    log.info(
        "Verified Finnish camera images: %d / %d",
        len(validated),
        len(candidates),
    )

    return validated


def load_database():
    if not DB_PATH.exists():
        raise FileNotFoundError(
            "Camera database not found: {}".format(DB_PATH)
        )

    with DB_PATH.open(
        "r",
        encoding="utf-8",
    ) as handle:
        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Invalid cameras.json; refusing to overwrite"
        )

    return data


def save_database(data):
    fd, temp_path = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DB_PATH.parent),
    )

    try:
        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as handle:

            json.dump(
                data,
                handle,
                ensure_ascii=False,
                indent=2,
            )

            handle.write("\n")

        os.replace(
            temp_path,
            DB_PATH,
        )

    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass

        raise


def main():
    log.info(
        "Starting Finland / Fintraffic camera collection"
    )

    database = load_database()

    features = fetch_json()

    log.info(
        "Downloaded %d Fintraffic stations",
        len(features),
    )

    candidates = make_candidates(features)

    verified = validate_candidates(candidates)

    if not verified:
        raise RuntimeError(
            "No Finnish camera image passed validation; "
            "database unchanged"
        )

    old_cameras = database["cameras"]

    old_count = sum(
        1
        for camera in old_cameras
        if isinstance(camera, dict)
        and str(camera.get("id", "")).startswith(
            SOURCE_PREFIX
        )
    )

    if (
        old_count
        and len(verified) < old_count * MIN_REPLACEMENT_RATIO
    ):
        raise RuntimeError(
            "Safety threshold failed: {} verified vs {} existing; "
            "old Finland records retained".format(
                len(verified),
                old_count,
            )
        )

    retained = [
        camera
        for camera in old_cameras
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(
                SOURCE_PREFIX
            )
        )
    ]

    used_urls = {
        str(camera.get("streamUrl", "")).strip().lower()
        for camera in retained
        if isinstance(camera, dict)
    }

    additions = []

    for camera in verified:
        url = camera["streamUrl"].strip().lower()

        if url in used_urls:
            continue

        additions.append(camera)
        used_urls.add(url)

    if not additions:
        raise RuntimeError(
            "All verified Finnish streams already exist; "
            "database unchanged"
        )

    merged = retained + additions

    database["cameras"] = merged
    database["cameraCount"] = len(merged)

    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_database(database)

    log.info(
        "Finland update complete: %d new cameras",
        len(additions),
    )

    log.info(
        "Total database cameras: %d",
        len(merged),
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Finland collection failed; previous records were preserved"
        )
        raise
