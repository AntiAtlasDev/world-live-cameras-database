
#!/usr/bin/env python3
"""Collect Australian traffic cameras from official NSW and Queensland APIs.

Primary sources:
- Transport for NSW Live Traffic Cameras API
- Queensland QLDTraffic Webcams API

ArcGIS endpoints are used as fallbacks.
Existing camera records are preserved when a source fails or returns
too few cameras.
"""

import concurrent.futures
import ipaddress
import json
import os
import re
import socket
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "cameras.json"

UA = "WorldLiveCamerasDatabase/1.4"
TIMEOUT = 25
MAX_API = 32 * 1024 * 1024
MAX_IMAGE = 256 * 1024
IMAGE_WORKERS = 12
MIN_REPLACEMENT_RATIO = 0.50
MAX_ARCGIS_PAGES = 10000

# Public Queensland developer key documented by Queensland TMR.
# It is subject to the government's shared request limit.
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
        "source_url": NSW_API,
        "fallback_url": NSW_ARCGIS,
    },
    "qld": {
        "prefix": "qld_",
        "provider": "Queensland Department of Transport and Main Roads",
        "source_url": QLD_API,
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


def valid_coordinates(lat, lon):
    return (
        lat is not None
        and lon is not None
        and -90 <= lat <= 90
        and -180 <= lon <= 180
    )


def public_url(url, schemes=("https",)):
    try:
        parsed = urlparse(url)

        if parsed.scheme.lower() not in schemes:
            return False

        if not parsed.hostname:
            return False

        host = parsed.hostname.lower()

        if host == "localhost" or host.endswith(
            (".localhost", ".local")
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


def fetch_json(url, headers=None):
    if not public_url(url):
        raise ValueError("Rejected non-public HTTPS API URL")

    request_headers = {
        "User-Agent": UA,
        "Accept": "application/geo+json,application/json",
        "Cache-Control": "no-cache",
    }

    if headers:
        request_headers.update(headers)

    request = Request(url, headers=request_headers)

    with urlopen(request, timeout=TIMEOUT) as response:
        if not public_url(response.geturl()):
            raise ValueError("API redirected to a non-public URL")

        body = response.read(MAX_API + 1)

    if len(body) > MAX_API:
        raise ValueError("API response exceeded size limit")

    data = json.loads(body.decode("utf-8-sig"))

    if isinstance(data, dict) and data.get("error"):
        error = data["error"]
        if isinstance(error, dict):
            message = clean(error.get("message"), "Unknown API error")
        else:
            message = clean(error, "Unknown API error")
        raise ValueError(message)

    return data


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
    if not public_url(url, ("http", "https")):
        return False

    request = Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
            "Range": "bytes=0-65535",
            "Cache-Control": "no-cache",
        }
    )

    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            if not public_url(
                response.geturl(),
                ("http", "https")
            ):
                return False

            body = response.read(MAX_IMAGE + 1)

            if not body or len(body) > MAX_IMAGE:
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

            return image_magic(body)

    except (
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        ValueError,
    ):
        return False


def extract_coordinates(feature):
    geometry = feature.get("geometry") or {}
    coordinates = geometry.get("coordinates") or []

    if len(coordinates) >= 2:
        lon = as_float(coordinates[0])
        lat = as_float(coordinates[1])

        if valid_coordinates(lat, lon):
            return lat, lon

    props = feature.get("properties") or {}

    lat = as_float(
        props.get("latitude")
        or props.get("LATITUDE")
        or props.get("lat")
    )

    lon = as_float(
        props.get("longitude")
        or props.get("LONGITUDE")
        or props.get("lon")
    )

    if valid_coordinates(lat, lon):
        return lat, lon

    return None, None


def make_camera(source, feature, source_url):
    cfg = SOURCES[source]

    if not isinstance(feature, dict):
        return None

    props = feature.get("properties") or {}

    if source == "nsw":
        camera_id = (
            props.get("id")
            or feature.get("id")
            or props.get("objectid")
            or props.get("OBJECTID")
        )

        name = (
            props.get("title")
            or props.get("view")
            or props.get("description")
        )

        city = (
            props.get("region")
            or props.get("suburb")
            or "New South Wales"
        )

        image_url = (
            props.get("href")
            or props.get("image_url")
            or props.get("imageUrl")
        )

    else:
        camera_id = (
            props.get("id")
            or props.get("camera_id")
            or props.get("CAMERA_ID")
            or props.get("objectid")
            or props.get("OBJECTID")
            or feature.get("id")
        )

        name = (
            props.get("description")
            or props.get("title")
            or props.get("name")
        )

        city = (
            props.get("locality")
            or props.get("district")
            or props.get("suburb")
            or "Queensland"
        )

        image_url = (
            props.get("image_url")
            or props.get("imageUrl")
            or props.get("href")
        )

    camera_id = safe_id(camera_id)
    name = clean(name)
    city = clean(city)
    image_url = clean(image_url)

    lat, lon = extract_coordinates(feature)

    if not camera_id or not image_url:
        return None

    if not name:
        name = f"{source.upper()} Camera {camera_id}"

    if not valid_coordinates(lat, lon):
        return None

    parsed = urlparse(image_url)

    if parsed.scheme.lower() not in ("http", "https"):
        return None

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
        return camera if image_is_live(camera["streamUrl"]) else None

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as executor:
        validated = [
            camera
            for camera in executor.map(check, unique)
            if camera
        ]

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
        payload.get("features", [])
        if isinstance(payload, dict)
        else None
    )

    if not isinstance(features, list):
        raise ValueError("NSW API returned no GeoJSON features")

    candidates = [
        make_camera("nsw", feature, NSW_API)
        for feature in features
    ]

    log(f"NSW API: received {len(features)} records")

    return validate_candidates(candidates, "nsw")


def collect_qld_api():
    url = QLD_API + "?" + urlencode({
        "apikey": QLD_PUBLIC_API_KEY
    })

    payload = fetch_json(url)

    features = (
        payload.get("features", [])
        if isinstance(payload, dict)
        else None
    )

    if not isinstance(features, list):
        raise ValueError("Queensland API returned no GeoJSON features")

    candidates = [
        make_camera("qld", feature, QLD_API)
        for feature in features
    ]

    log(f"QLD API: received {len(features)} records")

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
            payload.get("features", [])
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
    if source == "nsw":
        primary = collect_nsw_api()
    else:
        primary = collect_qld_api()

    if primary:
        log(
            f"{source.upper()}: primary API succeeded "
            f"with {len(primary)} cameras"
        )
        return primary

    log(
        f"{source.upper()}: primary API returned no validated cameras; "
        "trying ArcGIS fallback"
    )

    fallback = collect_arcgis(source)

    if fallback:
        log(
            f"{source.upper()}: ArcGIS fallback found "
            f"{len(fallback)} cameras"
        )
        return fallback

    raise RuntimeError(
        f"{source.upper()}: primary API and fallback "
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
                f"{source.upper()}: zero working cameras; "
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

    log(
        f"Database saved: {len(cameras)} total cameras; "
        f"Australia: {australia_count}; "
        f"updated sources: {', '.join(updated_sources) or 'none'}"
    )

    return 0 if updated_sources else 1


if __name__ == "__main__":
    raise SystemExit(main())
