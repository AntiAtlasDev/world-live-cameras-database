#!/usr/bin/env python3
"""Collect official camera catalogs and publish validated camera JSON.

Provider failures preserve previous records.

Ontario 511:
- Uses browser-like navigation headers for official CCTV view URLs.
- Retains HTTP 403 camera views as unverified.
- Never treats HTTP 403 as proof that a camera is offline.

Japan CCD Camera ViewMap:
- Collects road and river camera layers from the official ArcGIS service.
- Paginates in stable OBJECTID order.
- Validates public image URLs concurrently.
- Preserves old Japan records if collection is empty or drops below
  the configured replacement ratio.

Caltrans:
- Collects camera metadata district by district.
- Validates image URLs concurrently to reduce workflow runtime.
- Uses a shorter timeout for image probes.
- Preserves the previous Caltrans catalog if any district metadata request
  fails, or if the validated replacement catalog is too small.

Database safety:
- Previous records are preserved when a provider fails.
- Previous records are also preserved when a provider returns zero cameras.
"""

import concurrent.futures
import ipaddress
import json
import os
import re
import socket
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

UA = "WorldLiveCamerasDatabase/1.2"
TIMEOUT = 20
PROBE_TIMEOUT = 8
MAX_API = 32 * 1024 * 1024
MAX_PROBE = 256 * 1024

CALTRANS_IMAGE_WORKERS = 24
CALTRANS_MIN_REPLACEMENT_RATIO = 0.50

PREFIX = {
    "caltrans": "caltrans_",
    "ontario": "ontario_",
    "tfl": "tfl_",
    "nsw": "nsw_",
    "japan_roads": "japan_roads_",
    "japan_rivers": "japan_rivers_"
}

JAPAN_SERVICE = (
    "https://services.arcgis.com/wlVTGRSYTzAbjjiC/"
    "ArcGIS/rest/services/CCD_Camera_ViewMap/FeatureServer"
)
JAPAN_BATCH_SIZE = 2000
JAPAN_IMAGE_WORKERS = 12
JAPAN_MIN_REPLACEMENT_RATIO = 0.50
JAPAN_MAX_PAGES = 10000

_thread_local = threading.local()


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


def resolve_public_host(host, port):
    """Resolve a host and reject private, loopback and non-global addresses."""
    try:
        infos = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
        addresses = {
            ipaddress.ip_address(item[4][0].split("%", 1)[0])
            for item in infos
        }
        return bool(addresses) and all(
            address.is_global for address in addresses
        )
    except Exception:
        return False


def is_public_https(url):
    try:
        p = urlparse(url)

        if p.scheme.lower() != "https" or not p.hostname:
            return False

        host = p.hostname.lower()

        if host == "localhost" or host.endswith(
            (".localhost", ".local")
        ):
            return False

        return resolve_public_host(host, p.port or 443)

    except Exception:
        return False


def is_public_http_or_https(url):
    """Japan image URLs may use HTTP, but only on globally-routable hosts."""
    try:
        p = urlparse(url)

        if p.scheme.lower() not in ("http", "https") or not p.hostname:
            return False

        host = p.hostname.lower()

        if host == "localhost" or host.endswith(
            (".localhost", ".local")
        ):
            return False

        return resolve_public_host(
            host, p.port or (443 if p.scheme.lower() == "https" else 80)
        )
    except Exception:
        return False


def fetch(url, headers=None, limit=MAX_API, timeout=TIMEOUT):
    if not is_public_https(url):
        raise ValueError(
            "Rejected non-public or non-HTTPS URL"
        )

    request_headers = {
        "User-Agent": UA,
        "Accept": "application/json,*/*"
    }

    if headers:
        request_headers.update(headers)

    req = Request(url, headers=request_headers)

    with urlopen(req, timeout=timeout) as response:
        final_url = response.geturl()

        if not is_public_https(final_url):
            raise ValueError(
                "Redirect target is not a public HTTPS URL"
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


def fetch_japan(url, headers=None, limit=MAX_API):
    """Fetch official ArcGIS JSON, accepting only public HTTPS URLs."""
    return fetch(url, headers, limit)


def fetch_japan_image(url):
    """Probe Japan camera images; public HTTP is allowed for this source only."""
    if not is_public_http_or_https(url):
        return None

    headers = {
        "User-Agent": UA,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Range": "bytes=0-65535",
        "Cache-Control": "no-cache"
    }

    request = Request(url, headers=headers)

    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            final_url = response.geturl()
            if not is_public_http_or_https(final_url):
                return None

            body = response.read(MAX_PROBE + 1)
            if not body or len(body) > MAX_PROBE:
                return None

            content_type = text(
                response.headers.get("Content-Type")
            ).lower()

            if "text/html" in content_type or "application/json" in content_type:
                return None

            if content_type.startswith("image/") and image_magic(body):
                return "IMAGE"

            if image_magic(body):
                return "IMAGE"

    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return None

    return None


def fetch_json(url, headers=None):
    body, _, _ = fetch(url, headers)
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


def validate_stream(url, declared="", allow_403=False):
    """
    Probe a stream.

    Returns:
      HLS / MJPEG / MP4 / IMAGE
      IMAGE_UNVERIFIED_403
      None
    """

    if not is_public_https(url):
        return None

    path = urlparse(url).path.lower()
    kind = declared.upper()
    ontario_view = allow_403 and is_ontario_view_url(url)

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
            timeout=PROBE_TIMEOUT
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
    allow_403=False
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
        allow_403=allow_403
    )

    if not kind:
        return None

    unverified = kind == "IMAGE_UNVERIFIED_403"

    if unverified:
        kind = "IMAGE"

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
        "attribution": {
            "caltrans": "Caltrans",
            "ontario": "Ontario 511",
            "tfl": "Transport for London",
            "nsw": "Transport for NSW"
        }[source],
        "sourceUrl": source_url,
        "imageUpdateIntervalMinutes": interval
    }

    if unverified:
        camera["validationStatus"] = "unverified_403"

    return camera


def make_japan_camera(source, feature, layer_id):
    """Convert a CCD ArcGIS feature into a camera record."""
    attrs = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    if not isinstance(attrs, dict) or not isinstance(geometry, dict):
        return None

    object_id = text(
        attrs.get("OBJECTID")
        or attrs.get("ObjectId")
        or attrs.get("objectid")
    )
    if not object_id:
        return None

    # The service's published fields use PhotoURL, title and discription.
    image_url = text(
        attrs.get("PhotoURL")
        or attrs.get("PHOTOURL")
        or attrs.get("photoUrl")
        or attrs.get("photourl")
    )
    if not image_url:
        return None

    x = as_float(geometry.get("x"))
    y = as_float(geometry.get("y"))

    # Some ArcGIS responses may put coordinates in attributes.
    if x is None:
        x = as_float(attrs.get("longitude") or attrs.get("LONGITUDE"))
    if y is None:
        y = as_float(attrs.get("latitude") or attrs.get("LATITUDE"))

    spatial_ref = geometry.get("spatialReference") or {}
    wkid = spatial_ref.get("latestWkid") or spatial_ref.get("wkid")

    # The CCD service is expected to publish WGS84 coordinates.
    # Reject unknown projected coordinate systems rather than misplacing pins.
    if wkid not in (None, 4326, 102100, 3857):
        return None

    if wkid in (102100, 3857) and x is not None and y is not None:
        # Web Mercator to WGS84.
        import math
        lon = x / 20037508.34 * 180.0
        lat = (
            math.degrees(
                2.0 * math.atan(
                    math.exp(y / 6378137.0)
                ) - math.pi / 2.0
            )
        )
    else:
        lon, lat = x, y

    if not valid_point(lat, lon):
        return None

    name = text(
        attrs.get("title")
        or attrs.get("Title")
        or attrs.get("name")
        or attrs.get("Name"),
        f"Japan Camera {object_id}"
    )
    description = text(
        attrs.get("discription")
        or attrs.get("description")
        or attrs.get("Description")
    )

    if description and name == f"Japan Camera {object_id}":
        name = description

    category = "Traffic" if source == "japan_roads" else "River"
    return {
        "id": PREFIX[source] + object_id,
        "name": name,
        "country": "Japan",
        "city": "Japan",
        "category": category,
        "streamUrl": image_url,
        "latitude": lat,
        "longitude": lon,
        "streamType": "IMAGE",
        "attribution": "Japan CCD Camera ViewMap",
        "sourceUrl": f"{JAPAN_SERVICE}/{layer_id}",
        "imageUpdateIntervalMinutes": 2
    }


def japan_layer_metadata():
    payload = fetch_json(JAPAN_SERVICE + "?f=pjson")
    layers = payload.get("layers", []) if isinstance(payload, dict) else []
    if not layers:
        raise ValueError("Japan ArcGIS service returned no layers")
    return layers


def choose_japan_layers():
    """Resolve road and river layer IDs from official layer metadata."""
    layers = japan_layer_metadata()
    selected = {}

    for layer in layers:
        if not isinstance(layer, dict):
            continue
        name = text(layer.get("name")).lower()
        layer_id = layer.get("id")
        if layer_id is None:
            continue

        if "road" in name or "道路" in name:
            selected["japan_roads"] = int(layer_id)
        elif "river" in name or "川" in name or "河川" in name:
            selected["japan_rivers"] = int(layer_id)

    # Known layer IDs from the earlier CCD catalog implementation.
    # Metadata names take precedence if the service labels have changed.
    selected.setdefault("japan_roads", 1)
    selected.setdefault("japan_rivers", 2)
    return selected


def collect_japan_layer(source, layer_id):
    result = []
    offset = 0
    seen_page_ids = set()
    seen_streams = set()
    base = f"{JAPAN_SERVICE}/{layer_id}/query"

    for page_number in range(JAPAN_MAX_PAGES):
        params = (
            "?where=1%3D1"
            "&outFields=*"
            "&returnGeometry=true"
            "&outSR=4326"
            "&orderByFields=OBJECTID%20ASC"
            f"&resultOffset={offset}"
            f"&resultRecordCount={JAPAN_BATCH_SIZE}"
            "&f=json"
        )
        payload = fetch_json(base + params)

        if not isinstance(payload, dict):
            raise ValueError(
                f"Japan layer {layer_id}: invalid ArcGIS response"
            )

        if payload.get("error"):
            raise ValueError(
                f"Japan layer {layer_id}: "
                + text(payload["error"].get("message"), "ArcGIS error")
            )

        features = payload.get("features", [])
        if not isinstance(features, list):
            raise ValueError(
                f"Japan layer {layer_id}: missing features array"
            )

        if not features:
            break

        page_ids = []
        candidates = []
        for feature in features:
            if not isinstance(feature, dict):
                continue
            attrs = feature.get("attributes") or {}
            oid = text(attrs.get("OBJECTID"))
            if oid:
                page_ids.append(oid)
            candidates.append(feature)

        page_signature = tuple(page_ids)
        if page_signature and page_signature in seen_page_ids:
            log(
                f"Japan {source}: repeated page detected at offset "
                f"{offset}; stopping pagination"
            )
            break
        if page_signature:
            seen_page_ids.add(page_signature)

        for feature in candidates:
            camera = make_japan_camera(source, feature, layer_id)
            if camera:
                stream_key = camera["streamUrl"].strip().lower()
                if stream_key in seen_streams:
                    continue
                seen_streams.add(stream_key)
                result.append(camera)

        log(
            f"Japan {source}: page {page_number + 1}, "
            f"{len(features)} features, {len(result)} candidates"
        )

        if len(features) < JAPAN_BATCH_SIZE:
            break

        offset += len(features)
    else:
        raise RuntimeError(
            f"Japan layer {layer_id}: reached pagination safety limit"
        )

    # Validate image URLs concurrently. Keep the original order.
    def check(camera):
        if fetch_japan_image(camera["streamUrl"]):
            return camera
        return None

    accepted = []
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=JAPAN_IMAGE_WORKERS
    ) as executor:
        for camera in executor.map(check, result):
            if camera:
                accepted.append(camera)

    log(
        f"Japan {source}: {len(accepted)} image URLs validated "
        f"from {len(result)} features"
    )
    return accepted


def collect_japan():
    layers = choose_japan_layers()
    result = {}

    for source in ("japan_roads", "japan_rivers"):
        if source not in layers:
            raise ValueError(f"Japan layer not found: {source}")
        result[source] = collect_japan_layer(source, layers[source])

    return result


def collect_caltrans():
    """Collect Caltrans metadata first, then validate images concurrently."""
    source_page = (
        "https://cwwp2.dot.ca.gov/documentation/cctv/cctv.htm"
    )

    candidates = []
    failed_districts = []

    # Metadata requests remain sequential and use the normal API timeout.
    # If any district metadata request fails, fail the provider as a whole
    # so main() preserves the complete previous Caltrans catalog.
    for district in range(1, 13):
        url = (
            "https://cwwp2.dot.ca.gov/data/"
            f"d{district}/cctv/"
            f"cctvStatusD{district:02d}.json"
        )

        try:
            payload = fetch_json(url)
        except Exception as exc:
            failed_districts.append(district)
            log(
                f"Caltrans district {district}: metadata request failed: "
                f"{str(exc)[:160]}"
            )
            continue

        rows = (
            payload.get("data", [])
            if isinstance(payload, dict)
            else []
        )

        district_candidates = 0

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

            if not camera_id or not text(url_value):
                continue

            lat = as_float(loc.get("latitude"))
            lon = as_float(loc.get("longitude"))

            if not valid_point(lat, lon):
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

            candidates.append({
                "source": "caltrans",
                "camera_id": f"d{district}_{camera_id}",
                "name": name,
                "country": "United States",
                "city": city,
                "category": "Traffic",
                "url": text(url_value),
                "lat": lat,
                "lon": lon,
                "source_url": source_page,
                "declared": "IMAGE",
                "interval": 5,
                "district": district
            })
            district_candidates += 1

        log(
            f"Caltrans district {district}: "
            f"{district_candidates} candidates queued"
        )

    if failed_districts:
        failed_text = ", ".join(str(value) for value in failed_districts)
        raise RuntimeError(
            "Caltrans metadata failed for district(s) "
            + failed_text
            + "; preserving the previous complete Caltrans catalog"
        )

    if not candidates:
        log("Caltrans: no valid camera candidates received")
        return []

    def validate_candidate(candidate):
        item = make_camera(
            candidate["source"],
            candidate["camera_id"],
            candidate["name"],
            candidate["country"],
            candidate["city"],
            candidate["category"],
            candidate["url"],
            candidate["lat"],
            candidate["lon"],
            candidate["source_url"],
            candidate["declared"],
            candidate["interval"]
        )
        return candidate["district"], item

    result = []
    validated_by_district = {}

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=CALTRANS_IMAGE_WORKERS
    ) as executor:
        for district, item in executor.map(
            validate_candidate, candidates
        ):
            if item:
                result.append(item)
                validated_by_district[district] = (
                    validated_by_district.get(district, 0) + 1
                )

    for district in range(1, 13):
        log(
            f"Caltrans district {district}: "
            f"{validated_by_district.get(district, 0)} validated"
        )

    log(
        f"Caltrans: {len(result)} images validated from "
        f"{len(candidates)} candidates using "
        f"{CALTRANS_IMAGE_WORKERS} workers"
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


COLLECTORS = {
    "caltrans": collect_caltrans,
    "ontario": collect_ontario,
    "tfl": collect_tfl,
    "nsw": collect_nsw
}


def load_db():
    if not DB_PATH.exists():
        return {
            "schemaVersion": 1,
            "generatedAt": None,
            "cameraCount": 0,
            "cameras": []
        }

    with DB_PATH.open(encoding="utf-8") as f:
        data = json.load(f)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Existing data/cameras.json is invalid; "
            "refusing to overwrite"
        )

    return data


def main():
    db = load_db()

    existing = {
        item["id"]: item
        for item in db.get("cameras", [])
        if isinstance(item, dict) and item.get("id")
    }

    successful = set()
    new_by_source = {}

    for source, collector in COLLECTORS.items():
        try:
            collected = collector()

            if not isinstance(collected, list):
                raise ValueError(
                    "Collector returned an invalid result"
                )

            new_by_source[source] = collected
            successful.add(source)

        except Exception as exc:
            log(
                f"{source}: collection failed; "
                f"old records retained: {exc}"
            )

    # Japan is handled as two independent layers, but both are collected
    # together so a broken layer cannot partially replace the Japan catalog.
    japan_successful = set()
    try:
        japan_results = collect_japan()
        if not isinstance(japan_results, dict):
            raise ValueError("Japan collector returned invalid result")

        for source in ("japan_roads", "japan_rivers"):
            items = japan_results.get(source)
            if not isinstance(items, list):
                raise ValueError(f"{source} returned invalid result")
            new_by_source[source] = items
            japan_successful.add(source)
            successful.add(source)

    except Exception as exc:
        log(
            "Japan collection failed; previous road and river records "
            f"retained: {exc}"
        )

    merged = dict(existing)
    updated_sources = set()

    for source in successful:
        prefix = PREFIX[source]
        new_cameras = new_by_source[source]

        if not new_cameras:
            log(
                f"{source}: returned zero cameras; "
                "preserving previous records"
            )
            continue

        old_count = sum(
            1 for key in merged if key.startswith(prefix)
        )

        if source == "caltrans" and old_count and (
            len(new_cameras)
            < old_count * CALTRANS_MIN_REPLACEMENT_RATIO
        ):
            log(
                f"caltrans: received {len(new_cameras)} cameras "
                f"but {old_count} existed; below "
                f"{CALTRANS_MIN_REPLACEMENT_RATIO:.0%} safety threshold; "
                "preserving previous records"
            )
            continue

        if source in ("japan_roads", "japan_rivers"):
            if old_count and (
                len(new_cameras)
                < old_count * JAPAN_MIN_REPLACEMENT_RATIO
            ):
                log(
                    f"{source}: received {len(new_cameras)} cameras "
                    f"but {old_count} existed; below "
                    f"{JAPAN_MIN_REPLACEMENT_RATIO:.0%} safety threshold; "
                    "preserving previous records"
                )
                continue

        merged = {
            key: value
            for key, value in merged.items()
            if not key.startswith(prefix)
        }

        for camera in new_cameras:
            camera_id = text(camera.get("id"))

            if not camera_id or not camera_id.startswith(prefix):
                continue

            merged[camera_id] = camera

        updated_sources.add(source)

    cameras = sorted(
        merged.values(),
        key=lambda c: (
            text(c.get("country")).casefold(),
            text(c.get("city")).casefold(),
            text(c.get("name")).casefold()
        )
    )

    output = {
        "schemaVersion": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "cameraCount": len(cameras),
        "cameras": cameras
    }

    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp = DB_PATH.with_suffix(".tmp")

    with temp.open("w", encoding="utf-8") as f:
        json.dump(
            output,
            f,
            ensure_ascii=False,
            indent=2
        )
        f.write("\n")

    temp.replace(DB_PATH)

    log(
        f"Database saved: {len(cameras)} cameras; "
        f"successful providers: {len(successful)}; "
        f"providers updated: {len(updated_sources)}"
    )

    if not successful:
        log(
            "No provider succeeded. "
            "Previous camera records were preserved."
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
