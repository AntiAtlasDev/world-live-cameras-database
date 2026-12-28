#!/usr/bin/env python3
"""Collect Washington State DOT (WSDOT) traffic cameras."""

import importlib.util
import os
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPTS_DIR.parent
for _p in (str(SCRIPTS_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from common import fetch_json, log, make_camera, publish_sources, run_parallel, text
except ModuleNotFoundError:
    _spec = importlib.util.spec_from_file_location("common", SCRIPTS_DIR / "common.py")
    _common = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_common)
    fetch_json = _common.fetch_json
    log = _common.log
    make_camera = _common.make_camera
    publish_sources = _common.publish_sources
    run_parallel = _common.run_parallel
    text = _common.text

SOURCE = "us_washington"
FEED_URL = os.getenv("WA_DOT_CAMERAS_URL", "").strip()
API_KEY = os.getenv("WA_DOT_API_KEY", "").strip()
SOURCE_URL = "https://wsdot.com/traffic/"
MIN_REPLACEMENT_RATIO = 0.50


def parse_item(item):
    if not isinstance(item, dict):
        return None

    cam_id = text(item.get("CameraID") or item.get("id"))
    if not cam_id:
        return None

    name = text(item.get("Title") or item.get("name"), f"Washington Camera {cam_id}")
    city = text(item.get("Region") or item.get("city"), "Washington")
    url = text(item.get("ImageURL") or item.get("streamUrl") or item.get("url"))

    location = item.get("CameraLocation") if isinstance(item.get("CameraLocation"), dict) else {}
    lat = location.get("Latitude") if "Latitude" in location else item.get("latitude", item.get("lat"))
    lon = location.get("Longitude") if "Longitude" in location else item.get("longitude", item.get("lon"))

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
        log(f"[{SOURCE}] WA_DOT_CAMERAS_URL is not set; skipping.")
        return

    url = f"{FEED_URL}?AccessCode={API_KEY}" if API_KEY and "AccessCode=" not in FEED_URL else FEED_URL
    payload = fetch_json(url)
    items = payload if isinstance(payload, list) else payload.get("cameras", [])
    cameras = run_parallel(items, parse_item, max_workers=16)

    publish_sources(
        {SOURCE: cameras},
        replacement_ratios={SOURCE: MIN_REPLACEMENT_RATIO},
    )


if __name__ == "__main__":
    main()
