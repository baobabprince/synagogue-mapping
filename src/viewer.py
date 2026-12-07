"""
viewer.py
---------
Streamlit interactive viewer for the synagogue dataset.

All visual annotations (direction arrows, labels) are computed and rendered
client-side — the downloaded images stay clean and annotation-free.

Features:
  • Interactive Folium map — click any marker to load that synagogue
  • Satellite image with optional arrow overlay drawn in real time
  • Toggle between satellite / OSM map / both with opacity slider
  • Arrow controls: show/hide, color, thickness
  • Sidebar filters: city, distance range, status
  • Info panel: name, city, address, azimuth, distance
  • Download button for the annotated image

Run:
    streamlit run src/viewer.py
"""

import os
import math
import io
import html

import pandas as pd
import streamlit as st
import folium
from streamlit_folium import st_folium
from PIL import Image, ImageDraw

import sys
sys.path.insert(0, os.path.dirname(__file__))
from utils import (
    TARGET_COORDS,
    OUTPUT_CSV,
    IMAGES_DIR,
    map_path_for,
    osm_edit_url,
    osm_view_url,
    target_pixel_fraction,
)

# ── Page config ───────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Synagogue Viewer",
    page_icon="🕍",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ── Load data ─────────────────────────────────────────────────────────────────
@st.cache_data(ttl=30)
def load_data() -> pd.DataFrame:
    if not os.path.exists(OUTPUT_CSV):
        st.error(f"CSV not found: {OUTPUT_CSV}. Run the downloader first.")
        st.stop()
    df = pd.read_csv(OUTPUT_CSV, dtype={"osm_id": str})
    for col in ("osm_type", "name", "city", "address", "status", "image_path", "error_message"):
        if col in df.columns:
            df[col] = df[col].fillna("").astype(str)
    return df


# ── Re-centring on the synagogue ──────────────────────────────────────────────
def recenter_on_point(img: Image.Image, lat: float, lon: float) -> Image.Image:
    """
    Shift (and slightly zoom) the tile grid so the synagogue sits at the centre.

    The downloader stitches a 3×3 tile grid around the *tile* containing the
    synagogue, so the building can be up to half a tile (~128 px) off-centre.
    Since the image geometry only depends on the coordinates, we can undo that
    here without re-downloading anything.
    """
    w, h = img.size
    fx, fy = target_pixel_fraction(lat, lon)
    px, py = fx * w, fy * h

    # Smallest zoom that keeps the frame fully covered while the point is centred
    kx = (w / 2) / max(1.0, min(px, w - px))
    ky = (h / 2) / max(1.0, min(py, h - py))
    k  = max(1.0, kx, ky)

    if k > 1.0:
        img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))),
                         Image.LANCZOS)
        px, py = fx * img.width, fy * img.height

    iw, ih = img.size
    left = min(max(0, round(px - w / 2)), max(0, iw - w))
    top  = min(max(0, round(py - h / 2)), max(0, ih - h))
    return img.crop((left, top, left + w, top + h))


# ── Arrow drawing (client-side) ───────────────────────────────────────────────
def draw_arrow(
    img: Image.Image,
    azimuth: float,
    color: str,
    thickness: int,
    length_pct: float = 0.30,
    anchor: tuple[float, float] | None = None,
) -> Image.Image:
    """
    Draw a direction arrow pointing toward the Dome of the Rock.

    The arrow starts at `anchor` — the synagogue's own pixel — and is shortened
    if needed so the whole arrow stays inside the frame. When `anchor` is None
    the arrow starts from the centre (the image was re-centred beforehand).
    Nothing is baked into the saved PNG files.
    """
    img = img.copy()
    draw = ImageDraw.Draw(img)
    w, h = img.size
    cx, cy = anchor if anchor else (w / 2, h / 2)
    angle = math.radians(azimuth)
    ux, uy = math.sin(angle), -math.cos(angle)

    # Longest arrow that still fits, so a synagogue near an edge keeps its arrow
    room = min((w - cx) / ux if ux > 1e-6 else math.inf,
               -cx / ux       if ux < -1e-6 else math.inf,
               (h - cy) / uy if uy > 1e-6 else math.inf,
               -cy / uy       if uy < -1e-6 else math.inf)
    arrow_len = max(12.0, min(min(w, h) * length_pct, room - 4))

    # Shaft — start slightly away from the building so the building stays visible
    offset = min(14, arrow_len * 0.25)
    sx = cx + offset * ux
    sy = cy + offset * uy
    ex = cx + arrow_len * ux
    ey = cy + arrow_len * uy

    draw.line([(sx, sy), (ex, ey)], fill=color, width=thickness)
    draw.ellipse([cx - thickness, cy - thickness, cx + thickness, cy + thickness],
                 fill=color)

    # Arrowhead (two lines forming a V)
    head_len   = thickness * 4
    head_angle = math.radians(28)
    for sign in (+1, -1):
        hx = ex - head_len * math.sin(angle - sign * head_angle)
        hy = ey + head_len * math.cos(angle - sign * head_angle)
        draw.line([(ex, ey), (hx, hy)], fill=color, width=thickness)

    return img


# ── Image blending ────────────────────────────────────────────────────────────
def blend_images(sat: Image.Image, osm: Image.Image, opacity: float) -> Image.Image:
    """
    Blend satellite and OSM images.
    opacity=0 → pure satellite, opacity=1 → pure OSM map.
    """
    clamped = max(0.0, min(1.0, float(opacity)))
    sat = sat.convert("RGBA")
    osm = osm.convert("RGBA").resize(sat.size, Image.LANCZOS)
    osm_with_alpha = osm.copy()
    osm_with_alpha.putalpha(round(clamped * 255))
    result = Image.alpha_composite(sat, osm_with_alpha)
    return result.convert("RGB")


# ── Folium map ────────────────────────────────────────────────────────────────
def build_map(df: pd.DataFrame, selected_id: str | None) -> folium.Map:
    fmap = folium.Map(location=[31.5, 35.0], zoom_start=8, tiles=None)

    # Base maps (radio buttons in LayerControl)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="© Esri — World Imagery",
        name="Satellite (ESRI)",
        max_zoom=19,
        overlay=False,
        control=True,
        show=True,
    ).add_to(fmap)

    folium.TileLayer(
        "OpenStreetMap",
        name="OpenStreetMap (no satellite)",
        max_zoom=19,
        overlay=False,
        control=True,
        show=False,
    ).add_to(fmap)

    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
        attr="© Esri, HERE, Garmin, © OpenStreetMap",
        name="ESRI Streets (no satellite)",
        max_zoom=19,
        overlay=False,
        control=True,
        show=False,
    ).add_to(fmap)

    # Reference overlays (shown by default so satellite includes cities, roads & street names)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}",
        attr="Esri, HERE, Garmin, © OpenStreetMap",
        name="Roads & Street Names (ESRI)",
        max_zoom=19,
        overlay=True,
        control=True,
        show=True,
    ).add_to(fmap)

    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
        attr="Esri, HERE, Garmin, © OpenStreetMap",
        name="Cities & Boundaries (ESRI)",
        max_zoom=19,
        overlay=True,
        control=True,
        show=True,
    ).add_to(fmap)

    # Dome of the Rock
    folium.Marker(
        location=TARGET_COORDS,
        popup="Dome of the Rock",
        icon=folium.Icon(color="red", icon="star"),
    ).add_to(fmap)

    completed = df[df["status"] == "completed"]
    for _, row in completed.iterrows():
        is_selected = row["osm_id"] == selected_id
        color = "orange" if is_selected else "blue"
        safe_name = html.escape(row["name"] or "Unnamed synagogue")
        safe_city = html.escape(row["city"])
        edit_url = osm_edit_url(
            row["osm_id"],
            row["lat"],
            row["lon"],
            row.get("osm_type") or None,
        )
        folium.CircleMarker(
            location=[row["lat"], row["lon"]],
            radius=5 if is_selected else 4,
            color=color,
            fill=True,
            fill_color=color,
            fill_opacity=0.85,
            popup=folium.Popup(
                f"<b>{safe_name}</b><br>{safe_city}<br>"
                f"Az: {row['azimuth_to_dome']}° · {row['distance_to_dome_km']} km<br>"
                f'<a href="{html.escape(edit_url, quote=True)}" target="_blank" rel="noopener noreferrer">✏️ Edit in OSM</a>',
                max_width=250,
            ),
            tooltip=row["name"],
        ).add_to(fmap)

    folium.LayerControl().add_to(fmap)
    return fmap


# ── Main UI ───────────────────────────────────────────────────────────────────
def main():
    st.title("🕍 Synagogue Viewer")

    df = load_data()
    total     = len(df)
    completed = len(df[df["status"] == "completed"])
    failed    = len(df[df["status"] == "failed"])
    pending   = total - completed - failed

    # ── Sidebar ───────────────────────────────────────────────────────────────
    with st.sidebar:
        st.header("Filters")

        cities = sorted(c for c in df["city"].unique().tolist() if c)
        city_filter = st.multiselect("City", cities, placeholder="All cities")

        dist_min = float(df["distance_to_dome_km"].min())
        dist_max = float(df["distance_to_dome_km"].max())
        dist_range = st.slider(
            "Distance from Dome of the Rock (km)",
            dist_min, dist_max, (dist_min, dist_max), step=0.5,
        )

        show_pending = st.checkbox("Show pending", value=False)
        show_failed  = st.checkbox("Show failed",  value=False)

        st.divider()
        st.header("Image Options")

        show_arrow  = st.checkbox("Show direction arrow", value=True)
        center_view = st.checkbox("Centre the synagogue in the frame", value=False,
                                  help="Off: tiles stay untouched and the arrow starts "
                                       "at the building's real pixel (no resampling).")
        arrow_color = st.color_picker("Arrow color", "#FFD700")
        arrow_thick = st.slider("Arrow thickness", 1, 12, 5)

        st.divider()
        st.subheader("Layer Blend")
        layer_mode = st.radio(
            "Display",
            ["Satellite only", "Map only", "Blend"],
            index=0,
        )
        opacity = 1.0 if layer_mode == "Map only" else 0.0
        if layer_mode == "Blend":
            opacity = st.slider("Map opacity over satellite", 0.0, 1.0, 0.4, 0.05)

        st.divider()
        st.metric("Total", total)
        st.metric("✅ Downloaded", completed)
        st.metric("⏳ Pending", pending)
        st.metric("❌ Failed", failed)

        st.divider()
        if st.button("🔄 Refresh data"):
            st.cache_data.clear()
            st.rerun()

    # ── Filter dataframe ──────────────────────────────────────────────────────
    view = df.copy()
    if city_filter:
        view = view[view["city"].isin(city_filter)]
    view = view[
        (view["distance_to_dome_km"] >= dist_range[0]) &
        (view["distance_to_dome_km"] <= dist_range[1])
    ]
    statuses = ["completed"]
    if show_pending:
        statuses.append("pending")
    if show_failed:
        statuses.append("failed")
    view = view[view["status"].isin(statuses)]

    # ── Session state ─────────────────────────────────────────────────────────
    if "selected_id" not in st.session_state:
        st.session_state.selected_id = None

    # Quick-search box
    search = st.text_input("🔍 Search by name or city", "")
    if search:
        mask = (
            view["name"].str.contains(search, case=False, na=False) |
            view["city"].str.contains(search, case=False, na=False)
        )
        matches = view[mask]
        if not matches.empty:
            st.session_state.selected_id = matches.iloc[0]["osm_id"]

    # ── Layout: map left, detail right ───────────────────────────────────────
    col_map, col_detail = st.columns([3, 2])

    with col_map:
        shown = len(view[view["status"] == "completed"])
        st.subheader(f"Map ({shown} shown)")
        fmap    = build_map(view, st.session_state.selected_id)
        map_data = st_folium(fmap, width=700, height=550, returned_objects=["last_object_clicked"])

        # Pick from map click
        if map_data and map_data.get("last_object_clicked"):
            click = map_data["last_object_clicked"]
            clat, clon = click.get("lat"), click.get("lng")
            if clat and clon:
                dist = ((view["lat"] - clat) ** 2 + (view["lon"] - clon) ** 2) ** 0.5
                nearest_idx = dist.idxmin()
                st.session_state.selected_id = view.at[nearest_idx, "osm_id"]

    with col_detail:
        sel_id = st.session_state.selected_id

        if sel_id is None:
            st.info("Click a marker on the map, or search above, to view a synagogue.")
        else:
            rows = df[df["osm_id"] == sel_id]
            if rows.empty:
                st.warning("Synagogue not found.")
            else:
                row = rows.iloc[0]

                st.subheader(row["name"] or "Unnamed synagogue")
                info_cols = st.columns(2)
                with info_cols[0]:
                    st.metric("Azimuth to Dome", f"{row['azimuth_to_dome']}°")
                    st.metric("Distance", f"{row['distance_to_dome_km']} km")
                with info_cols[1]:
                    st.metric("City", row["city"] or "—")
                    st.metric("Status", row["status"])

                if row["address"]:
                    st.caption(f"📍 {row['address']}")
                osm_type = row.get("osm_type") or None
                osm_ref = f"{osm_type}/{row['osm_id']}" if osm_type in ("node", "way", "relation") else row["osm_id"]
                st.caption(f"OSM: {osm_ref} · lat {row['lat']:.5f}, lon {row['lon']:.5f}")

                osm_cols = st.columns([2, 1])
                with osm_cols[0]:
                    st.link_button(
                        "✏️ Edit in OSM",
                        osm_edit_url(row["osm_id"], row["lat"], row["lon"], osm_type),
                        use_container_width=True,
                    )
                with osm_cols[1]:
                    st.link_button(
                        "↗ View OSM",
                        osm_view_url(row["osm_id"], row["lat"], row["lon"], osm_type),
                        use_container_width=True,
                    )

                # ── Load images ───────────────────────────────────────────────
                sat_path = row["image_path"]
                map_path = map_path_for(sat_path)
                sat_ok   = bool(sat_path and os.path.exists(sat_path))
                map_ok   = bool(map_path and os.path.exists(map_path))

                if not sat_ok:
                    st.warning("Image not downloaded yet. Run the downloader first.")
                else:
                    sat_img = Image.open(sat_path).convert("RGB")

                    # Layer selection
                    if layer_mode == "Blend" and map_ok:
                        osm_img     = Image.open(map_path).convert("RGB")
                        display_img = blend_images(sat_img, osm_img, opacity)
                    elif layer_mode == "Map only" and map_ok:
                        display_img = Image.open(map_path).convert("RGB")
                    else:
                        if layer_mode in ("Blend", "Map only") and not map_ok:
                            st.caption("ℹ️ Map image (`_map.png`) not found locally — showing satellite only.")
                        display_img = sat_img.copy()

                    # GovMap screenshots are already centred on the synagogue (ITM);
                    # legacy stitched tile grids are centred on a tile boundary.
                    is_govmap = str(row.get("image_source", "")).strip().lower() == "govmap"
                    if is_govmap:
                        anchor = None
                    elif center_view:
                        display_img = recenter_on_point(display_img, row["lat"], row["lon"])
                        anchor = None
                    else:
                        fx, fy = target_pixel_fraction(row["lat"], row["lon"])
                        anchor = (fx * display_img.width, fy * display_img.height)

                    # Arrow — drawn here, not stored in the file
                    if show_arrow:
                        display_img = draw_arrow(
                            display_img,
                            row["azimuth_to_dome"],
                            arrow_color,
                            arrow_thick,
                            anchor=anchor,
                        )

                    st.image(display_img, use_container_width=True)

                    # Download button
                    buf = io.BytesIO()
                    display_img.save(buf, format="PNG")
                    buf.seek(0)
                    fname = f"{row['osm_id']}_{row['name'][:20].replace(' ', '_')}.png"
                    st.download_button(
                        "⬇ Download image",
                        data=buf,
                        file_name=fname,
                        mime="image/png",
                    )

                # ── Navigation ────────────────────────────────────────────────
                completed_ids = view[view["status"] == "completed"]["osm_id"].tolist()
                if sel_id in completed_ids and len(completed_ids) > 1:
                    cur_pos = completed_ids.index(sel_id)
                    nav_cols = st.columns(2)
                    with nav_cols[0]:
                        if st.button("⬅ Previous") and cur_pos > 0:
                            st.session_state.selected_id = completed_ids[cur_pos - 1]
                            st.rerun()
                    with nav_cols[1]:
                        if st.button("Next ➡") and cur_pos < len(completed_ids) - 1:
                            st.session_state.selected_id = completed_ids[cur_pos + 1]
                            st.rerun()

    # ── Table view ────────────────────────────────────────────────────────────
    with st.expander("📋 Full table", expanded=False):
        cols_show = ["osm_id", "name", "city", "azimuth_to_dome", "distance_to_dome_km", "status"]
        tbl = view[cols_show].rename(columns={
            "osm_id":              "ID",
            "name":                "Name",
            "city":                "City",
            "azimuth_to_dome":     "Azimuth°",
            "distance_to_dome_km": "Distance km",
            "status":              "Status",
        })
        event = st.dataframe(
            tbl,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
        )
        if event and event.selection and event.selection.get("rows"):
            row_idx = event.selection["rows"][0]
            st.session_state.selected_id = view.iloc[row_idx]["osm_id"]
            st.rerun()


if __name__ == "__main__":
    main()
