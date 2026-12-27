
#!/usr/bin/env python3
"""Collect official Queensland traffic cameras safely."""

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

QLD_API = "https://api.qldtraffic.qld.gov.au/v1/webcams"

QLD_ARCGIS = (
    "https://spatial-gis.information.qld.gov.au/arcgis/rest/"
    "services/Transportation/StateRoadInformation/MapServer/4/query"
)

SOURCE = {
    "prefix": "qld_",
    "provider": "Queensland Department of Transport and Main Roads",
    "fallback_url": QLD_ARCGIS,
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
    """Fetch JSON safely, with optional retries for temporary errors."""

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
    """Check the beginning of an image using browser-like headers."""

    if not public_url(url, ("http", "https")):
        return False

    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": (
            "image/avif,image/webp,image/apng,"
            "image/svg+xml,image/*,*/*;q=0.8"
        ),
        "Accept-Language": "en-AU,en;q=0.9",
        "Referer": "https://qldtraffic.qld.gov.au/",
        "Range": "bytes=0-65535",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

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

                body = response.read(IMAGE_READ_SIZE)

                if image_magic(body):
                    return True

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


def make_camera(feature, source_url):
    """Convert one Queensland GeoJSON feature into a camera record."""

    if not isinstance(feature, dict):
        return None

    props = feature.get("properties") or {}

    if not isinstance(props, dict):
        return None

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
        name = f"QLD Camera {camera_id}"

    return {
        "id": SOURCE["prefix"] + camera_id,
        "name": name,
        "country": "Australia",
        "city": city,
        "category": "Traffic",
        "streamUrl": image_url,
        "latitude": lat,
        "longitude": lon,
        "streamType": "IMAGE",
        "attribution": SOURCE["provider"],
        "sourceUrl": source_url,
        "imageUpdateIntervalMinutes": 1,
    }


def validate_candidates(candidates):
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
        f"QLD: {len(unique)} unique image candidates"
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
        f"QLD: {len(validated)} working images validated "
        f"from {len(unique)} candidates"
    )

    return validated


def collect_qld_api():
    url = QLD_API + "?" + urlencode({
        "apikey": QLD_PUBLIC_API_KEY
    })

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
        make_camera(feature, QLD_API)
        for feature in features
    ]

    return validate_candidates(candidates)


def collect_arcgis():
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

        url = SOURCE["fallback_url"] + "?" + urlencode(params)
        payload = fetch_json(url)

        features = (
            payload.get("features")
            if isinstance(payload, dict)
            else None
        )

        if not isinstance(features, list):
            raise ValueError(
                "QLD ArcGIS returned invalid features"
            )

        if not features:
            break

        for feature in features:
            camera = make_camera(
                feature,
                SOURCE["fallback_url"]
            )

            if camera:
                candidates.append(camera)

        log(
            f"QLD ArcGIS: page {page_number + 1}; "
            f"{len(features)} records; "
            f"{len(candidates)} candidates"
        )

        if len(features) < page_size:
            break

        offset += len(features)

    else:
        raise RuntimeError(
            "QLD ArcGIS pagination safety limit reached"
        )

    return validate_candidates(candidates)


def collect_source():
    try:
        primary = collect_qld_api()

        if primary:
            log(
                f"QLD: primary API succeeded "
                f"with {len(primary)} cameras"
            )

            return primary

        log(
            "QLD: primary API returned "
            "zero validated cameras"
        )

    except Exception as exc:
        log(
            f"QLD: primary API failed: "
            f"{str(exc)[:250]}"
        )

    log("QLD: trying ArcGIS fallback")

    fallback = collect_arcgis()

    if fallback:
        log(
            f"QLD: ArcGIS fallback found "
            f"{len(fallback)} working cameras"
        )

        return fallback

    raise RuntimeError(
        "QLD: primary API and ArcGIS fallback "
        "returned no working cameras"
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

    prefix = SOURCE["prefix"]

    try:
        found = collect_source()

    except Exception as exc:
        log(
            "QLD: collection unavailable; existing records preserved. "
            f"No database changes made: {str(exc)[:300]}"
        )

        return 0

    if not found:
        log(
            "QLD: no working cameras; "
            "existing records preserved. No database changes made."
        )

        return 0

    old_count = sum(
        1 for camera_id in merged
        if camera_id.startswith(prefix)
    )

    if (
        old_count > 0
        and len(found) < old_count * MIN_REPLACEMENT_RATIO
    ):
        log(
            f"QLD: received {len(found)} verified cameras but "
            f"{old_count} already exist; below 50% safety "
            "threshold. Existing records preserved; "
            "no database changes made."
        )

        return 0

    merged = {
        camera_id: camera
        for camera_id, camera in merged.items()
        if not camera_id.startswith(prefix)
    }

    for camera in found:
        merged[camera["id"]] = camera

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

    try:
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(
                output,
                handle,
                ensure_ascii=False,
                indent=2,
            )

            handle.write("\n")

        temp.replace(DB)

    except Exception:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass

        raise

    qld_count = sum(
        1 for camera in cameras
        if clean(camera.get("id")).startswith("qld_")
    )

    nsw_count = sum(
        1 for camera in cameras
        if clean(camera.get("id")).startswith("nsw_")
    )

    log(
        f"Database saved: {len(cameras)} total cameras; "
        f"Australia NSW: {nsw_count}; "
        f"Queensland: {qld_count}"
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
