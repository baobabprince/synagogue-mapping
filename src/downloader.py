"""
downloader.py
-------------
Fast async tile-based downloader — no Selenium, no browser.

Downloads satellite + map tiles directly from ESRI/OSM tile servers,
stitches a 3×3 grid centred on each synagogue, and saves raw PNGs.

**No annotations** — the viewer renders arrows and labels client-side.

Speed: ~100-200 synagogues/min depending on network.

Usage:
    python src/downloader.py                 # resume from CSV
    python src/downloader.py --reset         # mark all pending and restart
    python src/downloader.py --workers 60    # tune concurrency
"""

import os
import asyncio
import aiohttp
import argparse
import logging
from io import BytesIO
from datetime import datetime

import pandas as pd
from PIL import Image
from tqdm import tqdm

from utils import (
    initialize_dataframe,
    sanitize_filename,
    deg2tile,
    OUTPUT_CSV,
    IMAGES_DIR,
    TILE_ZOOM,
    TILE_GRID,
)

# ── Config ────────────────────────────────────────────────────────────────────
ZOOM            = TILE_ZOOM   # tile zoom level (shared with the viewers)
GRID            = TILE_GRID   # NxN grid of tiles to stitch (must be odd)

# Tile sources
SAT_URL   = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
MAP_URL   = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

MIN_TILE_BYTES  = 1_000       # skip/retry if tile is smaller (blank/error tile)
MAX_WORKERS     = 20          # concurrent synagogues processed at once
MAX_TILE_CONNS  = 60          # hard cap on simultaneous tile HTTP requests
RETRY_TILES     = 3           # per-tile retry attempts
SAVE_BOTH       = True        # save satellite AND map; set False for sat-only

logging.basicConfig(
    filename="downloader.log", level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8"
)


# ── Tile fetching ─────────────────────────────────────────────────────────────
async def fetch_tile(
    session: aiohttp.ClientSession,
    url: str,
    tile_sem: asyncio.Semaphore,
    retries: int = RETRY_TILES,
) -> bytes | None:
    """Fetch a single tile with retries. Returns None if all attempts fail."""
    for attempt in range(retries):
        try:
            async with tile_sem:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    data = await resp.read()
                    if len(data) >= MIN_TILE_BYTES:
                        return data
        except Exception:
            pass
        await asyncio.sleep(0.3 * (attempt + 1))
    return None


async def fetch_grid(
    session: aiohttp.ClientSession,
    url_tmpl: str,
    cx: int,
    cy: int,
    zoom: int,
    tile_sem: asyncio.Semaphore,
) -> Image.Image | None:
    """
    Fetch and stitch a GRID×GRID tile grid centred on (cx, cy).
    Returns a PIL Image or None if all tiles failed.
    """
    half = GRID // 2
    coords = [(dy, dx) for dy in range(-half, half + 1) for dx in range(-half, half + 1)]
    urls   = [url_tmpl.format(z=zoom, x=cx + dx, y=cy + dy) for (dy, dx) in coords]
    datas  = await asyncio.gather(*[fetch_tile(session, url, tile_sem) for url in urls])
    results = {c: d for c, d in zip(coords, datas)}

    # Find tile size from first successful tile
    sample = next((v for v in results.values() if v), None)
    if sample is None:
        return None
    tile_img = Image.open(BytesIO(sample))
    tw, th = tile_img.size

    # Create blank canvas
    grid_img = Image.new("RGB", (tw * GRID, th * GRID))

    # Paste tiles
    for (dy, dx), data in results.items():
        col = dx + half
        row = dy + half
        if data:
            img = Image.open(BytesIO(data)).convert("RGB")
        else:
            # Gray placeholder for failed tiles
            img = Image.new("RGB", (tw, th), color=(200, 200, 200))
        grid_img.paste(img, (col * tw, row * th))

    return grid_img


# ── Per-synagogue download ────────────────────────────────────────────────────
async def download_synagogue(
    session: aiohttp.ClientSession,
    row: pd.Series,
    semaphore: asyncio.Semaphore,
    tile_sem: asyncio.Semaphore,
) -> dict:
    """Download tiles for one synagogue. Returns a result dict."""
    async with semaphore:
        osm_id    = str(row["osm_id"])
        name      = str(row["name"])
        lat, lon  = row["lat"], row["lon"]

        # Build paths
        clean      = sanitize_filename(name)
        last_digit = osm_id[-1] if osm_id[-1].isdigit() else "0"
        sub_dir    = os.path.join(IMAGES_DIR, f"folder_{last_digit}")
        os.makedirs(sub_dir, exist_ok=True)

        sat_path = os.path.join(sub_dir, f"{osm_id}_{clean}.png")
        map_path = os.path.join(sub_dir, f"{osm_id}_{clean}_map.png")

        try:
            cx, cy = deg2tile(lat, lon, ZOOM)

            # Fetch satellite
            sat_img = await fetch_grid(session, SAT_URL, cx, cy, ZOOM, tile_sem)
            if sat_img is None:
                raise ValueError("All satellite tiles failed")
            sat_img.save(sat_path, "PNG")

            # Fetch map (optional)
            if SAVE_BOTH:
                map_img = await fetch_grid(session, MAP_URL, cx, cy, ZOOM, tile_sem)
                if map_img is None:
                    raise ValueError("All map tiles failed")
                map_img.save(map_path, "PNG")

            return {
                "osm_id": osm_id,
                "success": True,
                "image_path": sat_path,
                "error_message": "",
            }

        except Exception as exc:
            # Cleanup partial files
            for p in (sat_path, map_path):
                if os.path.exists(p):
                    os.remove(p)
            logging.error(f"Failed {osm_id}: {exc}")
            return {
                "osm_id": osm_id,
                "success": False,
                "image_path": "",
                "error_message": str(exc),
            }


# ── Main loop ─────────────────────────────────────────────────────────────────
async def run(workers: int):
    """Main download loop."""
    df = initialize_dataframe()
    pending = df[df["status"] != "completed"]

    if pending.empty:
        print("All synagogues already downloaded.")
        return

    print(f"Total: {len(df)} | Pending: {len(pending)} | Workers: {workers}")

    semaphore = asyncio.Semaphore(workers)
    tile_sem  = asyncio.Semaphore(MAX_TILE_CONNS)
    headers   = {"User-Agent": "Mozilla/5.0 SynagogueViewer/2.0"}
    connector = aiohttp.TCPConnector(limit=MAX_TILE_CONNS + 10, ttl_dns_cache=300)

    async with aiohttp.ClientSession(headers=headers, connector=connector) as session:
        tasks = [
            download_synagogue(session, row, semaphore, tile_sem)
            for _, row in pending.iterrows()
        ]

        with tqdm(total=len(tasks), unit="syn", desc="Downloading") as pbar:
            # Stream results as they finish; save CSV every 100 completions
            save_counter = 0
            for coro in asyncio.as_completed(tasks):
                res = await coro
                idx = df.index[df["osm_id"] == res["osm_id"]][0]
                if res["success"]:
                    df.at[idx, "status"]             = "completed"
                    df.at[idx, "last_captured_date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    df.at[idx, "error_message"]      = ""
                    df.at[idx, "image_path"]         = res["image_path"]
                else:
                    df.at[idx, "status"]             = "failed"
                    df.at[idx, "error_message"]      = res["error_message"]
                    df.at[idx, "image_path"]         = ""

                pbar.update(1)
                save_counter += 1
                if save_counter % 100 == 0:
                    df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

            # Final save
            df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

    completed = len(df[df["status"] == "completed"])
    print(f"\n✅ Done. {completed}/{len(df)} synagogues downloaded.")


def main():
    parser = argparse.ArgumentParser(description="Fast synagogue tile downloader")
    parser.add_argument(
        "--workers", type=int, default=MAX_WORKERS,
        help="Concurrent synagogue workers (default 20)",
    )
    parser.add_argument(
        "--reset", action="store_true",
        help="Mark all rows as pending and re-download everything",
    )
    args = parser.parse_args()

    if args.reset and os.path.exists(OUTPUT_CSV):
        df = pd.read_csv(OUTPUT_CSV, dtype={"osm_id": str})
        for col in ("status", "last_captured_date", "error_message", "image_path"):
            if col in df.columns:
                df[col] = df[col].astype(object)
        df["status"] = "pending"
        df.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
        print("Reset: all rows marked pending.")

    asyncio.run(run(args.workers))


if __name__ == "__main__":
    main()
