# Synagogue Mapping Project 🕍

An interactive tool for mapping and visualizing synagogues across Israel, with directional information towards the Dome of the Rock.

## Features

- 📥 **Fast Downloader**: Async tile-based downloading (100-200 synagogues/min)
- 🗺️ **Interactive Viewer**: Web-based interface with Streamlit
- 🧭 **Direction Arrows**: Client-side rendering of direction indicators
- 🎯 **Arrows on the building**: the arrow starts at the synagogue's real pixel, or the tile is re-centred under it — your choice
- 📊 **Data Tracking**: CSV-based progress tracking
- 🎨 **Layer Control**: Toggle between satellite and map views with opacity control
- 📐 **Direction deviation measurement**: Measure a building's facing direction against the Dome of the Rock azimuth; measurements are cached locally, sent to a shared Supabase table, and can be exported as CSV
- 🔍 **Three saved zoom levels**: Each synagogue is captured at 1:2,000 (z11), 1:1,000 (z12) and 1:500 (z13); the saved-image view opens at 1:500 and the `+`/`−` buttons switch levels

## Project Structure

```
.
├── src/
│   ├── downloader.py      # Fast async tile downloader
│   ├── viewer.py          # Streamlit interactive viewer
│   └── utils.py           # Shared utilities (geo calculations, etc.)
├── data/
│   └── synagogues_israel_tracking.csv
├── images/
│   └── synagogue_images/  # Downloaded tiles organized by OSM ID
├── docs/
│   ├── index.html         # static web app (GitHub Pages)
│   ├── config.js          # browser-safe Supabase settings (anon key only)
│   └── data.json          # synagogue data + image URLs
├── supabase/
│   └── measurements.sql   # shared measurements table + RLS policies
├── requirements.txt
├── .gitignore
└── README.md
```

## Installation

```bash
# Clone the repository
git clone https://github.com/baobabprince/synagogue-mapping.git
cd synagogue-mapping

# Install dependencies
pip install -r requirements.txt
```

## Usage

### 1. Download Images

Download satellite and map tiles for all synagogues:

```bash
python src/downloader.py
```

Options:
- `--workers N`: Set number of concurrent workers (default: 20)
- `--zooms 11,12,13`: Zoom levels to save (default; 1:2,000 / 1:1,000 / 1:500)
- `--zoom 13`: Capture a single level instead (overrides `--zooms`)
- `--reset`: Mark all synagogues as pending and re-download

Saved files use the original names for z11 (`<osm_id>_<name>.png`) and `_z12` / `_z13`
suffixes for the higher levels; the companion map images add `_map` after that suffix.

### 2. Upload to Supabase

```bash
export SUPABASE_KEY=<service-role-key>
python src/upload_to_supabase.py               # uploads missing zoom variants
python src/upload_to_supabase.py --workers 10  # faster bulk upload
python src/upload_to_supabase.py --overwrite   # replace all existing keys
```

Each level is stored as `<osm_id>.jpg` (z11), `<osm_id>_z12.jpg` and `<osm_id>_z13.jpg`
(with matching `_map.jpg` keys). The keys keep the historical `.jpg` suffix, but the
bytes are **WebP** (`Content-Type: image/webp`) so the bucket stays under the free
Supabase quota (~1 GB): z13 (1:500, the default view) keeps the full 768 px at high
quality, z12 is stored at 640 px and z11 at 512 px (see `ENCODE_PROFILES` in
`src/upload_to_supabase.py`). `docs/data.json` records every available URL in
`supabase_url_zN` / `supabase_map_url_zN`; `supabase_url` always points to the highest
level available (1:500 when z13 was captured). The viewer opens saved images at that
level and the `+` / `−` controls select the others. If a level is not available yet,
the viewer falls back to the next lower level. Captured PNGs stay local / in Supabase
(the `images/` directory is gitignored); the code and URL manifest are committed to GitHub.

### 3. Enable shared measurements in Supabase (one-time)

Measurements are cached in the browser, but can also be sent to a single shared table
so results from all users are collected centrally:

1. Run [`supabase/measurements.sql`](supabase/measurements.sql) in the Supabase SQL Editor.
   It creates `public.synagogue_measurements` and enables RLS: browsers may insert and
   read rows, but cannot update or delete them.
2. Put the project URL and its **anon / publishable** key into
   [`docs/config.js`](docs/config.js) (`supabaseUrl` and `supabaseKey`).
   **Never** put the service-role key (`sb_secret_...`) in a browser file —
   it is only for the server-side upload scripts.
3. Reload the page. New measurements are uploaded automatically; failures stay pending
   and can be retried with **⬆ שליחה לשרת** in the header. The badge shows how many
   measurements are still waiting. Leaving `config.js` empty keeps everything local.

Retries reuse a client-generated UUID, so repeated syncs cannot duplicate a measurement.
The **מחק** button removes only the local copy; remote rows are managed in Supabase.

### 4. View Interactive Map

Launch the web viewer:

```bash
streamlit run src/viewer.py
```

Features:
- Click any marker to view the synagogue
- Toggle direction arrow on/off
- Customize arrow color and thickness
- Blend satellite and map layers
- Filter by city, distance, and status
- Navigate between synagogues
- Download annotated images
- To measure direction deviation, open a synagogue in **Image** mode (the saved GovMap image), click **📐 מדוד סטייה**, then mark two points on the image. The straight segment between them defines the measured direction, which is compared with the Dome of the Rock azimuth.
- Measurements are cached in this browser's local storage and (when configured) sent to the shared Supabase table. Use **⬇ ייצוא מדידות** in the header to download a CSV; an individual measurement can also be deleted from the synagogue details (local copy only).

## Configuration

Edit the following constants in the source files:

- `TARGET_COORDS`: Reference point (default: Dome of the Rock)
- `BOUNDING_BOX`: Geographic area for Overpass query
- `GOVMAP_SAVE_ZOOMS`: Saved GovMap levels in `src/utils.py` (default: 11, 12, 13 → 1:2,000 / 1:1,000 / 1:500)
- `TILE_ZOOM` / `TILE_GRID`: Legacy ESRI tile geometry (17 / 3×3)

## Data Source

Synagogue data is fetched from [OpenStreetMap](https://www.openstreetmap.org/) via the [Overpass API](https://overpass-api.de/).

Imagery sources:
- Satellite: ESRI World Imagery
- Map: OpenStreetMap tiles

## Technical Details

### Architecture

The project separates concerns into three layers:

1. **Data Layer** (`downloader.py`): Downloads raw tiles without annotations
2. **Processing Layer** (`utils.py`): Calculates distances, bearings, and coordinates
3. **Presentation Layer** (`viewer.py`): Renders images with arrows in real-time

### Why Client-Side Rendering?

All visual annotations (arrows, labels) are rendered client-side in the viewer.

The downloader stitches a 3×3 grid of 256 px tiles around the *tile* that contains a
synagogue, so the building can land up to half a tile (~128 px) away from the middle
of the saved image. The viewers therefore project the coordinates again
(`utils.target_pixel_fraction`) to find the building's exact pixel, and offer two ways
to annotate it:

- **Anchor (default)** — the tiles are drawn untouched and the arrow starts at the
  building's real pixel. No resampling, identical zoom for every image; the arrow is
  shortened if needed so it always fits inside the panel.
- **Centre** — the image is slid (and zoomed slightly on large panels) so the building
  sits exactly in the middle, giving every image the same composition.

Both are toggles in the viewer; nothing is re-downloaded either way.
This approach:
- Keeps downloaded images clean and reusable
- Allows interactive customization (color, thickness, visibility)
- Separates data from presentation
- Enables different visualizations without re-downloading

### Performance

- **Downloader**: Uses asyncio with configurable worker pools for parallel downloads
- **Tile Caching**: Downloaded tiles are stored locally and reused
- **Viewer**: Streamlit provides efficient re-rendering with session state

## Contributing

Contributions are welcome! Please feel free to submit issues or pull requests.

## License

MIT License - see LICENSE file for details

## Credits

- Synagogue data: OpenStreetMap contributors
- Satellite imagery: ESRI
- Map tiles: OpenStreetMap
