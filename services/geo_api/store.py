"""In-memory copy of the demo data, loaded once from BigQuery.

The data set is small (7 sub-regions, 242 residential blocks, a 76k-node walking network), so
the service keeps it in memory and answers catchment queries without a round trip per request.

This service's identity is the only one allowed to read igp_agency (block-level demographics).

igp_mock holds MOCK opening hours and road travel times (pipeline/05b_mock_maps_data.py). They
stand in for Google Maps Platform sources and are labelled as mock wherever they are returned.
"""
import json
import logging
import os
import threading
import time

from google.cloud import bigquery

import walknet

log = logging.getLogger("geo_api.store")

AGE_BANDS = ["age_0_19", "age_20_39", "age_40_59", "age_60_64", "age_65_74", "age_75_plus"]
# (total, women, men): each total is also held split by sex.
SEX_SPLITS = [("residents_total", "residents_female", "residents_male"),
              ("seniors_65_plus", "seniors_65_plus_female", "seniors_65_plus_male"),
              ("seniors_living_alone", "seniors_living_alone_female", "seniors_living_alone_male")]
# (group, the total it is part of): profile of seniors and households.
SUBGROUPS = [("seniors_mobility_limited", "seniors_65_plus"), ("seniors_dementia", "seniors_65_plus"),
             ("seniors_low_income", "seniors_65_plus"), ("seniors_not_enrolled", "seniors_65_plus"),
             ("households_rental", "households_total"), ("households_with_children", "households_total")]
COUNT_FIELDS = ["residents_total", *AGE_BANDS, "seniors_65_plus", "seniors_living_alone",
                *[f for _, female, male in SEX_SPLITS for f in (female, male)],
                "households_total", *[group for group, _ in SUBGROUPS]]


def dev_credentials():
    """Local development only: a short-lived user token instead of the service account.

    On Cloud Run the variable is unset and the service runs as its own service account.
    Locally:  export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=...)
    """
    token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
    if not token:
        return None
    from google.oauth2.credentials import Credentials
    return Credentials(token=token)


class Store:
    def __init__(self, project, location):
        self.project = project
        self.location = location
        self._lock = threading.Lock()
        self._loaded = False
        self.client = None

    # ------------------------------------------------------------------ loading
    def ensure_loaded(self):
        if self._loaded:
            return
        with self._lock:
            if not self._loaded:
                self._load()
                self._loaded = True

    def _rows(self, sql):
        return [dict(r) for r in self.client.query(sql).result(page_size=20000)]

    def _load(self):
        t0 = time.time()
        self.client = bigquery.Client(project=self.project, location=self.location, credentials=dev_credentials())

        self.subregions = self._rows("""
            SELECT s.subzone_name AS name, s.subzone_code AS code, ST_ASGEOJSON(s.geom) AS geojson,
                   a.residents_total AS census_residents, h.residents_hdb AS census_residents_hdb,
                   a.age_65_74 + a.age_75_plus AS census_residents_65_plus
            FROM igp_core.subzones s
            JOIN igp_core.census_age a ON a.subregion = s.subzone_name
            JOIN igp_core.census_hdb h ON h.subregion = s.subzone_name
            WHERE s.is_subregion ORDER BY name""")
        self.blocks = {r["block_id"]: r for r in self._rows("""
            SELECT block_id, address, postal_code, subzone_name AS subregion, year_completed, max_floor_lvl,
                   total_dwelling_units, units_rental_1_2_room, units_sold_studio, lon, lat,
                   ST_ASGEOJSON(footprint) AS geojson
            FROM igp_core.blocks WHERE residential AND is_subregion ORDER BY block_id""")}
        self.facilities = self._rows("""
            SELECT f.facility_id, f.layer, f.name, f.address, f.building, f.postal_code, f.phone, f.website,
                   f.subzone_name AS subzone, f.is_subregion, f.lon, f.lat, f.source_dataset, f.source_last_updated,
                   p.google_place_id   -- an ID only; the portal fetches opening hours live from Google Maps
            FROM igp_core.facilities f LEFT JOIN igp_core.facility_places p USING (facility_id)
            ORDER BY f.layer, f.name""")
        self.centres = {r["centre_id"]: r for r in self._rows("""
            SELECT c.centre_id, c.subregion, c.name, c.address, c.postal_code, c.source_layer, c.source_facility_id, c.is_stand_in,
                   c.assignment_basis, c.lon, c.lat,
                   p.google_place_id   -- the place of the facility the centre was taken from (an ID only)
            FROM igp_core.centres c LEFT JOIN igp_core.facility_places p ON p.facility_id = c.source_facility_id
            ORDER BY c.subregion""")}
        self.centre_of = {c["subregion"]: c["centre_id"] for c in self.centres.values()}

        # SYNTHETIC agency data. Never returned row by row; recipes return aggregates only.
        self.demographics = {r["block_id"]: r for r in self._rows(
            f"SELECT block_id, {', '.join(COUNT_FIELDS)} FROM igp_agency.block_demographics")}

        # MOCK opening hours: {facility_id: {day_of_week (1 = Monday): (open, close) in minutes after midnight}}
        self.hours = {}
        for r in self._rows("""
            SELECT facility_id, day_of_week,
                   EXTRACT(HOUR FROM open_time) * 60 + EXTRACT(MINUTE FROM open_time) AS open_min,
                   EXTRACT(HOUR FROM close_time) * 60 + EXTRACT(MINUTE FROM close_time) AS close_min
            FROM igp_mock.facility_hours WHERE is_open"""):
            self.hours.setdefault(r["facility_id"], {})[r["day_of_week"]] = (r["open_min"], r["close_min"])

        # Transport routes (line from OpenStreetMap roads) and their MOCK hourly travel times.
        self.routes = self._rows("""
            SELECT selected_route_id, display_name, origin_centre_id, origin_subregion, origin_name,
                   destination_id, destination_name, destination_lon, destination_lat, distance_m,
                   static_duration_in_seconds, ST_ASGEOJSON(route_geometry) AS geojson
            FROM igp_mock.transport_routes ORDER BY origin_subregion, destination_id""")
        self.travel = {}   # {route id: [(is_weekend, local hour, seconds)]}
        for r in self._rows("""
            SELECT selected_route_id,
                   EXTRACT(DAYOFWEEK FROM record_time AT TIME ZONE 'Asia/Singapore') IN (1, 7) AS is_weekend,
                   EXTRACT(HOUR FROM record_time AT TIME ZONE 'Asia/Singapore') AS hour,
                   duration_in_seconds
            FROM igp_mock.historical_travel_time"""):
            self.travel.setdefault(r["selected_route_id"], []).append((r["is_weekend"], r["hour"], r["duration_in_seconds"]))

        self.matrix = {}
        for r in self._rows("SELECT block_id, centre_id, walk_m FROM igp_derived.walk_matrix"):
            self.matrix.setdefault(r["block_id"], {})[r["centre_id"]] = r["walk_m"]

        nodes = self._rows("SELECT node_id, lon, lat FROM igp_derived.walk_nodes")
        edges = self._rows("SELECT u, v, length_m FROM igp_derived.walk_edges")
        self.graph = walknet.WalkGraph(((n["node_id"], n["lon"], n["lat"]) for n in nodes),
                                       ((e["u"], e["v"], e["length_m"]) for e in edges))
        self.block_access = {}
        for r in self._rows("SELECT block_id, node_id, snap_m FROM igp_derived.block_access"):
            self.block_access.setdefault(r["block_id"], []).append((r["node_id"], r["snap_m"]))

        lons = [b["lon"] for b in self.blocks.values()]
        lats = [b["lat"] for b in self.blocks.values()]
        # Study area: the residential blocks' extent plus roughly 500 m.
        self.bounds = (min(lons) - 0.005, min(lats) - 0.005, max(lons) + 0.005, max(lats) + 0.005)

        self.catalog = self._rows("SELECT table_name, title, kind, description, source, agent_readable FROM igp_core.layer_catalog ORDER BY table_name")
        self.network_meta = self._rows("SELECT * FROM igp_derived.network_meta")[0]

        for name in ("demographics", "matrix", "block_access"):
            missing = set(self.blocks) - set(getattr(self, name))
            if missing:
                raise RuntimeError(f"{name} is missing {len(missing)} blocks, e.g. {sorted(missing)[:3]}")
        no_hours = [f["facility_id"] for f in self.facilities if f["facility_id"] not in self.hours]
        no_times = [r["selected_route_id"] for r in self.routes if r["selected_route_id"] not in self.travel]
        if no_hours or no_times or not self.routes:
            raise RuntimeError(f"mock data incomplete: {len(no_hours)} facilities without hours, {len(no_times)} routes without travel times, {len(self.routes)} routes")
        log.info("loaded %d sub-regions, %d blocks, %d facilities, %d centres, %d routes, graph %d nodes / %d edges in %.1fs",
                 len(self.subregions), len(self.blocks), len(self.facilities), len(self.centres), len(self.routes),
                 len(self.graph.adj), self.graph.edge_count, time.time() - t0)

    # ------------------------------------------------------------------ layers as GeoJSON
    @staticmethod
    def _feature(geometry, properties):
        return {"type": "Feature", "geometry": geometry, "properties": properties}

    def subregions_geojson(self):
        feats = []
        for s in self.subregions:
            centre = self.centres[self.centre_of[s["name"]]]
            props = {k: s[k] for k in ("name", "code", "census_residents", "census_residents_hdb", "census_residents_65_plus")}
            props.update({
                "residential_blocks": sum(1 for b in self.blocks.values() if b["subregion"] == s["name"]),
                "centre_id": centre["centre_id"],
                "centre_name": centre["name"],
                "centre_is_stand_in": centre["is_stand_in"],
            })
            feats.append(self._feature(json.loads(s["geojson"]), props))
        return {"type": "FeatureCollection", "features": feats}

    def blocks_geojson(self):
        feats = []
        for b in self.blocks.values():
            props = {k: b[k] for k in ("block_id", "address", "postal_code", "subregion", "year_completed",
                                       "max_floor_lvl", "total_dwelling_units", "units_rental_1_2_room", "units_sold_studio")}
            feats.append(self._feature(json.loads(b["geojson"]), props))
        return {"type": "FeatureCollection", "features": feats}

    def facilities_geojson(self, layer=None):
        feats = []
        for f in self.facilities:
            if layer and f["layer"] != layer:
                continue
            props = {k: (str(v) if k == "source_last_updated" and v is not None else v) for k, v in f.items() if k not in ("lon", "lat")}
            feats.append(self._feature({"type": "Point", "coordinates": [f["lon"], f["lat"]]}, props))
        return {"type": "FeatureCollection", "features": feats}

    def centres_geojson(self):
        return {"type": "FeatureCollection", "features": [
            self._feature({"type": "Point", "coordinates": [c["lon"], c["lat"]]}, {k: v for k, v in c.items() if k not in ("lon", "lat")})
            for c in self.centres.values()]}
