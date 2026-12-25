#!/usr/bin/env python3
"""Collect public NSW and Queensland traffic cameras and merge them safely."""

import concurrent.futures
import ipaddress
import json
import re
import socket
import time

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


# ==================================================
# Configuration
# ==================================================

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "cameras.json"

USER_AGENT = "WorldLiveCamerasDatabase/1.6"
TIMEOUT = 30
MAX_API_BYTES = 32 * 1024 * 1024
IMAGE_CHECK_BYTES = 64 * 1024
IMAGE_WORKERS = 12
MIN_REPLACEMENT_RATIO = 0.50
MAX_PAGES = 10000

HTTP_RETRIES = 4
IMAGE_RETRIES = 3
RETRY_BASE_SECONDS = 2
MAX_RETRY_SECONDS = 30

RETRYABLE_HTTP_CODES = {
    408, 425, 429, 500, 502, 503, 504
}


SOURCES = {
    "nsw": {
        "prefix": "nsw_",
        "provider": "Transport for NSW",
        "service_url": (
            "https://portal.data.nsw.gov.au/arcgis/rest/services/"
            "Hosted/TfNSW_Traffic_Cameras_Public/FeatureServer/0"
        ),
        "query_url": (
            "https://portal.data.nsw.gov.au/arcgis/rest/services/"
            "Hosted/TfNSW_Traffic_Cameras_Public/FeatureServer/0/query"
        ),
        "page_size": 1000,
    },

    "qld": {
        "prefix": "qld_",
        "provider": "Queensland Department of Transport and Main Roads",
        "service_url": (
            "https://spatial-gis.information.qld.gov.au/arcgis/rest/"
            "services/Transportation/StateRoadInformation/MapServer/4"
        ),
        "query_url": (
            "https://spatial-gis.information.qld.gov.au/arcgis/rest/"
            "services/Transportation/StateRoadInformation/MapServer/4/query"
        ),
        "page_size": 2000,
    },
}


# ==================================================
# Logging and text helpers
# ==================================================

def log(message):
    print(message, flush=True)


def clean(value, default=""):
    if value is None:
        return default

    value = str(value).strip()
    return value if value else default


def safe_id(value):
    return re.sub(
        r"[^A-Za-z0-9_.-]+",
        "_",
        clean(value)
    ).strip("_")


def as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ==================================================
# Public URL validation
# ==================================================

def is_public_url(url, allowed_schemes=("https",)):
    """Reject local/private destinations and unsafe redirects."""

    try:
        parsed = urlparse(str(url))

        scheme = parsed.scheme.lower()
        host = parsed.hostname

        if scheme not in allowed_schemes or not host:
            return False

        if parsed.username or parsed.password:
            return False

        host = host.rstrip(".").lower()

        if host == "localhost" or host.endswith(
            (".localhost", ".local")
        ):
            return False

        port = parsed.port or (
            443 if scheme == "https" else 80
        )

        addresses = {
            ipaddress.ip_address(
                item[4][0].split("%", 1)[0]
            )
            for item in socket.getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM
            )
        }

        return bool(addresses) and all(
            address.is_global for address in addresses
        )

    except (OSError, ValueError, TypeError):
        return False


# ==================================================
# HTTP retry helpers
# ==================================================

def retry_delay(attempt, response=None):
    """
    Calculate a bounded retry delay.

    Respect Retry-After when the server provides it.
    """

    if response is not None:
        retry_after = response.headers.get("Retry-After")

        if retry_after:
            try:
                seconds = float(retry_after)

                return min(
                    max(seconds, 1),
                    MAX_RETRY_SECONDS
                )

            except (TypeError, ValueError):
                try:
                    retry_date = parsedate_to_datetime(
                        retry_after
                    )

                    seconds = (
                        retry_date
                        - datetime.now(timezone.utc)
                    ).total_seconds()

                    return min(
                        max(seconds, 1),
                        MAX_RETRY_SECONDS
                    )

                except (TypeError, ValueError, OverflowError):
                    pass

    return min(
        RETRY_BASE_SECONDS * (2 ** attempt),
        MAX_RETRY_SECONDS
    )


def read_limited(response, limit):
    body = response.read(limit + 1)

    if len(body) > limit:
        raise ValueError(
            "Response exceeded configured size limit"
        )

    return body


# ==================================================
# JSON API requests
# ==================================================

def fetch_json(url):
    """
    Fetch JSON with retries for temporary server failures.

    Permanent HTTP errors are not retried.
    """

    if not is_public_url(url):
        raise ValueError(
            "Rejected non-public HTTPS API URL"
        )

    last_error = None

    for attempt in range(HTTP_RETRIES):

        request = Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": (
                    "application/json, "
                    "application/geo+json, "
                    "*/*"
                ),
                "Cache-Control": "no-cache",
            },
        )

        try:

            with urlopen(
                request,
                timeout=TIMEOUT
            ) as response:

                final_url = response.geturl()

                if not is_public_url(final_url):
                    raise ValueError(
                        "API redirected to a non-public URL"
                    )

                body = read_limited(
                    response,
                    MAX_API_BYTES
                )

            data = json.loads(
                body.decode("utf-8-sig")
            )

            if not isinstance(data, dict):
                raise ValueError(
                    "ArcGIS returned a non-object response"
                )

            if data.get("error"):
                error = data["error"]

                if isinstance(error, dict):
                    message = clean(
                        error.get("message"),
                        "unknown ArcGIS error"
                    )
                    code = error.get("code")
                else:
                    message = clean(
                        error,
                        "unknown ArcGIS error"
                    )
                    code = None

                # ArcGIS sometimes reports temporary server errors
                # inside a JSON response rather than HTTP status.
                if (
                    code in RETRYABLE_HTTP_CODES
                    and attempt < HTTP_RETRIES - 1
                ):
                    delay = retry_delay(attempt)

                    log(
                        f"API temporary error {code}; "
                        f"retrying in {delay:.1f}s "
                        f"({attempt + 1}/{HTTP_RETRIES})"
                    )

                    time.sleep(delay)
                    continue

                raise ValueError(
                    f"ArcGIS error {code}: {message}"
                )

            return data

        except HTTPError as exc:

            last_error = exc

            if (
                exc.code not in RETRYABLE_HTTP_CODES
                or attempt >= HTTP_RETRIES - 1
            ):
                raise

            delay = retry_delay(
                attempt,
                exc
            )

            log(
                f"HTTP {exc.code}; retrying API request "
                f"in {delay:.1f}s "
                f"({attempt + 1}/{HTTP_RETRIES})"
            )

            time.sleep(delay)

        except (
            URLError,
            TimeoutError,
            ConnectionError
        ) as exc:

            last_error = exc

            if attempt >= HTTP_RETRIES - 1:
                raise

            delay = retry_delay(attempt)

            log(
                f"Temporary network error: {exc}; "
                f"retrying in {delay:.1f}s "
                f"({attempt + 1}/{HTTP_RETRIES})"
            )

            time.sleep(delay)

    if last_error:
        raise last_error

    raise RuntimeError(
        "API request failed without a response"
    )


# ==================================================
# Image validation
# ==================================================

def image_magic(body):
    """Recognize common image file signatures."""

    if not body:
        return False

    return (
        body.startswith(b"\xff\xd8\xff")
        or body.startswith(b"\x89PNG\r\n\x1a\n")
        or body.startswith(b"GIF8")
        or body.startswith(b"BM")
        or body.startswith(b"II*\x00")
        or body.startswith(b"MM\x00*")
        or (
            len(body) >= 12
            and body.startswith(b"RIFF")
            and body[8:12] == b"WEBP"
        )
    )


def check_image_request(url, use_range):
    """
    Perform one image request.

    A second request without Range is useful for servers that
    reject or mishandle partial-content requests.
    """

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": (
            "image/jpeg,image/png,image/webp,"
            "image/gif,image/*,*/*;q=0.5"
        ),
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    if use_range:
        headers["Range"] = (
            f"bytes=0-{IMAGE_CHECK_BYTES - 1}"
        )

    request = Request(
        url,
        headers=headers
    )

    with urlopen(
        request,
        timeout=TIMEOUT
    ) as response:

        final_url = response.geturl()

        if not is_public_url(
            final_url,
            ("http", "https")
        ):
            return False

        content_type = clean(
            response.headers.get("Content-Type")
        ).lower()

        # Never accept a web page or JSON response as an image.
        if (
            "text/html" in content_type
            or "application/json" in content_type
            or "text/plain" in content_type
            or "xml" in content_type
        ):
            return False

        body = response.read(
            IMAGE_CHECK_BYTES
        )

        return image_magic(body)


def image_is_live(url):
    """
    Validate a direct image URL.

    First try a partial request. If that fails, retry using
    a normal GET request without the Range header.

    HTML pages are always rejected.
    """

    if not is_public_url(
        url,
        ("http", "https")
    ):
        return False

    last_error = None

    for attempt in range(IMAGE_RETRIES):

        # Attempt 1 uses Range.
        # Later attempts use a normal GET request.
        use_range = attempt == 0

        try:

            if check_image_request(
                url,
                use_range
            ):
                return True

            # A valid HTTP response with non-image content
            # is not accepted as a camera image.
            return False

        except HTTPError as exc:

            last_error = exc

            # A server may reject Range requests.
            # The next attempt will use a normal GET.
            if attempt >= IMAGE_RETRIES - 1:
                break

            if exc.code not in (
                403, 408, 416, 425, 429,
                500, 502, 503, 504
            ):
                return False

            delay = retry_delay(
                attempt,
                exc
            )

            time.sleep(delay)

        except (
            URLError,
            TimeoutError,
            ConnectionError,
            OSError
        ) as exc:

            last_error = exc

            if attempt >= IMAGE_RETRIES - 1:
                break

            delay = retry_delay(attempt)
            time.sleep(delay)

        except ValueError:
            return False

    if last_error:
        return False

    return False


# ==================================================
# ArcGIS pagination
# ==================================================

def arcgis_pages(source):
    cfg = SOURCES[source]

    offset = 0
    previous_first_id = None

    for page_number in range(1, MAX_PAGES + 1):

        params = {
            "where": "1=1",
            "outFields": "*",
            "returnGeometry": "true",
            "outSR": "4326",
            "orderByFields": "OBJECTID ASC",
            "resultOffset": offset,
            "resultRecordCount": cfg["page_size"],
            "f": "geojson",
        }

        url = (
            cfg["query_url"]
            + "?"
            + urlencode(params)
        )

        payload = fetch_json(url)

        features = payload.get("features")

        if not isinstance(features, list):
            raise ValueError(
                f"{source.upper()}: ArcGIS response "
                "has no features array"
            )

        if not features:
            return

        first_feature = features[0] if features else {}
        first_props = first_feature.get("properties") or {}

        first_id = clean(
            first_props.get("objectid")
            or first_props.get("OBJECTID")
            or first_feature.get("id")
        )

        if first_id and first_id == previous_first_id:
            raise ValueError(
                f"{source.upper()}: repeated ArcGIS page detected"
            )

        previous_first_id = first_id

        yield page_number, features

        if len(features) < cfg["page_size"]:
            return

        offset += len(features)

    raise RuntimeError(
        f"{source.upper()}: pagination safety limit reached"
    )


# ==================================================
# Camera conversion
# ==================================================

def make_camera(source, feature):

    cfg = SOURCES[source]

    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}

    coordinates = geometry.get("coordinates")

    if not isinstance(coordinates, (list, tuple)):
        return None

    if len(coordinates) < 2:
        return None

    longitude = as_float(coordinates[0])
    latitude = as_float(coordinates[1])

    if longitude is None or latitude is None:
        return None

    if not (
        -180 <= longitude <= 180
        and -90 <= latitude <= 90
    ):
        return None

    if source == "nsw":

        raw_id = (
            properties.get("id")
            or feature.get("id")
            or properties.get("objectid")
            or properties.get("OBJECTID")
        )

        camera_name = clean(
            properties.get("title")
            or properties.get("view")
        )

        city = clean(
            properties.get("region"),
            "New South Wales"
        )

        image_url = clean(
            properties.get("href")
        )

    else:

        raw_id = (
            properties.get("camera_id")
            or properties.get("CAMERA_ID")
            or properties.get("objectid")
            or properties.get("OBJECTID")
            or feature.get("id")
        )

        camera_name = clean(
            properties.get("description")
        )

        city = clean(
            properties.get("locality")
            or properties.get("district"),
            "Queensland"
        )

        # Queensland's official data identifies image_url
        # as the current JPEG image URL.
        image_url = clean(
            properties.get("image_url")
        )

    camera_id = safe_id(raw_id)

    if not camera_id or not camera_name or not image_url:
        return None

    if not is_public_url(
        image_url,
        ("http", "https")
    ):
        return None

    return {
        "id": cfg["prefix"] + camera_id,
        "name": camera_name,
        "country": "Australia",
        "city": city,
        "category": "Traffic",
        "streamUrl": image_url,
        "latitude": latitude,
        "longitude": longitude,
        "streamType": "IMAGE",
        "attribution": cfg["provider"],
        "sourceUrl": cfg["service_url"],
        "imageUpdateIntervalMinutes": 1,
    }


# ==================================================
# Collect one source
# ==================================================

def collect(source):

    candidates = []
    seen_ids = set()
    seen_urls = set()

    for page_number, features in arcgis_pages(source):

        for feature in features:

            if not isinstance(feature, dict):
                continue

            camera = make_camera(
                source,
                feature
            )

            if camera is None:
                continue

            camera_id = camera["id"]
            image_url = camera["streamUrl"].strip().lower()

            if (
                camera_id in seen_ids
                or image_url in seen_urls
            ):
                continue

            seen_ids.add(camera_id)
            seen_urls.add(image_url)

            candidates.append(camera)

        log(
            f"{source.upper()}: page {page_number}; "
            f"{len(features)} features; "
            f"{len(candidates)} candidates"
        )

    if not candidates:
        return []

    valid = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:

        checks = executor.map(
            lambda camera: image_is_live(
                camera["streamUrl"]
            ),
            candidates,
        )

        for camera, is_valid in zip(
            candidates,
            checks
        ):

            if is_valid:
                valid.append(camera)

    log(
        f"{source.upper()}: {len(valid)} verified image URLs "
        f"from {len(candidates)} candidates"
    )

    return valid


# ==================================================
# Database loading
# ==================================================

def load_database():

    if not DB.exists():

        return {
            "schemaVersion": 1,
            "generatedAt": None,
            "cameraCount": 0,
            "cameras": [],
        }

    with DB.open(
        "r",
        encoding="utf-8"
    ) as handle:

        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Existing cameras.json is invalid; refusing to overwrite"
        )

    for camera in data["cameras"]:

        if (
            not isinstance(camera, dict)
            or not camera.get("id")
        ):
            raise ValueError(
                "Existing cameras.json contains an invalid camera record"
            )

    return data


# ==================================================
# Safe merge
# ==================================================

def merge_source(merged, source, found):

    cfg = SOURCES[source]
    prefix = cfg["prefix"]

    old_count = sum(
        1
        for camera_id in merged
        if camera_id.startswith(prefix)
    )

    if not found:

        log(
            f"{source.upper()}: no verified cameras; "
            f"preserving {old_count} old records"
        )

        return False

    if (
        old_count
        and len(found) < old_count * MIN_REPLACEMENT_RATIO
    ):

        log(
            f"{source.upper()}: only {len(found)} verified cameras "
            f"versus {old_count} existing; below the 50% "
            "safety threshold. Preserving old records."
        )

        return False

    # Replace only this source's own records.
    # All other countries and manually added cameras remain untouched.

    for camera_id in list(merged):

        if camera_id.startswith(prefix):
            del merged[camera_id]

    for camera in found:
        merged[camera["id"]] = camera

    log(
        f"{source.upper()}: replaced {old_count} records "
        f"with {len(found)} verified records"
    )

    return True


# ==================================================
# Main
# ==================================================

def main():

    data = load_database()

    merged = {
        camera["id"]: camera
        for camera in data["cameras"]
    }

    updated_sources = []

    for source in SOURCES:

        try:

            found = collect(source)

            if merge_source(
                merged,
                source,
                found
            ):
                updated_sources.append(source)

        except Exception as exc:

            # A source failure must not affect the other source.
            log(
                f"{source.upper()}: FAILED; "
                f"old records preserved: {exc}"
            )

    if not updated_sources:

        log(
            "Australia: no source was safely updated; "
            "database left unchanged"
        )

        return 1

    cameras = sorted(
        merged.values(),
        key=lambda item: (
            clean(item.get("country")).casefold(),
            clean(item.get("city")).casefold(),
            clean(item.get("name")).casefold(),
        ),
    )

    output = {
        "schemaVersion": data.get("schemaVersion", 1),
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "cameraCount": len(cameras),
        "cameras": cameras,
    }

    DB.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temporary_file = DB.with_suffix(".tmp")

    with temporary_file.open(
        "w",
        encoding="utf-8"
    ) as handle:

        json.dump(
            output,
            handle,
            ensure_ascii=False,
            indent=2
        )

        handle.write("\n")

    temporary_file.replace(DB)

    log(
        f"Australia update complete: {len(cameras)} total cameras; "
        f"updated sources: {', '.join(updated_sources)}"
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
