#!/usr/bin/env python3
"""Collect verified Spanish DGT national-road camera snapshots.

Source: Spain's Dirección General de Tráfico (DGT), NAP DATEX II v3.7.
Only camera devices with valid coordinates and a verified JPEG snapshot are
accepted. Existing Spain records are retained if collection/validation fails.
"""

import concurrent.futures
import json
import logging
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

CATALOG_URL = (
    "https://nap.dgt.es/datex2/v3/dgt/"
    "DevicePublication/camaras_datex2_v37.xml"
)
IMAGE_HOST = "etraffic.dgt.es"
PREFIX = "es_dgt_"
ATTRIBUTION = "Dirección General de Tráfico (DGT), Spain"
TIMEOUT = 25
MAX_XML_SIZE = 50 * 1024 * 1024
IMAGE_READ_SIZE = 65536
IMAGE_WORKERS = 24
MIN_REPLACEMENT_RATIO = 0.50
USER_AGENT = "WorldLiveCamerasDatabase/1.0 (+https://github.com/AntiAtlasDev/world-live-cameras-database)"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SPAIN] %(levelname)s: %(message)s",
)
log = logging.getLogger("spain")


def local_name(tag):
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def descendants(element, wanted):
    wanted = wanted.lower()
    return [
        node for node in element.iter()
        if local_name(node.tag).lower() == wanted
    ]


def first_text(element, names):
    wanted = {name.lower() for name in names}
    for node in element.iter():
        if local_name(node.tag).lower() in wanted and node.text:
            value = re.sub(r"\s+", " ", node.text).strip()
            if value:
                return value
    return ""


def safe_id(value):
    value = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value).strip())
    return value.strip("_")[:100]


def fetch_catalog():
    request = Request(CATALOG_URL, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/xml,text/xml,*/*",
        "Cache-Control": "no-cache",
    })
    with urlopen(request, timeout=TIMEOUT) as response:
        final = urlparse(response.geturl())
        if final.scheme != "https" or final.hostname != "nap.dgt.es":
            raise RuntimeError("DGT catalog redirected to an unexpected host")
        body = response.read(MAX_XML_SIZE + 1)

    if len(body) > MAX_XML_SIZE:
        raise RuntimeError("DGT XML exceeded the configured size limit")
    if not body.lstrip().startswith(b"<"):
        raise RuntimeError("DGT catalog did not return XML")
    return ET.fromstring(body)


def valid_image_url(url):
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme.lower() == "https"
            and parsed.hostname == IMAGE_HOST
            and not parsed.username
            and not parsed.password
            and re.fullmatch(r"/camarasEtraffic/[A-Za-z0-9_-]+\.jpg", parsed.path)
            and not parsed.query
            and not parsed.fragment
        )
    except Exception:
        return False


def jpeg_is_live(url):
    if not valid_image_url(url):
        return False
    try:
        request = Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "image/jpeg,image/*;q=0.8,*/*;q=0.5",
            "Range": "bytes=0-65535",
            "Cache-Control": "no-cache",
        })
        with urlopen(request, timeout=TIMEOUT) as response:
            final = urlparse(response.geturl())
            if final.scheme != "https" or final.hostname != IMAGE_HOST:
                return False
            content_type = (response.headers.get("Content-Type") or "").lower()
            data = response.read(IMAGE_READ_SIZE)
            status = response.status
        return (
            status in (200, 206)
            and data.startswith(b"\xff\xd8\xff")
            and (not content_type or "image/" in content_type)
        )
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return False
    except Exception as exc:
        log.debug("JPEG validation error for %s: %s", url, exc)
        return False


def parse_camera_devices(root):
    candidates = []
    seen = set()

    for device in descendants(root, "device"):
        device_type = first_text(device, ["typeOfDevice"]).lower()
        if device_type != "camera":
            continue

        camera_id = safe_id(device.attrib.get("id", ""))
        if not camera_id or camera_id in seen:
            continue

        image_url = first_text(device, ["deviceUrl"])
        if not valid_image_url(image_url):
            continue

        lat_text = first_text(device, ["latitude"])
        lon_text = first_text(device, ["longitude"])
        try:
            latitude = float(lat_text)
            longitude = float(lon_text)
        except (TypeError, ValueError):
            continue
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            continue

        road = first_text(device, ["roadName", "roadNumber"])
        province = first_text(device, ["province"])
        km = first_text(device, ["kilometerPoint"])
        location_parts = [part for part in (road, province) if part]
        city = province or "Spain"
        name = " - ".join(location_parts) if location_parts else "DGT Road Camera"
        if km:
            name += " PK " + km

        seen.add(camera_id)
        candidates.append({
            "id": PREFIX + camera_id,
            "name": name[:180],
            "country": "Spain",
            "city": city[:100],
            "category": "Traffic",
            "streamUrl": image_url,
            "latitude": latitude,
            "longitude": longitude,
            "streamType": "IMAGE",
            "attribution": ATTRIBUTION,
            "sourceUrl": CATALOG_URL,
            "imageUpdateIntervalMinutes": 3,
        })

    return candidates


def validate_candidates(candidates):
    log.info("DGT camera candidates: %d", len(candidates))

    def check(camera):
        return camera if jpeg_is_live(camera["streamUrl"]) else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as pool:
        valid = [item for item in pool.map(check, candidates) if item]

    log.info("Verified DGT JPEG images: %d / %d", len(valid), len(candidates))
    return valid


def load_database():
    if not DB_PATH.exists():
        raise FileNotFoundError("Camera database not found: {}".format(DB_PATH))
    with DB_PATH.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(data.get("cameras"), list):
        raise ValueError("Invalid cameras.json; refusing to overwrite")
    return data


def save_database(data):
    fd, temp_path = tempfile.mkstemp(
        prefix="cameras_", suffix=".json", dir=str(DB_PATH.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_path, DB_PATH)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def main():
    log.info("Starting Spain DGT camera collection")
    database = load_database()
    xml_root = fetch_catalog()
    candidates = parse_camera_devices(xml_root)
    if not candidates:
        raise RuntimeError("DGT XML contained no valid camera candidates")

    verified = validate_candidates(candidates)
    if not verified:
        raise RuntimeError("No DGT image passed JPEG validation; database unchanged")

    old_cameras = database["cameras"]
    old_count = sum(
        1 for camera in old_cameras
        if isinstance(camera, dict)
        and str(camera.get("id", "")).startswith(PREFIX)
    )
    if old_count and len(verified) < old_count * MIN_REPLACEMENT_RATIO:
        raise RuntimeError(
            "Safety threshold failed: {} verified vs {} existing; "
            "old Spain records retained".format(len(verified), old_count)
        )

    retained = [
        camera for camera in old_cameras
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    ]
    used_urls = {
        str(camera.get("streamUrl", "")).strip().lower()
        for camera in retained if isinstance(camera, dict)
    }
    additions = []
    for camera in verified:
        url = camera["streamUrl"].strip().lower()
        if url in used_urls:
            continue
        additions.append(camera)
        used_urls.add(url)

    if not additions:
        raise RuntimeError("All verified DGT image URLs already exist")

    merged = retained + additions
    database["cameras"] = merged
    database["cameraCount"] = len(merged)
    database["generatedAt"] = datetime.now(timezone.utc).isoformat()
    save_database(database)

    log.info("Spain update complete: %d verified cameras added", len(additions))
    log.info("Total database cameras: %d", len(merged))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("Spain collection failed; existing records were preserved")
        raise
