
#!/usr/bin/env python3
"""Collect official Japan CCD road and river camera layers."""

import concurrent.futures
import math

from camera_common import (
    fetch_json,
    fetch_japan_image,
    log,
    publish_sources,
    text,
    valid_point,
)

JAPAN_SERVICE = (
    "https://services.arcgis.com/wlVTGRSYTzAbjjiC/"
    "ArcGIS/rest/services/CCD_Camera_ViewMap/FeatureServer"
)

JAPAN_BATCH_SIZE = 2000
JAPAN_IMAGE_WORKERS = 12
JAPAN_MAX_PAGES = 10000
MIN_REPLACEMENT_RATIO = 0.50

PREFIX = {
    "japan_roads": "japan_roads_",
    "japan_rivers": "japan_rivers_",
}


def japan_layer_metadata():
    payload = fetch_json(JAPAN_SERVICE + "?f=pjson")

    if not isinstance(payload, dict):
        raise ValueError("Invalid Japan ArcGIS service metadata")

    if payload.get("error"):
        raise ValueError(
            "Japan ArcGIS metadata error: "
            + text(
                payload["error"].get("message"),
                "Unknown ArcGIS error"
            )
        )

    layers = payload.get("layers")

    if not isinstance(layers, list) or not layers:
        raise ValueError("Japan ArcGIS service returned no layers")

    return layers


def choose_japan_layers():
    """Resolve road and river layer IDs from official metadata."""

    layers = japan_layer_metadata()
    selected = {}

    for layer in layers:
        if not isinstance(layer, dict):
            continue

        name = text(layer.get("name")).lower()
        layer_id = layer.get("id")

        if layer_id is None:
            continue

        try:
            layer_id = int(layer_id)
        except (TypeError, ValueError):
            continue

        if "road" in name or "道路" in name:
            selected["japan_roads"] = layer_id

        elif (
            "river" in name
            or "川" in name
            or "河川" in name
        ):
            selected["japan_rivers"] = layer_id

    # Preserve the original implementation's fallback IDs.
    selected.setdefault("japan_roads", 1)
    selected.setdefault("japan_rivers", 2)

    log(
        "Japan ArcGIS layers: "
        f"roads={selected['japan_roads']}, "
        f"rivers={selected['japan_rivers']}"
    )

    return selected


def make_japan_camera(source, feature, layer_id):
    """Convert one CCD ArcGIS feature into a camera record."""

    if not isinstance(feature, dict):
        return None

    attrs = feature.get("attributes") or {}
    geometry = feature.get("geometry") or {}

    if not isinstance(attrs, dict):
        return None

    if not isinstance(geometry, dict):
        return None

    object_id = text(
        attrs.get("OBJECTID")
        or attrs.get("ObjectId")
        or attrs.get("objectid")
    )

    if not object_id:
        return None

    image_url = text(
        attrs.get("PhotoURL")
        or attrs.get("PHOTOURL")
        or attrs.get("photoUrl")
        or attrs.get("photourl")
    )

    if not image_url:
        return None

    x = geometry.get("x")
    y = geometry.get("y")

    try:
        x = float(x) if x is not None else None
    except (TypeError, ValueError):
        x = None

    try:
        y = float(y) if y is not None else None
    except (TypeError, ValueError):
        y = None

    if x is None:
        value = attrs.get("longitude") or attrs.get("LONGITUDE")
        try:
            x = float(value) if value is not None else None
        except (TypeError, ValueError):
            x = None

    if y is None:
        value = attrs.get("latitude") or attrs.get("LATITUDE")
        try:
            y = float(value) if value is not None else None
        except (TypeError, ValueError):
            y = None

    spatial_ref = geometry.get("spatialReference") or {}

    if not isinstance(spatial_ref, dict):
        spatial_ref = {}

    wkid = (
        spatial_ref.get("latestWkid")
        or spatial_ref.get("wkid")
    )

    try:
        wkid = int(wkid) if wkid is not None else None
    except (TypeError, ValueError):
        return None

    # Reject unknown projected coordinate systems.
    if wkid not in (None, 4326, 102100, 3857):
        return None

    if wkid in (102100, 3857) and x is not None and y is not None:
        try:
            lon = x / 20037508.34 * 180.0

            lat = math.degrees(
                2.0 * math.atan(
                    math.exp(y / 6378137.0)
                ) - math.pi / 2.0
            )
        except (ValueError, OverflowError):
            return None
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

    # Preserve the original source field spelling.
    description = text(
        attrs.get("discription")
        or attrs.get("description")
        or attrs.get("Description")
    )

    if description and name == f"Japan Camera {object_id}":
        name = description

    category = (
        "Traffic"
        if source == "japan_roads"
        else "River"
    )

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
        "imageUpdateIntervalMinutes": 2,
    }


def collect_japan_layer(source, layer_id):
    """Collect one layer using stable OBJECTID pagination."""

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
            error = payload.get("error")

            if isinstance(error, dict):
                message = text(
                    error.get("message"),
                    "ArcGIS query error"
                )
            else:
                message = "ArcGIS query error"

            raise ValueError(
                f"Japan layer {layer_id}: {message}"
            )

        features = payload.get("features")

        if not isinstance(features, list):
            raise ValueError(
                f"Japan layer {layer_id}: missing features array"
            )

        exceeded_limit = (
            payload.get("exceededTransferLimit") is True
        )

        if not features:
            if exceeded_limit:
                raise RuntimeError(
                    f"Japan {source}: ArcGIS reported more records "
                    "but returned an empty page"
                )
            break

        page_ids = []
        candidates = []

        for feature in features:
            if not isinstance(feature, dict):
                continue

            attrs = feature.get("attributes") or {}

            if isinstance(attrs, dict):
                oid = text(
                    attrs.get("OBJECTID")
                    or attrs.get("ObjectId")
                    or attrs.get("objectid")
                )

                if oid:
                    page_ids.append(oid)

            camera = make_japan_camera(
                source,
                feature,
                layer_id
            )

            if not camera:
                continue

            stream_key = camera["streamUrl"].strip().lower()

            if stream_key in seen_streams:
                continue

            seen_streams.add(stream_key)
            candidates.append(camera)

        page_signature = tuple(page_ids)

        if (
            page_signature
            and page_signature in seen_page_ids
        ):
            raise RuntimeError(
                f"Japan {source}: repeated ArcGIS page "
                f"detected at offset {offset}"
            )

        if page_signature:
            seen_page_ids.add(page_signature)

        result.extend(candidates)

        log(
            f"Japan {source}: page {page_number + 1}, "
            f"{len(features)} features, "
            f"{len(result)} unique candidates, "
            f"more_records={exceeded_limit}"
        )

        # Continue whenever ArcGIS explicitly reports that
        # additional records remain, even if this page contains
        # fewer than JAPAN_BATCH_SIZE features.
        if not exceeded_limit and len(features) < JAPAN_BATCH_SIZE:
            break

        offset += len(features)

    else:
        raise RuntimeError(
            f"Japan layer {layer_id}: "
            "reached pagination safety limit"
        )

    # Japan allows public HTTP and HTTPS image URLs.
    # Do not use make_camera() here because its shared stream
    # validator intentionally requires HTTPS.
    def validate_image(camera):
        if fetch_japan_image(camera["streamUrl"]):
            return camera
        return None

    accepted = []

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=JAPAN_IMAGE_WORKERS
    ) as executor:
        for camera in executor.map(
            validate_image,
            result
        ):
            if camera:
                accepted.append(camera)

    log(
        f"Japan {source}: {len(accepted)} image URLs validated "
        f"from {len(result)} unique candidates"
    )

    return accepted


def collect_japan():
    """Collect both Japan layers before allowing either to be published."""

    layers = choose_japan_layers()
    result = {}

    for source in ("japan_roads", "japan_rivers"):
        if source not in layers:
            raise ValueError(
                f"Japan layer not found: {source}"
            )

        result[source] = collect_japan_layer(
            source,
            layers[source]
        )

    return result


def main():
    try:
        # Both layers must finish successfully before publishing.
        results = collect_japan()

        if not isinstance(results, dict):
            raise ValueError("Japan collector returned invalid result")

        for source in ("japan_roads", "japan_rivers"):
            if not isinstance(results.get(source), list):
                raise ValueError(
                    f"{source} returned an invalid result"
                )

        publish_sources(
            results,
            replacement_ratios={
                "japan_roads": MIN_REPLACEMENT_RATIO,
                "japan_rivers": MIN_REPLACEMENT_RATIO,
            },
        )

        return 0

    except Exception as exc:
        log(
            "Japan collection failed; "
            "previous road and river records preserved: "
            f"{exc}"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
