
#!/usr/bin/env python3
"""Collect official NSW and Queensland traffic cameras safely."""

import concurrent.futures
import ipaddress
import json
import os
import re
import socket
import time

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "cameras.json"

API_UA = "WorldLiveCamerasDatabase/1.5"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

TIMEOUT = 30
MAX_API_SIZE = 32 * 1024 * 1024
IMAGE_READ_SIZE = 65536
IMAGE_WORKERS = 8
IMAGE_RETRIES = 2
MIN_REPLACEMENT_RATIO = 0.50
MAX_ARCGIS_PAGES = 100

QLD_PUBLIC_API_KEY = "3e83add325cbb69ac4d8e5bf433d770b"

NSW_API = "https://api.transport.nsw.gov.au/v1/live/cameras"
QLD_API = "https://api.qldtraffic.qld.gov.au/v1/webcams"

NSW_ARCGIS = (
    "https://portal.data.nsw.gov.au/arcgis/rest/services/"
    "Hosted/TfNSW_Traffic_Cameras_Public/FeatureServer/0/query"
)

QLD_ARCGIS = (
    "https://spatial-gis.information.qld.gov.au/arcgis/rest/"
    "services/Transportation/StateRoadInformation/MapServer/4/query"
)

SOURCES = {
    "nsw": {
        "prefix": "nsw_",
        "provider": "Transport for NSW",
        "fallback_url": NSW_ARCGIS,
    },
    "qld": {
        "prefix": "qld_",
        "provider": "Queensland Department of Transport and Main Roads",
        "fallback_url": QLD_ARCGIS,
    },
}


def log(message):
    print(message, flush=True)


def clean(value, default=""):
    if value is None:
        return default
    value = str(value).strip()
    return value or default


def first_value(*values):
    for value in values:
        if value is not None and str(value).strip():
            return value
    return None


def safe_id(value):
    return re.sub(
        r"[^A-Za-z0-9_.-]+",
        "_",
        clean(value)
    ).strip("_")


def as_float(value):
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def valid_coordinates(lat, lon):
    return (
        lat is not None
        and lon is not None
        and -90 <= lat <= 90
        and -180 <= lon <= 180
    )


def public_url(url, schemes=("https",)):
    """Reject non-public hosts before making outbound requests."""
    try:
        parsed = urlparse(url)

        if parsed.scheme.lower() not in schemes:
            return False

        if not parsed.hostname:
            return False

        host = parsed.hostname.lower()

        if (
            host == "localhost"
            or host.endswith((".localhost", ".local"))
        ):
            return False

        port = parsed.port or (
            443 if parsed.scheme.lower() == "https" else 80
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

    except Exception:
        return False


def fetch_json(url, headers=None, retries=0):
    """
    Fetch JSON safely, with optional retries for temporary errors.

    Retries are opt-in so existing NSW and ArcGIS request behaviour
    remains unchanged. Queensland uses a small retry budget for
    HTTP 429 and temporary server/network failures.
    """
    if not public_url(url):
        raise ValueError("Rejected non-public HTTPS API URL")

    request_headers = {
        "User-Agent": API_UA,
        "Accept": "application/geo+json,application/json",
        "Cache-Control": "no-cache",
    }

    if headers:
        request_headers.update(headers)

    request = Request(url, headers=request_headers)

    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=TIMEOUT) as response:
                if not public_url(response.geturl()):
                    raise ValueError(
                        "API redirected to a non-public URL"
                    )

                body = response.read(MAX_API_SIZE + 1)

            if len(body) > MAX_API_SIZE:
                raise ValueError(
                    "API response exceeded size limit"
                )

            payload = json.loads(body.decode("utf-8-sig"))

            if isinstance(payload, dict) and payload.get("error"):
                raise ValueError(
                    clean(payload.get("error"), "Unknown API error")
                )

            return payload

        except HTTPError as exc:
            retryable = exc.code in (429, 500, 502, 503, 504)

            if not retryable or attempt >= retries:
                raise

            retry_after = clean(
                exc.headers.get("Retry-After")
                if exc.headers else ""
            )

            delay = None

            if retry_after:
                try:
                    delay = max(0.0, float(retry_after))
                except ValueError:
                    try:
                        retry_date = parsedate_to_datetime(
                            retry_after
                        )

                        if retry_date.tzinfo is None:
                            retry_date = retry_date.replace(
                                tzinfo=timezone.utc
                            )

                        delay = max(
                            0.0,
                            (
                                retry_date
                                - datetime.now(timezone.utc)
                            ).total_seconds()
                        )

                    except (
                        TypeError,
                        ValueError,
                        OverflowError
                    ):
                        delay = None

            if delay is None:
                delay = min(
                    5.0 * (2 ** attempt),
                    30.0
                )

            # Avoid an unexpectedly long pause from a malformed header.
            delay = min(delay, 60.0)

            log(
                f"API HTTP {exc.code}; retry "
                f"{attempt + 1}/{retries} in {delay:.1f}s"
            )

            exc.close()
            time.sleep(delay)

        except (
            URLError,
            TimeoutError,
            OSError
        ) as exc:
            if attempt >= retries:
                raise

            delay = min(
                5.0 * (2 ** attempt),
                30.0
            )

            log(
                f"API connection error ({str(exc)[:120]}); retry "
                f"{attempt + 1}/{retries} in {delay:.1f}s"
            )

            time.sleep(delay)

    raise RuntimeError("API request failed after retry limit")


def image_magic(body):
    return (
        body.startswith(b"\xff\xd8\xff")
        or body.startswith(b"\x89PNG\r\n\x1a\n")
        or body.startswith(b"GIF8")
        or (
            body.startswith(b"RIFF")
            and body[8:12] == b"WEBP"
        )
    )


def image_is_live(url):
    """
    Check the beginning of an image.

    NSW image servers may return an HTML placeholder to generic
    HTTP clients. Use a normal browser User-Agent and Referer.
    Read only the first 64 KB because some servers ignore Range.
    """
    if not public_url(url, ("http", "https")):
        return False

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": (
            "image/avif,image/webp,image/apng,"
            "image/svg+xml,image/*,*/*;q=0.8"
        ),
        "Accept-Language": "en-AU,en;q=0.9",
        "Referer": "https://www.livetraffic.com/",
        "Range": "bytes=0-65535",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    # The NSW image service is particularly sensitive to client headers.
    if (
        host.endswith("transport.nsw.gov.au")
        or host.endswith("rms.nsw.gov.au")
        or host.endswith("livettraffic.com")
        or host.endswith("livetraffic.com")
    ):
        headers["User-Agent"] = BROWSER_UA

    for attempt in range(IMAGE_RETRIES + 1):
        try:
            request = Request(url, headers=headers)

            with urlopen(request, timeout=TIMEOUT) as response:
                final_url = response.geturl()

                if not public_url(
                    final_url,
                    ("http", "https")
                ):
                    return False

                content_type = clean(
                    response.headers.get("Content-Type")
                ).lower()

                if any(
                    item in content_type
                    for item in (
                        "text/html",
                        "application/json",
                        "text/xml",
                        "application/xml",
                    )
                ):
                    return False

                # Do not reject a valid image just because the server
                # ignored Range and the complete image is larger.
                body = response.read(IMAGE_READ_SIZE)

                if image_magic(body):
                    return True

                # NSW documentation specifies JPEG images.
                if (
                    "image/jpeg" in content_type
                    and body.startswith(b"\xff\xd8")
                ):
                    return True

                return False

        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
            ValueError,
        ):
            if attempt < IMAGE_RETRIES:
                time.sleep(1.5 * (attempt + 1))

    return False


def extract_coordinates(feature):
    geometry = feature.get("geometry") or {}
    coordinates = geometry.get("coordinates") or []

    if (
        isinstance(coordinates, (list, tuple))
        and len(coordinates) >= 2
    ):
        lon = as_float(coordinates[0])
        lat = as_float(coordinates[1])

        if valid_coordinates(lat, lon):
            return lat, lon

    props = feature.get("properties") or {}

    lat = as_float(first_value(
        props.get("latitude"),
        props.get("LATITUDE"),
        props.get("lat"),
    ))

    lon = as_float(first_value(
        props.get("longitude"),
        props.get("LONGITUDE"),
        props.get("lon"),
    ))

    if valid_coordinates(lat, lon):
        return lat, lon

    return None, None


def make_camera(source, feature, source_url):
    cfg = SOURCES[source]

    if not isinstance(feature, dict):
        return None

    props = feature.get("properties") or {}

    if source == "nsw":
        camera_id = first_value(
            props.get("id"),
            feature.get("id"),
            props.get("objectid"),
            props.get("OBJECTID"),
        )

        name = first_value(
            props.get("title"),
            props.get("view"),
            props.get("description"),
        )

        city = first_value(
            props.get("suburb"),
            props.get("region"),
            "New South Wales",
        )

        image_url = first_value(
            props.get("href"),
            props.get("image_url"),
            props.get("imageUrl"),
        )

    else:
        camera_id = first_value(
            props.get("id"),
            props.get("camera_id"),
            props.get("CAMERA_ID"),
            props.get("objectid"),
            props.get("OBJECTID"),
            feature.get("id"),
        )

        name = first_value(
            props.get("description"),
            props.get("title"),
            props.get("name"),
        )

        city = first_value(
            props.get("locality"),
            props.get("district"),
            props.get("suburb"),
            "Queensland",
        )

        image_url = first_value(
            props.get("image_url"),
            props.get("imageUrl"),
            props.get("href"),
        )

    camera_id = safe_id(camera_id)
    name = clean(name)
    city = clean(city)
    image_url = clean(image_url)

    lat, lon = extract_coordinates(feature)

    if not camera_id or not image_url:
        return None

    if not valid_coordinates(lat, lon):
        return None

    parsed = urlparse(image_url)

    if parsed.scheme.lower() not in ("http", "https"):
        return None

    if not name:
        name = f"{source.upper()} Camera {camera_id}"

    return {
        "id": cfg["prefix"] + camera_id,
        "name": name,
        "country": "Australia",
        "city": city,
        "category": "Traffic",
        "streamUrl": image_url,
        "latitude": lat,
        "longitude": lon,
        "streamType": "IMAGE",
        "attribution": cfg["provider"],
        "sourceUrl": source_url,
        "imageUpdateIntervalMinutes": 1,
    }


def validate_candidates(candidates, source):
    unique = []
    seen_ids = set()
    seen_urls = set()

    for camera in candidates:
        if not camera:
            continue

        camera_id = camera["id"]
        image_url = camera["streamUrl"].lower()

        if camera_id in seen_ids or image_url in seen_urls:
            continue

        seen_ids.add(camera_id)
        seen_urls.add(image_url)
        unique.append(camera)

    log(
        f"{source.upper()}: "
        f"{len(unique)} unique image candidates"
    )

    def check(camera):
        if image_is_live(camera["streamUrl"]):
            return camera
        return None

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:
        results = list(executor.map(check, unique))

    validated = [item for item in results if item]

    log(
        f"{source.upper()}: "
        f"{len(validated)} working images validated "
        f"from {len(unique)} candidates"
    )

    return validated


def collect_nsw_api():
    token = os.getenv("NSW_API_TOKEN", "").strip()

    if not token:
        raise RuntimeError("NSW_API_TOKEN secret is missing")

    payload = fetch_json(
        NSW_API,
        {
            "Authorization": "apikey " + token,
            "Accept": "application/geo+json,application/json",
        }
    )

    features = (
        payload.get("features")
        if isinstance(payload, dict)
        else None
    )

    if not isinstance(features, list):
        raise ValueError("NSW API returned no GeoJSON features")

    log(f"NSW API: received {len(features)} records")

    candidates = [
        make_camera("nsw", feature, NSW_API)
        for feature in features
    ]

    return validate_candidates(candidates, "nsw")


def collect_qld_api():
    url = QLD_API + "?" + urlencode({
        "apikey": QLD_PUBLIC_API_KEY
    })

    # Queensland's public API can temporarily rate-limit requests.
    payload = fetch_json(url, retries=3)

    features = (
        payload.get("features")
        if isinstance(payload, dict)
        else None
    )

    if not isinstance(features, list):
        raise ValueError(
            "Queensland API returned no GeoJSON features"
        )

    log(f"QLD API: received {len(features)} records")

    candidates = [
        make_camera("qld", feature, QLD_API)
        for feature in features
    ]

    return validate_candidates(candidates, "qld")


def collect_arcgis(source):
    cfg = SOURCES[source]
    offset = 0
    page_size = 1000
    candidates = []

    for page_number in range(MAX_ARCGIS_PAGES):
        params = {
            "where": "1=1",
            "outFields": "*",
            "returnGeometry": "true",
            "outSR": "4326",
            "orderByFields": "OBJECTID ASC",
            "resultOffset": str(offset),
            "resultRecordCount": str(page_size),
            "f": "geojson",
        }

        url = cfg["fallback_url"] + "?" + urlencode(params)
        payload = fetch_json(url)

        features = (
            payload.get("features")
            if isinstance(payload, dict)
            else None
        )

        if not isinstance(features, list):
            raise ValueError(
                f"{source.upper()} ArcGIS returned invalid features"
            )

        if not features:
            break

        for feature in features:
            camera = make_camera(
                source,
                feature,
                cfg["fallback_url"]
            )
            if camera:
                candidates.append(camera)

        log(
            f"{source.upper()} ArcGIS: page {page_number + 1}; "
            f"{len(features)} records; "
            f"{len(candidates)} candidates"
        )

        if len(features) < page_size:
            break

        offset += len(features)

    else:
        raise RuntimeError(
            f"{source.upper()} ArcGIS pagination safety limit reached"
        )

    return validate_candidates(candidates, source)


def collect_source(source):
    collector = (
        collect_nsw_api
        if source == "nsw"
        else collect_qld_api
    )

    try:
        primary = collector()

        if primary:
            log(
                f"{source.upper()}: primary API succeeded "
                f"with {len(primary)} cameras"
            )
            return primary

        log(
            f"{source.upper()}: primary API returned "
            "zero validated cameras"
        )

    except Exception as exc:
        log(
            f"{source.upper()}: primary API failed: "
            f"{str(exc)[:250]}"
        )

    log(f"{source.upper()}: trying ArcGIS fallback")

    fallback = collect_arcgis(source)

    if fallback:
        log(
            f"{source.upper()}: ArcGIS fallback found "
            f"{len(fallback)} working cameras"
        )
        return fallback

    raise RuntimeError(
        f"{source.upper()}: primary API and ArcGIS "
        "fallback returned no working cameras"
    )


def load_database():
    if not DB.exists():
        return {
            "schemaVersion": 1,
            "generatedAt": None,
            "cameraCount": 0,
            "cameras": [],
        }

    with DB.open(encoding="utf-8") as handle:
        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Existing cameras.json is invalid; refusing to overwrite"
        )

    return data


def main():
    data = load_database()

    merged = {
        item["id"]: item
        for item in data["cameras"]
        if isinstance(item, dict) and item.get("id")
    }

    updated_sources = []

    for source, cfg in SOURCES.items():
        prefix = cfg["prefix"]

        try:
            found = collect_source(source)

        except Exception as exc:
            log(
                f"{source.upper()}: collection failed; "
                f"existing records preserved: {str(exc)[:300]}"
            )
            continue

        if not found:
            log(
                f"{source.upper()}: no working cameras; "
                "existing records preserved"
            )
            continue

        old_count = sum(
            1 for camera_id in merged
            if camera_id.startswith(prefix)
        )

        if (
            old_count > 0
            and len(found) < old_count * MIN_REPLACEMENT_RATIO
        ):
            log(
                f"{source.upper()}: received {len(found)} cameras "
                f"but {old_count} already exist; "
                "below 50% safety threshold; preserving old records"
            )
            continue

        merged = {
            camera_id: camera
            for camera_id, camera in merged.items()
            if not camera_id.startswith(prefix)
        }

        for camera in found:
            merged[camera["id"]] = camera

        updated_sources.append(source)

        log(
            f"{source.upper()}: database updated with "
            f"{len(found)} cameras"
        )

    cameras = sorted(
        merged.values(),
        key=lambda camera: (
            clean(camera.get("country")).casefold(),
            clean(camera.get("city")).casefold(),
            clean(camera.get("name")).casefold(),
        )
    )

    output = {
        "schemaVersion": data.get("schemaVersion", 1),
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "cameraCount": len(cameras),
        "cameras": cameras,
    }

    DB.parent.mkdir(parents=True, exist_ok=True)
    temp = DB.with_suffix(".tmp")

    with temp.open("w", encoding="utf-8") as handle:
        json.dump(
            output,
            handle,
            ensure_ascii=False,
            indent=2,
        )
        handle.write("\n")

    temp.replace(DB)

    australia_count = sum(
        1 for camera in cameras
        if clean(camera.get("country")).casefold() == "australia"
    )

    nsw_count = sum(
        1 for camera in cameras
        if clean(camera.get("id")).startswith("nsw_")
    )

    qld_count = sum(
        1 for camera in cameras
        if clean(camera.get("id")).startswith("qld_")
    )

    log(
        f"Database saved: {len(cameras)} total cameras; "
        f"Australia: {australia_count}; "
        f"NSW: {nsw_count}; QLD: {qld_count}; "
        f"updated sources: {', '.join(updated_sources) or 'none'}"
    )

    return 0 if updated_sources else 1


if __name__ == "__main__":
    raise SystemExit(main())
