"""
refresh_data.py
---------------
Re-fetch the synagogue list from Overpass (places of worship + building=synagogue)
and merge it into the tracking CSV and docs/data.json.

* New OSM objects               -> added as `pending` (downloader fetches their images)
* Existing, same location       -> keep status / image_path / image_source / data.json fields
* Existing, moved > MOVE_M m    -> reset to `pending` (image must be re-captured)
* Gone from OSM                 -> removed from CSV / data.json (bucket files stay)

Usage:
    python src/refresh_data.py
"""

import json
import shutil
from pathlib import Path

import pandas as pd
from geopy.distance import geodesic

from utils import fetch_overpass_df, OUTPUT_CSV

ROOT      = Path(__file__).resolve().parent.parent
DATA_JSON = ROOT / "docs" / "data.json"
MOVE_M    = 15      # coordinate change that invalidates a captured image

KEEP_COLS = ["status", "last_captured_date", "error_message", "image_path", "image_source"]
# fields refreshed from OSM on existing data.json entries
OSM_FIELDS = ["osm_type", "category", "name", "lat", "lon", "city", "address",
              "azimuth_to_dome", "distance_to_dome_km"]


def _py(v):
    return v.item() if hasattr(v, "item") else v


def main():
    fresh = fetch_overpass_df()
    print(f"Overpass: {len(fresh)} objects "
          f"({(fresh.category == 'synagogue').sum()} synagogues, "
          f"{(fresh.category == 'synagogue_building').sum()} synagogue buildings)")

    old = pd.read_csv(OUTPUT_CSV, dtype={"osm_id": str}).set_index("osm_id")
    old_json = {x["osm_id"]: x for x in json.loads(DATA_JSON.read_text(encoding="utf-8"))}
    shutil.copy(OUTPUT_CSV, str(OUTPUT_CSV) + ".pre-refresh.bak")
    shutil.copy(DATA_JSON, str(DATA_JSON) + ".pre-refresh.bak")

    for col in KEEP_COLS:
        fresh[col] = ""
        fresh[col] = fresh[col].astype(object)

    new, moved, kept = [], [], []
    for idx, row in fresh.iterrows():
        oid = row["osm_id"]
        if oid not in old.index:
            new.append(oid)
            continue
        prev = old.loc[oid]
        if geodesic((prev["lat"], prev["lon"]), (row["lat"], row["lon"])).meters > MOVE_M:
            moved.append(oid)
            continue
        for col in KEEP_COLS:
            if col in old.columns and pd.notna(prev[col]):
                fresh.at[idx, col] = prev[col]
        kept.append(oid)

    present = set(fresh["osm_id"])
    removed = [o for o in old.index if o not in present]
    print(f"kept {len(kept)} | new {len(new)} | moved>{MOVE_M}m {len(moved)} | removed {len(removed)}")

    fresh.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

    out = []
    for _, row in fresh.iterrows():
        oid = row["osm_id"]
        item = dict(old_json.get(oid, {})) if oid not in moved else {}
        item["osm_id"] = oid
        for f in OSM_FIELDS:
            item[f] = _py(row[f])
        item["status"] = "completed" if item.get("supabase_url") else "pending"
        out.append(item)
    DATA_JSON.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")),
                         encoding="utf-8")
    print(f"Wrote {len(out)} entries to {DATA_JSON}")


if __name__ == "__main__":
    main()
