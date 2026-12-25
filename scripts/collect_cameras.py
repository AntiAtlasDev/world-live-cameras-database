
#!/usr/bin/env python3
"""Collect official camera catalogs and publish validated camera JSON.

Provider failures preserve previous records.

Ontario 511:
- Uses browser-like navigation headers for official CCTV view URLs.
- Retains HTTP 403 camera views as unverified.
- Never treats HTTP 403 as proof that a camera is offline.

Japan:
- Collects roads and rivers independently from the ArcGIS service.
- Uses paginated queries with WGS84 coordinates.
- Validates direct image responses before accepting cameras.
- Allows public HTTP image URLs for Japan only.
- Uses bounded concurrent image validation.

Database safety:
- Previous records are preserved when a provider fails.
- Previous records are preserved when a provider returns zero cameras.
- Japan catalogs are protected against unusually large drops.
- Exact duplicate stream URLs are avoided for newly collected Japan cameras.
"""

import ipaddress
import json
import os
import re
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

UA = "WorldLiveCamerasDatabase/1.2"
TIMEOUT = 20
MAX_API = 32 * 1024 * 1024
MAX_PROBE = 256 * 1024

JAPAN_SERVICE = (
    "https://services.arcgis.com/wlVTGRSYTzAbjjiC/"
    "ArcGIS/rest/services/CCD_Camera_ViewMap/FeatureServer"
)

JAPAN_BATCH_SIZE = 2000
JAPAN_IMAGE_WORKERS = 12
JAPAN_MIN_REPLACEMENT_RATIO = 0.50

PREFIX = {
    "caltrans": "caltrans_",
    "ontario": "ontario_",
    "tfl": "tfl_",
    "nsw": "nsw_",
    "japan_roads": "japan_roads_",
    "japan_rivers": "japan_rivers_"
}


def log(message):
    print(message, flush=True)


def text(value, default=""):
    if value is None:
        return default

    value = str(value).strip()
    return value if value else default


def as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def valid_point(lat, lon):
    return (
        lat is not None
        and lon is not None
        and -90 <= lat <= 90
        and -180 <= lon <= 180
    )


def is_public_url(url, allow_http=False):
    """Accept only public network addresses and permitted schemes."""

    try:
        p = urlparse(url)

        scheme = p.scheme.lower()

        if scheme != "https":
            if not (allow_http and scheme == "http"):
                return False

        if not p.hostname:
            return False

        host = p.hostname.lower()

        if host == "localhost" or host.endswith(
            (".localhost", ".local")
        ):
            return False

        port = p.port or (443 if scheme == "https" else 80)

        infos = socket.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM
        )

        return bool(infos) and all(
            ipaddress.ip_address(x[4][0]).is_global
            for x in infos
        )

    except Exception:
        return False


def is_public_https(url):
    return is_public_url(url, allow_http=False)


def fetch(url, headers=None, limit=MAX_API, allow_http=False):
    if not is_public_url(url, allow_http=allow_http):
        raise ValueError(
            "Rejected non-public or disallowed URL"
        )

    request_headers = {
        "User-Agent": UA,
        "Accept": "application/json,*/*"
    }

    if headers:
        request_headers.update(headers)

    req = Request(url, headers=request_headers)

    with urlopen(req, timeout=TIMEOUT) as response:
        final_url = response.geturl()

        if not is_public_url(
            final_url,
            allow_http=allow_http
        ):
            raise ValueError(
                "Redirect target is not a permitted public URL"
            )

        body = response.read(limit + 1)

        if len(body) > limit:
            raise ValueError(
                "Response exceeded configured size limit"
            )

        return (
            body,
            dict(response.headers.items()),
            final_url
        )


def fetch_json(url, headers=None, allow_http=False):
    body, _, _ = fetch(
        url,
        headers,
        allow_http=allow_http
    )

    return json.loads(body.decode("utf-8-sig"))


def image_magic(data):
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"GIF8")
        or (
            data.startswith(b"RIFF")
            and data[8:12] == b"WEBP"
        )
    )


def is_ontario_view_url(url):
    try:
        parsed = urlparse(url)

        return (
            parsed.hostname
            and parsed.hostname.lower() == "511on.ca"
            and parsed.path.lower().startswith("/map/cctv/")
        )

    except Exception:
        return False


def validate_stream(
    url,
    declared="",
    allow_403=False,
    allow_http=False
):
    """
    Probe a stream.

    Returns:
      HLS / MJPEG / MP4 / IMAGE
      IMAGE_UNVERIFIED_403
      None
    """

    if not is_public_url(url, allow_http=allow_http):
        return None

    path = urlparse(url).path.lower()
    kind = declared.upper()

    ontario_view = (
        allow_403 and is_ontario_view_url(url)
    )

    if ".m3u8" in path or kind == "HLS":
        kind = "HLS"

    elif (
        ".mjpg" in path
        or ".mjpeg" in path
        or kind == "MJPEG"
    ):
        kind = "MJPEG"

    elif path.endswith(".mp4") or kind == "MP4":
        kind = "MP4"

    elif (
        re.search(r"\.(jpg|jpeg|png|webp|gif)$", path)
        or kind == "IMAGE"
    ):
        kind = "IMAGE"

    if ontario_view:
        headers = {
            "Accept": (
                "text/html,application/xhtml+xml,"
                "application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,"
                "image/*,*/*;q=0.8"
            ),
            "Referer": "https://511on.ca/",
            "Origin": "https://511on.ca",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Cache-Control": "no-cache"
        }

    else:
        headers = {
            "Accept": (
                "application/vnd.apple.mpegurl,"
                "application/x-mpegURL,"
                "multipart/x-mixed-replace,"
                "image/*,video/mp4,*/*"
            ),
            "Range": "bytes=0-65535",
            "Cache-Control": "no-cache"
        }

    if allow_403:
        headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 "
            "(KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )

        headers["Referer"] = "https://511on.ca/"
        headers["Origin"] = "https://511on.ca"

    try:
        body, response_headers, final_url = fetch(
            url,
            headers,
            MAX_PROBE,
            allow_http=allow_http
        )

        if not body:
            return None

        content_type = text(
            response_headers.get("Content-Type")
        ).lower()

        if (
            "text/html" in content_type
            or "application/json" in content_type
        ):
            if ontario_view:
                log(
                    "  Ontario view returned HTML; "
                    "not treating the page as a direct image"
                )

            return None

        if kind == "HLS" or b"#EXTM3U" in body[:512]:
            if b"#EXTM3U" not in body[:512]:
                return None

            return "HLS"

        if (
            kind == "MJPEG"
            or "multipart/x-mixed-replace" in content_type
        ):
            if (
                "multipart/x-mixed-replace" in content_type
                or b"\xff\xd8" in body
            ):
                return "MJPEG"

            return None

        if kind == "MP4" or content_type.startswith("video/"):
            return "MP4" if body else None

        if kind == "IMAGE" or content_type.startswith("image/"):
            return "IMAGE" if image_magic(body) else None

    except HTTPError as exc:
        if exc.code == 403 and allow_403 and kind == "IMAGE":
            log(
                "  Ontario image returned HTTP 403; "
                "retaining as UNVERIFIED"
            )

            return "IMAGE_UNVERIFIED_403"

        log("  probe failed: " + str(exc)[:160])

    except (
        URLError,
        TimeoutError,
        OSError,
        ValueError
    ) as exc:
        log("  probe failed: " + str(exc)[:160])

    return None


def make_camera(
    source,
    camera_id,
    name,
    country,
    city,
    category,
    url,
    lat,
    lon,
    source_url,
    declared="IMAGE",
    interval=5,
    allow_403=False,
    allow_http=False
):
    lat = as_float(lat)
    lon = as_float(lon)

    if not valid_point(lat, lon):
        return None

    url = text(url)

    if not url:
        return None

    kind = validate_stream(
        url,
        declared,
        allow_403=allow_403,
        allow_http=allow_http
    )

    if not kind:
        return None

    unverified = kind == "IMAGE_UNVERIFIED_403"

    if unverified:
        kind = "IMAGE"

    attribution = {
        "caltrans": "Caltrans",
        "ontario": "Ontario 511",
        "tfl": "Transport for London",
        "nsw": "Transport for NSW",
        "japan_roads": "Japan MLIT / JICE / ESRI Japan",
        "japan_rivers": "Japan MLIT / JICE / ESRI Japan"
    }

    camera = {
        "id": PREFIX[source] + text(camera_id),
        "name": text(name, "Live Camera"),
        "country": text(country),
        "city": text(city, "Unknown"),
        "category": text(category, "City"),
        "streamUrl": url,
        "latitude": lat,
        "longitude": lon,
        "streamType": kind,
        "attribution": attribution[source],
        "sourceUrl": source_url,
        "imageUpdateIntervalMinutes": interval
    }

    if unverified:
        camera["validationStatus"] = "unverified_403"

    return camera


def collect_caltrans():
    result = []

    source_page = (
        "https://cwwp2.dot.ca.gov/documentation/cctv/cctv.htm"
    )

    for district in range(1, 13):
        url = (
            "https://cwwp2.dot.ca.gov/data/"
            f"d{district}/cctv/"
            f"cctvStatusD{district:02d}.json"
        )

        payload = fetch_json(url)

        rows = (
            payload.get("data", [])
            if isinstance(payload, dict)
            else []
        )

        before = len(result)

        for row in rows:
            c = row.get("cctv", {}) if isinstance(row, dict) else {}

            if not isinstance(c, dict):
                continue

            loc = c.get("location") or {}
            image_data = c.get("imageData") or {}
            static_data = c.get("static") or {}

            url_value = (
                static_data.get("currentImageURL")
                or (
                    image_data.get("static") or {}
                ).get("currentImageURL")
                or image_data.get("streamingVideoURL")
                or c.get("streamingVideoURL")
            )

            camera_id = text(
                c.get("index")
                or c.get("cctvId")
                or c.get("id")
            )

            if not camera_id:
                continue

            name = text(
                c.get("locationName")
                or loc.get("nearbyPlace"),
                f"Caltrans District {district} Camera {camera_id}"
            )

            city = text(
                loc.get("nearbyPlace")
                or loc.get("city")
                or loc.get("county"),
                f"California District {district}"
            )

            item = make_camera(
                "caltrans",
                f"d{district}_{camera_id}",
                name,
                "United States",
                city,
                "Traffic",
                url_value,
                loc.get("latitude"),
                loc.get("longitude"),
                source_page,
                "IMAGE",
                5
            )

            if item:
                result.append(item)

        log(
            f"Caltrans district {district}: "
            f"{len(result) - before} validated"
        )

    return result


def collect_ontario():
    key = os.getenv("ONTARIO_API_KEY", "").strip()

    if not key:
        raise RuntimeError(
            "ONTARIO_API_KEY secret is missing"
        )

    url = (
        "https://511on.ca/api/v2/get/cameras?key="
        + quote(key)
        + "&format=json&lang=en"
    )

    payload = fetch_json(url)

    if not isinstance(payload, list):
        raise ValueError(
            "Unexpected Ontario 511 response format"
        )

    result = []
    unverified_count = 0

    for c in payload:
        if not isinstance(c, dict):
            continue

        views = c.get("Views") or []

        view = next(
            (
                v for v in views
                if isinstance(v, dict)
                and text(v.get("Url")).startswith("https://")
                and text(
                    v.get("Status"),
                    "enabled"
                ).lower() not in (
                    "disabled",
                    "offline"
                )
            ),
            None
        )

        if not view:
            continue

        cid = text(c.get("Id"))

        if not cid:
            continue

        item = make_camera(
            "ontario",
            cid,
            (
                c.get("Location")
                or c.get("Roadway")
                or f"Ontario Camera {cid}"
            ),
            "Canada",
            c.get("Roadway") or "Ontario",
            "Traffic",
            view.get("Url"),
            c.get("Latitude"),
            c.get("Longitude"),
            "https://511on.ca/developers/doc",
            "IMAGE",
            2,
            allow_403=True
        )

        if item:
            if item.get("validationStatus") == "unverified_403":
                unverified_count += 1

            result.append(item)

    verified_count = len(result) - unverified_count

    log(
        f"Ontario 511: {verified_count} verified; "
        f"{unverified_count} retained but unverified after HTTP 403; "
        f"{len(result)} total accepted"
    )

    return result


def collect_tfl():
    url = "https://api.tfl.gov.uk/Place/Type/JamCam"

    key = os.getenv("TFL_APP_KEY", "").strip()

    if key:
        url += "?app_key=" + quote(key)

    payload = fetch_json(url)

    if not isinstance(payload, list):
        raise ValueError(
            "Unexpected TfL response format"
        )

    result = []

    for c in payload:
        if not isinstance(c, dict):
            continue

        props = {}

        for p in c.get("additionalProperties") or []:
            if isinstance(p, dict):
                props[text(p.get("key")).lower()] = p.get("value")

        image_url = text(props.get("imageurl"))
        video_url = text(props.get("videourl"))

        stream = (
            image_url
            if image_url.startswith("https://")
            else video_url
        )

        if not stream:
            continue

        cid = text(c.get("id"))

        if not cid:
            continue

        item = make_camera(
            "tfl",
            cid,
            c.get("commonName"),
            "United Kingdom",
            "London",
            "Traffic",
            stream,
            c.get("lat"),
            c.get("lon"),
            "https://api.tfl.gov.uk/",
            "IMAGE" if stream == image_url else "",
            3
        )

        if item:
            result.append(item)

    log(f"TfL JamCams: {len(result)} validated")

    return result


def collect_nsw():
    token = os.getenv("NSW_API_TOKEN", "").strip()

    if not token:
        raise RuntimeError(
            "NSW_API_TOKEN secret is missing"
        )

    payload = fetch_json(
        "https://api.transport.nsw.gov.au/v1/live/cameras",
        {
            "Authorization": "apikey " + token,
            "Accept": "application/geo+json,application/json"
        }
    )

    features = (
        payload.get("features", [])
        if isinstance(payload, dict)
        else []
    )

    result = []

    for feature in features:
        props = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}
        coords = geometry.get("coordinates") or []

        if len(coords) < 2:
            continue

        cid = text(
            feature.get("id")
            or props.get("id")
        )

        if not cid:
            continue

        stream = text(props.get("href"))

        item = make_camera(
            "nsw",
            cid,
            props.get("title") or props.get("view"),
            "Australia",
            props.get("region") or "New South Wales",
            "Traffic",
            stream,
            coords[1],
            coords[0],
            "https://api.transport.nsw.gov.au/",
            "IMAGE",
            1
        )

        if item:
            result.append(item)

    log(
        f"Transport for NSW: {len(result)} validated"
    )

    return result


def collect_japan_layer(source, layer_id, category, label):
    """Collect one Japan ArcGIS layer independently."""

    layer_url = f"{JAPAN_SERVICE}/{layer_id}"
    query_url = layer_url + "/query"

    log(f"Japan {label}: checking layer metadata")

    metadata = fetch_json(
        layer_url + "?f=pjson"
    )

    if not isinstance(metadata, dict):
        raise ValueError(
            f"Japan {label}: invalid layer metadata"
        )

    if metadata.get("error"):
        raise ValueError(
            f"Japan {label}: ArcGIS metadata error"
        )

    fields = {
        text(field.get("name"))
        for field in metadata.get("fields", [])
        if isinstance(field, dict)
    }

    required_fields = {
        "OBJECTID",
        "title",
        "PhotoURL",
        "discription"
    }

    if not required_fields.issubset(fields):
        raise ValueError(
            f"Japan {label}: required fields are missing"
        )

    if metadata.get("geometryType") != "esriGeometryPoint":
        raise ValueError(
            f"Japan {label}: unexpected geometry type"
        )

    capabilities = (
        metadata.get("advancedQueryCapabilities") or {}
    )

    if not capabilities.get("supportsPagination"):
        raise ValueError(
            f"Japan {label}: pagination is not supported"
        )

    batch_size = min(
        JAPAN_BATCH_SIZE,
        int(metadata.get("maxRecordCount") or JAPAN_BATCH_SIZE)
    )

    if batch_size < 1:
        raise ValueError(
            f"Japan {label}: invalid batch size"
        )

    log(
        f"Japan {label}: metadata accepted; "
        f"batch size {batch_size}"
    )

    rows = []
    offset = 0
    page_number = 0
    seen_object_ids = set()

    while True:
        page_number += 1

        if page_number > 10000:
            raise ValueError(
                f"Japan {label}: pagination safety limit reached"
            )

        params = {
            "where": "1=1",
            "outFields": (
                "OBJECTID,title,PhotoURL,discription"
            ),
            "returnGeometry": "true",
            "outSR": "4326",
            "orderByFields": "OBJECTID ASC",
            "resultOffset": str(offset),
            "resultRecordCount": str(batch_size),
            "f": "json"
        }

        request_url = (
            query_url + "?" + urlencode(params)
        )

        payload = fetch_json(request_url)

        if not isinstance(payload, d
