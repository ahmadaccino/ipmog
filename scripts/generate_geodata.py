#!/usr/bin/env python3
"""
Download Natural Earth datasets and generate Rust source files with
embedded geographic data (cities + highways) for the ipmog TUI map.

Usage:
    pip install requests shapely
    python scripts/generate_geodata.py

Outputs:
    src/geo_cities.rs
    src/geo_highways.rs
"""

import io
import json
import os
import zipfile
from pathlib import Path

import requests
from shapely.geometry import LineString

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CITIES_URL = (
    "https://naciscdn.org/naturalearth/10m/cultural/"
    "ne_10m_populated_places_simple.zip"
)
ROADS_URL = (
    "https://naciscdn.org/naturalearth/10m/cultural/"
    "ne_10m_roads.zip"
)

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"

# Douglas-Peucker tolerance for road simplification (degrees).
# ~0.05° ≈ 5 km — keeps road shapes recognisable at regional zoom.
DP_TOLERANCE = 0.05
MAX_WAYPOINTS_PER_ROAD = 30

# Population thresholds for city tiers
TIER1_POP = 5_000_000
TIER2_POP = 1_000_000
TIER3_POP = 300_000

# Major-country capitals that should be Tier 1 regardless of population
MAJOR_CAPITALS = {
    "Washington, D.C.", "Washington", "London", "Paris", "Berlin", "Tokyo",
    "Beijing", "Moscow", "Ottawa", "Canberra", "Brasília", "Brasilia",
    "New Delhi", "Rome", "Madrid", "Seoul", "Ankara", "Cairo", "Riyadh",
    "Jakarta", "Mexico City", "Buenos Aires", "Pretoria", "Nairobi",
}

# Road types to keep
KEEP_ROAD_TYPES = {"Major Highway", "Secondary Highway", "Beltway"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def download_and_extract_geojson(url: str, prefix: str) -> dict:
    """Download a Natural Earth zip and return the GeoJSON inside it."""
    print(f"  Downloading {url} ...")
    resp = requests.get(url, timeout=60)
    resp.raise_for_status()

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    # Look for the .geojson or .json file; fall back to .shp conversion hint
    geojson_name = None
    for name in zf.namelist():
        if name.endswith(".geojson") or name.endswith(".json"):
            geojson_name = name
            break

    if geojson_name:
        print(f"  Found GeoJSON: {geojson_name}")
        with zf.open(geojson_name) as f:
            return json.load(f)

    # Natural Earth zips usually contain shapefiles, not GeoJSON.
    # We need to convert using the dbf/shp/shx files.
    # Fall back: try to find .shp and use shapely/fiona
    shp_name = None
    for name in zf.namelist():
        if name.endswith(".shp"):
            shp_name = name
            break

    if not shp_name:
        raise RuntimeError(f"No .geojson or .shp found in {url}")

    # Extract all to a temp dir and read with fiona
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix=f"ne_{prefix}_")
    zf.extractall(tmpdir)
    shp_path = os.path.join(tmpdir, shp_name)

    try:
        import fiona
        features = []
        with fiona.open(shp_path) as src:
            for feat in src:
                # Convert fiona geometry to GeoJSON-style dict
                features.append({
                    "type": "Feature",
                    "properties": dict(feat["properties"]),
                    "geometry": dict(feat["geometry"]),
                })
        return {"type": "FeatureCollection", "features": features}
    except ImportError:
        # If fiona is not available, try pyshp
        import shapefile
        reader = shapefile.Reader(shp_path)
        features = []
        for sr in reader.shapeRecords():
            geom = sr.shape.__geo_interface__
            props = {}
            for i, field in enumerate(reader.fields[1:]):  # skip DeletionFlag
                props[field[0]] = sr.record[i]
            features.append({
                "type": "Feature",
                "properties": props,
                "geometry": geom,
            })
        return {"type": "FeatureCollection", "features": features}


def rust_escape(s: str) -> str:
    """Escape a string for embedding in a Rust &str literal."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


# ---------------------------------------------------------------------------
# City processing
# ---------------------------------------------------------------------------

def process_cities(geojson: dict) -> list[dict]:
    """Filter and tier cities from Natural Earth populated_places_simple."""
    cities = []
    for feat in geojson["features"]:
        props = feat["properties"]
        geom = feat["geometry"]

        if geom["type"] != "Point":
            continue

        name = props.get("name") or props.get("nameascii") or ""
        if not name:
            continue

        lon, lat = geom["coordinates"][:2]
        pop = props.get("pop_max") or props.get("pop_min") or 0
        try:
            pop = int(pop)
        except (ValueError, TypeError):
            pop = 0

        # Determine tier
        if pop >= TIER1_POP or name in MAJOR_CAPITALS:
            tier = 1
        elif pop >= TIER2_POP:
            tier = 2
        elif pop >= TIER3_POP:
            tier = 3
        else:
            continue  # skip small cities

        cities.append({
            "name": name,
            "lat": round(lat, 4),
            "lon": round(lon, 4),
            "tier": tier,
            "pop": pop,
        })

    # Sort by population descending, cap at ~300
    cities.sort(key=lambda c: c["pop"], reverse=True)
    cities = cities[:300]

    print(f"  Kept {len(cities)} cities "
          f"(T1={sum(1 for c in cities if c['tier']==1)}, "
          f"T2={sum(1 for c in cities if c['tier']==2)}, "
          f"T3={sum(1 for c in cities if c['tier']==3)})")
    return cities


def write_cities_rs(cities: list[dict], path: Path):
    """Write src/geo_cities.rs from processed city list."""
    lines = [
        "// Auto-generated by scripts/generate_geodata.py — do not edit manually.",
        "// Source: Natural Earth ne_10m_populated_places_simple (public domain).",
        "",
        "#[derive(Debug, Clone, Copy)]",
        "pub struct CityEntry {",
        "    pub name: &'static str,",
        "    pub lat: f64,",
        "    pub lon: f64,",
        "    pub tier: u8,",
        "}",
        "",
        "pub const CITIES: &[CityEntry] = &[",
    ]

    for c in cities:
        name_escaped = rust_escape(c["name"])
        lines.append(
            f'    CityEntry {{ name: "{name_escaped}", '
            f'lat: {c["lat"]}_f64, lon: {c["lon"]}_f64, tier: {c["tier"]} }},'
        )

    lines.append("];")
    lines.append("")
    lines.append("/// Return cities whose coordinates fall within the given viewport bounds.")
    lines.append("/// `max_tier` controls detail level (1 = capitals only, 3 = all cities).")
    lines.append(
        "pub fn cities_in_view(lon_min: f64, lon_max: f64, lat_min: f64, lat_max: f64, "
        "max_tier: u8) -> Vec<&'static CityEntry> {"
    )
    lines.append("    CITIES")
    lines.append("        .iter()")
    lines.append("        .filter(|c| {")
    lines.append("            c.tier <= max_tier")
    lines.append("                && c.lon >= lon_min")
    lines.append("                && c.lon <= lon_max")
    lines.append("                && c.lat >= lat_min")
    lines.append("                && c.lat <= lat_max")
    lines.append("        })")
    lines.append("        .collect()")
    lines.append("}")
    lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"  Wrote {path}  ({len(cities)} cities)")


# ---------------------------------------------------------------------------
# Highway processing
# ---------------------------------------------------------------------------

def process_highways(geojson: dict) -> list[dict]:
    """Filter and simplify highways from Natural Earth roads dataset.

    Collects all coordinate segments per feature, simplifies each one,
    and emits one entry per feature (not per sub-segment).
    """
    highways = []
    for feat in geojson["features"]:
        props = feat["properties"]
        geom = feat["geometry"]

        road_type = props.get("type") or props.get("featurecla") or ""
        name = (props.get("name") or props.get("label") or
                props.get("name_en") or props.get("ne_part") or "")

        if road_type not in KEEP_ROAD_TYPES:
            continue

        # Extract coordinate list(s)
        if geom["type"] == "LineString":
            coord_lists = [geom["coordinates"]]
        elif geom["type"] == "MultiLineString":
            coord_lists = geom["coordinates"]
        else:
            continue

        # Process each sub-segment of this feature as its own highway entry
        for coords in coord_lists:
            if len(coords) < 2:
                continue

            # Simplify with Douglas-Peucker
            ls = LineString([(c[0], c[1]) for c in coords])
            simplified = ls.simplify(DP_TOLERANCE, preserve_topology=True)
            waypoints = list(simplified.coords)

            # Further cap if still too many points
            if len(waypoints) > MAX_WAYPOINTS_PER_ROAD:
                step = len(waypoints) / MAX_WAYPOINTS_PER_ROAD
                indices = [int(i * step) for i in range(MAX_WAYPOINTS_PER_ROAD)]
                if indices[-1] != len(waypoints) - 1:
                    indices.append(len(waypoints) - 1)
                waypoints = [waypoints[i] for i in indices]

            # Skip very short segments (< 3 points after simplification)
            if len(waypoints) < 3:
                continue

            waypoints = [(round(lon, 4), round(lat, 4)) for lon, lat in waypoints]

            highways.append({
                "name": name or f"Highway",
                "waypoints": waypoints,
            })

    # Cap total segments — keep longer ones (more waypoints = more prominent roads)
    highways.sort(key=lambda h: len(h["waypoints"]), reverse=True)
    MAX_SEGMENTS = 2000
    if len(highways) > MAX_SEGMENTS:
        highways = highways[:MAX_SEGMENTS]

    print(f"  Kept {len(highways)} highway segments")
    return highways


def write_highways_rs(highways: list[dict], path: Path):
    """Write src/geo_highways.rs from processed highway list."""
    lines = [
        "// Auto-generated by scripts/generate_geodata.py — do not edit manually.",
        "// Source: Natural Earth ne_10m_roads (public domain).",
        "",
        "#[derive(Debug, Clone, Copy)]",
        "#[allow(dead_code)]",
        "pub struct HighwaySegment {",
        "    pub name: &'static str,",
        "    pub waypoints: &'static [(f64, f64)],",
        "}",
        "",
    ]

    # Emit each waypoint array as a separate const to keep things tidy
    for i, hw in enumerate(highways):
        wps = hw["waypoints"]
        wp_strs = [f"({lon}_f64, {lat}_f64)" for lon, lat in wps]
        lines.append(
            f"const HW_{i}_WPS: &[(f64, f64)] = &[{', '.join(wp_strs)}];"
        )

    lines.append("")
    lines.append("pub const HIGHWAYS: &[HighwaySegment] = &[")

    for i, hw in enumerate(highways):
        name_escaped = rust_escape(hw["name"])
        lines.append(
            f'    HighwaySegment {{ name: "{name_escaped}", waypoints: HW_{i}_WPS }},'
        )

    lines.append("];")
    lines.append("")
    lines.append("/// Return highway segments that overlap the given viewport bounds.")
    lines.append(
        "pub fn highways_in_view(lon_min: f64, lon_max: f64, lat_min: f64, lat_max: f64"
        ") -> Vec<&'static HighwaySegment> {"
    )
    lines.append("    HIGHWAYS")
    lines.append("        .iter()")
    lines.append("        .filter(|h| {")
    lines.append("            h.waypoints.iter().any(|&(lon, lat)| {")
    lines.append("                lon >= lon_min && lon <= lon_max && lat >= lat_min && lat <= lat_max")
    lines.append("            })")
    lines.append("        })")
    lines.append("        .collect()")
    lines.append("}")
    lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"  Wrote {path}  ({len(highways)} highway segments)")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("=== ipmog geodata generator ===\n")

    print("[1/4] Downloading cities ...")
    cities_geojson = download_and_extract_geojson(CITIES_URL, "cities")

    print("[2/4] Processing cities ...")
    cities = process_cities(cities_geojson)
    write_cities_rs(cities, SRC_DIR / "geo_cities.rs")

    print("[3/4] Downloading roads ...")
    roads_geojson = download_and_extract_geojson(ROADS_URL, "roads")

    print("[4/4] Processing highways ...")
    highways = process_highways(roads_geojson)
    write_highways_rs(highways, SRC_DIR / "geo_highways.rs")

    print("\nDone! Generated Rust data files in src/.")


if __name__ == "__main__":
    main()
