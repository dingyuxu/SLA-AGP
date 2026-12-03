#!/usr/bin/env python3
"""Load the staging files into BigQuery, build the demo tables, and check them.

Uses the bq CLI with the active gcloud account, in the project named by PROJECT_ID.
Everything lives in one BigQuery location (BQ_LOCATION, default asia-southeast1).
The checks at the end re-derive in BigQuery (ST_CONTAINS, ST_DISTANCE, ST_AREA) what the
Python steps computed, so a mistake in either implementation shows up as a mismatch.

Usage: PROJECT_ID=<project id> python3 pipeline/06_load_bigquery.py
"""
import json
import subprocess
import sys

import config

DATASETS = {
    "igp_staging": "Demo staging loads (raw newline-delimited JSON). Safe to delete after the build.",
    "igp_core": "SLA IGP demo: public reference data for Queenstown (data.gov.sg).",
    "igp_derived": "SLA IGP demo: walking network (OpenStreetMap) and walking-distance matrix.",
    "igp_agency": "SLA IGP demo: SYNTHETIC block-level demographics standing in for agency data.",
    "igp_mock": "SLA IGP demo: MOCK data standing in for Google Maps Platform sources (place opening hours, Roads Management Insights travel times). Not real.",
}

AGE = "age_0_19:INTEGER,age_20_39:INTEGER,age_40_59:INTEGER,age_60_64:INTEGER,age_65_74:INTEGER,age_75_plus:INTEGER"
SCHEMAS = {
    "subzones": "subzone_code:STRING,subzone_name:STRING,planning_area:STRING,is_subregion:BOOLEAN,source_area_m2:FLOAT,geojson:STRING",
    "blocks": "block_id:STRING,blk_no:STRING,street:STRING,address:STRING,postal_code:STRING,subzone_name:STRING,is_subregion:BOOLEAN,"
              "residential:BOOLEAN,year_completed:INTEGER,max_floor_lvl:INTEGER,total_dwelling_units:INTEGER,units_rental_1_2_room:INTEGER,"
              "units_rental_other:INTEGER,units_sold_studio:INTEGER,units_sold_1_2_room:INTEGER,units_sold_3_room:INTEGER,units_sold_4_room:INTEGER,"
              "units_sold_5_room_exec:INTEGER,lon:FLOAT,lat:FLOAT,geojson:STRING",
    "facilities": "facility_id:STRING,layer:STRING,name:STRING,address:STRING,building:STRING,postal_code:STRING,phone:STRING,website:STRING,"
                  "subzone_name:STRING,is_subregion:BOOLEAN,lon:FLOAT,lat:FLOAT,source_dataset:STRING,source_last_updated:DATE",
    # Google Maps place IDs only (pipeline/05c_match_google_places.py); no other Google content is stored.
    "facility_places": "facility_id:STRING,google_place_id:STRING,match_method:STRING,matched_on:DATE",
    "centres": "centre_id:STRING,subregion:STRING,name:STRING,address:STRING,postal_code:STRING,source_layer:STRING,source_facility_id:STRING,"
               "is_stand_in:BOOLEAN,assignment_basis:STRING,lon:FLOAT,lat:FLOAT",
    "census_age": f"subregion:STRING,residents_total:INTEGER,{AGE}",
    "census_hdb": "subregion:STRING,residents_total:INTEGER,residents_hdb:INTEGER,residents_hdb_1_2_room:INTEGER",
    "census_sex": f"subregion:STRING,sex:STRING,residents_total:INTEGER,{AGE}",
    "walk_nodes": "node_id:INTEGER,lon:FLOAT,lat:FLOAT",
    "walk_edges": "u:INTEGER,v:INTEGER,length_m:FLOAT,highway:STRING,osm_way_id:INTEGER",
    "block_access": "block_id:STRING,node_id:INTEGER,snap_m:FLOAT",
    "centre_access": "centre_id:STRING,node_id:INTEGER,snap_m:FLOAT",
    "walk_matrix": "block_id:STRING,centre_id:STRING,walk_m:FLOAT,straight_m:FLOAT",
    "network_meta": "source:STRING,osm_base_timestamp:TIMESTAMP,nodes:INTEGER,edges:INTEGER,length_km:FLOAT,densify_max_m:FLOAT,"
                    "block_access_margin_m:FLOAT,point_access_radius_m:FLOAT",
    "block_demographics": f"block_id:STRING,subregion:STRING,residents_total:INTEGER,{AGE},seniors_65_plus:INTEGER,seniors_living_alone:INTEGER,"
                          "residents_female:INTEGER,residents_male:INTEGER,seniors_65_plus_female:INTEGER,seniors_65_plus_male:INTEGER,"
                          "seniors_living_alone_female:INTEGER,seniors_living_alone_male:INTEGER,"
                          "seniors_mobility_limited:INTEGER,seniors_dementia:INTEGER,seniors_low_income:INTEGER,seniors_not_enrolled:INTEGER,"
                          "households_total:INTEGER,households_rental:INTEGER,households_with_children:INTEGER,is_synthetic:BOOLEAN,model_version:STRING",
    # MOCK data from pipeline/05b_mock_maps_data.py
    "mock_facility_hours": "facility_id:STRING,layer:STRING,day_of_week:INTEGER,day_name:STRING,is_open:BOOLEAN,open_time:TIME,close_time:TIME,"
                           "is_mock:BOOLEAN,model_version:STRING",
    "mock_transport_routes": "selected_route_id:STRING,display_name:STRING,origin_centre_id:STRING,origin_subregion:STRING,origin_name:STRING,"
                             "destination_id:STRING,destination_name:STRING,destination_lon:FLOAT,destination_lat:FLOAT,distance_m:FLOAT,straight_m:FLOAT,"
                             "static_duration_in_seconds:FLOAT,geojson:STRING,is_mock:BOOLEAN,model_version:STRING",
    "mock_travel_time": "selected_route_id:STRING,display_name:STRING,record_time:TIMESTAMP,duration_in_seconds:FLOAT,"
                        "static_duration_in_seconds:FLOAT,is_mock:BOOLEAN",
}

# Each check returns one row: name, ok, detail.
CHECKS = """
SELECT 'subzones: 15 polygons, area within 1% of the source figure' AS name,
       COUNT(*) = 15 AND MAX(ABS(ST_AREA(geom) - source_area_m2) / source_area_m2) < 0.01 AS ok,
       FORMAT('%d rows, max area difference %.3f%%', COUNT(*), 100 * MAX(ABS(ST_AREA(geom) - source_area_m2) / source_area_m2)) AS detail
FROM igp_core.subzones
UNION ALL
SELECT 'blocks: BigQuery ST_CONTAINS agrees with the Python sub-region assignment',
       COUNT(*) = 341 AND COUNTIF(s.subzone_name IS NULL OR s.subzone_name != b.subzone_name) = 0,
       FORMAT('%d blocks, %d disagreements', COUNT(*), COUNTIF(s.subzone_name IS NULL OR s.subzone_name != b.subzone_name))
FROM igp_core.blocks b LEFT JOIN igp_core.subzones s ON ST_CONTAINS(s.geom, b.centroid)
UNION ALL
SELECT 'blocks: footprints are valid polygons of plausible size',
       COUNTIF(ST_AREA(footprint) NOT BETWEEN 50 AND 20000) = 0,
       FORMAT('area min %.0f m2, max %.0f m2', MIN(ST_AREA(footprint)), MAX(ST_AREA(footprint)))
FROM igp_core.blocks
UNION ALL
SELECT 'facilities: BigQuery ST_CONTAINS agrees with the Python sub-region assignment',
       COUNTIF(s.subzone_name IS NULL OR s.subzone_name != f.subzone_name) = 0,
       FORMAT('%d facilities, %d disagreements', COUNT(*), COUNTIF(s.subzone_name IS NULL OR s.subzone_name != f.subzone_name))
FROM igp_core.facilities f LEFT JOIN igp_core.subzones s ON ST_CONTAINS(s.geom, f.geom)
UNION ALL
SELECT 'facility_places: at most one Google Maps place per facility, every facility known',
       COUNT(*) = COUNT(DISTINCT p.facility_id) AND COUNTIF(f.facility_id IS NULL) = 0 AND COUNTIF(p.google_place_id IS NULL OR p.google_place_id = '') = 0,
       FORMAT('%d of %d facilities have a place ID', COUNT(*), (SELECT COUNT(*) FROM igp_core.facilities))
FROM igp_core.facility_places p LEFT JOIN igp_core.facilities f USING (facility_id)
UNION ALL
SELECT 'centres: one per sub-region, each inside its own sub-region',
       COUNT(*) = 7 AND COUNTIF(NOT ST_CONTAINS(s.geom, c.geom)) = 0,
       FORMAT('%d centres, %d stand-ins', COUNT(*), COUNTIF(c.is_stand_in))
FROM igp_core.centres c JOIN igp_core.subzones s ON s.subzone_name = c.subregion
UNION ALL
SELECT 'walk_edges: Python edge lengths match BigQuery ST_DISTANCE',
       MAX(ABS(e.length_m - ST_DISTANCE(ST_GEOGPOINT(a.lon, a.lat), ST_GEOGPOINT(b.lon, b.lat)))) < 0.05,
       FORMAT('%d edges, %.1f km, max difference %.3f m', COUNT(*), SUM(e.length_m) / 1000,
              MAX(ABS(e.length_m - ST_DISTANCE(ST_GEOGPOINT(a.lon, a.lat), ST_GEOGPOINT(b.lon, b.lat)))))
FROM igp_derived.walk_edges e
JOIN igp_derived.walk_nodes a ON a.node_id = e.u
JOIN igp_derived.walk_nodes b ON b.node_id = e.v
UNION ALL
SELECT 'walk_matrix: every residential block has a distance to all 7 centres, never shorter than the straight line',
       COUNT(*) = 242 * 7 AND COUNT(DISTINCT block_id) = 242 AND MIN(walk_m - straight_m) > -2,
       FORMAT('%d pairs, %d blocks, min(walk - straight) %.1f m', COUNT(*), COUNT(DISTINCT block_id), MIN(walk_m - straight_m))
FROM igp_derived.walk_matrix
UNION ALL
SELECT 'walk_matrix: straight_m matches BigQuery ST_DISTANCE from centre to footprint',
       MAX(ABS(m.straight_m - ST_DISTANCE(c.geom, b.footprint))) < 1.0,
       FORMAT('max difference %.2f m', MAX(ABS(m.straight_m - ST_DISTANCE(c.geom, b.footprint))))
FROM igp_derived.walk_matrix m
JOIN igp_core.blocks b USING (block_id)
JOIN igp_core.centres c USING (centre_id)
UNION ALL
SELECT 'block_demographics: block totals sum to the Census 2020 HDB residents of each sub-region',
       COUNTIF(d.residents != h.residents_hdb) = 0,
       FORMAT('%d sub-regions, %d residents, %d seniors living alone', COUNT(*), SUM(d.residents), SUM(d.alone))
FROM (SELECT subregion, SUM(residents_total) AS residents, SUM(seniors_living_alone) AS alone
      FROM igp_agency.block_demographics GROUP BY subregion) d
JOIN igp_core.census_hdb h USING (subregion)
UNION ALL
SELECT 'block_demographics: women and men add up to the totals in every block',
       COUNTIF(residents_female + residents_male != residents_total OR seniors_65_plus_female + seniors_65_plus_male != seniors_65_plus
               OR seniors_living_alone_female + seniors_living_alone_male != seniors_living_alone
               OR seniors_living_alone_female > seniors_65_plus_female OR seniors_living_alone_male > seniors_65_plus_male) = 0,
       FORMAT('%d blocks, %d women, %d men', COUNT(*), SUM(residents_female), SUM(residents_male))
FROM igp_agency.block_demographics
UNION ALL
SELECT 'block_demographics: profile groups never exceed the seniors or households they are part of',
       COUNTIF(GREATEST(seniors_mobility_limited, seniors_dementia, seniors_low_income, seniors_not_enrolled) > seniors_65_plus
               OR LEAST(seniors_mobility_limited, seniors_dementia, seniors_low_income, seniors_not_enrolled, households_rental, households_with_children) < 0
               OR households_rental > households_total OR households_with_children > households_total
               OR households_total > residents_total OR households_total < seniors_living_alone) = 0,
       FORMAT('%d households; seniors: %d limited mobility, %d dementia, %d on assistance, %d not enrolled', SUM(households_total),
              SUM(seniors_mobility_limited), SUM(seniors_dementia), SUM(seniors_low_income), SUM(seniors_not_enrolled))
FROM igp_agency.block_demographics
UNION ALL
SELECT 'block_demographics: share of women per sub-region is within 1 point of Census 2020',
       MAX(ABS(d.women / d.residents - c.women / c.residents)) < 0.01,
       FORMAT('largest difference %.2f points', 100 * MAX(ABS(d.women / d.residents - c.women / c.residents)))
FROM (SELECT subregion, SUM(residents_female) AS women, SUM(residents_total) AS residents FROM igp_agency.block_demographics GROUP BY subregion) d
JOIN (SELECT subregion, SUM(IF(sex = 'female', residents_total, 0)) AS women, SUM(residents_total) AS residents FROM igp_core.census_sex GROUP BY subregion) c USING (subregion)
UNION ALL
SELECT 'census_sex: women plus men equal the Census total of each sub-region (figures are rounded to 10 at source)',
       MAX(ABS(s.residents - a.residents_total)) <= 20,
       FORMAT('%d sub-regions, largest difference %d', COUNT(*), MAX(ABS(s.residents - a.residents_total)))
FROM (SELECT subregion, SUM(residents_total) AS residents FROM igp_core.census_sex GROUP BY subregion) s
JOIN igp_core.census_age a USING (subregion)
UNION ALL
SELECT 'mock facility_hours: seven days for every facility, closing after opening',
       COUNT(*) = 7 * (SELECT COUNT(*) FROM igp_core.facilities) AND COUNT(DISTINCT h.facility_id) = (SELECT COUNT(*) FROM igp_core.facilities)
         AND COUNTIF(f.facility_id IS NULL) = 0 AND COUNTIF(h.is_open AND h.close_time <= h.open_time) = 0 AND COUNTIF(NOT h.is_mock) = 0,
       FORMAT('%d rows, %d facilities, %d open days', COUNT(*), COUNT(DISTINCT h.facility_id), COUNTIF(h.is_open))
FROM igp_mock.facility_hours h LEFT JOIN igp_core.facilities f USING (facility_id)
UNION ALL
SELECT 'mock transport_routes: 14 routes, each longer than the straight line, starting at its centre',
       COUNT(*) = 14 AND COUNTIF(r.distance_m < r.straight_m) = 0 AND MAX(ST_DISTANCE(ST_STARTPOINT(r.route_geometry), c.geom)) < 1
         AND MAX(ABS(ST_LENGTH(r.route_geometry) - r.distance_m)) < 5,
       FORMAT('%d routes, %.1f to %.1f km, line length within %.1f m of distance_m', COUNT(*), MIN(r.distance_m) / 1000, MAX(r.distance_m) / 1000,
              MAX(ABS(ST_LENGTH(r.route_geometry) - r.distance_m)))
FROM igp_mock.transport_routes r JOIN igp_core.centres c ON c.centre_id = r.origin_centre_id
UNION ALL
SELECT 'mock historical_travel_time: 14 routes x 28 days x 17 hours, never faster than free-flow',
       COUNT(*) = 14 * 28 * 17 AND COUNT(DISTINCT selected_route_id) = 14 AND COUNTIF(duration_in_seconds < static_duration_in_seconds) = 0
         AND MIN(EXTRACT(HOUR FROM record_time AT TIME ZONE 'Asia/Singapore')) = 6 AND MAX(EXTRACT(HOUR FROM record_time AT TIME ZONE 'Asia/Singapore')) = 22,
       FORMAT('%d rows, %s to %s', COUNT(*), CAST(MIN(DATE(record_time, 'Asia/Singapore')) AS STRING), CAST(MAX(DATE(record_time, 'Asia/Singapore')) AS STRING))
FROM igp_mock.historical_travel_time
ORDER BY name
"""


def bq(*args, stdin=None, capture=False):
    cmd = ["bq", f"--project_id={config.PROJECT_ID}", f"--location={config.BQ_LOCATION}", *args]
    r = subprocess.run(cmd, input=stdin, text=True, capture_output=True)
    if r.returncode != 0:
        sys.exit(f"FAILED: {' '.join(cmd[:6])} ...\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")
    return r.stdout if capture else None


# Staging files that may be absent. facility_places is written by 05c_match_google_places.py, which is
# only needed for the Google basemap; without it the table is created empty.
OPTIONAL = {"facility_places"}
SQL_TYPES = {"STRING": "STRING", "INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL", "DATE": "DATE", "TIME": "TIME", "TIMESTAMP": "TIMESTAMP"}


def empty_table_sql(table, schema):
    """CREATE statement for an empty staging table with the columns of a bq schema string ("a:STRING,b:DATE")."""
    columns = ", ".join(f"{name} {SQL_TYPES[kind]}" for name, kind in (c.split(":") for c in schema.split(",")))
    return f"CREATE OR REPLACE TABLE igp_staging.{table} ({columns})"


def main():
    config.require_project()
    missing = [t for t in SCHEMAS if t not in OPTIONAL and not (config.BUILD / f"{t}.ndjson").exists()]
    if missing:
        sys.exit(f"missing staging files in {config.BUILD}: {', '.join(missing)}. Run pipeline steps 01 to 05b first.")
    for name, description in DATASETS.items():
        bq("mk", "--force", "--dataset", f"--description={description}", "--label=app:sla-igp-demo", f"{config.PROJECT_ID}:{name}")
    print(f"datasets ready: {', '.join(DATASETS)} ({config.BQ_LOCATION})")

    for table, schema in SCHEMAS.items():
        path = config.BUILD / f"{table}.ndjson"
        if not path.exists():   # an optional table (checked above): create it empty
            bq("query", "--use_legacy_sql=false", "--format=none", stdin=empty_table_sql(table, schema))
            print(f"created igp_staging.{table:19s} empty ({path.name} not present)")
            continue
        bq("load", "--replace", "--source_format=NEWLINE_DELIMITED_JSON", f"igp_staging.{table}", str(path), schema)
        rows = sum(1 for _ in open(path, encoding="utf-8"))
        print(f"loaded igp_staging.{table:20s} {rows:7,d} rows")

    bq("query", "--use_legacy_sql=false", "--format=none", stdin=(config.ROOT / "pipeline" / "sql" / "build_tables.sql").read_text())
    print("built igp_core, igp_derived, igp_agency, igp_mock tables")

    raw = bq("query", "--use_legacy_sql=false", "--format=json", "--max_rows=100", stdin=CHECKS, capture=True)
    results = json.loads(raw[raw.index("["):])
    failed = 0
    for r in results:
        ok = str(r["ok"]).lower() == "true"
        failed += not ok
        print(f"  [{'ok' if ok else 'FAIL'}] {r['name']}\n         {r['detail']}")
    if failed:
        sys.exit(f"{failed} check(s) failed")
    print(f"all {len(results)} checks passed")


if __name__ == "__main__":
    main()
