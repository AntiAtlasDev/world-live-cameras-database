
#!/usr/bin/env python3
"""Collect public Czech road-camera snapshots from MEDIPO."""

import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, parse_qs

from camera_common import (
    fetch,
    make_camera,
    validate_stream,
    run_parallel,
    publish_sources,
    log,
)

SOURCE = "czech_medipo"
COUNTRY = "Czechia"
REGION = "South Moravia"

INDEX_URL = "https://meteo.medipo.cz/index_susjmk.php"
BASE_URL = "https://meteo.medipo.cz/"
SOURCE_URL = "https://meteo.medipo.cz/index_susjmk.php"

IMAGE_TEMPLATE = (
    "https://meteo.medipo.cz/foto/{}/aktualni/aktualni.jpg"
)
METADATA_TEMPLATE = (
    "https://meteo.medipo.cz/foto/{}/aktualni/metadata.xml"
)


class CameraLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.camera_ids = set()

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return

        attributes = dict(attrs)
        href = attributes.get("href", "")

        if not href:
            return

        absolute = urljoin(BASE_URL, href)
        parsed = urlparse(absolute)

        if parsed.hostname != "meteo.medipo.cz":
            return

        if not parsed.path.endswith("pictures.php"):
            return

        query = parse_qs(parsed.query)
        path = query.get("path", [""])[0]

        match = re.fullmatch(r"foto/([A-Za-z0-9_-]+)", path)
        if match:
            self.camera_ids.add(match.group(1))


def decode_body(body):
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    return str(body)


def xml_values(root):
    values = {}

    for element in root.iter():
        tag = element.tag.split("}")[-1].lower()
        value = (element.text or "").strip()

        if value:
            values[tag] = value

        for key, attr_value in element.attrib.items():
            values[f"{tag}.{key.lower()}"] = attr_value.strip()

    return values


def get_metadata(camera_id):
    url = METADATA_TEMPLATE.format(camera_id)

    body, _, final_url = fetch(url, limit=500_000)
    root = ET.fromstring(body)

    # MEDIPO stores the camera information in attributes
    # of the root <camera> element.
    camera = root if root.tag.split("}")[-1].lower() == "camera" else None

    if camera is None:
        camera = next(
            (
                element
                for element in root.iter()
                if element.tag.split("}")[-1].lower() == "camera"
            ),
            None,
        )

    if camera is None:
        raise ValueError("Camera element missing from metadata XML")

    camera_attributes = {
        key.lower(): value.strip()
        for key, value in camera.attrib.items()
    }

    # Actual MEDIPO format:
    # <coords-wgs84 x="48.96219" y="17.04392"/>
    coords = next(
        (
            element
            for element in camera.iter()
            if element.tag.split("}")[-1].lower() == "coords-wgs84"
        ),
        None,
    )

    if coords is None:
        raise ValueError("WGS84 coordinates missing")

    coords_attributes = {
        key.lower(): value.strip()
        for key, value in coords.attrib.items()
    }

    lat = coords_attributes.get("x")
    lon = coords_attributes.get("y")

    if not lat or not lon:
        raise ValueError("WGS84 coordinate attributes missing")

    lat = float(lat.replace(",", "").strip())
    lon = float(lon.replace(",", "").strip())

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid GPS coordinates")

    # MEDIPO metadata attributes.
    road = camera_attributes.get("road-name", "")
    name = camera_attributes.get("name", "")
    direction = (
        camera_attributes.get("default-view-direction", "")
        or camera_attributes.get("actual-view-direction", "")
    )

    title = " ".join(
        part for part in (road, name) if part
    ).strip()

    if direction:
        title = f"{title} - {direction}" if title else direction

    if not title:
        title = f"Road camera {camera_id}"

    return {
        "lat": lat,
        "lon": lon,
        "name": title,
        "metadata_url": final_url,
    }


def discover_cameras():
    log("Downloading MEDIPO camera directory...")

    body, _, _ = fetch(INDEX_URL, limit=2_000_000)
    parser = CameraLinkParser()
    parser.feed(decode_body(body))

    camera_ids = sorted(parser.camera_ids)

    if not camera_ids:
        raise RuntimeError(
            "No camera IDs found in MEDIPO directory"
        )

    log(f"Discovered {len(camera_ids)} camera IDs")

    candidates = []

    for camera_id in camera_ids:
        try:
            metadata = get_metadata(camera_id)

            candidates.append({
                "camera_id": camera_id,
                "name": metadata["name"],
                "lat": metadata["lat"],
                "lon": metadata["lon"],
                "url": IMAGE_TEMPLATE.format(camera_id),
                "metadata_url": metadata["metadata_url"],
            })

        except Exception as exc:
            log(f"Skipping {camera_id}: {exc}")

    return candidates


def validate_camera(candidate):
    try:
        stream_type = validate_stream(
            candidate["url"],
            declared="IMAGE",
        )

        if stream_type != "IMAGE":
            log(
                f"Invalid image: {candidate['camera_id']}"
            )
            return None

        return make_camera(
            source=SOURCE,
            camera_id=candidate["camera_id"],
            name=candidate["name"],
            country=COUNTRY,
            city=REGION,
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
            f"Validation failed "
            f"{candidate['camera_id']}: {exc}"
        )
        return None


def main():
    candidates = discover_cameras()

    log(
        f"Validating {len(candidates)} MEDIPO cameras..."
    )

    cameras = run_parallel(
        candidates,
        validate_camera,
        max_workers=12,
    )

    log(
        f"Validated {len(cameras)} "
        f"of {len(candidates)} cameras"
    )

    if not cameras:
        log("No verified cameras. Database unchanged.")
        return

    result = publish_sources(
        {SOURCE: cameras},
        replacement_ratios={SOURCE: 0.50},
    )

    log(f"MEDIPO result: {result}")


if __name__ == "__main__":
    main()
