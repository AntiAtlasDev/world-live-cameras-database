
#!/usr/bin/env python3
"""Collect Swedish road cameras from the official Trafikverket API."""

import concurrent.futures
import json
import logging
import os
import re
import time

from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
)

from camera_common import (
    is_public_https,
    make_camera,
    publish_sources,
)


SOURCE = "sweden_trafikverket"

API_URL = "https://api.trafikinfo.trafikverket.se/v2/data.json"

SOURCE_URL = (
    "https://www.trafikverket.se/"
    "e-tjanster/trafikverkets-oppna-api-for-trafikinformation/"
)

API_KEY = os.environ.get("TRAFIKVERKET_API_KEY", "").strip()

TIMEOUT = 60
MAX_RESPONSE_SIZE = 32 * 1024 * 1024
MAX_WORKERS = 8
MAX_ATTEMPTS = 4
RETRY_DELAY = 5

MIN_REPLACEMENT_RATIO = 0.50


# Trafikverket Camera schema version 1.
# Both filters are grouped explicitly with AND.
QUERY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<REQUEST>
    <LOGIN authenticationkey="{api_key}" />
    <QUERY
        objecttype="Camera"
        schemaversion="1"
        limit="5000">
        <FILTER>
            <AND>
                <EQ name="Active" value="true" />
                <EQ name="Deleted" value="false" />
            </AND>
        </FILTER>
        <INCLUDE>Id</INCLUDE>
        <INCLUDE>Name</INCLUDE>
        <INCLUDE>Description</INCLUDE>
        <INCLUDE>Type</INCLUDE>
        <INCLUDE>PhotoUrl</INCLUDE>
        <INCLUDE>PhotoUrlFullsize</INCLUDE>
        <INCLUDE>PhotoTime</INCLUDE>
        <INCLUDE>Location</INCLUDE>
        <INCLUDE>RoadNumber</INCLUDE>
        <INCLUDE>Direction</INCLUDE>
        <INCLUDE>Geometry.WGS84</INCLUDE>
    </QUERY>
</REQUEST>
"""


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SWEDEN] %(levelname)s: %(message)s",
)

log = logging.getLogger("sweden")


class NoRedirectHandler(HTTPRedirectHandler):
    """Do not follow unexpected API redirects."""

    def redirect_request(
        self,
        req,
        fp,
        code,
        msg,
        headers,
        newurl,
    ):
        return None


HTTP_OPENER = build_opener(NoRedirectHandler())


def clean(value, fallback=""):
    if value is None:
        return fallback

    value = " ".join(str(value).split())

    return value or fallback


def get_value(item, *names):
    """Read a field without depending on JSON key casing."""
    if not isinstance(item, dict):
        return None

    normalized = {
        str(key).lower(): value
        for key, value in item.items()
    }

    for name in names:
        value = normalized.get(name.lower())

        if value is not None and clean(value):
            return value

    return None


def escape_xml_attribute(value):
    """Escape an API key before inserting it into XML."""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("'", "&apos;")
    )


def request_catalog():
    """Send the official Trafikverket API query."""
    if not API_KEY:
        raise RuntimeError(
            "Missing TRAFIKVERKET_API_KEY environment variable"
        )

    if not is_public_https(API_URL):
        raise RuntimeError(
            "Trafikverket API URL failed public HTTPS validation"
        )

    xml = QUERY_XML.format(
        api_key=escape_xml_attribute(API_KEY)
    )

    request = Request(
        API_URL,
        data=xml.encode("utf-8"),
        headers={
            "User-Agent": "WorldLiveCamerasDatabase/1.4",
            "Content-Type": "text/xml; charset=utf-8",
            "Accept": "application/json",
        },
        method="POST",
    )

    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            log.info(
                "Requesting Trafikverket camera catalog "
                "(attempt %d/%d)",
                attempt,
                MAX_ATTEMPTS,
            )

            with HTTP_OPENER.open(
                request,
                timeout=TIMEOUT,
            ) as response:

                final_url = response.geturl()

                if not is_public_https(final_url):
                    raise RuntimeError(
                        "Unexpected API response destination"
                    )

                body = response.read(
                    MAX_RESPONSE_SIZE + 1
                )

                if len(body) > MAX_RESPONSE_SIZE:
                    raise RuntimeError(
                        "Trafikverket response exceeded size limit"
                    )

            result = json.loads(
                body.decode("utf-8-sig")
            )

            if not isinstance(result, dict):
                raise RuntimeError(
                    "Invalid Trafikverket JSON response"
                )

            if result.get("ERROR"):
                raise RuntimeError(
                    "Trafikverket API error: {}".format(
                        str(result["ERROR"])[:1000]
                    )
                )

            return result

        except HTTPError as exc:
            last_error = exc

            error_body = ""

            try:
                error_body = exc.read(4096).decode(
                    "utf-8",
                    errors="replace",
                ).strip()
            except Exception:
                pass

            log.error(
                "Trafikverket HTTP error: %s",
                str(exc)[:200],
            )

            if error_body:
                log.error(
                    "Trafikverket error response: %s",
                    error_body[:3000],
                )

            # HTTP 400 is normally a malformed query or invalid field.
            # Retrying the same request will not fix that problem.
            if exc.code == 400:
                raise RuntimeError(
                    "Trafikverket rejected the camera query "
                    "with HTTP 400. Response: {}".format(
                        error_body[:2000] or "No response body"
                    )
                ) from exc

        except (
            URLError,
            TimeoutError,
            OSError,
            ValueError,
            RuntimeError,
        ) as exc:
            last_error = exc

            log.warning(
                "Trafikverket request failed: %s",
                str(exc)[:500],
            )

        if attempt < MAX_ATTEMPTS:
            delay = RETRY_DELAY * attempt

            log.info(
                "Retrying in %d seconds",
                delay,
            )

            time.sleep(delay)

    raise RuntimeError(
        "Trafikverket API unavailable after {} attempts: {}".format(
            MAX_ATTEMPTS,
            str(last_error)[:500],
        )
    )


def extract_camera_records(data):
    """Extract Camera objects from the Trafikverket JSON response."""
    response = get_value(data, "RESPONSE")

    if not isinstance(response, dict):
        raise RuntimeError(
            "Trafikverket response does not contain RESPONSE"
        )

    results = get_value(response, "RESULT")

    if not isinstance(results, list) or not results:
        raise RuntimeError(
            "Trafikverket response does not contain RESULT records"
        )

    cameras = []

    for result in results:
        if not isinstance(result, dict):
            continue

        records = get_value(result, "Camera")

        if isinstance(records, dict):
            records = [records]

        if isinstance(records, list):
            cameras.extend(
                item
                for item in records
                if isinstance(item, dict)
            )

    if not cameras:
        raise RuntimeError(
            "No Camera objects were returned by Trafikverket"
        )

    return cameras


def extract_coordinates(camera):
    """Read WGS84 coordinates from the Camera geometry."""
    geometry = get_value(
        camera,
        "Geometry",
    )

    if not isinstance(geometry, dict):
        return None

    wgs84 = get_value(
        geometry,
        "WGS84",
    )

    if isinstance(wgs84, dict):
        longitude = get_value(
            wgs84,
            "longitude",
            "lon",
            "x",
        )

        latitude = get_value(
            wgs84,
            "latitude",
            "lat",
            "y",
        )

        try:
            return float(latitude), float(longitude)
        except (TypeError, ValueError):
            return None

    if isinstance(wgs84, (list, tuple)) and len(wgs84) >= 2:
        try:
            return float(wgs84[1]), float(wgs84[0])
        except (TypeError, ValueError):
            return None

    # Trafikverket commonly returns WGS84 as WKT:
    # POINT (longitude latitude)
    if isinstance(wgs84, str):
        match = re.search(
            r"POINT\s*\(\s*(-?\d+(?:\.\d+)?)"
            r"\s+(-?\d+(?:\.\d+)?)\s*\)",
            wgs84,
            re.IGNORECASE,
        )

        if match:
            try:
                longitude = float(match.group(1))
                latitude = float(match.group(2))

                return latitude, longitude

            except (TypeError, ValueError):
                return None

    return None


def normalize_image_url(camera):
    """Prefer the full-size official image URL."""
    value = get_value(
        camera,
        "PhotoUrlFullsize",
        "PhotoUrl",
    )

    value = clean(value)

    if not value:
        return None

    url = urljoin(API_URL, value)

    try:
        parsed = urlparse(url)

        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return None

        if parsed.port not in (None, 443):
            return None

        return url

    except (TypeError, ValueError):
        return None


def parse_camera(camera):
    """Convert one Trafikverket camera into a candidate record."""
    camera_id = clean(
        get_value(camera, "Id")
    )

    if not camera_id:
        return None

    coordinates = extract_coordinates(camera)

    if not coordinates:
        return None

    latitude, longitude = coordinates

    # Approximate Swedish geographic bounds.
    if not (
        55.0 <= latitude <= 69.5
        and 10.5 <= longitude <= 24.5
    ):
        return None

    image_url = normalize_image_url(camera)

    if not image_url:
        return None

    camera_type = clean(
        get_value(camera, "Type"),
        "Traffic camera",
    )

    name = clean(
        get_value(camera, "Name"),
        "Sweden Road Camera",
    )

    description = clean(
        get_value(camera, "Description")
    )

    location = clean(
        get_value(camera, "Location"),
        "Sweden",
    )

    road_number = clean(
        get_value(camera, "RoadNumber")
    )

    direction = clean(
        get_value(camera, "Direction")
    )

    details = [
        value
        for value in (
            road_number,
            direction,
        )
        if value
    ]

    if details:
        name += " - " + " / ".join(details)

    if description and name.lower() == "sweden road camera":
        name = description

    return {
        "id": camera_id,
        "name": name,
        "city": location,
        "category": camera_type,
        "url": image_url,
        "latitude": latitude,
        "longitude": longitude,
    }


def build_candidates(records):
    """Build unique camera candidates."""
    candidates = []
    seen_ids = set()
    seen_urls = set()

    for record in records:
        camera = parse_camera(record)

        if not camera:
            continue

        normalized_url = camera["url"].split("#", 1)[0]

        if camera["id"] in seen_ids:
            continue

        if normalized_url in seen_urls:
            continue

        seen_ids.add(camera["id"])
        seen_urls.add(normalized_url)

        candidates.append(camera)

    log.info(
        "Usable Swedish camera candidates: %d",
        len(candidates),
    )

    return candidates


def validate_camera(item):
    """Validate the live image through camera_common."""
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Sweden",
        city=item["city"],
        category=item["category"],
        url=item["url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=1,
    )


def validate_all(candidates):
    """Validate images concurrently."""
    verified = []

    log.info(
        "Validating %d Swedish camera images...",
        len(candidates),
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = [
            executor.submit(validate_camera, item)
            for item in candidates
        ]

        for future in concurrent.futures.as_completed(futures):
            try:
                camera = future.result()

                if camera:
                    verified.append(camera)

            except Exception as exc:
                log.warning(
                    "Camera validation failed: %s",
                    str(exc)[:160],
                )

    verified.sort(
        key=lambda camera: camera.get("id", "")
    )

    return verified


def main():
    log.info("Starting Sweden Trafikverket collection")

    try:
        data = request_catalog()

        records = extract_camera_records(data)

        log.info(
            "Trafikverket returned %d Camera objects",
            len(records),
        )

        candidates = build_candidates(records)

        if not candidates:
            raise RuntimeError(
                "No usable Swedish camera image candidates found"
            )

        verified = validate_all(candidates)

        log.info(
            "Verified Swedish images: %d / %d",
            len(verified),
            len(candidates),
        )

        if not verified:
            raise RuntimeError(
                "No Swedish camera images passed validation"
            )

        result = publish_sources(
            {SOURCE: verified},
            replacement_ratios={
                SOURCE: MIN_REPLACEMENT_RATIO,
            },
        )

        log.info(
            "Sweden completed: %d verified cameras; "
            "database contains %d cameras",
            len(verified),
            result["cameraCount"],
        )

        return 0

    except Exception as exc:
        log.exception(
            "Sweden collection failed: %s",
            exc,
        )

        log.warning(
            "Existing Swedish records are preserved "
            "because publication was not completed."
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
