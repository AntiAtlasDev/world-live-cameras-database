
#!/usr/bin/env python3
"""Collect verified public camera snapshots from Morocco."""

from camera_common import make_camera, publish_sources, log

SOURCE = "morocco_vision"

CATALOG_URL = (
    "https://www.vision-environnement.com/"
    "webcam/maroc/marrakech-safi/2607-essaouira/"
)

IMAGE_URL = (
    "https://s1.vision-environnement.com/"
    "live/modules/timelapse/capture/essaouira.jpg"
)

# Approximate camera-area coordinates, not exact device coordinates.
LATITUDE = 31.5085
LONGITUDE = -9.7595


def main():
    log("Starting Morocco camera collection")
    log("Checking Essaouira direct JPEG snapshot")

    camera = make_camera(
        source=SOURCE,
        camera_id="essaouira_beach",
        name="Essaouira Beach – Live Snapshot",
        country="Morocco",
        city="Essaouira",
        category="Beach",
        url=IMAGE_URL,
        lat=LATITUDE,
        lon=LONGITUDE,
        source_url=CATALOG_URL,
        declared="IMAGE",
        interval=1,
    )

    if camera is None:
        raise RuntimeError(
            "Essaouira image validation failed; "
            "previous records preserved"
        )

    result = publish_sources(
        {SOURCE: [camera]},
        replacement_ratios={SOURCE: 0.50},
    )

    log("Morocco collection result: %s" % result)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(
            "Morocco collection failed; "
            "previous records were preserved"
        )
        raise
