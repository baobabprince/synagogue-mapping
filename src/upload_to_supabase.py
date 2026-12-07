"""
upload_to_supabase.py
---------------------
Compresses synagogue PNGs to JPEG (quality 85) and uploads them to
Supabase Storage.  Skips files that are already uploaded.

Usage:
    python src/upload_to_supabase.py

Environment variables (or edit the constants below):
    SUPABASE_URL        https://xxxx.supabase.co
    SUPABASE_KEY        service_role JWT
"""

import os
import io
import sys
import time
import logging
import asyncio
import aiohttp
import pandas as pd
from PIL import Image
from tqdm import tqdm
from pathlib import Path

from utils import target_pixel_fraction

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
        log.error(f"Failed after 3 attempts: {osm_id}")
        return {"osm_id": osm_id, "ok": False, "error": "max retries"}

# ── Public URL helper ─────────────────────────────────────────────────────────
def public_url(storage_key: str) -> str:
    return f"{SUPABASE_URL}/storage/v1/object/public/{BUCKET}/{storage_key}"

# ── Main ──────────────────────────────────────────────────────────────────────
async def main():
    if not SUPABASE_KEY:
        print("ERROR: set SUPABASE_KEY environment variable", file=sys.stderr)
        sys.exit(1)

    df = pd.read_csv(CSV_PATH, dtype={"osm_id": str})
    completed = df[df["status"] == "completed"].copy()
    print(f"Completed images in CSV: {len(completed)}")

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
    print(f"Already uploaded: {len(already_uploaded)} files — skipping those")

    # ── Build upload tasks (skip already done) ────────────────────────────────
    tasks = []
    for _, row in completed.iterrows():
        img_path = str(row.get("image_path", ""))
        if not img_path:
            continue
        full = IMAGES_ROOT / img_path
        if not full.exists():
            continue
        last_digit  = str(row["osm_id"])[-1] if str(row["osm_id"])[-1].isdigit() else "0"
        storage_key = f"folder_{last_digit}/{row['osm_id']}.jpg"
        if storage_key in already_uploaded:
            continue   # already done
        tasks.append((str(row["osm_id"]), full, storage_key))

    if not tasks:
        print("All images already uploaded!")
    else:
        print(f"Files to upload: {len(tasks)}")

    sem       = asyncio.Semaphore(MAX_WORKERS)
    connector = aiohttp.TCPConnector(limit=MAX_WORKERS + 5, ttl_dns_cache=300)

    results = {}
    async with aiohttp.ClientSession(connector=connector) as session:
        coros = [upload_one(session, sem, osm_id, path, key)
                 for osm_id, path, key in tasks]
        with tqdm(total=len(coros), unit="img", desc="Uploading") as pbar:
            for coro in asyncio.as_completed(coros):
                r = await coro
                results[r["osm_id"]] = r
                pbar.update(1)

    ok  = sum(1 for r in results.values() if r["ok"])
    err = sum(1 for r in results.values() if not r["ok"])
    print(f"\nDone: {ok} uploaded, {err} failed, {len(already_uploaded)} skipped")

    # ── Update data.json with supabase_url for all completed ─────────────────
    import json
    with open(OUTPUT_CSV) as f:
        data = json.load(f)

    updated = 0
    for item in data:
        osm_id = item["osm_id"]
        last_digit  = osm_id[-1] if osm_id[-1].isdigit() else "0"
        storage_key = f"folder_{last_digit}/{osm_id}.jpg"
        # mark if newly uploaded OR was already there
        if (storage_key in already_uploaded) or (osm_id in results and results[osm_id]["ok"]):
            item["supabase_url"] = public_url(storage_key)
            item["status"] = "completed"
            # Where the synagogue sits inside the stitched tile grid (0–1), so the
            # viewer can drop the arrow exactly on the building.
            px, py = target_pixel_fraction(item["lat"], item["lon"])
            item["px"] = round(px, 6)
            item["py"] = round(py, 6)
            updated += 1

    with open(OUTPUT_CSV, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    print(f"data.json updated: {updated} entries got supabase_url")


if __name__ == "__main__":
    asyncio.run(main())
