#!/usr/bin/env python3
"""Collect Texas DOT / 511 traffic cameras."""

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for path in (str(ROOT_DIR), str(SCRIPTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from common import fetch_json, log, make_camera, publish_sources, run_parallel, text

SOURCE = "us_texas"
FEED_URL = os.getenv("TX_DOT_CAMERAS_URL", "").strip()
SOURCE_URL = "https://its.txdot.gov/"
MIN_REPLACEMENT_RATIO = 0.50


def parse_item(item):
    if not isinstance(item, dict):
        return None

    cam_id = text(item.get("id") or item.get("cameraId"))
    if not cam_id:
        return None

    name = text(item.get("name") or item.get("title"), f"Texas Camera {cam_id}")
    city = text(item.get("city") or item.get("district"), "Texas")
    url = text(item.get("snapshotUrl") or item.get("streamUrl") or item.get("url"))
    lat = item.get("latitude") if "latitude" in item else item.get("lat")
    lon = item.get("longitude") if "longitude" in item else item.get("lon")

    declared = "HLS" if ".m3u8" in url.lower() else "IMAGE"

    return make_camera(
        source=SOURCE,
        camera_id=cam_id,
        name=name,
        country="United States",
        city=city,
        category="Traffic",
        url=url,
        lat=lat,
        lon=lon,
        source_url=SOURCE_URL,
        declared=declared,
        interval=2,
    )


def main():
    if not FEED_URL:
        log(f"[{SOURCE}] TX_DOT_CAMERAS_URL is not set; skipping.")
        return

    payload = fetch_json(FEED_URL)
    items = payload if isinstance(payload, list) else payload.get("cameras", [])
    cameras = run_parallel(items, parse_item, max_workers=16)

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={SOURCE: MIN_REPLACEMENT_RATIO},
    )


if __name__ == "__main__":
    main()
