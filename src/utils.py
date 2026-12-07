"""
utils.py
--------
Shared utilities: geo calculations, filename sanitization, and data initialization.
"""

import os
import re
import math
import time
import logging

import requests
import pandas as pd
from geopy.distance import geodesic

# ── Constants ─────────────────────────────────────────────────────────────────
TARGET_COORDS = (31.7781, 35.2354)   # Dome of the Rock
OUTPUT_CSV    = "data/synagogues_israel_tracking.csv"
IMAGES_DIR    = "images/synagogue_images"
BOUNDING_BOX  = "29.45,34.2,33.35,35.9"

# Geometry of the downloaded images.  The downloader stitches a TILE_GRID×TILE_GRID
# grid of tiles at TILE_ZOOM — the viewers MUST know these numbers to be able to
# re-centre the image on the synagogue (see target_pixel_fraction below).
TILE_ZOOM = 17
TILE_GRID = 3


# ── Geo helpers ───────────────────────────────────────────────────────────────
def calculate_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return compass bearing from (lat1, lon1) to (lat2, lon2) in degrees [0–360]."""
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(lat2_r)
    y = (math.cos(lat1_r) * math.sin(lat2_r)
         - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon))
    return round((math.degrees(math.atan2(x, y)) + 360) % 360, 2)


def calculate_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return geodesic distance in km, rounded to 2 decimal places."""
    return round(geodesic((lat1, lon1), (lat2, lon2)).kilometers, 2)


def deg2tile_f(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Convert geographic coordinates to *fractional* tile (x, y) at the given zoom."""
    lat_r = math.radians(lat)
    n = 2 ** zoom
    x = (lon + 180) / 360 * n
    y = (1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n
    return x, y


def deg2tile(lat: float, lon: float, zoom: int) -> tuple[int, int]:
    """Convert geographic coordinates to tile (x, y) at the given zoom level."""
    x, y = deg2tile_f(lat, lon, zoom)
    return int(x), int(y)


def target_pixel_fraction(
    lat: float,
    lon: float,
    zoom: int = TILE_ZOOM,
    grid: int = TILE_GRID,
) -> tuple[float, float]:
    """
    Position of (lat, lon) inside a stitched grid×grid tile image, as a
    fraction of the image width/height in the range [0, 1].

    The downloader centres the grid on the *tile* that contains the point, not
    on the point itself, so the building can be up to half a tile (~128 px at
    zoom 17) away from the middle of the image.  Viewers use this fraction to
    place the arrow on the building (or to re-centre the image on it).
    """
    xf, yf = deg2tile_f(lat, lon, zoom)
    half = (grid - 1) / 2
    return (
        (xf - (math.floor(xf) - half)) / grid,
        (yf - (math.floor(yf) - half)) / grid,
    )


def osm_edit_url(osm_id: str, lat: float, lon: float, osm_type: str | None = None, zoom: int = 19) -> str:
    """Return an OpenStreetMap URL that opens the synagogue directly in the editor."""
    coords = f"#map={zoom}/{lat}/{lon}"
    if osm_type in ("node", "way", "relation") and osm_id:
        return f"https://www.openstreetmap.org/edit?{osm_type}={osm_id}{coords}"
    return f"https://www.openstreetmap.org/edit{coords}"


def osm_view_url(osm_id: str, lat: float, lon: float, osm_type: str | None = None, zoom: int = 19) -> str:
    """Return an OpenStreetMap URL showing the synagogue object or location."""
    if osm_type in ("node", "way", "relation") and osm_id:
        return f"https://www.openstreetmap.org/{osm_type}/{osm_id}"
    return f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map={zoom}/{lat}/{lon}"


# ── Filename helpers ──────────────────────────────────────────────────────────
def sanitize_filename(name: str) -> str:
    """Strip characters illegal in filenames; truncate to 50 chars."""
    if not name or name == "ללא שם":
        return "unnamed"
    s = re.sub(r'[\\/*?:"<>|#]', "", str(name)).strip().replace(" ", "_")
    return s[:50]


def image_paths_for(osm_id: str, name: str) -> tuple[str, str]:
    """
    Return (sat_path, map_path) for a given synagogue.

    Files are stored in IMAGES_DIR/folder_<last_digit>/<osm_id>_<name>.png
    """
    clean      = sanitize_filename(name)
    last_digit = osm_id[-1] if osm_id[-1].isdigit() else "0"
    sub_dir    = os.path.join(IMAGES_DIR, f"folder_{last_digit}")
    sat_path   = os.path.join(sub_dir, f"{osm_id}_{clean}.png")
    map_path   = os.path.join(sub_dir, f"{osm_id}_{clean}_map.png")
    return sat_path, map_path


# ── Data initialization ───────────────────────────────────────────────────────
def initialize_dataframe() -> pd.DataFrame:
    """
    Load the tracking CSV if it exists, or fetch synagogue data from Overpass API
    and create a new one.
    """
    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)

    if os.path.exists(OUTPUT_CSV):
        print(f"Loading existing CSV: {OUTPUT_CSV}")
        df = pd.read_csv(OUTPUT_CSV, dtype={"osm_id": str})

        # Backfill any columns added in later versions
        for col in ("osm_type", "last_captured_date", "error_message", "image_path", "status",
                    "name", "city", "address"):
            if col in df.columns:
                df[col] = df[col].astype(object)

        if "distance_to_dome_km" not in df.columns:
            df["distance_to_dome_km"] = df.apply(
                lambda r: calculate_distance(r["lat"], r["lon"], *TARGET_COORDS), axis=1
            )
        return df

    print("Downloading synagogue data from Overpass API…")
    query = f"""
    [out:json][timeout:300];
    (
      node["amenity"="place_of_worship"]["religion"="jewish"]({BOUNDING_BOX});
      way["amenity"="place_of_worship"]["religion"="jewish"]({BOUNDING_BOX});
      relation["amenity"="place_of_worship"]["religion"="jewish"]({BOUNDING_BOX});
    );
    out center;
    """
    headers = {"User-Agent": "SynagogueViewer/2.0"}

    response = None
    for attempt in range(3):
        try:
            response = requests.post(
                "https://overpass-api.de/api/interpreter",
                data={"data": query},
                headers=headers,
                timeout=320,
            )
            if response.status_code == 200:
                break
        except Exception as exc:
            logging.warning(f"Overpass attempt {attempt + 1} failed: {exc}")
            time.sleep(10)

    if response is None or response.status_code != 200:
        raise RuntimeError("Failed to reach Overpass API after 3 attempts.")

    elements = response.json().get("elements", [])
    print(f"Found {len(elements)} synagogues.")

    rows = []
    for elem in elements:
        tags = elem.get("tags", {})
        if elem["type"] == "node":
            lat, lon = elem.get("lat"), elem.get("lon")
        else:
            center = elem.get("center", {})
            lat, lon = center.get("lat"), center.get("lon")
        if not lat or not lon:
            continue

        name    = tags.get("name", tags.get("name:he", "ללא שם"))
        city    = tags.get("addr:city", tags.get("is_in:city", ""))
        street  = tags.get("addr:street", "")
        house   = tags.get("addr:housenumber", "")
        address = f"{street} {house}".strip()

        rows.append({
            "osm_id":              str(elem["id"]),
            "osm_type":            elem["type"],
            "name":                name,
            "lat":                 lat,
            "lon":                 lon,
            "city":                city,
            "address":             address,
            "azimuth_to_dome":     calculate_bearing(lat, lon, *TARGET_COORDS),
            "distance_to_dome_km": calculate_distance(lat, lon, *TARGET_COORDS),
            "status":              "pending",
            "last_captured_date":  "",
            "error_message":       "",
            "image_path":          "",
        })

    df = pd.DataFrame(rows)
    df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    print(f"CSV created: {OUTPUT_CSV}")
    return df
