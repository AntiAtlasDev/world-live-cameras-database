
#!/usr/bin/env python3
"""Collect verified Geneva traffic cameras from the official SITG FeatureServer."""

import concurrent.futures
import logging
import time

from urllib.parse import urlencode, urlparse

from camera_common import (
    fetch_json,
    make_camera,
    publish_sources,
)


SOURCE = "switzerland"

# New official SITG vector infrastructure.
API_URL = (
    "https://vector.sitg.ge.ch/arcgis/rest/services/"
    "INFOMOB_CAMERA/FeatureServer/0/query"
)

SOURCE_URL = (
    "https://sitg.ge.ch/jeudonnees/infomob-camera"
)

TIMEOUT = 60
MAX_ATTEMPTS = 4
RETRY_BASE_DELAY = 5

PAGE_SIZE = 2000
MAX_PAGES = 5
MAX_WORKERS = 6

MIN_REPLACEMENT_RATIO = 0.50

OUT_FIELDS = (
    "OBJECTID,GLOBALID,NOM,"
    "DIRECTION_ALLER,DIRECTION_RETOUR,"
    "IMAGE_ALLER,IMAGE_RETOUR"
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [SWITZERLAND] %(levelname)s: %(message)s",
)

log = logging.getLogger("switzerland")


def clean(value, fallback=""):
    if value is None:
        return fallback

    value = " ".join(str(value).split())

    return value or fallback


def get_attribute(attributes, *names):
    """Read an ArcGIS attribute without depending on field casing."""
    if not isinstance(attributes, dict):
        return None

    normalized = {
        str(key).lower(): value
        for key, value in attributes.items()
    }

    for name in names:
        value = normalized.get(name.lower())

        if value is not None and clean(value):
            return value

    return None


def fetch_json_retry(url):
    """Fetch SITG JSON with retries."""
    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = fetch_json(
                url,
                timeout=TIMEOUT,
            )

            if not isinstance(result, dict):
                raise RuntimeError(
                    "Invalid SITG JSON response"
                )

            if result.get("error"):
                raise RuntimeError(
                    "SITG API error: {}".format(
                        result["error"]
                    )
                )

            return result

        except Exception as exc:
            last_error = exc

            log.warning(
                "SITG request attempt %d/%d failed: %s",
                attempt,
                MAX_ATTEMPTS,
                str(exc)[:180],
            )

            if attempt < MAX_ATTEMPTS:
                delay = min(
                    RETRY_BASE_DELAY * (2 ** (attempt - 1)),
                    40,
                )

                log.info(
                    "Retrying SITG request in %d seconds",
                    delay,
                )

                time.sleep(delay)

    raise RuntimeError(
        "SITG unavailable after {} attempts: {}".format(
            MAX_ATTEMPTS,
            str(last_error)[:200],
        )
    )


def normalize_image_url(value):
    """Accept valid HTTPS image URLs."""
    value = clean(value)

    if not value:
        return None

    try:
        parsed = urlparse(value)

        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return None

        if parsed.port not in (None, 443):
            return None

        return value

    except (TypeError, ValueError):
        return None


def fetch_page(offset):
    """Fetch one page from the new SITG FeatureServer."""
    params = {
        "where": "1=1",
        "outFields": OUT_FIELDS,
        "returnGeometry": "true",
        "outSR": "4326",
        "resultOffset": offset,
        "resultRecordCount": PAGE_SIZE,
        "orderByFields": "OBJECTID ASC",
        "f": "json",
    }

    url = API_URL + "?" + urlencode(params)

    result = fetch_json_retry(url)

    features = result.get("features")

    if not isinstance(features, list):
        raise RuntimeError(
            "SITG features array missing"
        )

    exceeded = (
        result.get("exceededTransferLimit") is True
    )

    return features, exceeded


def fetch_catalog():
    """Download the complete official SITG camera catalog."""
    log.info(
        "Fetching official SITG INFOMOB_CAMERA catalog"
    )

    log.info(
        "Using new FeatureServer: %s",
        API_URL,
    )

    all_features = []
    seen = set()

    for page in range(MAX_PAGES):
        offset = page * PAGE_SIZE

        features, exceeded = fetch_page(offset)

        log.info(
            "Page %d: received %d records; "
            "exceededTransferLimit=%s",
            page + 1,
            len(features),
            exceeded,
        )

        for feature in features:
            if not isinstance(feature, dict):
                continue

            attributes = feature.get("attributes") or {}

            # GLOBALID is preferred because OBJECTID is not
            # guaranteed to remain stable between publications.
            object_id = get_attribute(
                attributes,
                "GLOBALID",
                "globalid",
                "OBJECTID",
            )

            if object_id is None:
                continue

            object_id = str(object_id).strip().strip("{}")

            if not object_id:
                continue

            if object_id in seen:
                continue

            seen.add(object_id)
            all_features.append(feature)

        has_more = (
            exceeded
            or len(features) == PAGE_SIZE
        )

        if not has_more:
            break

        if page == MAX_PAGES - 1:
            raise RuntimeError(
                "SITG pagination limit reached after {} pages; "
                "additional records may remain. "
                "Refusing to publish an incomplete catalog.".format(
                    MAX_PAGES
                )
            )

        time.sleep(1)

    if not all_features:
        raise RuntimeError(
            "SITG returned no camera records"
        )

    log.info(
        "Total unique SITG records: %d",
        len(all_features),
    )

    return all_features


def parse_feature(feature):
    """Extract one or more camera images from an ArcGIS feature."""
    if not isinstance(feature, dict):
        return []

    attributes = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    object_id = get_attribute(
        attributes,
        "GLOBALID",
        "globalid",
        "OBJECTID",
    )

    if object_id is None:
        return []

    object_id = str(object_id).strip().strip("{}")

    if not object_id:
        return []

    # fetch_page requests outSR=4326, so geometry coordinates
    # should be longitude (x), latitude (y).
    try:
        latitude = float(geometry["y"])
        longitude = float(geometry["x"])
    except (KeyError, TypeError, ValueError):
        return []

    if not (
        -90 <= latitude <= 90
        and -180 <= longitude <= 180
    ):
        return []

    # Geneva geographic bounds.
    if not (
        5.9 <= longitude <= 6.6
        and 46.0 <= latitude <= 46.5
    ):
        return []

    base_name = clean(
        get_attribute(
            attributes,
            "NOM",
            "nom",
            "NAME",
        ),
        "Geneva Traffic Camera",
    )

    image_fields = [
        (
            "aller",
            (
                "IMAGE_ALLER",
                "image_aller",
                "IMAGE",
                "image",
            ),
            (
                "DIRECTION_ALLER",
                "direction_aller",
                "DIRECTION",
                "direction",
            ),
        ),
        (
            "retour",
            (
                "IMAGE_RETOUR",
                "image_retour",
            ),
            (
                "DIRECTION_RETOUR",
                "direction_retour",
            ),
        ),
    ]

    cameras = []

    for suffix, image_names, direction_names in image_fields:
        raw_image = get_attribute(
            attributes,
            *image_names,
        )

        image_url = normalize_image_url(raw_image)

        if not image_url:
            continue

        direction = clean(
            get_attribute(
                attributes,
                *direction_names,
            )
        )

        name = base_name

        if direction:
            name += " - " + direction
        elif suffix == "retour":
            name += " - Retour"
        elif suffix == "aller":
            name += " - Aller"

        camera_id = "{}_{}".format(
            object_id,
            suffix,
        )

        cameras.append({
            "id": camera_id,
            "name": name,
            "url": image_url,
            "latitude": latitude,
            "longitude": longitude,
        })

    return cameras


def build_candidates(features):
    """Build unique HTTPS image candidates."""
    candidates = []
    seen_urls = set()
    rejected_values = 0

    for feature in features:
        cameras = parse_feature(feature)

        if not cameras:
            attributes = (
                feature.get("attributes") or {}
                if isinstance(feature, dict)
                else {}
            )

            image_values = [
                get_attribute(
                    attributes,
                    "IMAGE_ALLER",
                    "image_aller",
                    "IMAGE_RETOUR",
                    "image_retour",
                    "IMAGE",
                    "image",
                )
            ]

            if any(clean(value) for value in image_values):
                rejected_values += 1

            continue

        for camera in cameras:
            normalized_url = camera["url"].rstrip("/").lower()

            if normalized_url in seen_urls:
                continue

            seen_urls.add(normalized_url)
            candidates.append(camera)

    log.info(
        "SITG HTTPS camera candidates: %d",
        len(candidates),
    )

    if rejected_values:
        log.warning(
            "Rejected %d records containing image values "
            "that could not be parsed",
            rejected_values,
        )

    return candidates


def validate_camera(item):
    """Validate the image using the shared camera validator."""
    return make_camera(
        source=SOURCE,
        camera_id=item["id"],
        name=item["name"],
        country="Switzerland",
        city="Geneva",
        category="Traffic",
        url=item["url"],
        lat=item["latitude"],
        lon=item["longitude"],
        source_url=SOURCE_URL,
        declared="",
        interval=1,
    )


def validate_all(candidates):
    """Validate camera images concurrently."""
    verified = []

    log.info(
        "Validating %d SITG image candidates...",
        len(candidates),
    )

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = [
            executor.submit(validate_camera, item)
            for item in candidates
        ]

        for future in concurrent.futures.as_completed(futures):
            try:
                camera = future.result()

                if camera:
                    verified.append(camera)

            except Exception as exc:
                log.warning(
                    "Camera validation failed: %s",
                    str(exc)[:150],
                )

    verified.sort(
        key=lambda camera: camera.get("id", "")
    )

    return verified


def main():
    log.info("Starting Geneva SITG collection")

    try:
        features = fetch_catalog()

        candidates = build_candidates(features)

        log.info(
            "Usable camera candidates: %d",
            len(candidates),
        )

        if not candidates:
            raise RuntimeError(
                "No usable SITG camera image URLs found"
            )

        verified = validate_all(candidates)

        log.info(
            "Verified images: %d / %d",
            len(verified),
            len(candidates),
        )

        if not verified:
            raise RuntimeError(
                "No SITG images passed validation"
            )

        result = publish_sources(
            {SOURCE: verified},
            replacement_ratios={
                SOURCE: MIN_REPLACEMENT_RATIO,
            },
        )

        log.info(
            "Switzerland completed: %d verified cameras; "
            "database contains %d cameras",
            len(verified),
            result["cameraCount"],
        )

        return 0

    except Exception as exc:
        log.exception(
            "Switzerland collection failed: %s",
            exc,
        )

        log.warning(
            "Existing Switzerland records are preserved "
            "because publication was not completed."
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
