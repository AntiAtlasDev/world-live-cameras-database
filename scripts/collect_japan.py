
#!/usr/bin/env python3
"""Collect Japanese road and river cameras from the official CCD ArcGIS service."""

import concurrent.futures
import logging
import sys
from urllib.parse import urlencode

from camera_common import (
    fetch_json,
    fetch_japan_image,
    make_camera,
    publish_sources,
)

BASE_URL = (
    "https://services.arcgis.com/wlVTGRSYTzAbjjiC/"
    "ArcGIS/rest/services/CCD_Camera_ViewMap/FeatureServer"
)

SOURCE_URL = (
    "https://services.arcgis.com/wlVTGRSYTzAbjjiC/"
    "ArcGIS/rest/services/CCD_Camera_ViewMap/FeatureServer"
)

LAYERS = {
    "roads": {
        "layer_id": 1,
        "source": "japan_roads",
        "category": "Traffic",
    },
    "rivers": {
        "layer_id": 2,
        "source": "japan_rivers",
        "category": "River",
    },
}

PAGE_SIZE = 2000
WORKERS = 12

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

log = logging.getLogger("collect_japan")


def arcgis_query(layer_id, parameters):
    """Execute one ArcGIS REST query."""

    query_url = (
        f"{BASE_URL}/{layer_id}/query?"
        + urlencode(parameters)
    )

    response = fetch_json(query_url)

    if not isinstance(response, dict):
        raise ValueError(
            f"Layer {layer_id}: invalid ArcGIS response"
        )

    if response.get("error"):
        raise ValueError(
            f"Layer {layer_id}: ArcGIS error: {response['error']}"
        )

    return response


def fetch_layer(layer_id):
    """Fetch a complete layer using stable OBJECTID pagination."""

    log.info("Fetching Japan layer %d", layer_id)

    features = []
    last_object_id = 0
    seen_object_ids = set()

    while True:
        parameters = {
            "where": f"OBJECTID > {last_object_id}",
            "outFields": "*",
            "returnGeometry": "true",
            "outSR": "4326",
            "orderByFields": "OBJECTID ASC",
            "resultRecordCount": str(PAGE_SIZE),
            "returnExceededLimitFeatures": "true",
            "f": "json",
        }

        response = arcgis_query(
            layer_id,
            parameters,
        )

        page = response.get("features")

        if not isinstance(page, list):
            raise ValueError(
                f"Layer {layer_id}: missing features list"
            )

        if not page:
            break

        page_ids = []

        for feature in page:
            if not isinstance(feature, dict):
                continue

            attributes = feature.get("attributes")

            if not isinstance(attributes, dict):
                continue

            try:
                object_id = int(attributes["OBJECTID"])
            except (KeyError, TypeError, ValueError):
                continue

            if object_id in seen_object_ids:
                continue

            seen_object_ids.add(object_id)
            page_ids.append(object_id)
            features.append(feature)

        if not page_ids:
            raise ValueError(
                f"Layer {layer_id}: pagination made no progress"
            )

        next_object_id = max(page_ids)

        if next_object_id <= last_object_id:
            raise ValueError(
                f"Layer {layer_id}: invalid OBJECTID pagination"
            )

        last_object_id = next_object_id

        log.info(
            "Layer %d: collected %d records",
            layer_id,
            len(features),
        )

        if len(page) < PAGE_SIZE:
            break

    if not features:
        raise ValueError(
            f"Layer {layer_id}: returned no camera records"
        )

    log.info(
        "Layer %d completed: %d records",
        layer_id,
        len(features),
    )

    return features


def extract_image_url(attributes):
    """Find a usable image URL in the feature attributes."""

    if not isinstance(attributes, dict):
        return None

    preferred_fields = (
        "PhotoURL",
        "photourl",
        "photo_url",
        "ImageURL",
        "imageurl",
        "image_url",
        "URL",
        "url",
        "ViewURL",
        "viewurl",
    )

    checked = set()

    for field in preferred_fields:
        value = attributes.get(field)

        if isinstance(value, str) and value.strip():
            checked.add(value.strip())
            return value.strip()

    for value in attributes.values():
        if not isinstance(value, str):
            continue

        value = value.strip()

        if value in checked:
            continue

        if value.lower().startswith(("https://", "http://")):
            return value

    return None


def feature_to_candidate(feature, layer_name):
    """Convert an ArcGIS feature into a normalized candidate."""

    if not isinstance(feature, dict):
        return None

    attributes = feature.get("attributes")
    geometry = feature.get("geometry")

    if not isinstance(attributes, dict):
        return None

    if not isinstance(geometry, dict):
        return None

    try:
        latitude = float(geometry["y"])
        longitude = float(geometry["x"])
    except (KeyError, TypeError, ValueError):
        return None

    if not (-90 <= latitude <= 90):
        return None

    if not (-180 <= longitude <= 180):
        return None

    try:
        object_id = int(attributes["OBJECTID"])
    except (KeyError, TypeError, ValueError):
        return None

    image_url = extract_image_url(attributes)

    if not image_url:
        return None

    name = (
        attributes.get("title")
        or attributes.get("Title")
        or attributes.get("name")
        or attributes.get("Name")
        or f"Japan {layer_name} camera {object_id}"
    )

    description = (
        attributes.get("discription")
        or attributes.get("description")
        or ""
    )

    return {
        "camera_id": f"{layer_name}_{object_id}",
        "name": str(name),
        "latitude": latitude,
        "longitude": longitude,
        "image_url": image_url,
        "description": str(description),
        "layer": layer_name,
    }


def validate_candidate(candidate):
    """Validate the image and create a standard camera record."""

    image_url = candidate["image_url"]

    if not fetch_japan_image(image_url):
        return None

    layer = LAYERS[candidate["layer"]]

    return make_camera(
        source=layer["source"],
        camera_id=candidate["camera_id"],
        name=candidate["name"],
        country="Japan",
        city="Japan",
        category=layer["category"],
        url=image_url,
        lat=candidate["latitude"],
        lon=candidate["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=5,
    )


def collect_layer(features, layer_name):
    """Extract, deduplicate, and validate one camera layer."""

    candidates = []
    seen_urls = set()

    for feature in features:
        candidate = feature_to_candidate(
            feature,
            layer_name,
        )

        if not candidate:
            continue

        normalized_url = candidate["image_url"].strip()

        if normalized_url in seen_urls:
            continue

        seen_urls.add(normalized_url)
        candidates.append(candidate)

    if not candidates:
        raise ValueError(
            f"Japan {layer_name}: no valid candidates found"
        )

    log.info(
        "Japan %s: %d unique image candidates",
        layer_name,
        len(candidates),
    )

    verified = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=WORKERS
    ) as executor:

        futures = [
            executor.submit(
                validate_candidate,
                candidate,
            )
            for candidate in candidates
        ]

        for future in concurrent.futures.as_completed(futures):
            try:
                camera = future.result()

                if camera:
                    verified.append(camera)

            except Exception as exc:
                log.warning(
                    "Japan %s camera validation failed: %s",
                    layer_name,
                    exc,
                )

    if not verified:
        raise ValueError(
            f"Japan {layer_name}: no cameras passed validation"
        )

    log.info(
        "Japan %s: accepted %d/%d cameras",
        layer_name,
        len(verified),
        len(candidates),
    )

    return verified


def main():
    try:
        # Both layers must be fetched successfully before publishing.
        roads_features = fetch_layer(
            LAYERS["roads"]["layer_id"]
        )

        rivers_features = fetch_layer(
            LAYERS["rivers"]["layer_id"]
        )

        # Validate both layers before changing the database.
        roads = collect_layer(
            roads_features,
            "roads",
        )

        rivers = collect_layer(
            rivers_features,
            "rivers",
        )

        # Publish both sources together.
        publish_sources(
            {
                "japan_roads": roads,
                "japan_rivers": rivers,
            },
            replacement_ratios={
                "japan_roads": 0.50,
                "japan_rivers": 0.50,
            },
        )

        log.info(
            "Japan collection completed: roads=%d, rivers=%d",
            len(roads),
            len(rivers),
        )

        return 0

    except Exception:
        log.exception(
            "Japan collection failed; existing road and river "
            "camera records were preserved"
        )

        return 1


if __name__ == "__main__":
    sys.exit(main())
