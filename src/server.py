"""
server.py
---------
Local development server for the synagogue viewer.

Serves:
  GET /           → docs/index.html  (the web app)
  GET /data.json  → docs/data.json   (synagogue data)
  GET /img/<path> → actual PNG from the local synagogue_images/ directory

The image paths in data.json look like:
  synagogue_images/folder_3/268161833_unnamed.png

The browser requests them as:
  /img/synagogue_images/folder_3/268161833_unnamed.png

CORS headers are added so the browser can draw tiles onto a canvas and
export annotated images for download.

Usage:
    python src/server.py              # default port 8080
    python src/server.py --port 5000
"""

import csv
import json
import os
import re
import sys
import argparse
import mimetypes
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote

# Project root is one level up from src/
PROJECT_ROOT = Path(__file__).parent.parent
DOCS_DIR     = PROJECT_ROOT / "docs"
IMAGES_ROOT  = PROJECT_ROOT   # image_path in CSV is relative to the project root
CSV_PATH     = PROJECT_ROOT / "data" / "synagogues_israel_tracking.csv"
IMAGES_DIR   = PROJECT_ROOT / "images" / "synagogue_images"
IMAGE_EXTS   = (".png", ".jpg", ".jpeg", ".webp")

_DATA_CACHE = {"key": None, "body": None}


def _derive_map_rel(sat_rel: str) -> str:
    p = Path(sat_rel)
    return (p.parent / f"{p.stem}_map{p.suffix}").as_posix()


def _build_local_image_index() -> tuple[dict[str, str], dict[str, str]]:
    """Map osm_id -> project-relative paths for existing local sat and _map images."""
    sat_by_id: dict[str, str] = {}
    map_by_id: dict[str, str] = {}

    if CSV_PATH.is_file():
        try:
            with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    oid = str(row.get("osm_id") or "").strip()
                    raw = str(row.get("image_path") or "").strip().replace("\\", "/")
                    if not oid or not raw:
                        continue
                    sat_full = IMAGES_ROOT / raw
                    if sat_full.is_file():
                        sat_by_id[oid] = raw
                    map_rel = _derive_map_rel(raw)
                    if (IMAGES_ROOT / map_rel).is_file():
                        map_by_id[oid] = map_rel
        except Exception as e:
            print(f"WARNING: failed to index local CSV paths: {e}", file=sys.stderr)

    if IMAGES_DIR.is_dir():
        for p in IMAGES_DIR.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                continue
            m = re.match(r"^(\d+)_", p.stem, re.DOTALL)
            if not m:
                continue
            oid = m.group(1)
            rel = p.relative_to(IMAGES_ROOT).as_posix()
            if p.stem.endswith("_map"):
                map_by_id.setdefault(oid, rel)
            else:
                sat_by_id.setdefault(oid, rel)

    return sat_by_id, map_by_id


def _load_enriched_data_json() -> bytes:
    """Serve docs/data.json enriched in-memory with existing local image_path / map_image_path."""
    data_path = DOCS_DIR / "data.json"
    key = (
        data_path.stat().st_mtime_ns,
        CSV_PATH.stat().st_mtime_ns if CSV_PATH.is_file() else 0,
    )
    if _DATA_CACHE["key"] == key and _DATA_CACHE["body"] is not None:
        return _DATA_CACHE["body"]

    items = json.loads(data_path.read_text(encoding="utf-8"))
    sat_by_id, map_by_id = _build_local_image_index()
    for item in items:
        oid = str(item.get("osm_id", ""))
        if oid in sat_by_id and not item.get("image_path"):
            item["image_path"] = sat_by_id[oid]
        if oid in map_by_id and not item.get("map_image_path"):
            item["map_image_path"] = map_by_id[oid]

    body = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _DATA_CACHE["key"] = key
    _DATA_CACHE["body"] = body
    return body


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        path = unquote(self.path.split("?")[0])

        if path in ("/", "/index.html"):
            self._serve_file(DOCS_DIR / "index.html", "text/html; charset=utf-8", cache="no-cache")

        elif path == "/data.json":
            try:
                body = _load_enriched_data_json()
                self._send(200, "application/json; charset=utf-8", body, cache="no-cache")
            except FileNotFoundError:
                self._send(404, "text/plain", b"File not found", cache="no-cache")
            except Exception as e:
                self._send(500, "text/plain", str(e).encode(), cache="no-cache")

        elif path.startswith("/img/"):
            # Strip /img/ prefix — the rest is the relative path from IMAGES_ROOT
            rel = path[5:]  # e.g. "images/synagogue_images/folder_3/268161833_unnamed.png"
            root = IMAGES_ROOT.resolve()
            rel_path = Path(rel)
            full = (IMAGES_ROOT / rel_path).resolve()
            if (
                not rel_path.is_absolute()
                and full.is_relative_to(root)
                and full.is_file()
                and full.suffix.lower() in IMAGE_EXTS
            ):
                mime = mimetypes.guess_type(str(full))[0] or "image/png"
                self._serve_file(full, mime)
            else:
                self._send(404, "text/plain", b"Image not found", cache="no-cache")

        else:
            self._send(404, "text/plain", b"Not found", cache="no-cache")

    def _serve_file(self, path: Path, content_type: str, cache: str = "public, max-age=86400"):
        try:
            data = path.read_bytes()
            self._send(200, content_type, data, cache=cache)
        except FileNotFoundError:
            self._send(404, "text/plain", b"File not found", cache="no-cache")
        except Exception as e:
            self._send(500, "text/plain", str(e).encode(), cache="no-cache")

    def _send(self, code: int, content_type: str, body: bytes, cache: str = "public, max-age=86400"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Allow canvas to read image pixels (needed for download button)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # Suppress noisy access log; only print errors
        if args and str(args[1]) not in ("200", "304"):
            print(f"  {self.address_string()} - {fmt % args}")


def main():
    parser = argparse.ArgumentParser(description="Local synagogue viewer server")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    # Sanity checks
    if not (DOCS_DIR / "index.html").exists():
        print(f"ERROR: docs/index.html not found at {DOCS_DIR}", file=sys.stderr)
        sys.exit(1)
    if not (DOCS_DIR / "data.json").exists():
        print(f"ERROR: docs/data.json not found at {DOCS_DIR}", file=sys.stderr)
        sys.exit(1)

    addr = ("", args.port)
    httpd = HTTPServer(addr, Handler)
    print(f"🕍  Synagogue viewer running at http://localhost:{args.port}")
    print(f"    Serving images from: {IMAGES_ROOT}")
    print(f"    Press Ctrl+C to stop.\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")


if __name__ == "__main__":
    main()
