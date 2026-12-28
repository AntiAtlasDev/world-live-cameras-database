#!/usr/bin/env python3
"""Shared utilities for World Live Cameras collectors."""

import concurrent.futures
import ipaddress
import json
import math
import os
import re
import socket
import tempfile
import threading
import time

from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
    urlopen,
)


ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"
LOCK_PATH = DB_PATH.with_suffix(".lock")

UA = "WorldLiveCamerasDatabase/1.3"

TIMEOUT = 20
PROBE_TIMEOUT = 8

MAX_API = 32 * 1024 * 1024
MAX_PROBE = 256 * 1024

DNS_CACHE_TTL = 300

PREFIX = {
    "caltrans": "caltrans_",
    "ontario": "ontario_",
    "tfl": "tfl_",
    "nsw": "nsw_",
    "japan_roads": "japan_roads_",
    "japan_rivers": "japan_rivers_",
    "iceland": "iceland_",
    "estonia": "estonia_",
    "poland": "poland_",
    "france": "france_",
    "singapore": "singapore_",
    "switzerland": "switzerland_",
    "quebec": "quebec_",
    "hong_kong": "hong_kong_",
    "madrid_m30": "es_madrid_m30_",
    "vitoria_gasteiz": "es_vitoria_",
    "morocco_vision": "ma_vision_",
    "czech_medipo": "cz_medipo_",
    "portugal_viaverde": "pt_viaverde_",
    "luxembourg_cita": "lu_cita_",
    "sweden_trafikverket": "se_trafikverket_",
    "nz_geonet": "nz_geonet_",
    "us_texas": "us_tx_",
    "us_georgia": "us_ga_",
    "us_pennsylvania": "us_pa_",
    "us_washington": "us_wa_",
    "us_maryland": "us_md_",
    "us_oregon": "us_or_",
    "us_iowa": "us_ia_",
}

ATTRIBUTION = {
    "caltrans": "Caltrans",
    "ontario": "Ontario 511",
    "tfl": "Transport for London",
    "nsw": "Transport for NSW",
    "japan_roads": "Japan CCD Camera ViewMap",
    "japan_rivers": "Japan CCD Camera ViewMap",
    "iceland": "Vegagerðin",
    "estonia": "Transpordiamet – Tark Tee",
    "poland": "Zarząd Dróg Wojewódzkich w Krakowie",
    "france": "Métropole de Lyon – CRITER",
    "singapore": "Land Transport Authority (LTA), data.gov.sg",
    "switzerland": "Canton de Genève – SITG",
    "quebec": "Ministère des Transports et de la Mobilité durable – Québec 511",
    "hong_kong": "Transport Department, Hong Kong SAR Government – DATA.GOV.HK",
    "madrid_m30": "Madrid Calle 30, S.A. / Ayuntamiento de Madrid",
    "vitoria_gasteiz": "Ayuntamiento de Vitoria-Gasteiz",
    "morocco_vision": "Essaouira Maroc Webcam / Vision-Environnement",
    "czech_medipo": "MEDIPO-SI, s.r.o. / SÚS Jihomoravského kraje",
    "portugal_viaverde": "Via Verde Portugal",
    "luxembourg_cita": "CITA, Administration des ponts et chaussées (Luxembourg)",
    "sweden_trafikverket": "Trafikverket – Sweden",
    "nz_geonet": "GeoNet / Earth Sciences New Zealand (CC BY 3.0 NZ)",
    "us_texas": "City of Austin Transportation and Public Works",
    "us_georgia": "Georgia DOT / 511 Georgia",
    "us_pennsylvania": "PennDOT / 511PA",
    "us_washington": "Washington State Department of Transportation (WSDOT)",
    "us_maryland": "Maryland CHART / MD iMAP",
    "us_oregon": "Oregon Department of Transportation (ODOT)",
    "us_iowa": "Iowa Department of Transportation (CC BY 4.0)",
}

_dns_cache = {}
_dns_lock = threading.Lock()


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
    except (TypeError, ValueError, OverflowError):
        return None


def valid_point(lat, lon):
    return (
        lat is not None
        and lon is not None
        and math.isfinite(lat)
        and math.isfinite(lon)
        and -90 <= lat <= 90
        and -180 <= lon <= 180
    )


# ---------------------------------------------------------
# DNS and public URL validation
# ---------------------------------------------------------

def resolve_public_host(host, port):
    """Resolve a hostname and reject private or non-global addresses."""

    host = text(host).lower()

    if not host:
        return False

    cache_key = (host, int(port))
    now = time.monotonic()

    with _dns_lock:
        cached = _dns_cache.get(cache_key)

        if cached and now - cached[0] < DNS_CACHE_TTL:
            return cached[1]

    try:
        infos = socket.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM
        )

        addresses = {
            ipaddress.ip_address(
                item[4][0].split("%", 1)[0]
            )
            for item in infos
        }

        result = bool(addresses) and all(
            address.is_global for address in addresses
        )

    except Exception:
        result = False

    with _dns_lock:
        _dns_cache[cache_key] = (now, result)

    return result


def _valid_host(parsed):
    host = parsed.hostname

    if not host:
        return False

    host = host.lower()

    if host == "localhost" or host.endswith(
        (".localhost", ".local")
    ):
        return False

    return True


def is_public_https(url):
    try:
        parsed = urlparse(url)

        if parsed.scheme.lower() != "https":
            return False

        if not _valid_host(parsed):
            return False

        return resolve_public_host(
            parsed.hostname,
            parsed.port or 443
        )

    except Exception:
        return False


def is_public_http_or_https(url):
    """Allow public HTTP or HTTPS, used only by Japan image validation."""

    try:
        parsed = urlparse(url)

        scheme = parsed.scheme.lower()

        if scheme not in ("http", "https"):
            return False

        if not _valid_host(parsed):
            return False

        port = parsed.port or (
            443 if scheme == "https" else 80
        )

        return resolve_public_host(parsed.hostname, port)

    except Exception:
        return False


# ---------------------------------------------------------
# Safe HTTP redirects
# ---------------------------------------------------------

class SafeHTTPSRedirectHandler(HTTPRedirectHandler):
    """
    Validate redirect destinations before urllib follows them.

    This prevents redirects to private IP addresses, localhost,
    non-public hosts, or plain HTTP destinations.
    """

    def redirect_request(
        self,
        req,
        fp,
        code,
        msg,
        headers,
        newurl
    ):
        target_url = urljoin(req.full_url, newurl)

        if not is_public_https(target_url):
            raise ValueError(
                "Rejected redirect to non-public HTTPS destination"
            )

        return super().redirect_request(
            req,
            fp,
            code,
            msg,
            headers,
            target_url
        )


_HTTP_OPENER = build_opener(
    SafeHTTPSRedirectHandler()
)


# ---------------------------------------------------------
# HTTP requests
# ---------------------------------------------------------

def fetch(url, headers=None, limit=MAX_API, timeout=TIMEOUT):
    """Fetch a public HTTPS URL and validate every redirect."""

    if not is_public_https(url):
        raise ValueError(
            "Rejected non-public or non-HTTPS URL"
        )

    if not isinstance(limit, int) or limit <= 0:
        raise ValueError("Invalid HTTP response size limit")

    if timeout <= 0:
        raise ValueError("Invalid HTTP timeout")

    request_headers = {
        "User-Agent": UA,
        "Accept": "application/json,*/*"
    }

    if headers:
        request_headers.update(headers)

    request = Request(
        url,
        headers=request_headers
    )

    with _HTTP_OPENER.open(
        request,
        timeout=timeout
    ) as response:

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


def fetch_json(url, headers=None, timeout=TIMEOUT):
    body, _, _ = fetch(
        url,
        headers=headers,
        timeout=timeout
    )

    return json.loads(
        body.decode("utf-8-sig")
    )


def image_magic(data):
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"GIF8")
        or (
            len(data) >= 12
            and data.startswith(b"RIFF")
            and data[8:12] == b"WEBP"
        )
    )


# ---------------------------------------------------------
# Stream validation
# ---------------------------------------------------------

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
    Validate a camera stream.

    Returns:
        HLS
        MJPEG
        MP4
        IMAGE
        IMAGE_UNVERIFIED_403
        None
    """

    if not is_public_https(url):
        return None

    path = urlparse(url).path.lower()
    kind = text(declared).upper()

    ontario_view = (
        allow_403
        and is_ontario_view_url(url)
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
        re.search(
            r"\.(jpg|jpeg|png|webp|gif)$",
            path
        )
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
        body, response_headers, _ = fetch(
            url,
            headers=headers,
            limit=MAX_PROBE,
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
                    "Ontario view returned HTML; "
                    "not treating it as a direct image"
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
            # ISO Base Media File Format normally starts with an
            # ftyp box. Do not accept arbitrary non-empty responses.
            if (
                len(body) >= 8
                and body[4:8] == b"ftyp"
            ):
                return "MP4"

            return None

        if kind == "IMAGE" or content_type.startswith("image/"):
            return "IMAGE" if image_magic(body) else None

    except HTTPError as exc:
        if exc.code == 403 and allow_403 and kind == "IMAGE":
            log(
                "Ontario image returned HTTP 403; "
                "retaining as UNVERIFIED"
            )

            return "IMAGE_UNVERIFIED_403"

        log("Probe failed: " + str(exc)[:160])

    except (
        URLError,
        TimeoutError,
        OSError,
        ValueError
    ) as exc:
        log("Probe failed: " + str(exc)[:160])

    return None


# ---------------------------------------------------------
# Camera creation
# ---------------------------------------------------------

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
    if source not in PREFIX:
        raise ValueError(
            f"Unknown camera source: {source}"
        )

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

    unverified = (
        kind == "IMAGE_UNVERIFIED_403"
    )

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
        "attribution": ATTRIBUTION[source],
        "sourceUrl": source_url,
        "imageUpdateIntervalMinutes": interval
    }

    if unverified:
        camera["validationStatus"] = "unverified_403"

    return camera


# ---------------------------------------------------------
# Japan image validation
# ---------------------------------------------------------

def fetch_japan_image(url):
    """Validate a Japan camera image on a public HTTP or HTTPS host."""

    if not is_public_http_or_https(url):
        return None

    headers = {
        "User-Agent": UA,
        "Accept": (
            "image/avif,image/webp,image/apng,"
            "image/*,*/*;q=0.8"
        ),
        "Range": "bytes=0-65535",
        "Cache-Control": "no-cache"
    }

    request = Request(
        url,
        headers=headers
    )

    try:
        with urlopen(
            request,
            timeout=PROBE_TIMEOUT
        ) as response:

            final_url = response.geturl()

            if not is_public_http_or_https(final_url):
                return None

            body = response.read(MAX_PROBE + 1)

            if not body or len(body) > MAX_PROBE:
                return None

            content_type = text(
                response.headers.get("Content-Type")
            ).lower()

            if (
                "text/html" in content_type
                or "application/json" in content_type
            ):
                return None

            if (
                content_type.startswith("image/")
                and image_magic(body)
            ):
                return "IMAGE"

            if image_magic(body):
                return "IMAGE"

    except (
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        ValueError
    ):
        return None

    return None


# ---------------------------------------------------------
# Parallel processing
# ---------------------------------------------------------

def run_parallel(items, worker, max_workers=20):
    """
    Run a worker concurrently while preserving input order.

    Worker exceptions are logged and do not terminate the whole batch.
    """

    if not items:
        return []

    results = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, int(max_workers))
    ) as executor:

        # executor.map preserves the original input order.
        futures = [
            executor.submit(worker, item)
            for item in items
        ]

        for future in futures:
            try:
                result = future.result()

                if result is not None:
                    results.append(result)

            except Exception as exc:
                log(
                    "Parallel worker failed: "
                    + str(exc)[:160]
                )

    return results


# ---------------------------------------------------------
# Database loading and safe publishing
# ---------------------------------------------------------

def load_db():
    if not DB_PATH.exists():
        return {
            "schemaVersion": 1,
            "generatedAt": None,
            "cameraCount": 0,
            "cameras": []
        }

    with DB_PATH.open(
        "r",
        encoding="utf-8"
    ) as file:
        data = json.load(file)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Existing data/cameras.json is invalid; "
            "refusing to overwrite"
        )

    return data


def _acquire_database_lock():
    """
    Lock the database across independent Python processes.

    GitHub Actions runs on Ubuntu, where fcntl is available.
    """

    import fcntl

    LOCK_PATH.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    lock_file = LOCK_PATH.open("a+")

    fcntl.flock(
        lock_file.fileno(),
        fcntl.LOCK_EX
    )

    return lock_file


def _release_database_lock(lock_file):
    if lock_file is None:
        return

    try:
        import fcntl

        fcntl.flock(
            lock_file.fileno(),
            fcntl.LOCK_UN
        )

    finally:
        lock_file.close()


def _atomic_save(output):
    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=DB_PATH.parent,
            prefix="cameras_",
            suffix=".tmp",
            delete=False
        ) as file:

            temp_path = Path(file.name)

            json.dump(
                output,
                file,
                ensure_ascii=False,
                indent=2
            )

            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        os.replace(
            str(temp_path),
            str(DB_PATH)
        )

    finally:
        if temp_path and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def publish_sources(
    new_by_source,
    replacement_ratios=None
):
    """
    Safely merge one or more successful source catalogs.

    Each source is replaced independently.

    Empty catalogs never delete old records.
    Failed sources must not be included in new_by_source.

    The database lock prevents concurrent collectors from overwriting
    each other's updates.
    """

    if not isinstance(new_by_source, dict):
        raise ValueError(
            "Invalid source catalog collection"
        )

    replacement_ratios = replacement_ratios or {}

    if not isinstance(replacement_ratios, dict):
        raise ValueError(
            "Invalid replacement ratio configuration"
        )

    lock_file = _acquire_database_lock()

    try:
        # Always reload after acquiring the lock.
        # Another collector may have updated the database meanwhile.
        db = load_db()

        existing = {
            item["id"]: item
            for item in db.get("cameras", [])
            if (
                isinstance(item, dict)
                and item.get("id")
            )
        }

        merged = dict(existing)
        updated_sources = set()

        for source, new_cameras in new_by_source.items():

            if source not in PREFIX:
                raise ValueError(
                    f"Unknown source: {source}"
                )

            if not isinstance(new_cameras, list):
                raise ValueError(
                    f"{source}: invalid camera list"
                )

            prefix = PREFIX[source]

            if not new_cameras:
                log(
                    f"{source}: returned zero cameras; "
                    "preserving previous records"
                )
                continue

            valid_cameras = []
            seen_ids = set()

            for camera in new_cameras:
                if not isinstance(camera, dict):
                    continue

                camera_id = text(camera.get("id"))

                if not camera_id.startswith(prefix):
                    continue

                if camera_id in seen_ids:
                    continue

                seen_ids.add(camera_id)
                valid_cameras.append(camera)

            if not valid_cameras:
                log(
                    f"{source}: no valid camera records; "
                    "preserving previous records"
                )
                continue

            old_count = sum(
                1
                for key in merged
                if key.startswith(prefix)
            )

            try:
                ratio = float(
                    replacement_ratios.get(source, 0)
                )
            except (TypeError, ValueError):
                raise ValueError(
                    f"{source}: invalid replacement ratio"
                )

            if (
                not math.isfinite(ratio)
                or ratio < 0
                or ratio > 1
            ):
                raise ValueError(
                    f"{source}: replacement ratio must be between 0 and 1"
                )

            if old_count and ratio > 0:
                minimum_count = old_count * ratio

                if len(valid_cameras) < minimum_count:
                    log(
                        f"{source}: received "
                        f"{len(valid_cameras)} cameras, "
                        f"but {old_count} existed. "
                        f"Below {ratio:.0%} safety threshold; "
                        "preserving previous records"
                    )
                    continue

            # Replace only this source.
            merged = {
                key: value
                for key, value in merged.items()
                if not key.startswith(prefix)
            }

            for camera in valid_cameras:
                merged[camera["id"]] = camera

            updated_sources.add(source)

            log(
                f"{source}: replaced {old_count} old records "
                f"with {len(valid_cameras)} validated records"
            )

        if not updated_sources:
            log(
                "No source catalog was changed; "
                "database file left untouched"
            )

            return {
                "cameraCount": len(existing),
                "updatedSources": [],
                "changed": False
            }

        cameras = sorted(
            merged.values(),
            key=lambda camera: (
                text(camera.get("country")).casefold(),
                text(camera.get("city")).casefold(),
                text(camera.get("name")).casefold()
            )
        )

        output = {
            "schemaVersion": 1,
            "generatedAt": datetime.now(
                timezone.utc
            ).isoformat(),
            "cameraCount": len(cameras),
            "cameras": cameras
        }

        _atomic_save(output)

        log(
            f"Database saved: {len(cameras)} cameras; "
            f"updated sources: "
            f"{', '.join(sorted(updated_sources))}"
        )

        return {
            "cameraCount": len(cameras),
            "updatedSources": sorted(updated_sources),
            "changed": True
        }

    finally:
        _release_database_lock(lock_file)
