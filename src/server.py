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

import os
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


class Handler(BaseHTTPRequestHandler):

    def do_GET(self):
        path = unquote(self.path.split("?")[0])

        if path in ("/", "/index.html"):
            self._serve_file(DOCS_DIR / "index.html", "text/html; charset=utf-8")

        elif path == "/data.json":
            self._serve_file(DOCS_DIR / "data.json", "application/json; charset=utf-8")

        elif path.startswith("/img/"):
            # Strip /img/ prefix — the rest is the relative path from IMAGES_ROOT
            rel = path[5:]  # e.g. "synagogue_images/folder_3/268161833_unnamed.png"
            root = IMAGES_ROOT.resolve()
            full = (IMAGES_ROOT / rel).resolve()
            if (
                full.is_relative_to(root)
                and full.is_file()
                and full.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
            ):
                mime = mimetypes.guess_type(str(full))[0] or "image/png"
                self._serve_file(full, mime)
            else:
                self._send(404, "text/plain", b"Image not found")

        else:
            self._send(404, "text/plain", b"Not found")

    def _serve_file(self, path: Path, content_type: str):
        try:
            data = path.read_bytes()
            self._send(200, content_type, data)
        except FileNotFoundError:
            self._send(404, "text/plain", b"File not found")
        except Exception as e:
            self._send(500, "text/plain", str(e).encode())

    def _send(self, code: int, content_type: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # Allow canvas to read image pixels (needed for download button)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "public, max-age=86400")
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
