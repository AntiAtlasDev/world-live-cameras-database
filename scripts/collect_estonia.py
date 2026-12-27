
#!/usr/bin/env python3
"""Collect Estonian road cameras from the official Tark Tee DATEX II feeds."""

import concurrent.futures
import logging
import time
import xml.etree.ElementTree as ET

from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from camera_common import make_camera, publish_sources


SOURCE = "estonia"
PREFIX = "estonia_"

BASE_URL = "https://tarktee.transpordiamet.ee"

LOCATIONS_URL = (
    BASE_URL + "/api/v1/datex/roadCameraLocations"
)

IMAGES_URL = (
    BASE_URL + "/api/v1/datex/roadCameraImages"
)

SOURCE_URL = "https://tarktee.transpordiamet.ee/"

# Longer timeout for the large DATEX II feeds.
TIMEOUT = 120
MAX_RETRIES = 4
RETRY_DELAYS = (5, 15, 30)

MAX_XML_BYTES = 16 * 1024 * 1024
IMAGE_INTERVAL = 10
MAX_WORKERS = 8

MIN_REPLACEMENT_RATIO = 0.50

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [ESTONIA] %(levelname)s: %(message)s",
)

log = logging.getLogger("estonia")


def local_name(tag):
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def children(element, name):
    return [
        child
        for child in element.iter()
        if local_name(child.tag) == name
    ]


def first_text(element, name):
    for child in children(element, name):
        value = (child.text or "").strip()

        if value:
            return value

    return ""


def fetch_xml(url):
    """Download XML with retries for temporary server/network failures."""

    parsed_url = urlparse(url)

    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != "tarktee.transpordiamet.ee"
    ):
        raise RuntimeError("Refusing non-official DATEX URL")

    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):

        request = Request(
            url,
            headers={
                "User-Agent": "AntiAtlasDev-WorldLiveCameras/1.0",
                "Accept": "application/xml,text/xml,*/*",
                "Connection": "close",
            },
        )

        try:
            log.info(
                "Downloading DATEX feed (attempt %d/%d): %s",
                attempt,
                MAX_RETRIES,
                parsed_url.path,
            )

            with urlopen(request, timeout=TIMEOUT) as response:

                final_url = response.geturl()
                final_host = urlparse(final_url).hostname

                if final_host != "tarktee.transpordiamet.ee":
                    raise RuntimeError(
                        "Unexpected DATEX redirect destination"
                    )

                content_length = response.headers.get(
                    "Content-Length"
                )

                if content_length:
                    try:
                        size = int(content_length)
                    except ValueError:
                        size = 0

                    if size > MAX_XML_BYTES:
                        raise RuntimeError(
                            "DATEX XML exceeds size limit"
                        )

                body = response.read(MAX_XML_BYTES + 1)

                if not body:
                    raise RuntimeError(
                        "Empty DATEX response"
                    )

                if len(body) > MAX_XML_BYTES:
                    raise RuntimeError(
                        "DATEX XML exceeds size limit"
                    )

                root = ET.fromstring(body)

                log.info(
                    "DATEX feed downloaded successfully: %d bytes",
                    len(body),
                )

                return root

        except HTTPError as exc:

            last_error = exc

            # Retry temporary server errors and rate limiting.
            if exc.code not in (408, 425, 429, 500, 502, 503, 504):
                raise RuntimeError(
                    "Tark Tee HTTP error {} for {}".format(
                        exc.code,
                        parsed_url.path,
                    )
                ) from exc

            log.warning(
                "Temporary Tark Tee HTTP %d (attempt %d/%d)",
                exc.code,
                attempt,
                MAX_RETRIES,
            )

        except (
            TimeoutError,
            OSError,
            URLError,
        ) as exc:

            last_error = exc

            log.warning(
                "DATEX download failed (attempt %d/%d): %s",
                attempt,
                MAX_RETRIES,
                str(exc)[:200],
            )

        except ET.ParseError as exc:

            last_error = exc

            log.warning(
                "Invalid DATEX XML (attempt %d/%d): %s",
                attempt,
                MAX_RETRIES,
                str(exc)[:200],
            )

        if attempt < MAX_RETRIES:

            delay = RETRY_DELAYS[attempt - 1]

            log.info(
                "Retrying DATEX feed in %d seconds",
                delay,
            )

            time.sleep(delay)

    raise RuntimeError(
        "Tark Tee DATEX feed unavailable after {} attempts: {}".format(
            MAX_RETRIES,
            str(last_error)[:250],
        )
    ) from last_error


def parse_locations(root):
    """Return camera locations keyed by DATEX predefinedLocation ID."""

    locations = {}

    for element in children(root, "predefinedLocation"):

        camera_id = element.attrib.get("id", "").strip()

        if not camera_id:
            continue

        name = first_text(element, "value")

        if not name:
            name = "Estonia Road Camera"

        coordinates = children(
            element,
            "pointCoordinates",
        )

        if not coordinates:
            continue

        try:
            latitude = float(
                first_text(coordinates[0], "latitude")
            )

            longitude = float(
                first_text(coordinates[0], "longitude")
            )

        except (TypeError, ValueError):
            continue

        if not (
            21.0 <= longitude <= 28.5
            and 57.0 <= latitude <= 60.0
        ):
            continue

        locations[camera_id] = {
            "id": camera_id,
            "name": name,
            "latitude": latitude,
            "longitude": longitude,
        }

    return locations


def normalize_image_url(value):
    """Accept direct HTTPS images on the official Tark Tee host."""

    value = (value or "").strip()

    if not value:
        return None

    parsed = urlparse(value)

    if parsed.scheme != "https":
        return None

    if parsed.hostname != "tarktee.transpordiamet.ee":
        return None

    if parsed.port not in (None, 443):
        return None

    if parsed.query or parsed.fragment:
        return None

    path = parsed.path.lower()

    if not path.startswith("/images/"):
        return None

    if not path.endswith((".jpg", ".jpeg")):
        return None

    if ".." in path or "\\" in path:
        return None

    return value


def parse_images(root):
    """Map DATEX location IDs to their image URLs."""

    images = {}

    for view in children(root, "linearTrafficView"):

        references = children(
            view,
            "linearPredefinedLocationReference",
        )

        if not references:
            continue

        location_id = references[0].attrib.get(
            "id",
            "",
        ).strip()

        if not location_id:
            continue

        for record in children(
            view,
            "trafficViewRecord",
        ):

            address = first_text(
                record,
                "urlLinkAddress",
            )

            image_url = normalize_image_url(address)

            if image_url:
                images[location_id] = image_url
                break

    return images


def fetch_catalog():
    log.info(
        "Downloading official Tark Tee DATEX II feeds"
    )

    locations_root = fetch_xml(LOCATIONS_URL)

    time.sleep(2)

    images_root = fetch_xml(IMAGES_URL)

    locations = parse_locations(locations_root)
    images = parse_images(images_root)

    log.info(
        "DATEX locations: %d",
        len(locations),
    )

    log.info(
        "DATEX image records: %d",
        len(images),
    )

    cameras = []

    for camera_id, location in locations.items():

        image_url = images.get(camera_id)

        if not image_url:
            continue

        cameras.append({
            "id": camera_id,
            "name": location["name"],
            "image_url": image_url,
            "latitude": location["latitude"],
            "longitude": location["longitude"],
        })

    if not cameras:
        raise RuntimeError(
            "No cameras matched between DATEX locations and images"
        )

    log.info(
        "Matched cameras with current images: %d",
        len(cameras),
    )

    return cameras


def validate_camera(item):
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Estonia",
        city="Estonia",
        category="Traffic",
        url=item["image_url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL,
    )


def validate_all(cameras):
    verified = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = [
            executor.submit(validate_camera, camera)
            for camera in cameras
        ]

        for future in concurrent.futures.as_completed(futures):

            try:
                result = future.result()

                if result:
                    verified.append(result)

            except Exception as exc:
                log.warning(
                    "Camera validation failed: %s",
                    str(exc)[:180],
                )

    return verified


def main():
    log.info(
        "Starting Estonia / Tark Tee DATEX collection"
    )

    candidates = fetch_catalog()

    verified = validate_all(candidates)

    log.info(
        "Verified camera images: %d / %d",
        len(verified),
        len(candidates),
    )

    if not verified:
        raise RuntimeError(
            "No Estonian DATEX camera image passed validation; "
            "existing database records will be preserved"
        )

    publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: MIN_REPLACEMENT_RATIO,
        },
    )

    log.info(
        "Estonia collection completed: %d verified cameras",
        len(verified),
    )


if __name__ == "__main__":

    try:
        main()

    except Exception:

        log.exception(
            "Estonia collection failed; "
            "existing records should be preserved"
        )

        raise
