"""
downloader.py
-------------
Playwright-based async GovMap downloader.

Captures two pixel-aligned, synagogue-centred PNG images from GovMap
(https://www.govmap.gov.il/map.html) for every synagogue using Israeli
Transverse Mercator (EPSG:2039 / IG05/12) coordinates:

  1. ``<osm_id>_<name>.png``      — ``b=1`` aerial orthophoto (תצלום אוויר)
  2. ``<osm_id>_<name>_map.png``  — ``b=0`` streets & buildings (רחובות ומבנים)

**No annotations** — the viewers render direction arrows client-side.
Because GovMap centres the viewport directly on ``c=X,Y``, the synagogue sits
at the exact centre of both images (``px = 0.5, py = 0.5``).

Setup (one-time):
    pip install -r requirements.txt
    playwright install chromium

Usage:
    python src/downloader.py                          # resume from tracking CSV
    python src/downloader.py --from-json docs/data.json --limit 3   # quick smoke test
    python src/downloader.py --reset --workers 4      # re-download all from GovMap
    python src/downloader.py --zooms 11,12,13         # save all three zoom levels (default)
    python src/downloader.py --zoom 13 --size 768     # capture only 1:500, 768x768 PNGs
    python src/downloader.py --crop-margin 90         # symmetrical overscan crop
    python src/downloader.py --headed --osm-id 12345  # inspect single capture visually

Note: Use responsibly and respect the Survey of Israel (מפ"י / GovMap) terms of use.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from PIL import Image, ImageStat
from tqdm import tqdm

from utils import (
    GOVMAP_BG_MAP,
    GOVMAP_BG_SAT,
    GOVMAP_BASE_SAVE_ZOOM,
    GOVMAP_MAX_ZOOM,
    GOVMAP_MIN_ZOOM,
    GOVMAP_SAT_FALLBACKS,
    GOVMAP_SAVE_ZOOMS,
    OUTPUT_CSV,
    TARGET_COORDS,
    calculate_bearing,
    calculate_distance,
    govmap_embed_url,
    image_paths_for_zoom,
    initialize_dataframe,
)

# ── Config defaults ───────────────────────────────────────────────────────────
DEFAULT_WORKERS      = 4        # concurrent headless Chromium pages
DEFAULT_SIZE         = 768      # output square PNG width & height (px)
DEFAULT_CROP_MARGIN  = 0        # optional symmetrical overscan margin around centre (px)
DEFAULT_SETTLE_MS    = 1_200    # wait after tile network quiet for canvas fade-in
DEFAULT_TIMEOUT_MS   = 30_000   # per-page navigation & canvas wait timeout (ms)
DEFAULT_RETRIES      = 3        # retry attempts per synagogue
DEFAULT_DELAY_SEC    = 0.3      # polite pacing pause between captures per worker
DEFAULT_SAVE_EVERY   = 25       # flush tracking CSV every N completions
QUIET_WINDOW_MS      = 450      # required idle window with 0 pending image/tile requests
RECYCLE_PAGE_EVERY   = 50       # recreate worker Page periodically to curb memory growth
MIN_IMAGE_BYTES      = 5_000    # reject suspiciously small PNGs (blank / error page)
MIN_CHANNEL_STDDEV   = 1.5      # reject completely flat white/grey/black frames
MIN_CHANNEL_SPAN     = 6        # reject frames where max(hi - lo) across RGB < 6
MIN_LAPLACIAN_VAR    = 50.0     # reject blurry / upscaled low-res aerial frames
SAVE_BOTH            = True     # capture b=1 (aerial) AND b=0 (streets/buildings)

VIEWPORT_SLACK       = 320      # extra window px so the centred clip avoids the header

GOVMAP_ERROR_MARKERS = (
    "לא קיימת גישה או שסביבת העבודה אינה זמינה",
    "אירעה שגיאה בטעינת המפה",
)

TILE_RESOURCE_TYPES = {"image", "fetch", "xhr"}

# Hide every piece of page chrome (search bar, zoom buttons, scale bar, logo …) so the
# screenshot is the bare map, centred on the synagogue.
HIDE_UI_JS = """
() => {
  const vp = document.querySelector('.ol-viewport');
  if (!vp) return false;
  if (!document.getElementById('__hide_ui')) {
    const st = document.createElement('style');
    st.id = '__hide_ui';
    st.textContent = `
      body * { visibility: hidden !important; }
      .ol-viewport, .ol-viewport .ol-layers, .ol-viewport .ol-layer,
      .ol-viewport canvas { visibility: visible !important; }
      .ol-overlaycontainer, .ol-overlaycontainer *, .ol-overlaycontainer-stopevent,
      .ol-control, .ol-control * { visibility: hidden !important; }`;
    document.head.appendChild(st);
  }
  return true;
}
"""

logging.basicConfig(
    filename="downloader.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)


@dataclass(frozen=True)
class CaptureConfig:
    """Immutable runtime parameters shared across downloader workers."""

    workers: int = DEFAULT_WORKERS
    zooms: tuple[int, ...] = GOVMAP_SAVE_ZOOMS
    size: int = DEFAULT_SIZE
    crop_margin: int = DEFAULT_CROP_MARGIN
    settle_ms: int = DEFAULT_SETTLE_MS
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    retries: int = DEFAULT_RETRIES
    delay_sec: float = DEFAULT_DELAY_SEC
    save_both: bool = SAVE_BOTH
    save_every: int = DEFAULT_SAVE_EVERY
    headed: bool = False
    recycle_every: int = RECYCLE_PAGE_EVERY

    @property
    def clip_size(self) -> int:
        """Side of the square cut out of the map (centred on the synagogue)."""
        return self.size + 2 * self.crop_margin

    @property
    def viewport_size(self) -> int:
        # GovMap overlays a ~80 px header on the (full-window) map; a window larger than the
        # clip by this slack keeps the centred clip clear of it.
        return self.clip_size + VIEWPORT_SLACK


# ── Playwright import helper ──────────────────────────────────────────────────
def load_async_playwright():
    """Return ``playwright.async_api.async_playwright`` or exit with setup help."""
    try:
        from playwright.async_api import async_playwright
        return async_playwright
    except ImportError:
        print(
            "ERROR: Playwright is not installed. Run:\n"
            "    pip install -r requirements.txt\n"
            "    playwright install chromium",
            file=sys.stderr,
        )
        raise SystemExit(1)


# ── Image processing & validation ─────────────────────────────────────────────
def process_and_validate_png(
    raw_png: bytes,
    size: int,
    crop_margin: int = 0,
    check_sharpness: bool = False,
) -> bytes:
    """
    Validate a captured GovMap screenshot, crop symmetrically if ``crop_margin > 0``,
    resize if needed to ``(size, size)``, and return normalized RGB PNG bytes.

    Raises ``ValueError`` if the screenshot is too small, looks blank/flat, or
    (when ``check_sharpness=True``) is too blurry / low-resolution.
    """
    if not raw_png or len(raw_png) < MIN_IMAGE_BYTES:
        raise ValueError(f"Captured PNG too small ({len(raw_png) if raw_png else 0} bytes)")

    img = Image.open(BytesIO(raw_png)).convert("RGB")
    w, h = img.size

    if crop_margin > 0:
        expected = size + 2 * crop_margin
        if w < expected or h < expected:
            raise ValueError(
                f"Screenshot ({w}x{h}) smaller than expected overscan ({expected}x{expected})"
            )
        left = (w - size) // 2
        top  = (h - size) // 2
        img = img.crop((left, top, left + size, top + size))
    elif (w, h) != (size, size):
        img = img.resize((size, size), Image.LANCZOS)

    # Check on a downsampled thumbnail that the frame is not a blank solid canvas
    thumb = img.resize((64, 64), Image.BILINEAR)
    stat  = ImageStat.Stat(thumb)
    max_std  = max(stat.stddev) if stat.stddev else 0.0
    extrema  = thumb.getextrema()
    max_span = max((hi - lo) for (lo, hi) in extrema) if extrema else 0
    if max_std < MIN_CHANNEL_STDDEV or max_span < MIN_CHANNEL_SPAN:
        raise ValueError(
            f"Captured image appears blank/flat (stddev={max_std:.2f}, span={max_span})"
        )

    # Reject frames where GovMap's white header leaked into the clip (solid white top rows)
    top = ImageStat.Stat(img.crop((0, 0, img.width, 3)))
    if min(top.mean) > 250 and max(top.stddev) < 1.0:
        raise ValueError("Captured image has a solid white band at the top (GovMap header leaked in)")

    if check_sharpness:
        gray = np.asarray(img.convert("L"), dtype=np.float32)
        lap = (
            gray[1:-1, 1:-1] * 4
            - gray[:-2, 1:-1]
            - gray[2:, 1:-1]
            - gray[1:-1, :-2]
            - gray[1:-1, 2:]
        )
        lap_var = float(lap.var())
        if lap_var < MIN_LAPLACIAN_VAR:
            raise ValueError(
                f"Captured aerial image is too blurry/low-quality (lap_var={lap_var:.2f} < {MIN_LAPLACIAN_VAR})"
            )

    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def write_bytes_atomic(path: str, data: bytes) -> None:
    """Write ``data`` to ``path`` via a sibling ``.tmp`` file and atomic replace."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


# ── CSV initialization / seeding from docs/data.json ─────────────────────────
def ensure_tracking_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure all expected columns exist with object dtypes for string fields."""
    defaults: dict[str, Any] = {
        "osm_type": "",
        "city": "",
        "address": "",
        "status": "pending",
        "last_captured_date": "",
        "error_message": "",
        "image_path": "",
        "image_source": "",
    }
    for z in GOVMAP_SAVE_ZOOMS:
        if z != GOVMAP_BASE_SAVE_ZOOM:
            defaults[f"image_path_z{z}"] = ""
    for col, default in defaults.items():
        if col not in df.columns:
            df[col] = default
        df[col] = df[col].astype(object)
    df["osm_id"] = df["osm_id"].astype(str)
    return df


def _clean_str(val: Any, default: str = "") -> str:
    """Convert CSV/JSON cell values to strings, turning None/NaN into ``default``."""
    if val is None or pd.isna(val):
        return default
    s = str(val)
    return s if s else default


def dataframe_from_json(json_path: str, csv_path: str = OUTPUT_CSV, reset: bool = False) -> pd.DataFrame:
    """
    Create or merge ``csv_path`` from ``docs/data.json`` without hitting Overpass API.
    Preserves existing ``completed`` rows in ``csv_path`` unless ``reset=True``.
    """
    with open(json_path, encoding="utf-8") as f:
        items = json.load(f)

    existing_by_id: dict[str, dict[str, Any]] = {}
    if not reset and os.path.exists(csv_path):
        old_df = ensure_tracking_columns(pd.read_csv(csv_path, dtype={"osm_id": str}))
        for _, r in old_df.iterrows():
            existing_by_id[str(r["osm_id"])] = r.to_dict()

    rows = []
    for item in items:
        osm_id = str(item["osm_id"])
        lat = float(item["lat"])
        lon = float(item["lon"])
        prev = existing_by_id.get(osm_id)
        if prev is not None and not reset:
            status   = _clean_str(prev.get("status"), "pending")
            captured = _clean_str(prev.get("last_captured_date"))
            err_msg  = _clean_str(prev.get("error_message"))
            img_path = _clean_str(prev.get("image_path"))
            zoom_paths = {z: _clean_str(prev.get(f"image_path_z{z}"))
                          for z in GOVMAP_SAVE_ZOOMS if z != GOVMAP_BASE_SAVE_ZOOM}
            img_src  = _clean_str(prev.get("image_source"))
        else:
            status = "pending"
            captured = ""
            err_msg = ""
            img_path = ""
            zoom_paths = {z: "" for z in GOVMAP_SAVE_ZOOMS if z != GOVMAP_BASE_SAVE_ZOOM}
            img_src = ""

        az = item.get("azimuth_to_dome")
        if az is None:
            az = calculate_bearing(lat, lon, *TARGET_COORDS)
        dist = item.get("distance_to_dome_km")
        if dist is None:
            dist = calculate_distance(lat, lon, *TARGET_COORDS)

        rows.append({
            "osm_id": osm_id,
            "osm_type": item.get("osm_type", "") or "",
            "name": item.get("name", "ללא שם") or "ללא שם",
            "lat": lat,
            "lon": lon,
            "city": item.get("city", "") or "",
            "address": item.get("address", "") or "",
            "azimuth_to_dome": az,
            "distance_to_dome_km": dist,
            "status": status,
            "last_captured_date": captured,
            "error_message": err_msg,
            "image_path": img_path,
            **{f"image_path_z{z}": zoom_paths.get(z, "")
               for z in GOVMAP_SAVE_ZOOMS if z != GOVMAP_BASE_SAVE_ZOOM},
            "image_source": img_src,
        })

    df = ensure_tracking_columns(pd.DataFrame(rows))
    parent = os.path.dirname(csv_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    return df


# ── Page capture logic ────────────────────────────────────────────────────────
def _is_relevant_tile_request(req: Any) -> bool:
    """Return True for image / map-tile / vector requests that affect GovMap rendering."""
    try:
        rtype = req.resource_type
        url = (req.url or "").lower()
    except Exception:
        return False
    if rtype == "image":
        return True
    if rtype in TILE_RESOURCE_TYPES and "govmap.gov.il" in url:
        return True
    return False


async def wait_for_network_quiet(
    inflight: set[Any],
    last_activity: list[float],
    deadline: float,
    quiet_ms: int = QUIET_WINDOW_MS,
) -> None:
    """Poll until no tracked tile/image requests are in flight for ``quiet_ms``."""
    quiet_sec = quiet_ms / 1000.0
    while True:
        now = time.monotonic()
        if not inflight and (now - last_activity[0]) >= quiet_sec:
            return
        if now >= deadline:
            return
        await asyncio.sleep(0.08)


async def capture_govmap_layer(
    page: Any,
    url: str,
    cfg: CaptureConfig,
    extra_settle_ms: int = 0,
    check_sharpness: bool = False,
) -> bytes:
    """
    Navigate ``page`` to a GovMap embed URL, wait for the map canvas and tiles
    to settle, check for GovMap access errors, and return validated PNG bytes.
    """
    inflight: set[int] = set()
    last_activity = [time.monotonic()]

    def on_request(req: Any) -> None:
        if _is_relevant_tile_request(req):
            inflight.add(id(req))
            last_activity[0] = time.monotonic()

    def on_done(req: Any) -> None:
        rid = id(req)
        if rid in inflight:
            inflight.discard(rid)
            last_activity[0] = time.monotonic()

    page.on("request", on_request)
    page.on("requestfinished", on_done)
    page.on("requestfailed", on_done)

    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=cfg.timeout_ms)
        if response is not None and response.status >= 400:
            raise RuntimeError(f"GovMap returned HTTP {response.status} for {url}")

        # Wait for the map SPA to mount a real-sized <canvas>
        await page.wait_for_function(
            """() => {
                const canvases = Array.from(document.querySelectorAll('canvas'));
                return canvases.some(c => {
                    const r = c.getBoundingClientRect();
                    return r.width >= 200 && r.height >= 200 && c.width >= 200 && c.height >= 200;
                });
            }""",
            timeout=cfg.timeout_ms,
        )

        # Give the newly mounted canvas a full quiet window to trigger its initial tile burst
        last_activity[0] = time.monotonic()
        deadline = last_activity[0] + max(2.0, cfg.timeout_ms / 1000.0 * 0.65)
        await wait_for_network_quiet(inflight, last_activity, deadline)

        # Let OpenLayers/ArcGIS finish painting two animation frames + fade-in delay
        await page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        total_settle_ms = max(0, cfg.settle_ms + extra_settle_ms)
        if total_settle_ms:
            await page.wait_for_timeout(total_settle_ms)

        # Detect known GovMap error screen text
        body_text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
        for marker in GOVMAP_ERROR_MARKERS:
            if marker in body_text:
                raise RuntimeError(f"GovMap error page detected: {marker}")

        if not await page.evaluate(HIDE_UI_JS):
            raise RuntimeError("GovMap map viewport (.ol-viewport) not found")
        await page.wait_for_timeout(150)

        # The synagogue is at the exact centre of the OpenLayers viewport.
        box = await page.evaluate(
            """() => { const r = document.querySelector('.ol-viewport').getBoundingClientRect();
                       return [r.x + r.width / 2, r.y + r.height / 2]; }"""
        )
        half = cfg.clip_size / 2
        raw_png = await page.screenshot(
            type="png", full_page=False, timeout=cfg.timeout_ms,
            clip={"x": round(box[0] - half), "y": round(box[1] - half),
                  "width": cfg.clip_size, "height": cfg.clip_size},
        )
        return process_and_validate_png(
            raw_png,
            size=cfg.size,
            crop_margin=cfg.crop_margin,
            check_sharpness=check_sharpness,
        )
    finally:
        for ev, fn in (("request", on_request), ("requestfinished", on_done), ("requestfailed", on_done)):
            try:
                page.remove_listener(ev, fn)
            except Exception:
                pass


async def _new_worker_page(context: Any, cfg: CaptureConfig) -> Any:
    """Create a fresh Chromium page configured for GovMap capture."""
    page = await context.new_page()
    await page.set_viewport_size({"width": cfg.viewport_size, "height": cfg.viewport_size})
    page.set_default_timeout(cfg.timeout_ms)
    return page


async def _capture_aerial_with_fallback(
    context: Any,
    page_holder: list[Any],
    lat: float,
    lon: float,
    osm_id: str,
    cfg: CaptureConfig,
    extra_settle: int,
    zoom: int,
) -> tuple[bytes, int]:
    """
    Capture aerial imagery for ``(lat, lon)``, trying ``b=1`` (orthophoto) first
    and falling back to ``b=3`` (CIR) and ``b=40`` (sebe) on failure or low quality.
    """
    backgrounds = (GOVMAP_BG_SAT, *GOVMAP_SAT_FALLBACKS)
    last_exc: Exception | None = None
    for bg in backgrounds:
        url = govmap_embed_url(lat, lon, background=bg, zoom=zoom)
        try:
            if page_holder[0] is None:
                page_holder[0] = await _new_worker_page(context, cfg)
            png = await capture_govmap_layer(
                page_holder[0],
                url,
                cfg,
                extra_settle_ms=extra_settle,
                check_sharpness=True,
            )
            if bg != GOVMAP_BG_SAT:
                logging.info(f"Captured {osm_id} using fallback background b={bg}")
            return png, bg
        except Exception as exc:
            last_exc = exc
            logging.warning(f"Aerial b={bg} failed for {osm_id}: {exc}")
            if page_holder[0] is not None:
                try:
                    await page_holder[0].close()
                except Exception:
                    pass
                page_holder[0] = None
    assert last_exc is not None
    raise last_exc


async def download_synagogue_pair(
    context: Any,
    page_holder: list[Any],
    row: dict[str, Any],
    cfg: CaptureConfig,
) -> dict[str, Any]:
    """
    Capture one aerial + streets/buildings pair per saved zoom level for a
    synagogue.  All levels are captured before anything is written, so a
    partial failure never replaces a previously good image.
    """
    osm_id = str(row["osm_id"])
    name   = str(row.get("name", "ללא שם") or "ללא שם")
    lat    = float(row["lat"])
    lon    = float(row["lon"])

    captured: list[tuple[str, str, bytes, bytes | None]] = []
    paths_by_zoom: dict[int, tuple[str, str]] = {}
    for z in cfg.zooms:
        sat_path, map_path = image_paths_for_zoom(osm_id, name, z)
        paths_by_zoom[z] = (sat_path, map_path)
        map_url = govmap_embed_url(lat, lon, background=GOVMAP_BG_MAP, zoom=z)

        last_err: Exception | None = None
        for attempt in range(max(1, cfg.retries)):
            try:
                extra_settle = attempt * 600
                sat_png, used_bg = await _capture_aerial_with_fallback(
                    context, page_holder, lat, lon, osm_id, cfg, extra_settle, z
                )

                map_png: bytes | None = None
                if cfg.save_both:
                    if cfg.delay_sec > 0:
                        await asyncio.sleep(min(cfg.delay_sec, 0.5))
                    if page_holder[0] is None:
                        page_holder[0] = await _new_worker_page(context, cfg)
                    map_png = await capture_govmap_layer(
                        page_holder[0], map_url, cfg, extra_settle_ms=extra_settle
                    )
                    if map_png == sat_png:
                        raise ValueError(
                            f"Captured b={used_bg} and b=0 screenshots are byte-identical (possible error page)"
                        )

                captured.append((sat_path, map_path, sat_png, map_png))
                break
            except Exception as exc:
                last_err = exc
                logging.warning(f"Attempt {attempt + 1}/{cfg.retries} failed for {osm_id} z={z}: {exc}")
                # Recreate page on failure so a stuck/crashed SPA tab never poisons retries
                if page_holder[0] is not None:
                    try:
                        await page_holder[0].close()
                    except Exception:
                        pass
                    page_holder[0] = None
                if attempt + 1 < cfg.retries:
                    await asyncio.sleep(1.5 * (attempt + 1))

        if len(captured) < len(paths_by_zoom):
            err_str = str(last_err) if last_err else "Unknown capture error"
            logging.error(f"Failed {osm_id} at z={z}: {err_str}")
            return {
                "osm_id": osm_id,
                "success": False,
                "image_path": "",
                "image_source": "",
                "error_message": f"z={z}: {err_str}",
            }

    # Every requested level passed validation — commit them together.
    for sat_path, map_path, sat_png, map_png in captured:
        write_bytes_atomic(sat_path, sat_png)
        if map_png is not None:
            write_bytes_atomic(map_path, map_png)

    zoom_paths = {z: pair[0] for z, pair in paths_by_zoom.items()}
    # When capturing a single non-base level (e.g. --zoom 13), keep its suffix
    # so it is never mistaken for the base z11 image by the uploader.
    base_path = zoom_paths.get(GOVMAP_BASE_SAVE_ZOOM, zoom_paths[max(zoom_paths)])
    return {
        "osm_id": osm_id,
        "success": True,
        "image_path": base_path,
        "paths_by_zoom": zoom_paths,
        "image_source": "govmap",
        "error_message": "",
    }


# ── Main async runner ─────────────────────────────────────────────────────────
async def run(
    cfg: CaptureConfig,
    *,
    csv_path: str = OUTPUT_CSV,
    from_json: str | None = None,
    reset: bool = False,
    limit: int = 0,
    osm_ids: list[str] | None = None,
    playwright_factory: Any = None,
) -> pd.DataFrame:
    """Run the worker-pooled Playwright GovMap download loop."""
    if from_json:
        df = dataframe_from_json(from_json, csv_path=csv_path, reset=reset)
    else:
        df = ensure_tracking_columns(initialize_dataframe())
        if reset:
            df["status"] = "pending"
            df["last_captured_date"] = ""
            df["error_message"] = ""
            df["image_path"] = ""
            for z in GOVMAP_SAVE_ZOOMS:
                if z != GOVMAP_BASE_SAVE_ZOOM:
                    df[f"image_path_z{z}"] = ""
            df["image_source"] = ""
            df.to_csv(csv_path, index=False, encoding="utf-8-sig")
            print("Reset: all rows marked pending.")

    if osm_ids:
        wanted = {str(i).strip() for i in osm_ids if str(i).strip()}
        pending = df[df["osm_id"].isin(wanted)]
    else:
        pending = df[df["status"] != "completed"]

    if limit and limit > 0:
        pending = pending.head(limit)

    if pending.empty:
        print("All matching synagogues are already downloaded.")
        return df

    layers_desc = "b=1 (aerial) + b=0 (streets/buildings)" if cfg.save_both else "b=1 (aerial) only"
    zooms_desc  = ", ".join(f"z{z}" for z in cfg.zooms)
    print(
        f"Total: {len(df)} | To capture: {len(pending)} | Workers: {cfg.workers} | "
        f"Zooms: {zooms_desc} | Size: {cfg.size}x{cfg.size} (crop margin {cfg.crop_margin}px) | "
        f"Layers: {layers_desc}"
    )

    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    for _, row in pending.iterrows():
        queue.put_nowait(row.to_dict())

    row_index_by_id = {str(oid): idx for idx, oid in zip(df.index, df["osm_id"])}
    pw_factory = playwright_factory or load_async_playwright()

    save_counter = 0
    succeeded = 0
    failed = 0
    worker_count = max(1, min(cfg.workers, len(pending)))

    def flush_csv() -> None:
        df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    async with pw_factory() as pw:
        try:
            browser = await pw.chromium.launch(
                headless=not cfg.headed,
                args=[
                    "--disable-dev-shm-usage",
                    "--no-sandbox",
                ],
            )
        except Exception as exc:
            print(
                f"ERROR: Could not launch Chromium via Playwright ({exc}).\n"
                "Make sure the browser binary is installed:\n"
                "    playwright install chromium",
                file=sys.stderr,
            )
            raise

        pbar = tqdm(total=len(pending), unit="syn", desc="GovMap")

        async def worker() -> None:
            nonlocal save_counter, succeeded, failed
            context = await browser.new_context(
                viewport={"width": cfg.viewport_size, "height": cfg.viewport_size},
                device_scale_factor=1,
                locale="he-IL",
                timezone_id="Asia/Jerusalem",
            )
            page_holder: list[Any] = [None]
            processed_on_page = 0
            try:
                while True:
                    try:
                        item = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    try:
                        res = await download_synagogue_pair(context, page_holder, item, cfg)
                        idx = row_index_by_id[res["osm_id"]]
                        if res["success"]:
                            df.at[idx, "status"]             = "completed"
                            df.at[idx, "last_captured_date"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            df.at[idx, "error_message"]      = ""
                            df.at[idx, "image_path"]         = ""
                            for z, path in res.get("paths_by_zoom", {}).items():
                                col = "image_path" if z == GOVMAP_BASE_SAVE_ZOOM else f"image_path_z{z}"
                                df.at[idx, col] = path
                            df.at[idx, "image_source"]       = res["image_source"]
                            succeeded += 1
                        else:
                            df.at[idx, "status"]             = "failed"
                            df.at[idx, "error_message"]      = res["error_message"]
                            df.at[idx, "image_path"]         = ""
                            for z in GOVMAP_SAVE_ZOOMS:
                                if z != GOVMAP_BASE_SAVE_ZOOM:
                                    df.at[idx, f"image_path_z{z}"] = ""
                            df.at[idx, "image_source"]       = ""
                            failed += 1

                        pbar.update(1)
                        save_counter += 1
                        if cfg.save_every > 0 and save_counter % cfg.save_every == 0:
                            flush_csv()

                        processed_on_page += 1
                        if cfg.recycle_every > 0 and processed_on_page >= cfg.recycle_every and page_holder[0] is not None:
                            try:
                                await page_holder[0].close()
                            except Exception:
                                pass
                            page_holder[0] = None
                            processed_on_page = 0

                        if cfg.delay_sec > 0 and not queue.empty():
                            await asyncio.sleep(cfg.delay_sec)
                    finally:
                        queue.task_done()
            finally:
                if page_holder[0] is not None:
                    try:
                        await page_holder[0].close()
                    except Exception:
                        pass
                try:
                    await context.close()
                except Exception:
                    pass

        try:
            await asyncio.gather(*[asyncio.create_task(worker()) for _ in range(worker_count)])
        finally:
            pbar.close()
            flush_csv()
            try:
                await browser.close()
            except Exception:
                pass

    total_done = int((df["status"] == "completed").sum())
    print(f"\nDone: {succeeded} succeeded, {failed} failed this run ({total_done}/{len(df)} total completed).")
    return df


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download aligned GovMap aerial (b=1) and streets/buildings (b=0) PNG pairs using Playwright."
    )
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS,
        help=f"Concurrent Chromium pages (default {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--zooms", default=None,
        help=f"Comma-separated GovMap zoom levels to save (default {','.join(map(str, GOVMAP_SAVE_ZOOMS))}: 1:2,000 / 1:1,000 / 1:500)",
    )
    parser.add_argument(
        "--zoom", type=int, default=None,
        help=f"Capture a single zoom level {GOVMAP_MIN_ZOOM}–{GOVMAP_MAX_ZOOM} (overrides --zooms)",
    )
    parser.add_argument(
        "--size", type=int, default=DEFAULT_SIZE,
        help=f"Output square PNG size in pixels (default {DEFAULT_SIZE})",
    )
    parser.add_argument(
        "--crop-margin", type=int, default=DEFAULT_CROP_MARGIN,
        help="Optional symmetrical overscan crop margin in px to trim edge UI (default 0)",
    )
    parser.add_argument(
        "--settle-ms", type=int, default=DEFAULT_SETTLE_MS,
        help=f"Extra wait in ms after tile requests finish (default {DEFAULT_SETTLE_MS})",
    )
    parser.add_argument(
        "--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS,
        help=f"Per-layer navigation & render timeout in ms (default {DEFAULT_TIMEOUT_MS})",
    )
    parser.add_argument(
        "--retries", type=int, default=DEFAULT_RETRIES,
        help=f"Retry attempts per synagogue (default {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--min-lap-var", type=float, default=MIN_LAPLACIAN_VAR,
        help=f"Sharpness floor for aerial frames; lower it to recover valid low-texture 1:500 imagery (default {MIN_LAPLACIAN_VAR})",
    )
    parser.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY_SEC,
        help=f"Polite delay in seconds between captures per worker (default {DEFAULT_DELAY_SEC})",
    )
    parser.add_argument(
        "--save-every", type=int, default=DEFAULT_SAVE_EVERY,
        help=f"Save tracking CSV checkpoint every N synagogues (default {DEFAULT_SAVE_EVERY})",
    )
    parser.add_argument(
        "--limit", type=int, default=0,
        help="Capture at most N pending synagogues (0 = all; handy for smoke tests)",
    )
    parser.add_argument(
        "--osm-id", action="append", default=None,
        help="Capture/re-capture specific osm_id (can be passed multiple times)",
    )
    parser.add_argument(
        "--from-json", default=None,
        help="Seed/load tracking CSV from a JSON file such as docs/data.json (skips Overpass API)",
    )
    parser.add_argument(
        "--sat-only", action="store_true",
        help="Download only b=1 (aerial orthophoto), skipping b=0 (_map.png)",
    )
    parser.add_argument(
        "--headed", action="store_true",
        help="Show the Chromium window while downloading (for debugging)",
    )
    parser.add_argument(
        "--reset", action="store_true",
        help="Mark all rows as pending and re-download everything from GovMap",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.zooms:
        try:
            zooms = tuple(int(x.strip()) for x in args.zooms.split(",") if x.strip())
        except ValueError:
            parser.error("--zooms must be comma-separated integers, e.g. 11,12,13")
    elif args.zoom is not None:
        zooms = (args.zoom,)
    else:
        zooms = GOVMAP_SAVE_ZOOMS
    if not zooms:
        parser.error("at least one zoom level is required")
    for z in zooms:
        if not (GOVMAP_MIN_ZOOM <= z <= GOVMAP_MAX_ZOOM):
            parser.error(f"zoom must be between {GOVMAP_MIN_ZOOM} and {GOVMAP_MAX_ZOOM} (got {z})")
    if args.size < 128:
        parser.error("--size must be at least 128")
    if args.crop_margin < 0:
        parser.error("--crop-margin cannot be negative")
    if args.min_lap_var < 0:
        parser.error("--min-lap-var cannot be negative")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    global MIN_LAPLACIAN_VAR
    MIN_LAPLACIAN_VAR = args.min_lap_var
    if args.from_json and not Path(args.from_json).is_file():
        parser.error(f"--from-json file not found: {args.from_json}")

    cfg = CaptureConfig(
        workers=args.workers,
        zooms=zooms,
        size=args.size,
        crop_margin=args.crop_margin,
        settle_ms=args.settle_ms,
        timeout_ms=args.timeout_ms,
        retries=args.retries,
        delay_sec=max(0.0, args.delay),
        save_both=not args.sat_only,
        save_every=max(1, args.save_every),
        headed=args.headed,
    )

    try:
        asyncio.run(
            run(
                cfg,
                from_json=args.from_json,
                reset=args.reset,
                limit=args.limit,
                osm_ids=args.osm_id,
            )
        )
    except KeyboardInterrupt:
        print("\nInterrupted — progress saved to tracking CSV.", file=sys.stderr)
        raise SystemExit(130)


if __name__ == "__main__":
    main()
