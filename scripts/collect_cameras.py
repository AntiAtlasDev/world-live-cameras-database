
#!/usr/bin/env python3
"""Collect official camera catalogs and publish validated camera JSON.

Provider failures preserve previous records.

Ontario 511:
- Uses browser-like navigation headers for official CCTV view URLs.
- Retains HTTP 403 camera views as unverified.
- Never treats HTTP 403 as proof that a camera is offline.

Database safety:
- Previous records are preserved when a provider fails.
- Previous records are also preserved when a provider returns zero cameras.
"""

import ipaddress
import json
import os
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

UA = "WorldLiveCamerasDatabase/1.2"
TIMEOUT = 20
MAX_API = 32 * 1024 * 1024
MAX_PROBE = 256 * 1024

PREFIX = {
    "caltrans": "caltrans_",
    "ontario": "ontario_",
    "tfl": "tfl_",
    "nsw": "nsw_"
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

        infos = socket.getaddrinfo(
            host,
            p.port or 443,
            type=socket.SOCK_STREAM
        )

        return bool(infos) and all(
            ipaddress.ip_address(x[4][0]).is_global
            for x in infos
        )

    except Exception:
        return False


def fetch(url, headers=None, limit=MAX_API):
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

    with urlopen(req, timeout=TIMEOUT) as response:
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
        # The Ontario /map/Cctv/ URL is an official camera-view
        # endpoint. Request it like a browser navigation instead
        # of forcing an image-only Range request.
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
            MAX_PROBE
        )

        if not body:
            return None

        content_type = text(
            response_headers.get("Content-Type")
        ).lower()

        # Reject ordinary HTML pages and API responses.
        # A browser showing a camera page does not automatically
        # mean that the page URL is a directly loadable image.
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

    merged = dict(existing)
    updated_sources = set()

    for source in successful:
        prefix = PREFIX[source]
        new_cameras = new_by_source[source]

        # Safety rule:
        # Never delete an existing provider catalog merely because
        # its collector returned an empty result.
        if not new_cameras:
            log(
                f"{source}: returned zero cameras; "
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

            if not camera_id:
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
