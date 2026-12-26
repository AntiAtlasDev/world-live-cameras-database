
#!/usr/bin/env python3
"""Collect verified Norwegian road cameras from Statens vegvesen."""

import concurrent.futures
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_FILE = BASE_DIR / "data" / "cameras.json"

API_URL = (
    "https://ogckart-sn1.atlas.vegvesen.no/ogc/features/v1/"
    "collections/datex_3_1%3ACctvStatus/items"
)

PREFIX = "no_vegvesen_"
COUNTRY = "Norway"
ATTRIBUTION = "Statens vegvesen"
SOURCE_URL = "https://www.vegvesen.no/trafikk/"
PAGE_SIZE = 500
WORKERS = 20
TIMEOUT = 20
MIN_REPLACEMENT_RATIO = 0.50
MIN_CAMERAS = 5

HEADERS = {
    "User-Agent": "WorldLiveCamerasDatabase/1.0",
    "Accept": "application/geo+json, application/json",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("norway")


def text(value, default=""):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return default
    result = str(value).strip()
    return result or default


def as_float(value):
    try:
        number = float(value)
        if number != number or abs(number) == float("inf"):
            return None
        return number
    except (TypeError, ValueError):
        return None


def valid_point(lat, lon):
    return (
        lat is not None
        and lon is not None
        and 57.0 <= lat <= 72.5
        and 4.0 <= lon <= 32.0
    )


def normalize_key(value):
    value = str(value).split(":")[-1]
    return re.sub(r"[^a-z0-9]", "", value.lower())


def recursive_values(obj, wanted_keys):
    """Find values for keys anywhere in a nested JSON structure."""
    wanted = {normalize_key(key) for key in wanted_keys}
    found = []

    if isinstance(obj, dict):
        for key, value in obj.items():
            if normalize_key(key) in wanted:
                found.append(value)
            found.extend(recursive_values(value, wanted_keys))

    elif isinstance(obj, list):
        for item in obj:
            found.extend(recursive_values(item, wanted_keys))

    return found


def first_text(obj, keys, default=""):
    for value in recursive_values(obj, keys):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return default


def get_geometry_point(feature):
    geometry = feature.get("geometry") or {}
    coordinates = geometry.get("coordinates")

    if not isinstance(coordinates, list):
        return None, None

    # GeoJSON point coordinates are [longitude, latitude].
    while (
        isinstance(coordinates, list)
        and coordinates
        and isinstance(coordinates[0], list)
    ):
        coordinates = coordinates[0]

    if len(coordinates) < 2:
        return None, None

    lon = as_float(coordinates[0])
    lat = as_float(coordinates[1])

    if valid_point(lat, lon):
        return lat, lon

    return None, None


def fetch_page(start_index):
    params = urlencode({
        "f": "json",
        "limit": PAGE_SIZE,
        "startIndex": start_index,
    })

    request = Request(
        API_URL + "?" + params,
        headers=HEADERS,
    )

    last_error = None

    for attempt in range(4):
        try:
            with urlopen(request, timeout=TIMEOUT) as response:
                payload = json.loads(response.read().decode("utf-8"))

            if not isinstance(payload, dict):
                raise ValueError("Invalid API response")

            features = payload.get("features")
            if not isinstance(features, list):
                raise ValueError("API response has no features list")

            return features

        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            last_error = exc
            log.warning(
                "API page %s attempt %s failed: %s",
                start_index,
                attempt + 1,
                str(exc)[:180],
            )
            if attempt < 3:
                time.sleep(2 ** attempt)

    raise RuntimeError(
        "Could not retrieve API page {}: {}".format(
            start_index, last_error
        )
    )


def fetch_all_features():
    all_features = []
    start_index = 0

    while True:
        features = fetch_page(start_index)

        if not features:
            break

        all_features.extend(features)
        log.info(
            "Downloaded %s Norwegian camera records",
            len(all_features),
        )

        if len(features) < PAGE_SIZE:
            break

        start_index += len(features)

        if start_index > 20000:
            raise RuntimeError("Unexpectedly large API result")

    if not all_features:
        raise RuntimeError("The Norwegian API returned no camera records")

    return all_features


def extract_candidate(feature):
    if not isinstance(feature, dict):
        return None

    properties = feature.get("properties") or {}
    if not isinstance(properties, dict):
        return None

    lat, lon = get_geometry_point(feature)
    if not valid_point(lat, lon):
        return None

    # Only accept actual HLS video URLs, not still-image URLs.
    all_urls = recursive_values(
        properties,
        ["urlLinkAddress", "videoUrl", "videoURL"],
    )

    stream_url = ""
    for value in all_urls:
        if not isinstance(value, str):
            continue

        candidate = value.strip()
        if (
            candidate.startswith("https://")
            and ".m3u8" in candidate.lower()
            and "/public/" in candidate.lower()
        ):
            stream_url = candidate
            break

    if not stream_url:
        return None

    match = re.search(
        r"/public/([^/]+)/manifest\.m3u8",
        stream_url,
        re.IGNORECASE,
    )
    if not match:
        return None

    camera_id = match.group(1)

    # Reject cameras explicitly marked as unavailable.
    service_levels = recursive_values(
        properties,
        ["cctvVideoServiceLevel", "videoServiceLevel"],
    )

    for level in service_levels:
        if str(level).strip() == "0":
            return None

    name = first_text(
        properties,
        [
            "value",
            "orientationDescription",
            "cameraSiteLocalDescription",
            "name",
        ],
        "Norway Road Camera " + camera_id,
    )

    return {
        "camera_id": camera_id,
        "name": name,
        "lat": lat,
        "lon": lon,
        "stream_url": stream_url,
    }


def validate_hls(url):
    request = Request(
        url,
        headers={
            **HEADERS,
            "Range": "bytes=0-12000",
        },
    )

    with urlopen(request, timeout=TIMEOUT) as response:
        body = response.read(12000)
        content_type = response.headers.get(
            "Content-Type", ""
        ).lower()

    # A valid HLS playlist must contain the standard signature.
    if b"#EXTM3U" not in body[:2048]:
        raise ValueError("Response is not an HLS playlist")

    if not body.strip():
        raise ValueError("Empty HLS playlist")

    return True


def make_record(candidate):
    return {
        "id": PREFIX + candidate["camera_id"],
        "name": candidate["name"],
        "country": COUNTRY,
        "city": candidate["name"],
        "category": "Traffic",
        "streamUrl": candidate["stream_url"],
        "latitude": candidate["lat"],
        "longitude": candidate["lon"],
        "streamType": "HLS",
        "attribution": ATTRIBUTION,
        "sourceUrl": SOURCE_URL,
    }


def collect_verified():
    features = fetch_all_features()

    candidates = []
    seen_ids = set()

    for feature in features:
        candidate = extract_candidate(feature)
        if not candidate:
            continue

        camera_id = candidate["camera_id"]
        if camera_id in seen_ids:
            continue

        seen_ids.add(camera_id)
        candidates.append(candidate)

    log.info(
        "Found %s cameras with HLS URLs and valid coordinates",
        len(candidates),
    )

    if not candidates:
        raise RuntimeError("No valid Norwegian HLS candidates found")

    def check(candidate):
        try:
            validate_hls(candidate["stream_url"])
            log.info("Verified: %s", candidate["name"])
            return make_record(candidate)
        except Exception as exc:
            log.warning(
                "Rejected %s: %s",
                candidate["name"],
                str(exc)[:160],
            )
            return None

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=WORKERS
    ) as pool:
        results = list(pool.map(check, candidates))

    return [item for item in results if item]


def load_database():
    if not DATABASE_FILE.exists():
        raise FileNotFoundError(str(DATABASE_FILE))

    with DATABASE_FILE.open(encoding="utf-8") as handle:
        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Invalid camera database; refusing to overwrite"
        )

    return data


def save_database(data):
    DATABASE_FILE.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    fd, temp_name = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DATABASE_FILE.parent),
    )

    try:
        with os.fdopen(
            fd, "w", encoding="utf-8"
        ) as handle:
            json.dump(
                data,
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.write("\n")

        os.replace(temp_name, DATABASE_FILE)

    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def main():
    log.info("Starting Norway camera collection")

    database = load_database()
    verified = collect_verified()

    log.info(
        "HLS validation successful: %s cameras",
        len(verified),
    )

    if len(verified) < MIN_CAMERAS:
        raise RuntimeError(
            "Too few verified cameras: {}. Old records retained.".format(
                len(verified)
            )
        )

    old = database["cameras"]

    old_count = sum(
        1
        for camera in old
        if (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    )

    if (
        old_count
        and len(verified) < old_count * MIN_REPLACEMENT_RATIO
    ):
        raise RuntimeError(
            "Replacement safety check failed "
            "({} verified / {} existing). Old records retained.".format(
                len(verified), old_count
            )
        )

    retained = [
        camera
        for camera in old
        if not (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    ]

    used_urls = {
        str(camera.get("streamUrl", "")).strip().lower()
        for camera in retained
        if isinstance(camera, dict)
    }

    additions = []

    for camera in verified:
        url = camera["streamUrl"].strip().lower()

        if url in used_urls:
            log.warning(
                "Skipping duplicate URL: %s",
                camera["name"],
            )
            continue

        additions.append(camera)
        used_urls.add(url)

    if not additions:
        raise RuntimeError(
            "No new Norwegian cameras after duplicate checks"
        )

    merged = retained + additions

    database["cameras"] = merged
    database["cameraCount"] = len(merged)
    database["generatedAt"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_database(database)

    log.info(
        "Norway update complete: %s cameras added",
        len(additions),
    )
    log.info("Total database cameras: %s", len(merged))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception(
            "Norway collection failed; existing records were retained"
        )
        raise
