"""
upload_to_supabase.py
---------------------
Compresses synagogue PNGs to JPEG (quality 85) and uploads them to
Supabase Storage.  Skips files that are already uploaded.

Three zoom levels (z11 1:2,000 / z12 1:1,000 / z13 1:500) are stored per
synagogue.  z11 keeps the original keys (`<osm_id>.jpg`), higher levels use
`_z12` / `_z13`.  data.json records every available URL in
`supabase_url_zN` / `supabase_map_url_zN`, with `supabase_url` and
`supabase_map_url` pointing at the highest available level.

Usage:
    python src/upload_to_supabase.py
    python src/upload_to_supabase.py --workers 10  # faster bulk upload
    python src/upload_to_supabase.py --overwrite   # replace existing files in bucket

Environment variables (or edit the constants below):
    SUPABASE_URL        https://xxxx.supabase.co
    SUPABASE_KEY        service_role JWT
"""

import os
import io
import sys
import time
import argparse
import logging
import asyncio
import aiohttp
import pandas as pd
from PIL import Image
from tqdm import tqdm
from pathlib import Path

from utils import (
    GOVMAP_BASE_SAVE_ZOOM,
    GOVMAP_SAVE_ZOOMS,
    map_path_for,
    paths_for_zoom_from_base,
    target_pixel_fraction,
    zoom_suffix,
)

# ── Config ────────────────────────────────────────────────────────────────────
SUPABASE_URL  = os.environ.get("SUPABASE_URL",  "https://qqkfgkddxbdvqcrhnycp.supabase.co")
SUPABASE_KEY  = os.environ.get("SUPABASE_KEY",  "")
BUCKET        = "synagogue-images"
JPEG_QUALITY  = 85
MAX_WORKERS   = 5           # concurrent uploads (Supabase free tier limit)
PROJECT_ROOT  = Path(__file__).resolve().parent.parent
CSV_PATH      = PROJECT_ROOT / "data" / "synagogues_israel_tracking.csv"
IMAGES_ROOT   = PROJECT_ROOT          # image_path in the CSV is relative to the project root
OUTPUT_CSV    = PROJECT_ROOT / "docs" / "data.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# ── Compress PNG → JPEG in memory ────────────────────────────────────────────
def compress(png_path: Path) -> bytes:
    img = Image.open(png_path).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue()

# ── Upload one file ───────────────────────────────────────────────────────────
async def upload_one(
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
    osm_id: str,
    png_path: Path,
    storage_key: str,
) -> dict:
    async with sem:
        for attempt in range(3):
            try:
                data = await asyncio.get_event_loop().run_in_executor(None, compress, png_path)
                url  = f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{storage_key}"
                headers = {
                    "Authorization": f"Bearer {SUPABASE_KEY}",
                    "Content-Type":  "image/jpeg",
                    "x-upsert":      "true",
                }
                async with session.post(url, data=data, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=90)) as resp:
                    body = await resp.text()
                    if resp.status in (200, 201):
                        return {"osm_id": osm_id, "ok": True, "key": storage_key}
                    log.warning(f"HTTP {resp.status} on attempt {attempt+1} for {osm_id}: {body[:80]}")
            except Exception as e:
                log.warning(f"Attempt {attempt+1} error {osm_id}: {e}")
            await asyncio.sleep(2 ** attempt)   # backoff: 1s, 2s, 4s
        log.error(f"Failed after 3 attempts: {osm_id} ({storage_key})")
        return {"osm_id": osm_id, "ok": False, "key": storage_key, "error": "max retries"}

# ── Public URL / key helpers ──────────────────────────────────────────────────
def public_url(storage_key: str) -> str:
    return f"{SUPABASE_URL}/storage/v1/object/public/{BUCKET}/{storage_key}"


def storage_keys_for(osm_id: str, zoom: int) -> tuple[str, str]:
    """Return (satellite, map) Supabase keys for one saved zoom level.

    z11 keeps the original unsuffixed keys; higher levels use `_zN`.
    """
    last_digit = osm_id[-1] if osm_id[-1].isdigit() else "0"
    prefix = f"folder_{last_digit}/{osm_id}"
    suffix = zoom_suffix(zoom)
    return f"{prefix}{suffix}.jpg", f"{prefix}{suffix}_map.jpg"


def _clean_path(val) -> str:
    """Convert a CSV cell to a usable path string."""
    if val is None or pd.isna(val):
        return ""
    s = str(val).strip()
    return s if s and s.lower() != "nan" else ""

# ── Main ──────────────────────────────────────────────────────────────────────
async def main(
    overwrite: bool = False,
    osm_ids: list[str] | None = None,
    workers: int = MAX_WORKERS,
):
    if not SUPABASE_KEY:
        print("ERROR: set SUPABASE_KEY environment variable", file=sys.stderr)
        sys.exit(1)

    df = pd.read_csv(CSV_PATH, dtype={"osm_id": str})
    completed = df[df["status"] == "completed"].copy()
    if osm_ids:
        target_ids = {str(x) for x in osm_ids}
        completed = completed[completed["osm_id"].isin(target_ids)].copy()
        print(f"Completed images in CSV matching --osm-id: {len(completed)}")
    else:
        print(f"Completed images in CSV: {len(completed)}")

    source_by_id = {}
    if "image_source" in completed.columns:
        for _, row in completed.iterrows():
            src_val = row.get("image_source", "")
            if pd.notna(src_val) and str(src_val).strip():
                source_by_id[str(row["osm_id"])] = str(src_val).strip().lower()

    # ── Fetch already-uploaded keys from bucket ───────────────────────────────
    print("Checking existing files in bucket...")
    already_uploaded = set()
    headers = {"Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession() as session:
        for folder in range(10):
            url = f"{SUPABASE_URL}/storage/v1/object/list/{BUCKET}"
            offset = 0
            while True:   # paginate: a folder can hold more than one page
                async with session.post(url, headers=headers,
                                        json={"prefix": f"folder_{folder}/", "limit": 500,
                                              "offset": offset}) as resp:
                    items = await resp.json()
                if not isinstance(items, list) or not items:
                    break
                for item in items:
                    name = item.get("name", "")
                    if name:
                        already_uploaded.add(f"folder_{folder}/{name}")
                if len(items) < 500:
                    break
                offset += 500
    if overwrite:
        print(f"Already uploaded: {len(already_uploaded)} files (--overwrite enabled: will re-upload local files)")
    else:
        print(f"Already uploaded: {len(already_uploaded)} files — skipping those")

    # ── Build upload tasks (skip already done unless --overwrite) ─────────────
    tasks = []
    skipped_existing_govmap = 0
    for _, row in completed.iterrows():
        base_path = _clean_path(row.get("image_path"))
        osm_id = str(row["osm_id"])

        for z in GOVMAP_SAVE_ZOOMS:
            sat_key, map_key = storage_keys_for(osm_id, z)
            if z == GOVMAP_BASE_SAVE_ZOOM:
                sat_rel = base_path
            else:
                sat_rel = _clean_path(row.get(f"image_path_z{z}"))
                if not sat_rel and base_path:
                    sat_rel = paths_for_zoom_from_base(base_path, z)[0]
            if not sat_rel:
                continue
            sat_full = IMAGES_ROOT / sat_rel

            if sat_full.exists():
                if overwrite or sat_key not in already_uploaded:
                    tasks.append((osm_id, sat_full, sat_key))
                elif z == GOVMAP_BASE_SAVE_ZOOM and source_by_id.get(osm_id) == "govmap":
                    skipped_existing_govmap += 1

            map_full = IMAGES_ROOT / map_path_for(sat_rel)
            if map_full.exists() and (overwrite or map_key not in already_uploaded):
                tasks.append((osm_id, map_full, map_key))

    if skipped_existing_govmap:
        print(
            f"Note: {skipped_existing_govmap} GovMap satellite image(s) match existing keys in bucket; "
            "pass --overwrite to replace older ESRI files."
        )

    if not tasks:
        print("All images already uploaded!")
    else:
        print(f"Files to upload: {len(tasks)}")

    max_workers = max(1, workers)
    sem         = asyncio.Semaphore(max_workers)
    connector   = aiohttp.TCPConnector(limit=max_workers + 5, ttl_dns_cache=300)

    results = {}
    async with aiohttp.ClientSession(connector=connector) as session:
        coros = [upload_one(session, sem, osm_id, path, key)
                 for osm_id, path, key in tasks]
        with tqdm(total=len(coros), unit="img", desc="Uploading") as pbar:
            for coro in asyncio.as_completed(coros):
                r = await coro
                results[r["key"]] = r
                pbar.update(1)

    ok  = sum(1 for r in results.values() if r["ok"])
    err = sum(1 for r in results.values() if not r["ok"])
    skipped = 0 if overwrite else len(already_uploaded)
    print(f"\nDone: {ok} uploaded, {err} failed, {skipped} skipped")

    # ── Update data.json with supabase_url / supabase_map_url ────────────────
    import json
    with open(OUTPUT_CSV, encoding="utf-8") as f:
        data = json.load(f)

    updated_sat = 0
    updated_map = 0
    for item in data:
        osm_id = str(item["osm_id"])
        is_govmap = source_by_id.get(osm_id) == "govmap"
        already_govmap = str(item.get("image_source", "")).lower() == "govmap"
        new_sat = False
        new_govmap_sat = False
        best_sat = None   # (zoom, url) — highest available level wins as default
        best_map = None

        for z in GOVMAP_SAVE_ZOOMS:
            sat_key, map_key = storage_keys_for(osm_id, z)
            sat_now = sat_key in results and results[sat_key]["ok"]
            map_now = map_key in results and results[map_key]["ok"]
            if (sat_key in already_uploaded) or sat_now:
                url = public_url(sat_key)
                item[f"supabase_url_z{z}"] = url
                best_sat = (z, url)  # levels are ascending, so the last available is the max
                if sat_now:
                    new_sat = True
                    if is_govmap:
                        new_govmap_sat = True
            if (map_key in already_uploaded) or map_now:
                url = public_url(map_key)
                item[f"supabase_map_url_z{z}"] = url
                best_map = (z, url)

        if best_sat:
            # The default Supabase image is always the highest zoom available.
            item["supabase_url"] = best_sat[1]
            item["status"] = "completed"
            if new_govmap_sat or already_govmap:
                # GovMap Playwright captures are centred on ITM (x, y).
                item["px"] = 0.5
                item["py"] = 0.5
                item["image_source"] = "govmap"
            elif new_sat:
                # Newly uploaded stitched Web Mercator tile grid.
                px, py = target_pixel_fraction(item["lat"], item["lon"])
                item["px"] = round(px, 6)
                item["py"] = round(py, 6)
                item.pop("image_source", None)
            updated_sat += 1
        if best_map:
            item["supabase_map_url"] = best_map[1]
            updated_map += 1

    with open(OUTPUT_CSV, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    print(f"data.json updated: {updated_sat} supabase_url, {updated_map} supabase_map_url "
          f"(default = highest saved zoom)")


def cli():
    parser = argparse.ArgumentParser(description="Upload synagogue JPEG pairs to Supabase Storage")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-upload and overwrite existing keys in Supabase Storage (e.g. replacing ESRI images with GovMap)",
    )
    parser.add_argument(
        "--osm-id",
        action="append",
        default=None,
        help="Upload only specific osm_id (can be passed multiple times)",
    )
    parser.add_argument(
        "--workers", type=int, default=MAX_WORKERS,
        help=f"Concurrent uploads (default {MAX_WORKERS})",
    )
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    asyncio.run(main(overwrite=args.overwrite, osm_ids=args.osm_id, workers=args.workers))


if __name__ == "__main__":
    cli()
