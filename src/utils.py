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

# Verified live GovMap embed settings (identical scales for b=0, b=1, b=3, b=40).
GOVMAP_BG_MAP        = 0    # רחובות ומבנים (streets & buildings)
GOVMAP_BG_SAT        = 1    # תצלום אוויר (aerial orthophoto)
GOVMAP_BG_CIR        = 3    # תצלום אוויר CIR (color infrared)
GOVMAP_BG_SEBE       = 40   # תצלום אוויר sebe
GOVMAP_SAT_FALLBACKS = (GOVMAP_BG_CIR, GOVMAP_BG_SEBE)
GOVMAP_MIN_ZOOM      = 8    # 1:15,000
GOVMAP_MAX_ZOOM      = 13   # 1:500
# Levels captured for every synagogue.  The base level keeps the original,
# unsuffixed filenames so existing images/keys stay valid; higher levels get a
# `_zN` suffix.  The highest level is the default everywhere (1:500).
GOVMAP_SAVE_ZOOMS    = (11, 12, 13)  # 1:2,000, 1:1,000, 1:500
GOVMAP_BASE_SAVE_ZOOM = GOVMAP_SAVE_ZOOMS[0]
GOVMAP_DEFAULT_ZOOM  = GOVMAP_SAVE_ZOOMS[-1]  # 1:500 (max)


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


def wgs84_to_itm(lat_deg: float, lon_deg: float) -> tuple[float, float]:
    """
    Convert WGS84 (EPSG:4326) latitude/longitude in degrees to Israeli
    Transverse Mercator (EPSG:2039 / IG05/12) easting/northing in metres.

    Applies the official Survey of Israel 7-parameter Helmert transform
    (EPSG:9676, ~0.5 m accuracy; PROJ Position Vector
    +towgs84=23.772,17.49,17.859,-0.3132,-1.85274,1.67299,-5.4262), matching
    wgs84ToItm() in docs/index.html.
    """
    sec2rad = math.pi / (180.0 * 3600.0)

    # 1. WGS84 geodetic (h = 0) → ECEF
    a_w  = 6378137.0
    f_w  = 1.0 / 298.257223563
    e2_w = 2.0 * f_w - f_w * f_w
    lat  = math.radians(lat_deg)
    lon  = math.radians(lon_deg)
    s_lat, c_lat = math.sin(lat), math.cos(lat)
    s_lon, c_lon = math.sin(lon), math.cos(lon)
    n_w = a_w / math.sqrt(1.0 - e2_w * s_lat * s_lat)
    x_w = n_w * c_lat * c_lon
    y_w = n_w * c_lat * s_lon
    z_w = n_w * (1.0 - e2_w) * s_lat

    # 2. Inverse Helmert (WGS84 → Israel 1993 / GRS80)
    tx, ty, tz = 23.772, 17.49, 17.859
    rx = -0.3132  * sec2rad
    ry = -1.85274 * sec2rad
    rz =  1.67299 * sec2rad
    scale = 1.0 - 5.4262e-6
    dx = (x_w - tx) / scale
    dy = (y_w - ty) / scale
    dz = (z_w - tz) / scale
    x_i =  dx + rz * dy - ry * dz
    y_i = -rz * dx + dy + rx * dz
    z_i =  ry * dx - rx * dy + dz

    # 3. ECEF → GRS80 geodetic
    a  = 6378137.0
    f  = 1.0 / 298.257222100882711
    e2 = 2.0 * f - f * f
    lon_i = math.atan2(y_i, x_i)
    p = math.hypot(x_i, y_i)
    lat_i = math.atan2(z_i, p * (1.0 - e2))
    for _ in range(6):
        sl = math.sin(lat_i)
        n_i = a / math.sqrt(1.0 - e2 * sl * sl)
        lat_i = math.atan2(z_i + e2 * n_i * sl, p)

    # 4. Transverse Mercator projection (EPSG:2039 ITM)
    lat0 = math.radians(31.73439361111111)
    lon0 = math.radians(35.20451694444445)
    k0   = 1.0000067
    x0   = 219529.584
    y0   = 626907.390
    ep2  = e2 / (1.0 - e2)
    e4   = e2 * e2
    e6   = e4 * e2

    def meridional_arc(phi: float) -> float:
        return a * (
            (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * phi
            - (3.0 * e2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * phi)
            + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * phi)
            - (35.0 * e6 / 3072.0) * math.sin(6.0 * phi)
        )

    sl, cl, tl = math.sin(lat_i), math.cos(lat_i), math.tan(lat_i)
    n_val = a / math.sqrt(1.0 - e2 * sl * sl)
    t_val = tl * tl
    c_val = ep2 * cl * cl
    a_val = cl * (lon_i - lon0)
    a2    = a_val * a_val

    easting = x0 + k0 * n_val * (
        a_val
        + (1.0 - t_val + c_val) * (a2 * a_val) / 6.0
        + (5.0 - 18.0 * t_val + t_val * t_val + 72.0 * c_val - 58.0 * ep2) * (a2 * a2 * a_val) / 120.0
    )
    northing = y0 + k0 * (
        meridional_arc(lat_i) - meridional_arc(lat0) + n_val * tl * (
            a2 / 2.0
            + (5.0 - t_val + 9.0 * c_val + 4.0 * c_val * c_val) * (a2 * a2) / 24.0
            + (61.0 - 58.0 * t_val + t_val * t_val + 600.0 * c_val - 330.0 * ep2) * (a2 * a2 * a2) / 720.0
        )
    )
    return easting, northing


def govmap_embed_url(
    lat: float,
    lon: float,
    background: int = GOVMAP_BG_SAT,
    zoom: int = GOVMAP_DEFAULT_ZOOM,
) -> str:
    """
    Return the public GovMap URL centred on (lat, lon).

    Uses the regular site (``/?c=lon,lat``, WGS84) that ordinary visitors get.
    The ``/map.html?c=X,Y`` embed endpoint answers HTTP 403, so it is not used.
    """
    z = max(GOVMAP_MIN_ZOOM, min(GOVMAP_MAX_ZOOM, int(round(zoom))))
    return f"https://www.govmap.gov.il/?c={lon:.6f},{lat:.6f}&z={z}&b={int(background)}"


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


def map_path_for(sat_path: str) -> str:
    """Return the companion `_map` image path for a satellite image path."""
    if not sat_path:
        return ""
    stem, ext = os.path.splitext(sat_path)
    return f"{stem}_map{ext}"


def image_paths_for(osm_id: str, name: str) -> tuple[str, str]:
    """
    Return (sat_path, map_path) for a given synagogue at the base zoom (z11).

    Files are stored in IMAGES_DIR/folder_<last_digit>/<osm_id>_<name>.png
    """
    clean      = sanitize_filename(name)
    last_digit = osm_id[-1] if osm_id[-1].isdigit() else "0"
    sub_dir    = os.path.join(IMAGES_DIR, f"folder_{last_digit}")
    sat_path   = os.path.join(sub_dir, f"{osm_id}_{clean}.png")
    map_path   = map_path_for(sat_path)
    return sat_path, map_path


def zoom_suffix(zoom: int) -> str:
    """Return the filename suffix for a saved zoom level (empty for the base level)."""
    z = int(zoom)
    return "" if z == GOVMAP_BASE_SAVE_ZOOM else f"_z{z}"


def image_paths_for_zoom(
    osm_id: str,
    name: str,
    zoom: int = GOVMAP_BASE_SAVE_ZOOM,
) -> tuple[str, str]:
    """
    Return (sat_path, map_path) for one saved zoom level.

    z11 keeps the original unsuffixed names; z12/z13 use `_z12`/`_z13` before
    the extension, with the companion map carrying both suffixes
    (e.g. `<osm_id>_<name>_z13_map.png`).
    """
    sat_path, map_path = image_paths_for(osm_id, name)
    suffix = zoom_suffix(zoom)
    if not suffix:
        return sat_path, map_path
    stem, ext = os.path.splitext(sat_path)
    sat_path = f"{stem}{suffix}{ext}"
    return sat_path, map_path_for(sat_path)


def paths_for_zoom_from_base(base_sat_path: str, zoom: int) -> tuple[str, str]:
    """Derive the (sat, map) paths at ``zoom`` from an existing base (z11) path."""
    suffix = zoom_suffix(zoom)
    if not suffix or not base_sat_path:
        return base_sat_path, map_path_for(base_sat_path)
    stem, ext = os.path.splitext(base_sat_path)
    sat_path = f"{stem}{suffix}{ext}"
    return sat_path, map_path_for(sat_path)


def build_overpass_query() -> str:
    """Jewish places of worship AND buildings tagged building=synagogue."""
    parts = []
    for t in ("node", "way", "relation"):
        parts.append(f'{t}["amenity"="place_of_worship"]["religion"="jewish"]({BOUNDING_BOX});')
        parts.append(f'{t}["building"="synagogue"]({BOUNDING_BOX});')
    return "[out:json][timeout:300];(" + "".join(parts) + ");out center;"


def fetch_overpass_df() -> pd.DataFrame:
    """Fetch all synagogues / synagogue buildings from Overpass as a fresh DataFrame."""
    query = build_overpass_query()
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
        is_wor  = tags.get("amenity") == "place_of_worship" and tags.get("religion") == "jewish"
        city    = tags.get("addr:city", tags.get("is_in:city", ""))
        street  = tags.get("addr:street", "")
        house   = tags.get("addr:housenumber", "")
        address = f"{street} {house}".strip()

        rows.append({
            "osm_id":              str(elem["id"]),
            "osm_type":            elem["type"],
            "category":            "synagogue" if is_wor else "synagogue_building",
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

    return pd.DataFrame(rows).drop_duplicates(subset="osm_id").reset_index(drop=True)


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
        for col in ("osm_type", "last_captured_date", "error_message", "image_path",
                    "image_source", "status", "name", "city", "address"):
            if col in df.columns:
                df[col] = df[col].astype(object)

        if "distance_to_dome_km" not in df.columns:
            df["distance_to_dome_km"] = df.apply(
                lambda r: calculate_distance(r["lat"], r["lon"], *TARGET_COORDS), axis=1
            )
        return df

    print("Downloading synagogue data from Overpass API…")
    df = fetch_overpass_df()
    df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    print(f"CSV created: {OUTPUT_CSV}")
    return df
