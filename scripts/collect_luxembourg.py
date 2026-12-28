
#!/usr/bin/env python3
"""Collect public Luxembourg motorway cameras from the official CITA KML."""

import hashlib
import re
from html import unescape
from urllib.parse import urlparse

from camera_common import (
    fetch,
    image_magic,
    make_camera,
    run_parallel,
    publish_sources,
    log,
)


SOURCE = "luxembourg_cita"
COUNTRY = "Luxembourg"

KML_URL = "https://www.cita.lu/kml/cameras.kml"

IMAGE_BASE_URL = (
    "https://www.cita.lu/"
    "info_trafic/cameras/images/"
)

SOURCE_URL = "https://www.cita.lu/en/faq.html"

MAX_KML_SIZE = 1024 * 1024
MAX_IMAGE_SIZE = 256 * 1024

# SHA-256 of CITA's fixed unavailable-camera JPEG.
UNAVAILABLE_IMAGE_SHA256 = (
    "8aafed3f2412f087a21f2901a35e5add"
    "3bdc63ccff6534096e2e4da3d0d9b2b7"
)

# Luxembourg bounds, including motorway border areas.
MIN_LAT = 49.40
MAX_LAT = 50.20
MIN_LON = 5.70
MAX_LON = 6.60

IMAGE_INTERVAL = 1


def parse_kml_tag(block, tag):
    pattern = (
        r"<" + re.escape(tag) + r">\s*"
        r"([^<]*?)\s*</" + re.escape(tag) + r">"
    )

    match = re.search(
        pattern,
        block,
        flags=re.IGNORECASE
    )

    if not match:
        return ""

    return unescape(match.group(1)).strip()


def parse_kml(content):
    """Extract camera IDs, names and coordinates from CITA KML."""

    if isinstance(content, bytes):
        content = content.decode("utf-8-sig", errors="replace")

    # Ignore commented-out and retired camera placemarks.
    content = re.sub(
        r"<!--[\s\S]*?-->",
        "",
        content
    )

    placemark_pattern = re.compile(
        r'<Placemark\s+id="camera_([^"]+)"[^>]*>'
        r"([\s\S]*?)"
        r"</Placemark>",
        flags=re.IGNORECASE
    )

    cameras = []
    seen_ids = set()

    for match in placemark_pattern.finditer(content):
        camera_id = match.group(1).strip()
        block = match.group(2)

        if not re.fullmatch(r"[1-9]\d{0,5}", camera_id):
            continue

        if camera_id in seen_ids:
            continue

        name = parse_kml_tag(block, "name")
        coordinates = parse_kml_tag(
            block,
            "coordinates"
        )

        parts = [
            value.strip()
            for value in coordinates.split(",")
        ]

        if len(parts) < 2 or len(parts) > 3:
            continue

        try:
            lon = float(parts[0])
            lat = float(parts[1])
        except (TypeError, ValueError):
            continue

        if not (
            MIN_LAT <= lat <= MAX_LAT
            and MIN_LON <= lon <= MAX_LON
        ):
            continue

        if not name:
            name = f"CITA Camera {camera_id}"

        seen_ids.add(camera_id)

        cameras.append({
            "id": camera_id,
            "name": name,
            "latitude": lat,
            "longitude": lon,
        })

    return cameras


def download_catalog():
    log("Downloading official CITA camera catalog...")

    body, _, final_url = fetch(
        KML_URL,
        headers={
            "Accept": (
                "application/vnd.google-earth.kml+xml,"
                "application/xml,*/*"
            )
        },
        limit=MAX_KML_SIZE,
        timeout=30
    )

    parsed = urlparse(final_url)

    if (
        parsed.scheme != "https"
        or parsed.hostname not in (
            "www.cita.lu",
            "cita.lu"
        )
        or parsed.path != "/kml/cameras.kml"
    ):
        raise ValueError(
            "Unexpected CITA catalog destination"
        )

    cameras = parse_kml(body)

    if not cameras:
        raise ValueError(
            "CITA catalog returned zero valid camera locations"
        )

    log(
        f"Discovered {len(cameras)} CITA camera locations"
    )

    return cameras


def build_image_url(camera_id):
    if not re.fullmatch(r"[1-9]\d{0,5}", camera_id):
        return None

    return (
        IMAGE_BASE_URL
        + "cccam_"
        + camera_id
        + ".jpg"
    )


def validate_cita_image(camera):
    """Reject unavailable-camera placeholders and invalid images."""

    image_url = build_image_url(camera["id"])

    if not image_url:
        return None

    body, headers, final_url = fetch(
        image_url,
        headers={
            "Accept": "image/jpeg,image/*,*/*",
            "Cache-Control": "no-cache"
        },
        limit=MAX_IMAGE_SIZE,
        timeout=15
    )

    parsed = urlparse(final_url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != "www.cita.lu"
        or not parsed.path.startswith(
            "/info_trafic/cameras/images/"
        )
    ):
        return None

    content_type = (
        headers.get("Content-Type")
        or headers.get("content-type")
        or ""
    ).lower()

    if "text/html" in content_type:
        return None

    if not image_magic(body):
        return None

    image_hash = hashlib.sha256(body).hexdigest()

    if image_hash == UNAVAILABLE_IMAGE_SHA256:
        return None

    return image_url


def validate_camera(camera):
    image_url = validate_cita_image(camera)

    if not image_url:
        return None

    return make_camera(
        source=SOURCE,
        camera_id=camera["id"],
        name=camera["name"],
        country=COUNTRY,
        city="Luxembourg",
        category="Traffic",
        url=image_url,
        lat=camera["latitude"],
        lon=camera["longitude"],
        source_url=SOURCE_URL,
        declared="IMAGE",
        interval=IMAGE_INTERVAL
    )


def main():
    log("=" * 55)
    log("Luxembourg CITA Camera Collector")
    log("=" * 55)

    catalog = download_catalog()

    log(
        f"Validating {len(catalog)} CITA camera images..."
    )

    cameras = run_parallel(
        catalog,
        validate_camera,
        max_workers=12
    )

    log(
        f"Validated {len(cameras)} of "
        f"{len(catalog)} camera images"
    )

    if not cameras:
        raise RuntimeError(
            "No CITA camera images passed validation; "
            "previous database records will be preserved"
        )

    result = publish_sources(
        {
            SOURCE: cameras
        },
        replacement_ratios={
            SOURCE: 0.50
        }
    )

    log(
        "Luxembourg collection finished: "
        f"{len(cameras)} validated cameras"
    )

    log(
        f"Database changed: {result['changed']}"
    )


if __name__ == "__main__":
    try:
        main()

    except Exception as exc:
        log(
            "Luxembourg collector failed: "
            + str(exc)[:300]
        )
        raise
