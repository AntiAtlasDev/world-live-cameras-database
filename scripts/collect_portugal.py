
#!/usr/bin/env python3
"""Collect public Portuguese Via Verde traffic camera snapshots."""

import json
import time
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse
from urllib.request import (
    HTTPCookieProcessor,
    Request,
    build_opener,
)

from camera_common import (
    fetch,
    make_camera,
    validate_stream,
    run_parallel,
    publish_sources,
    log,
)


SOURCE = "portugal_viaverde"
COUNTRY = "Portugal"

MAIN_PAGE = (
    "https://www.viaverde.pt/"
    "ferramentas/informacao-de-transito"
)

API_URL = (
    "https://www.viaverde.pt/"
    "DesktopModules/Traffic/Handlers/Api.ashx"
)

SOURCE_URL = MAIN_PAGE

IMAGE_BASE_URL = (
    "https://s3.eu-west-1.amazonaws.com/"
    "brisa-vvservices-prod-images"
)

TIMEOUT = 30
MAX_RESPONSE_SIZE = 8 * 1024 * 1024
MAX_RETRIES = 4
RETRY_DELAYS = (5, 15, 30)
MAX_WORKERS = 10

ALLOWED_IMAGE_HOSTS = {
    "s3.eu-west-1.amazonaws.com",
}

PORTUGAL_BOUNDS = {
    "min_lat": 30.0,
    "max_lat": 42.5,
    "min_lon": -32.5,
    "max_lon": -6.0,
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)


def make_session():
    """Create a cookie-enabled HTTP session."""

    cookie_jar = CookieJar()

    opener = build_opener(
        HTTPCookieProcessor(cookie_jar)
    )

    return opener


def request_bytes(opener, url, limit=MAX_RESPONSE_SIZE):
    """Download a bounded response and validate its final host."""

    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
            "Referer": MAIN_PAGE,
            "X-Requested-With": "XMLHttpRequest",
        },
    )

    with opener.open(request, timeout=TIMEOUT) as response:
        final_url = response.geturl()

        parsed = urlparse(final_url)

        if parsed.scheme.lower() != "https":
            raise ValueError("Non-HTTPS redirect rejected")

        if parsed.hostname not in {
            "www.viaverde.pt",
            "viaverde.pt",
        }:
            raise ValueError(
                f"Unexpected Via Verde redirect host: "
                f"{parsed.hostname}"
            )

        body = response.read(limit + 1)

        if len(body) > limit:
            raise ValueError(
                "Via Verde response exceeded size limit"
            )

        return body, final_url


def fetch_with_retry(opener, url):
    """Fetch an API response with bounded retries."""

    last_error = None

    for attempt in range(MAX_RETRIES):
        try:
            return request_bytes(opener, url)

        except Exception as exc:
            last_error = exc

            log(
                f"Portugal request attempt "
                f"{attempt + 1}/{MAX_RETRIES} failed: {exc}"
            )

            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])

    raise RuntimeError(
        f"Portugal request failed after retries: {last_error}"
    )


def initialize_session(opener):
    """Visit the official Via Verde traffic page first."""

    log("Opening official Via Verde traffic page...")

    body, final_url = fetch_with_retry(
        opener,
        MAIN_PAGE,
    )

    if not body:
        raise RuntimeError(
            "Via Verde main page returned an empty response"
        )

    log(f"Via Verde session initialized: {final_url}")


def build_api_url():
    params = {
        "action": "cameras",
        "lang": "pt-PT",
        "_": int(time.time() * 1000),
    }

    return API_URL + "?" + urlencode(params)


def parse_camera_items(data):
    """Extract camera entries from the API response."""

    if isinstance(data, dict):
        items = data.get("Items")

        if items is None:
            items = data.get("items")

        if items is None:
            raise ValueError(
                "Camera API response has no Items field"
            )

    elif isinstance(data, list):
        items = data

    else:
        raise ValueError(
            "Unexpected camera API response format"
        )

    if not isinstance(items, list):
        raise ValueError(
            "Camera API Items is not a list"
        )

    if not items:
        raise RuntimeError(
            "Via Verde returned zero cameras; "
            "previous records will be preserved"
        )

    return items


def download_catalog(opener):
    """Download the available Via Verde camera catalog."""

    api_url = build_api_url()

    log("Downloading Via Verde camera catalog...")

    body, _ = fetch_with_retry(
        opener,
        api_url,
    )

    try:
        data = json.loads(body.decode("utf-8"))

    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Invalid Via Verde JSON response: {exc}"
        ) from exc

    items = parse_camera_items(data)

    log(
        f"Via Verde returned {len(items)} camera entries"
    )

    if len(items) >= 100:
        log(
            "Notice: Via Verde API currently exposes "
            "only its first 100 camera entries"
        )

    return items


def parse_coordinates(camera):
    coordinates = camera.get("coordinates") or {}

    if not isinstance(coordinates, dict):
        raise ValueError("Invalid coordinates object")

    lat = coordinates.get("latitude")
    lon = coordinates.get("longitude")

    if lat is None or lon is None:
        raise ValueError("GPS coordinates missing")

    lat = float(lat)
    lon = float(lon)

    if not (
        PORTUGAL_BOUNDS["min_lat"]
        <= lat
        <= PORTUGAL_BOUNDS["max_lat"]
    ):
        raise ValueError("Latitude outside Portugal bounds")

    if not (
        PORTUGAL_BOUNDS["min_lon"]
        <= lon
        <= PORTUGAL_BOUNDS["max_lon"]
    ):
        raise ValueError("Longitude outside Portugal bounds")

    return lat, lon


def normalize_image_url(camera):
    """Resolve and restrict camera snapshot URLs."""

    image_url = camera.get("imageUrl")

    if image_url:
        image_url = urljoin(
            IMAGE_BASE_URL + "/",
            str(image_url).strip(),
        )
    else:
        camera_id = camera.get("id")

        if camera_id is None:
            raise ValueError(
                "Camera ID missing; cannot build image URL"
            )

        image_url = (
            f"{IMAGE_BASE_URL}/CAM_{camera_id}.png"
        )

    parsed = urlparse(image_url)

    if parsed.scheme.lower() != "https":
        raise ValueError("Camera image is not HTTPS")

    if parsed.hostname not in ALLOWED_IMAGE_HOSTS:
        raise ValueError(
            f"Unapproved image host: {parsed.hostname}"
        )

    if not parsed.path.lower().endswith(
        (".jpg", ".jpeg", ".png", ".webp")
    ):
        raise ValueError("Unsupported camera image format")

    return image_url


def build_candidates(items):
    candidates = []
    seen_ids = set()

    for item in items:
        if not isinstance(item, dict):
            continue

        camera_id = item.get("id")

        if camera_id is None:
            continue

        camera_id = str(camera_id).strip()

        if not camera_id:
            continue

        if camera_id in seen_ids:
            continue

        seen_ids.add(camera_id)

        try:
            lat, lon = parse_coordinates(item)

            camera_name = str(
                item.get("name") or ""
            ).strip()

            road_name = str(
                item.get("roadName") or ""
            ).strip()

            if not camera_name and not road_name:
                raise ValueError("Camera name missing")

            name = " - ".join(
                part
                for part in (road_name, camera_name)
                if part
            )

            image_url = normalize_image_url(item)

            candidates.append({
                "camera_id": camera_id,
                "name": name,
                "road": road_name or "Portugal",
                "lat": lat,
                "lon": lon,
                "url": image_url,
            })

        except Exception as exc:
            log(
                f"Skipping Via Verde camera "
                f"{camera_id}: {exc}"
            )

    if not candidates:
        raise RuntimeError(
            "No usable Via Verde camera candidates; "
            "previous records will be preserved"
        )

    log(
        f"Prepared {len(candidates)} "
        f"unique camera candidates"
    )

    return candidates


def validate_camera(candidate):
    """Verify the snapshot before publishing a camera."""

    camera_id = candidate["camera_id"]

    try:
        stream_type = validate_stream(
            candidate["url"],
            declared="IMAGE",
        )

        if stream_type != "IMAGE":
            log(
                f"Rejected non-image camera: {camera_id}"
            )
            return None

        return make_camera(
            source=SOURCE,
            camera_id=camera_id,
            name=candidate["name"],
            country=COUNTRY,
            city=candidate["road"],
            category="Traffic",
            url=candidate["url"],
            lat=candidate["lat"],
            lon=candidate["lon"],
            source_url=SOURCE_URL,
            declared="IMAGE",
            interval=5,
        )

    except Exception as exc:
        log(
            f"Camera validation failed "
            f"{camera_id}: {exc}"
        )
        return None


def main():
    log("Starting Portugal Via Verde collection")

    opener = make_session()

    initialize_session(opener)

    items = download_catalog(opener)

    candidates = build_candidates(items)

    log(
        f"Validating {len(candidates)} "
        f"Portuguese traffic cameras..."
    )

    verified = run_parallel(
        candidates,
        validate_camera,
        max_workers=MAX_WORKERS,
    )

    log(
        f"Validated {len(verified)} "
        f"of {len(candidates)} candidates"
    )

    if not verified:
        log(
            "No verified cameras. "
            "Previous Portugal records preserved."
        )
        return

    result = publish_sources(
        {SOURCE: verified},
        replacement_ratios={
            SOURCE: 0.50,
        },
    )

    log(f"Portugal result: {result}")


if __name__ == "__main__":
    main()
