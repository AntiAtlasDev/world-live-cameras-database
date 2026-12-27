
#!/usr/bin/env python3
"""Collect verified Irish TII traffic-camera snapshots from the public CARS GraphQL API.

The collector accepts only active camera features with real WGS84 coordinates
and IMAGE views hosted by the official TII camera-image host.

Existing Irish cameras are preserved whenever the TII API is unavailable
or returns incomplete camera data.
"""

import concurrent.futures
import json
import logging
import random
import re
import tempfile
import os
import time

from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "cameras.json"

API_URL = "https://traffic.tii.ie/api/graphql"
IMAGE_HOST = "irecam.carsprogram.org"
PREFIX = "ie_tii_"
ATTRIBUTION = "Transport Infrastructure Ireland (TII), CC BY 4.0"
SOURCE_URL = "https://traffic.tii.ie/"

TIMEOUT = 25
MAX_API_SIZE = 32 * 1024 * 1024
IMAGE_READ_SIZE = 65536
IMAGE_WORKERS = 20

# GraphQL retry settings.
API_MAX_ATTEMPTS = 5
API_RETRY_BASE_SECONDS = 3
API_RETRY_MAX_SECONDS = 30

RETRYABLE_HTTP_CODES = {
    408,
    425,
    429,
    500,
    502,
    503,
    504,
}

GRAPHQL_QUERY = """
query MapFeatures($input: MapFeaturesArgs!, $plowType: String) {
  mapFeaturesQuery(input: $input) {
    mapFeatures {
      uri
      __typename
      features { id geometry properties }
      ... on Camera {
        views(limit: 10000) {
          uri
          ... on CameraView {
            title
            category
            url
            sources { type src }
          }
        }
      }
    }
    error { message type }
  }
}
"""

HEADERS = {
    "User-Agent": "WorldLiveCamerasDatabase/1.0",
    "Accept": "application/json",
    "Content-Type": "application/json",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [IRELAND] %(levelname)s: %(message)s",
)

log = logging.getLogger("ireland")


class TemporaryTIIError(Exception):
    """Temporary TII server-side GraphQL failure."""


class TIIUnavailableError(Exception):
    """TII API could not be reached after retry attempts."""


def clean(value, fallback=""):
    if value is None:
        return fallback

    value = re.sub(r"\s+", " ", str(value)).strip()
    return value or fallback


def safe_id(value):
    value = re.sub(
        r"[^A-Za-z0-9_-]+",
        "_",
        str(value).strip(),
    )

    return value.strip("_")[:120]


def valid_image_url(value):
    try:
        parsed = urlparse(value)

        return (
            parsed.scheme.lower() == "https"
            and parsed.hostname == IMAGE_HOST
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and parsed.path.lower().endswith((".jpg", ".jpeg"))
        )

    except Exception:
        return False


def is_retryable_graphql_error(errors):
    """Return True only for temporary server-side GraphQL errors."""

    if not isinstance(errors, list) or not errors:
        return False

    temporary_messages = (
        "server error",
        "internal server error",
        "service unavailable",
        "temporarily unavailable",
        "upstream error",
        "gateway timeout",
        "bad gateway",
        "timeout",
        "timed out",
    )

    for error in errors:
        if not isinstance(error, dict):
            return False

        message = clean(error.get("message")).lower()

        if not message:
            return False

        if not any(item in message for item in temporary_messages):
            return False

    return True


def retry_delay(attempt):
    delay = min(
        API_RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
        API_RETRY_MAX_SECONDS,
    )

    return delay + random.uniform(0, 1)


def fetch_catalog_once():
    """Perform one TII GraphQL request."""

    payload = [{
        "query": GRAPHQL_QUERY,
        "operationName": "MapFeatures",
        "variables": {
            "input": {
                "north": 55.6,
                "south": 51.2,
                "east": -5.2,
                "west": -11.2,
                "zoom": 18,
                "layerSlugs": ["normalCameras"],
                "nonClusterableUris": [],
            },
            "plowType": "plowCameras",
            "cluster": "false",
        },
    }]

    request = Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers=HEADERS,
        method="POST",
    )

    with urlopen(request, timeout=TIMEOUT) as response:
        final = urlparse(response.geturl())

        if (
            final.scheme != "https"
            or final.hostname != "traffic.tii.ie"
        ):
            raise RuntimeError(
                "TII API redirected to an unexpected host"
            )

        body = response.read(MAX_API_SIZE + 1)

    if len(body) > MAX_API_SIZE:
        raise RuntimeError(
            "TII API response exceeded size limit"
        )

    result = json.loads(body.decode("utf-8-sig"))

    if not isinstance(result, list) or not result:
        raise RuntimeError(
            "Unexpected TII GraphQL response format"
        )

    operation = result[0]

    if not isinstance(operation, dict):
        raise RuntimeError(
            "Invalid TII GraphQL operation response"
        )

    if operation.get("errors"):
        errors = operation["errors"]

        if is_retryable_graphql_error(errors):
            raise TemporaryTIIError(
                "TII temporary GraphQL error: {}".format(errors)
            )

        raise RuntimeError(
            "TII GraphQL errors: {}".format(errors)
        )

    data = operation.get("data") or {}
    map_result = data.get("mapFeaturesQuery") or {}

    if map_result.get("error"):
        raise RuntimeError(
            "TII map error: {}".format(map_result["error"])
        )

    features = map_result.get("mapFeatures")

    if not isinstance(features, list):
        raise RuntimeError(
            "TII response has no mapFeatures array"
        )

    return features


def fetch_catalog():
    """Fetch TII catalog with bounded retries."""

    log.info(
        "Fetching TII camera catalog (maximum %d attempts)",
        API_MAX_ATTEMPTS,
    )

    last_error = None

    for attempt in range(1, API_MAX_ATTEMPTS + 1):

        try:
            features = fetch_catalog_once()

            log.info(
                "TII catalog received successfully: %d groups",
                len(features),
            )

            return features

        except HTTPError as exc:

            if exc.code not in RETRYABLE_HTTP_CODES:
                raise RuntimeError(
                    "Non-retryable TII HTTP error: {} {}".format(
                        exc.code,
                        exc.reason,
                    )
                ) from exc

            error_message = "HTTP {} {}".format(
                exc.code,
                exc.reason,
            )

        except (
            URLError,
            TimeoutError,
            ConnectionError,
            ConnectionResetError,
        ) as exc:

            error_message = "Connection error: {}".format(exc)

        except TemporaryTIIError as exc:

            error_message = str(exc)

        except OSError as exc:

            error_message = "Network/OS error: {}".format(exc)

        last_error = error_message

        if attempt >= API_MAX_ATTEMPTS:
            log.error(
                "TII catalog failed after %d attempts: %s",
                attempt,
                error_message,
            )

            raise TIIUnavailableError(
                "TII catalog unavailable after {} attempts: {}".format(
                    attempt,
                    error_message,
                )
            )

        delay = retry_delay(attempt)

        log.warning(
            "TII request attempt %d/%d failed: %s. "
            "Retrying in %.1f seconds.",
            attempt,
            API_MAX_ATTEMPTS,
            error_message,
            delay,
        )

        time.sleep(delay)

    raise TIIUnavailableError(
        "Unexpected TII retry termination: {}".format(last_error)
    )


def parse_candidates(groups):
    candidates = []
    seen = set()

    for group in groups:

        if not isinstance(group, dict):
            continue

        if group.get("__typename") != "Camera":
            continue

        geometry_features = group.get("features") or []

        if not geometry_features:
            continue

        geometry = (
            geometry_features[0] or {}
        ).get("geometry") or {}

        coordinates = geometry.get("coordinates") or []

        if len(coordinates) < 2:
            continue

        try:
            longitude = float(coordinates[0])
            latitude = float(coordinates[1])

        except (TypeError, ValueError):
            continue

        # Keep only coordinates inside Ireland's geographic bounding box.
        if not (
            -11.2 <= longitude <= -5.2
            and 51.2 <= latitude <= 55.6
        ):
            continue

        group_uri = clean(group.get("uri"))
        views = group.get("views") or []

        for view in views:

            if not isinstance(view, dict):
                continue

            if clean(view.get("category")).upper() != "IMAGE":
                continue

            image_url = clean(view.get("url"))

            if not valid_image_url(image_url):
                continue

            view_uri = clean(view.get("uri"))

            native_id = safe_id(
                view_uri
                or group_uri
                or image_url.rsplit("/", 1)[-1]
            )

            if not native_id or native_id in seen:
                continue

            seen.add(native_id)

            name = clean(
                view.get("title"),
                "TII Traffic Camera",
            )

            candidates.append({
                "id": PREFIX + native_id,
                "name": name[:180],
                "country": "Ireland",
                "city": "Ireland",
                "category": "Traffic",
                "streamUrl": image_url,
                "latitude": latitude,
                "longitude": longitude,
                "streamType": "IMAGE",
                "attribution": ATTRIBUTION,
                "sourceUrl": SOURCE_URL,
                "imageUpdateIntervalMinutes": 1,
            })

    return candidates


def image_is_live(url):
    if not valid_image_url(url):
        return False

    try:
        request = Request(
            url,
            headers={
                "User-Agent": HEADERS["User-Agent"],
                "Accept": "image/jpeg,image/*;q=0.8,*/*;q=0.5",
                "Range": "bytes=0-65535",
                "Cache-Control": "no-cache",
            },
        )

        with urlopen(request, timeout=TIMEOUT) as response:

            final = urlparse(response.geturl())

            if (
                final.scheme != "https"
                or final.hostname != IMAGE_HOST
            ):
                return False

            content_type = (
                response.headers.get("Content-Type") or ""
            ).lower()

            body = response.read(IMAGE_READ_SIZE)
            status = response.status

        return (
            status in (200, 206)
            and body.startswith(b"\xff\xd8\xff")
            and (
                not content_type
                or "image/" in content_type
            )
        )

    except (
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        ValueError,
    ):
        return False

    except Exception as exc:
        log.debug(
            "Image validation failed for %s: %s",
            url,
            exc,
        )

        return False


def validate_candidates(candidates):
    log.info(
        "TII camera candidates: %d",
        len(candidates),
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=IMAGE_WORKERS
    ) as pool:

        checked = list(pool.map(
            lambda item: (
                item
                if image_is_live(item["streamUrl"])
                else None
            ),
            candidates,
        ))

    verified = [
        item for item in checked if item
    ]

    log.info(
        "Verified TII JPEG images: %d / %d",
        len(verified),
        len(candidates),
    )

    return verified


def load_database():
    if not DB_PATH.exists():
        raise FileNotFoundError(
            "Camera database not found: {}".format(DB_PATH)
        )

    with DB_PATH.open("r", encoding="utf-8") as handle:
        data = json.load(handle)

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("cameras"), list)
    ):
        raise ValueError(
            "Invalid cameras.json; refusing to overwrite"
        )

    return data


def save_database(data):
    fd, temp_path = tempfile.mkstemp(
        prefix="cameras_",
        suffix=".json",
        dir=str(DB_PATH.parent),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:

            json.dump(
                data,
                handle,
                ensure_ascii=False,
                indent=2,
            )

            handle.write("\n")

        os.replace(temp_path, DB_PATH)

    except Exception:

        try:
            os.unlink(temp_path)

        except OSError:
            pass

        raise


def get_existing_irish_cameras(cameras):
    return [
        camera
        for camera in cameras
        if (
            isinstance(camera, dict)
            and str(camera.get("id", "")).startswith(PREFIX)
        )
    ]


def merge_irish_cameras(old_cameras, verified):
    """
    Merge verified cameras without deleting existing Irish records.

    Matching IDs are refreshed.
    New IDs are appended.
    Duplicate image URLs are not added.
    Existing records absent from the API response are retained.
    """

    merged = list(old_cameras)

    id_to_index = {}
    url_to_id = {}

    for index, camera in enumerate(merged):

        if not isinstance(camera, dict):
            continue

        camera_id = str(camera.get("id", "")).strip()

        if camera_id:
            id_to_index[camera_id] = index

        stream_url = str(
            camera.get("streamUrl", "")
        ).strip().lower()

        if stream_url:
            url_to_id[stream_url] = camera_id

    added = 0
    updated = 0
    skipped = 0

    for camera in verified:

        camera_id = str(camera.get("id", "")).strip()
        stream_url = str(
            camera.get("streamUrl", "")
        ).strip().lower()

        if not camera_id or not stream_url:
            skipped += 1
            continue

        existing_index = id_to_index.get(camera_id)

        if existing_index is not None:

            existing = merged[existing_index]

            if not isinstance(existing, dict):
                skipped += 1
                continue

            # Preserve any additional fields in the existing record.
            refreshed = dict(existing)
            refreshed.update(camera)

            if refreshed != existing:
                merged[existing_index] = refreshed
                updated += 1

            url_to_id[stream_url] = camera_id
            continue

        existing_url_id = url_to_id.get(stream_url)

        if existing_url_id:
            skipped += 1
            continue

        merged.append(camera)

        id_to_index[camera_id] = len(merged) - 1
        url_to_id[stream_url] = camera_id

        added += 1

    return merged, added, updated, skipped


def main():
    log.info(
        "Starting Ireland / TII camera collection"
    )

    database = load_database()
    old_cameras = database["cameras"]

    existing_irish = get_existing_irish_cameras(old_cameras)
    old_count = len(existing_irish)

    log.info(
        "Existing Irish cameras in database: %d",
        old_count,
    )

    # If TII is temporarily unavailable, retain existing records
    # and treat the collection as a successful preservation run.
    try:
        groups = fetch_catalog()

    except TIIUnavailableError as exc:

        if old_count:
            log.warning(
                "%s. Keeping all %d existing Irish cameras. "
                "No database changes will be made.",
                exc,
                old_count,
            )
            return

        raise RuntimeError(
            "TII is unavailable and no existing Irish cameras "
            "are available to preserve."
        ) from exc

    candidates = parse_candidates(groups)

    if not candidates:

        if old_count:
            log.warning(
                "TII returned no valid camera candidates. "
                "Keeping all %d existing Irish cameras.",
                old_count,
            )
            return

        raise RuntimeError(
            "TII returned no valid Irish camera candidates "
            "and no existing Irish records are available."
        )

    verified = validate_candidates(candidates)

    if not verified:

        if old_count:
            log.warning(
                "No TII image passed validation. "
                "Keeping all %d existing Irish cameras.",
                old_count,
            )
            return

        raise RuntimeError(
            "No TII image passed validation and no existing "
            "Irish records are available."
        )

    merged, added, updated, skipped = merge_irish_cameras(
        old_cameras,
        verified,
    )

    log.info(
        "Irish camera merge: %d added, %d updated, %d skipped",
        added,
        updated,
        skipped,
    )

    if added == 0 and updated == 0:

        log.info(
            "No new or changed Irish cameras. "
            "Existing database records are already up to date."
        )

        return

    database["cameras"] = merged
    database["cameraCount"] = len(merged)

    database["generatedAt"] = (
        datetime.now(timezone.utc).isoformat()
    )

    save_database(database)

    log.info(
        "Ireland update complete: %d added, %d updated",
        added,
        updated,
    )

    log.info(
        "Preserved existing Irish records. "
        "Total Irish cameras: %d",
        len(get_existing_irish_cameras(merged)),
    )

    log.info(
        "Total database cameras: %d",
        len(merged),
    )


if __name__ == "__main__":

    try:
        main()

    except Exception:

        log.exception(
            "Ireland collection failed; existing records were preserved"
        )

        raise
