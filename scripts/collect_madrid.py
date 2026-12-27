
#!/usr/bin/env python3
"""Collect official Madrid Calle 30 (M-30) traffic camera images."""

import hashlib
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from camera_common import fetch, image_magic, is_public_https


ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

CATALOG_URL = (
    "https://datos.madrid.es/en/en/dataset/"
    "212166-0-trafico-calle30-camaras/resource/"
    "212166-0-trafico-calle30-camaras/download/"
    "212166-0-trafico-calle30-camaras.xml"
)

PREFIX = "es_madrid_m30_"
ATTRIBUTION = "Madrid Calle 30, S.A. / Ayuntamiento de Madrid"

TIMEOUT = 15
IMAGE_WORKERS = 12
IMAGE_READ_SIZE = 65536
MIN_REPLACEMENT_RATIO = 0.50

USER_AGENT = (
    "WorldLiveCamerasDatabase/1.3 "
    "(+https://github.com/AntiAtlasDev/world-live-cameras-database)"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [MADRID-M30] %(levelname)s: %(message)s",
)
log = logging.getLogger("madrid_m30")


def local_name(tag):
    return tag.rsplit("}", 1)[-1].split(":")[-1].lower()


def child_text(element, wanted):
    wanted = wanted.lower()

    for node in element.iter():
        if local_name(node.tag) == wanted and node.text:
            value = re.sub(r"\s+", " ", node.text).strip()

            if value:
                return value

    return ""


def safe_id(value):
    value = re.sub(
        r"[^A-Za-z0-9_-]+",
        "_",
        str(value).strip()
    )

    return value.strip("_")[:100]


def fetch_catalog():
    log.info("Downloading Madrid Calle 30 XML catalog")

    body, headers, final_url = fetch(
        CATALOG_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/xml,text/xml,*/*",
            "Cache-Control": "no-cache",
        },
        timeout=TIMEOUT,
    )

    content_type = str(
        headers.get("Content-Type", "")
    ).lower()

    if "html" in content_type:
        raise RuntimeError(
            "Catalog returned HTML instead of XML"
        )

    if not body.lstrip().startswith(b"<"):
        raise RuntimeError(
            "Madrid catalog is not valid XML"
        )

    log.info("Catalog downloaded from %s", final_url)

    return ET.fromstring(body)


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


def verify_image(url):
    if not valid_image_url(url):
        return False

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
            return False

        content_type = str(
            headers.get("Content-Type", "")
        ).lower()

        if "text/html" in content_type:
            return False

        if "application/json" in content_type:
            return False

        # Accept only real JPEG, PNG, GIF or WebP image data.
        if not image_magic(body):
            return False

        if content_type and not content_type.startswith("image/"):
            return False

        return True

    except Exception as exc:
        log.debug(
            "Image validation failed: %s",
            str(exc)[:160]
        )
        return False


def parse_catalog(root):
    cameras = []
    seen = set()

    for element in root.iter():
        if local_name(element.tag) != "camara":
            continue

        name = child_text(element, "Nombre")
        latitude_text = child_text(element, "Latitud")
        longitude_text = child_text(element, "Longitud")
        image_url = child_text(element, "URL")

        if not name or not image_url:
            continue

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

        if not valid_image_url(image_url):
            continue

        identity = (
            name.lower()
            + "|"
            + image_url.lower()
        )

        if identity in seen:
            continue

        seen.add(identity)

        camera_hash = hashlib.sha1(
            identity.encode("utf-8")
        ).hexdigest()[:16]

        camera_id = PREFIX + safe_id(name)[:65]
        camera_id += "_" + camera_hash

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


def validate_cameras(candidates):
    log.info(
        "Madrid M-30 camera candidates: %d",
        len(candidates)
    )

    def check(camera):
        if verify_image(camera["streamUrl"]):
            return camera

        return None

    with ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:

        results = list(
            executor.map(check, candidates)
        )

    valid = [
        camera
        for camera in results
        if camera is not None
    ]

    log.info(
        "Verified images: %d / %d",
        len(valid),
        len(candidates)
    )

    return valid


def load_database():
    if not DB_PATH.exists():
        raise FileNotFoundError(
            "Camera database not found: {}".format(DB_PATH)
        )

    with DB_PATH.open(
        "r",
        encoding="utf-8"
    ) as handle:
        database = json.load(handle)

    if (
        not isinstance(database, dict)
        or not isinstance(database.get("cameras"), list)
    ):
        raise ValueError(
            "Invalid cameras.json; refusing to overwrite"
        )

    return database


def save_database(database):
    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    fd, temp_path = tempfile.mkstemp(
        prefix="cameras_madrid_",
        suffix=".json",
        dir=str(DB_PATH.parent),
    )

    try:
        with os.fdopen(
            fd,
            "w",
            encoding="utf-8"
        ) as handle:

            json.dump(
                database,
                handle,
                ensure_ascii=False,
                indent=2
            )

            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(
            temp_path,
            DB_PATH
        )

    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass

        raise


def main():
    log.info("Starting Madrid Calle 30 collection")

    database = load_database()

    xml_root = fetch_catalog()
    candidates = parse_catalog(xml_root)

    if not candidates:
        raise RuntimeError(
            "No valid camera records found in Madrid XML"
        )

    verified = validate_cameras(candidates)

    if not verified:
        raise RuntimeError(
            "No image passed validation; database unchanged"
        )

    old_cameras = database["cameras"]

    old_count = sum(
        1
        for camera in old_cameras
        if (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    )

    if (
        old_count
        and len(verified) < old_count * MIN_REPLACEMENT_RATIO
    ):
        raise RuntimeError(
            "Safety threshold failed: {} verified vs {} "
            "existing Madrid cameras. Old records retained."
            .format(len(verified), old_count)
        )

    retained = [
        camera
        for camera in old_cameras
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    ]

    existing_ids = {
        str(camera.get("id", ""))
        for camera in retained
        if isinstance(camera, dict)
    }

    additions = [
        camera
        for camera in verified
        if camera["id"] not in existing_ids
    ]

    if not additions:
        log.info(
            "No new Madrid camera IDs; refreshing existing records"
        )

        verified_by_id = {
            camera["id"]: camera
            for camera in verified
        }

        merged = [
            verified_by_id.get(
                camera.get("id"),
                camera
            )
            if isinstance(camera, dict)
            else camera
            for camera in old_cameras
        ]

    else:
        merged = retained + verified

    database["cameras"] = merged
    database["cameraCount"] = len(merged)
    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_database(database)

    log.info(
        "Madrid M-30 collection complete: %d verified cameras",
        len(verified)
    )

    log.info(
        "Total database cameras: %d",
        len(merged)
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Madrid M-30 collection failed; "
            "existing database records were preserved"
        )
        raise
