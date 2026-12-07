# Synagogue Mapping Project 🕍

An interactive tool for mapping and visualizing synagogues across Israel, with directional information towards the Dome of the Rock.

## Features

- 📥 **Fast Downloader**: Async tile-based downloading (100-200 synagogues/min)
- 🗺️ **Interactive Viewer**: Web-based interface with Streamlit
- 🧭 **Direction Arrows**: Client-side rendering of direction indicators
- 🎯 **Auto-centered tiles**: Every image is shifted so the synagogue sits exactly in the middle under the arrow
- 📊 **Data Tracking**: CSV-based progress tracking
- 🎨 **Layer Control**: Toggle between satellite and map views with opacity control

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
- `--reset`: Mark all synagogues as pending and re-download

### 2. View Interactive Map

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

## Configuration

Edit the following constants in the source files:

- `TARGET_COORDS`: Reference point (default: Dome of the Rock)
- `BOUNDING_BOX`: Geographic area for Overpass query
- `ZOOM`: Tile zoom level (default: 17)
- `GRID`: NxN tile grid size (default: 3×3)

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
(`utils.target_pixel_fraction`) and shift/zoom the image until the synagogue is at the
centre — the arrow is then drawn from that exact point, with no re-download needed.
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
