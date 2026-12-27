
#!/usr/bin/env python3
"""
Collect verified Croatian traffic cameras from the official
Croatian National Access Point GeoRSS feed.

Source:
Croatian National Access Point / Hrvatske ceste / HAK

Only cameras whose image URLs return valid JPEG data are added.
Existing Croatian records are preserved if collection fails.
"""

import concurrent.futures
import json
import logging
import os
import tempfile
import time
import xml.etree.ElementTree as ET

from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DATABASE_FILE = ROOT / "data" / "cameras.json"

# Alternative official National Access Point endpoint.
# The previous hc-nap-b2b.realis.si endpoint repeatedly timed out.
FEED_URL = (
    "https://b2b.promet-info.hr/"
    "dc/b2b.cameras.georss.en_US"
)

SOURCE_URL = (
    "https://www.promet-info.hr/en/datasets"
)

COUNTRY = "Croatia"
ATTRIBUTION = "HAK / Croatian National Access Point"

REQUEST_TIMEOUT = 60
MAX_RETRIES = 5
IMAGE_MAX_RETRIES = 3
MAX_WORKERS = 24

MIN_VERIFIED_CAMERAS = 5
MIN_REPLACEMENT_RATIO = 0.50

USER_AGENT = (
    "Mozilla/5.0 (compatible; "
    "WorldLiveCamerasDatabase/1.0)"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

log = logging.getLogger("croatia_collector")


def local_name(tag):
    """Return an XML tag without its namespace."""
    return tag.split("}", 1)[-1]


def child_text(element, wanted_name):
    """Find a child element by its local XML name."""
    wanted_name = wanted_name.lower()

    for child in element.iter():
        if local_name(child.tag).lower() == wanted_name:
            if child.text:
                return child.text.strip()

    return ""


def download_url(url, timeout=REQUEST_TIMEOUT):
    """Download a URL with retries and extended timeout."""
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            request = Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": (
                        "application/rss+xml, "
                        "application/xml, text/xml, */*"
                    ),
                    "Connection": "close",
                },
            )

            with urlopen(request, timeout=timeout) as response:
                status = response.getcode()

                if status != 200:
                    raise RuntimeError(
                        f"Unexpected HTTP status: {status}"
                    )

                data = response.read()

                if not data:
                    raise RuntimeError(
                        "Croatian camera feed returned an empty response."
                    )

                return data

        except Exception as exc:
            last_error = exc

            if attempt < MAX_RETRIES:
                delay = min(3 * (2 ** (attempt - 1)), 30)

                log.warning(
                    "Croatian feed request attempt %s/%s failed: %s. "
                    "Retrying in %s seconds.",
                    attempt,
                    MAX_RETRIES,
                    exc,
                    delay,
                )

                time.sleep(delay)

    raise RuntimeError(
        f"Croatian camera feed download failed after "
        f"{MAX_RETRIES} attempts: {last_error}"
    )


def valid_image_url(url):
    """Accept only HAK webcam image endpoints."""
    try:
        parsed = urlparse(url)

        if parsed.scheme.lower() != "https":
            return False

        if (parsed.hostname or "").lower() != "api.hak.hr":
            return False

        if not parsed.path.startswith("/rest/2.8/webcams/"):
            return False

        return True

    except Exception:
        return False


def parse_coordinates(item):
    """
    GeoRSS point format:
    latitude longitude
    """
    for element in item.iter():
        if local_name(element.tag).lower() != "point":
            continue

        if not element.text:
            continue

        parts = element.text.strip().split()

        if len(parts) != 2:
            continue

        try:
            latitude = float(parts[0])
            longitude = float(parts[1])

            if not (-90 <= latitude <= 90):
                continue

            if not (-180 <= longitude <= 180):
                continue

            return latitude, longitude

        except ValueError:
            continue

    return None, None


def parse_feed(xml_data):
    """Parse the official GeoRSS feed and return camera candidates."""
    try:
        root = ET.fromstring(xml_data)

    except ET.ParseError as exc:
        raise RuntimeError(
            f"Invalid Croatian GeoRSS XML: {exc}"
        ) from exc

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for item in root.iter():
        if local_name(item.tag).lower() != "item":
            continue

        camera_id = child_text(item, "ID")

        if not camera_id:
            camera_id = child_text(item, "guid")

        if not camera_id:
            continue

        camera_id = camera_id.strip()

        image_url = child_text(item, "StillImageUrl")

        if not image_url:
            continue

        image_url = image_url.strip()

        if not valid_image_url(image_url):
            log.debug(
                "Skipping unsupported image URL: %s",
                image_url
            )
            continue

        latitude, longitude = parse_coordinates(item)

        if latitude is None or longitude is None:
            continue

        title = (
            child_text(item, "CameraTitle")
            or child_text(item, "title")
            or camera_id
        )

        title = title.strip()

        unique_id = f"hr_hak_{camera_id}"
        normalized_url = image_url.rstrip("/").lower()

        if unique_id in seen_ids:
            continue

        if normalized_url in seen_urls:
            continue

        seen_ids.add(unique_id)
        seen_urls.add(normalized_url)

        candidates.append({
            "id": unique_id,
            "name": title,
            "country": COUNTRY,
            "city": COUNTRY,
            "category": "Traffic",
            "streamUrl": image_url,
            "latitude": latitude,
            "longitude": longitude,
            "streamType": "IMAGE",
            "attribution": ATTRIBUTION,
            "sourceUrl": SOURCE_URL,
            "imageUpdateIntervalMinutes": 1,
        })

    return candidates


def verify_camera(camera):
    """
    Verify that the image endpoint returns JPEG data.
    JPEG magic bytes: FF D8 FF
    """
    url = camera["streamUrl"]
    last_error = None

    for attempt in range(1, IMAGE_MAX_RETRIES + 1):
        try:
            request = Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "image/jpeg,image/*,*/*",
                    "Connection": "close",
                },
            )

            with urlopen(
                request,
                timeout=REQUEST_TIMEOUT
            ) as response:

                if response.getcode() != 200:
                    raise RuntimeError(
                        f"Unexpected HTTP status: {response.getcode()}"
                    )

                content_type = (
                    response.headers.get("Content-Type", "")
                    .lower()
                )

                image_data = response.read(16)

                if len(image_data) < 3:
                    raise ValueError("Image response is too short")

                if not image_data.startswith(b"\xff\xd8\xff"):
                    raise ValueError("Response is not a valid JPEG")

                if (
                    content_type
                    and "image" not in content_type
                    and "octet-stream" not in content_type
                ):
                    raise ValueError(
                        f"Unexpected content type: {content_type}"
                    )

                return camera

        except Exception as exc:
            last_error = exc

            if attempt < IMAGE_MAX_RETRIES:
                delay = 2 ** attempt

                log.debug(
                    "Image verification retry %s/%s for %s: %s",
                    attempt,
                    IMAGE_MAX_RETRIES,
                    camera["id"],
                    exc,
                )

                time.sleep(delay)

    log.debug(
        "Camera verification failed after %s attempts (%s): %s",
        IMAGE_MAX_RETRIES,
        camera["id"],
        last_error,
    )

    return None


def verify_cameras(candidates):
    """Verify candidate images concurrently."""
    verified = []

    log.info(
        "Verifying %s Croatian camera image URLs...",
        len(candidates)
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(verify_camera, camera): camera
            for camera in candidates
        }

        for future in concurrent.futures.as_completed(futures):
            try:
                result = future.result()

                if result:
                    verified.append(result)

            except Exception as exc:
                log.debug(
                    "Verification worker error: %s",
                    exc
                )

    verified.sort(key=lambda camera: camera["id"])

    return verified


def load_database():
    """Load and validate the existing camera database."""
    if not DATABASE_FILE.exists():
        raise RuntimeError(
            f"Database file not found: {DATABASE_FILE}"
        )

    try:
        with DATABASE_FILE.open(
            "r",
            encoding="utf-8"
        ) as file:
            data = json.load(file)

    except Exception as exc:
        raise RuntimeError(
            f"Could not read camera database: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise RuntimeError(
            "Invalid database format: expected JSON object."
        )

    if not isinstance(data.get("cameras"), list):
        raise RuntimeError(
            "Invalid database: cameras must be a list."
        )

    return data


def save_database(data):
    """Atomically replace the database JSON file."""
    DATABASE_FILE.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DATABASE_FILE.parent),
    )

    try:
        with os.fdopen(
            file_descriptor,
            "w",
            encoding="utf-8"
        ) as file:

            json.dump(
                data,
                file,
                ensure_ascii=False,
                indent=2,
            )

            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        os.replace(
            temporary_path,
            DATABASE_FILE
        )

    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass

        raise


def update_database(new_cameras):
    """Replace Croatia records while preserving all other countries."""
    data = load_database()

    old_cameras = data["cameras"]

    old_croatia = [
        camera
        for camera in old_cameras
        if isinstance(camera, dict)
        and str(camera.get("country", "")).lower() == "croatia"
    ]

    other_countries = [
        camera
        for camera in old_cameras
        if not (
            isinstance(camera, dict)
            and str(camera.get("country", "")).lower() == "croatia"
        )
    ]

    log.info(
        "Existing Croatian records: %s",
        len(old_croatia)
    )

    log.info(
        "New verified Croatian records: %s",
        len(new_cameras)
    )

    if len(new_cameras) < MIN_VERIFIED_CAMERAS:
        raise RuntimeError(
            "Too few verified Croatian cameras. "
            "Existing records will be preserved."
        )

    if old_croatia:
        minimum_allowed = max(
            MIN_VERIFIED_CAMERAS,
            int(
                len(old_croatia)
                * MIN_REPLACEMENT_RATIO
            ),
        )

        if len(new_cameras) < minimum_allowed:
            raise RuntimeError(
                "New collection is significantly smaller "
                "than the existing Croatian dataset. "
                "Existing records will be preserved."
            )

    combined = other_countries + new_cameras

    seen_ids = set()
    seen_urls = set()
    final_cameras = []

    for camera in combined:
        camera_id = camera.get("id")
        stream_url = camera.get("streamUrl")

        if not camera_id or not stream_url:
            continue

        normalized_url = str(stream_url).rstrip("/").lower()

        if camera_id in seen_ids:
            continue

        if normalized_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(normalized_url)

        final_cameras.append(camera)

    data["cameras"] = final_cameras
    data["cameraCount"] = len(final_cameras)
    data["generatedAt"] = (
        datetime.now(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )

    save_database(data)

    log.info(
        "Database updated successfully. "
        "Total cameras: %s",
        len(final_cameras)
    )

    log.info(
        "Croatian cameras saved: %s",
        len(new_cameras)
    )


def main():
    log.info("Starting Croatia camera collection...")
    log.info("Using alternative official Croatian NAP GeoRSS endpoint:")
    log.info("%s", FEED_URL)

    try:
        xml_data = download_url(FEED_URL)

        log.info(
            "Croatian GeoRSS feed downloaded: %s bytes",
            len(xml_data)
        )

        candidates = parse_feed(xml_data)

        log.info(
            "Croatian camera candidates found: %s",
            len(candidates)
        )

        if not candidates:
            raise RuntimeError(
                "No valid camera candidates found in the Croatian feed."
            )

        verified = verify_cameras(candidates)

        log.info(
            "Verified working JPEG cameras: %s / %s",
            len(verified),
            len(candidates),
        )

        update_database(verified)

        log.info(
            "Croatia collection completed successfully."
        )

    except Exception as exc:
        log.exception(
            "Croatia collection failed: %s",
            exc
        )

        log.warning(
            "Existing Croatian records remain unchanged."
        )

        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
