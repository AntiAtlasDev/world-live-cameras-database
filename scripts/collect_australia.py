#!/usr/bin/env python3
"""Collect public NSW and Queensland traffic cameras and merge them safely."""
import ipaddress
import json
import re
import socket
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "cameras.json"
UA = "WorldLiveCamerasDatabase/1.3"
TIMEOUT = 20
MAX_API = 32 * 1024 * 1024
MAX_IMAGE = 256 * 1024
MIN_RATIO = 0.50

SOURCES = {
    "nsw": {
        "prefix": "nsw_",
        "provider": "Transport for NSW",
        "url": "https://portal.data.nsw.gov.au/arcgis/rest/services/Hosted/TfNSW_Traffic_Cameras_Public/FeatureServer/0",
        "query": "https://portal.data.nsw.gov.au/arcgis/rest/services/Hosted/TfNSW_Traffic_Cameras_Public/FeatureServer/0/query",
        "page": 1000,
    },
    "qld": {
        "prefix": "qld_",
        "provider": "Queensland Department of Transport and Main Roads",
        "url": "https://spatial-gis.information.qld.gov.au/arcgis/rest/services/Transportation/StateRoadInformation/MapServer/4",
        "query": "https://spatial-gis.information.qld.gov.au/arcgis/rest/services/Transportation/StateRoadInformation/MapServer/4/query",
        "page": 2000,
    },
}


def log(message):
    print(message, flush=True)


def clean(value, default=""):
    value = "" if value is None else str(value).strip()
    return value or default


def safe_id(value):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", clean(value)).strip("_")


def as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def public_url(url, schemes=("https",)):
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in schemes or not parsed.hostname:
            return False
        host = parsed.hostname.lower()
        if host == "localhost" or host.endswith((".localhost", ".local")):
            return False
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        addresses = {
            ipaddress.ip_address(x[4][0].split("%", 1)[0])
            for x in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        }
        return bool(addresses) and all(x.is_global for x in addresses)
    except Exception:
        return False


def fetch_json(url):
    if not public_url(url):
        raise ValueError("Rejected non-public HTTPS API URL")
    request = Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/geo+json,application/json",
    })
    with urlopen(request, timeout=TIMEOUT) as response:
        if not public_url(response.geturl()):
            raise ValueError("API redirected to a non-public URL")
        body = response.read(MAX_API + 1)
    if len(body) > MAX_API:
        raise ValueError("API response exceeded size limit")
    data = json.loads(body.decode("utf-8-sig"))
    if isinstance(data, dict) and data.get("error"):
        raise ValueError("ArcGIS: " + clean(data["error"].get("message"), "unknown error"))
    return data


def image_magic(body):
    return (
        body.startswith(b"\xff\xd8\xff")
        or body.startswith(b"\x89PNG\r\n\x1a\n")
        or body.startswith(b"GIF8")
        or (body.startswith(b"RIFF") and body[8:12] == b"WEBP")
    )


def image_is_live(url):
    if not public_url(url, ("http", "https")):
        return False
    request = Request(url, headers={
        "User-Agent": UA,
        "Accept": "image/*,*/*;q=0.8",
        "Range": "bytes=0-65535",
        "Cache-Control": "no-cache",
    })
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            if not public_url(response.geturl(), ("http", "https")):
                return False
            body = response.read(MAX_IMAGE + 1)
            if not body or len(body) > MAX_IMAGE:
                return False
            kind = clean(response.headers.get("Content-Type")).lower()
            return "text/html" not in kind and "application/json" not in kind and image_magic(body)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return False


def pages(source):
    cfg = SOURCES[source]
    offset = 0
    for page_no in range(10000):
        url = (
            cfg["query"] + "?where=1%3D1&outFields=*&returnGeometry=true"
            + "&outSR=4326&orderByFields=OBJECTID%20ASC"
            + f"&resultOffset={offset}&resultRecordCount={cfg['page']}"
            + "&f=geojson"
        )
        data = fetch_json(url)
        features = data.get("features", []) if isinstance(data, dict) else None
        if not isinstance(features, list):
            raise ValueError(f"{source}: missing ArcGIS features")
        if not features:
            return
        yield features
        if len(features) < cfg["page"]:
            return
        offset += len(features)
    raise RuntimeError(f"{source}: pagination safety limit reached")


def make_camera(source, feature):
    cfg = SOURCES[source]
    props = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []
    if len(coords) < 2:
        return None
    lon, lat = as_float(coords[0]), as_float(coords[1])
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None

    if source == "nsw":
        camera_id = safe_id(props.get("id") or feature.get("id") or props.get("objectid"))
        name = clean(props.get("title") or props.get("view"))
        city = clean(props.get("region"), "New South Wales")
        image = clean(props.get("href"))
    else:
        camera_id = safe_id(props.get("camera_id") or props.get("CAMERA_ID") or props.get("objectid"))
        name = clean(props.get("description"))
        city = clean(props.get("locality") or props.get("district"), "Queensland")
        image = clean(props.get("image_url"))

    if not camera_id or not name or not image:
        return None
    return {
        "id": cfg["prefix"] + camera_id,
        "name": name,
        "country": "Australia",
        "city": city,
        "category": "Traffic",
        "streamUrl": image,
        "latitude": lat,
        "longitude": lon,
        "streamType": "IMAGE",
        "attribution": cfg["provider"],
        "sourceUrl": cfg["url"],
        "imageUpdateIntervalMinutes": 1,
    }


def collect(source):
    candidates, ids, urls = [], set(), set()
    for page_no, features in enumerate(pages(source), 1):
        for feature in features:
            if not isinstance(feature, dict):
                continue
            camera = make_camera(source, feature)
            if not camera:
                continue
            key = camera["id"]
            image = camera["streamUrl"].lower()
            if key in ids or image in urls:
                continue
            ids.add(key)
            urls.add(image)
            candidates.append(camera)
        log(f"{source.upper()}: page {page_no}; {len(features)} records; {len(candidates)} candidates")
    valid = [camera for camera in candidates if image_is_live(camera["streamUrl"])]
    log(f"{source.upper()}: {len(valid)} image URLs validated from {len(candidates)} candidates")
    return valid


def main():
    if DB.exists():
        with DB.open(encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or not isinstance(data.get("cameras"), list):
            raise ValueError("Existing cameras.json is invalid; refusing to overwrite")
    else:
        data = {"schemaVersion": 1, "generatedAt": None, "cameraCount": 0, "cameras": []}

    merged = {
        item["id"]: item for item in data["cameras"]
        if isinstance(item, dict) and item.get("id")
    }
    updated = []

    for source, cfg in SOURCES.items():
        try:
            found = collect(source)
        except Exception as exc:
            log(f"{source.upper()}: failed; existing records preserved: {exc}")
            continue
        if not found:
            log(f"{source.upper()}: zero working cameras; existing records preserved")
            continue

        prefix = cfg["prefix"]
        old_count = sum(1 for key in merged if key.startswith(prefix))
        if old_count and len(found) < old_count * MIN_RATIO:
            log(f"{source.upper()}: {len(found)} is below 50% of {old_count}; preserving old records")
            continue

        merged = {key: value for key, value in merged.items() if not key.startswith(prefix)}
        for camera in found:
            merged[camera["id"]] = camera
        updated.append(source)

    cameras = sorted(
        merged.values(),
        key=lambda x: (clean(x.get("country")).casefold(),
                       clean(x.get("city")).casefold(),
                       clean(x.get("name")).casefold())
    )
    output = {
        "schemaVersion": data.get("schemaVersion", 1),
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "cameraCount": len(cameras),
        "cameras": cameras,
    }
    DB.parent.mkdir(parents=True, exist_ok=True)
    temp = DB.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(output, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temp.replace(DB)
    log(f"Database saved: {len(cameras)} total cameras; updated Australia sources: {', '.join(updated) or 'none'}")
    return 0 if updated else 1


if __name__ == "__main__":
    raise SystemExit(main())
