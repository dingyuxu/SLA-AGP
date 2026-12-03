"""Shared settings for the data pipeline (standard library only)."""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
BUILD = ROOT / "data" / "build"

PROJECT_ID = "dingyuxu-geospatial"
BQ_LOCATION = "asia-southeast1"

PLANNING_AREA = "QUEENSTOWN"

# The demo's sub-regions are the URA Master Plan 2019 subzones of Queenstown that contain HDB
# blocks. The proposal lists eight sub-regions; seven of them are URA subzones. The eighth,
# "Dawson", is not a URA subzone (the Dawson estate lies inside MARGARET DRIVE), so there is no
# public boundary for it and the demo works with seven.
SUBREGIONS = [
    "COMMONWEALTH",
    "DOVER",
    "GHIM MOH",
    "HOLLAND DRIVE",
    "MARGARET DRIVE",
    "MEI CHIN",
    "TANGLIN HALT",
]

# Walking network: OpenStreetMap ways fetched for the sub-regions' bounding box plus this margin,
# so that routes may leave a sub-region and come back.
OSM_MARGIN_DEG = 0.004  # about 440 m
OVERPASS_URLS = [
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]

# highway=* values a pedestrian can use. Expressways and their ramps are left out.
WALKABLE_HIGHWAYS = {
    "footway", "path", "pedestrian", "steps", "living_street", "residential", "service",
    "unclassified", "tertiary", "tertiary_link", "secondary", "secondary_link",
    "primary", "primary_link", "cycleway", "track", "corridor", "bridleway",
}

# Long edges are split so that snapping a point to its nearest network node is accurate.
DENSIFY_MAX_M = 15.0

# How buildings and points connect to the network. HDB blocks have open ground floors (void
# decks), so residents can leave in any direction: a block is linked to every network node
# within this many metres of its footprint. Linking only the single nearest node produced
# detours of up to 6x between neighbouring blocks where OSM has no inter-block footpaths.
BLOCK_ACCESS_MARGIN_M = 20.0
# A point location (centre, candidate site) is linked to every node within this radius.
POINT_ACCESS_RADIUS_M = 40.0

# Deterministic synthetic demographics (see pipeline/04_synth_demographics.py).
SYNTH_SEED = 20261123
