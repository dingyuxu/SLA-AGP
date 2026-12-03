-- Build the demo's BigQuery tables from the staging loads.
-- Run by pipeline/06_load_bigquery.py as one script. Location: asia-southeast1.
--
-- igp_core    public reference data (URA, HDB, MOH, MSF, PA, NParks, SingStat via data.gov.sg)
-- igp_derived walking network (OpenStreetMap) and the block-to-centre walking matrix
-- igp_agency  SYNTHETIC block-level demographics, standing in for agency data. Only the
--             Geo Analytics API's service account can read it; the agent's cannot.
-- igp_mock    MOCK opening hours and road travel times, standing in for Google Maps Platform
--             sources the demo does not have. Not real. Readable by both services.

-- ---------------------------------------------------------------------------- igp_core
CREATE OR REPLACE TABLE igp_core.subzones
OPTIONS (description = 'Queenstown subzones, URA Master Plan 2019 (data.gov.sg). is_subregion marks the seven subzones with HDB blocks that the demo analyses.')
AS
SELECT
  subzone_code,
  subzone_name,
  planning_area,
  is_subregion,
  source_area_m2,
  ST_GEOGFROMGEOJSON(geojson, make_valid => TRUE) AS geom
FROM igp_staging.subzones;

CREATE OR REPLACE TABLE igp_core.blocks
CLUSTER BY subzone_name
OPTIONS (description = 'HDB blocks in Queenstown: HDB Existing Building footprints joined to HDB Property Information (data.gov.sg). No resident data.')
AS
SELECT
  * EXCEPT (geojson, lon, lat),
  lon,
  lat,
  ST_GEOGPOINT(lon, lat) AS centroid,
  ST_GEOGFROMGEOJSON(geojson, make_valid => TRUE) AS footprint
FROM igp_staging.blocks;

CREATE OR REPLACE TABLE igp_core.facilities
CLUSTER BY layer
OPTIONS (description = 'Community touchpoints in Queenstown from six public layers on data.gov.sg: eldercare, clinic, family_service, social_service_agency, community_club, community_garden.')
AS
SELECT *, ST_GEOGPOINT(lon, lat) AS geom
FROM igp_staging.facilities;

CREATE OR REPLACE TABLE igp_core.facility_places
OPTIONS (description = 'Google Maps place ID matched to a facility of the public register. Place IDs only: the Google Maps Platform terms do not allow other Places content (names, opening hours) to be stored. The portal uses the ID to fetch opening hours live.')
AS SELECT * FROM igp_staging.facility_places;

CREATE OR REPLACE TABLE igp_core.centres
OPTIONS (description = 'One assigned eldercare centre per sub-region. DEMO ASSUMPTION: derived from public layers, not an official assignment. is_stand_in = TRUE where the public eldercare layer has no service in the sub-region.')
AS
SELECT *, ST_GEOGPOINT(lon, lat) AS geom
FROM igp_staging.centres;

CREATE OR REPLACE TABLE igp_core.census_age
OPTIONS (description = 'Census of Population 2020 (SingStat): residents by sub-region and age band. Source figures are rounded to the nearest 10.')
AS SELECT * FROM igp_staging.census_age;

CREATE OR REPLACE TABLE igp_core.census_hdb
OPTIONS (description = 'Census of Population 2020 (SingStat): residents living in HDB flats by sub-region.')
AS SELECT * FROM igp_staging.census_hdb;

CREATE OR REPLACE TABLE igp_core.census_sex
OPTIONS (description = 'Census of Population 2020 (SingStat): residents by sub-region, sex (female, male) and age band. All dwelling types. Source figures are rounded to the nearest 10.')
AS SELECT * FROM igp_staging.census_sex;

-- ------------------------------------------------------------------------- igp_derived
CREATE OR REPLACE TABLE igp_derived.walk_nodes
OPTIONS (description = 'Walking network nodes. Source: OpenStreetMap (ODbL), a stand-in for SLA OneMap routing.')
AS SELECT node_id, lon, lat FROM igp_staging.walk_nodes;

CREATE OR REPLACE TABLE igp_derived.walk_edges
OPTIONS (description = 'Walking network edges (undirected), length in metres. Source: OpenStreetMap (ODbL).')
AS SELECT u, v, length_m, highway, osm_way_id FROM igp_staging.walk_edges;

CREATE OR REPLACE TABLE igp_derived.block_access
OPTIONS (description = 'Network nodes within 20 m of each residential block footprint; snap_m is the distance from the building to the node.')
AS SELECT * FROM igp_staging.block_access;

CREATE OR REPLACE TABLE igp_derived.centre_access
OPTIONS (description = 'Network nodes within 40 m of each centre; snap_m is the distance from the centre to the node.')
AS SELECT * FROM igp_staging.centre_access;

CREATE OR REPLACE TABLE igp_derived.walk_matrix
CLUSTER BY block_id
OPTIONS (description = 'Walking distance in metres from every residential block to every centre over the OpenStreetMap network. straight_m is the straight line from the centre to the building.')
AS SELECT * FROM igp_staging.walk_matrix;

CREATE OR REPLACE TABLE igp_derived.network_meta
OPTIONS (description = 'One row describing the walking network build: source, OSM data timestamp, size, parameters.')
AS SELECT * FROM igp_staging.network_meta;

-- -------------------------------------------------------------------------- igp_agency
CREATE OR REPLACE TABLE igp_agency.block_demographics
OPTIONS (description = 'SYNTHETIC. Fabricated block-level residents by age band and sex and seniors living alone (fitted to Census 2020 subzone totals), plus a profile of seniors (mobility, dementia, financial assistance, enrolment) and households that rests on assumptions only. Stands in for agency data. Not statistics.')
AS SELECT * FROM igp_staging.block_demographics;

-- ---------------------------------------------------------------------------- igp_mock
CREATE OR REPLACE TABLE igp_mock.facility_hours
CLUSTER BY layer
OPTIONS (description = 'MOCK. Made-up opening hours per facility and day of the week (1 = Monday, 7 = Sunday), local time. Stands in for place opening hours from Google Maps Platform. Not real.')
AS SELECT * FROM igp_staging.mock_facility_hours;

CREATE OR REPLACE TABLE igp_mock.transport_routes
OPTIONS (description = 'Transport routes of the demo: from the assigned eldercare centre of each sub-region to two hospitals. The line and the free-flow time are computed over OpenStreetMap roads (no one-way or turn rules). Stands in for routes registered with Roads Management Insights.')
AS
SELECT * EXCEPT (geojson), ST_GEOGFROMGEOJSON(geojson, make_valid => TRUE) AS route_geometry
FROM igp_staging.mock_transport_routes;

CREATE OR REPLACE TABLE igp_mock.historical_travel_time
CLUSTER BY selected_route_id
OPTIONS (description = 'MOCK. Made-up hourly travel times per route for 28 days (06:00 to 22:00 local). Column names follow the Roads Management Insights table historical_travel_time. Not real.')
AS SELECT * FROM igp_staging.mock_travel_time;

-- --------------------------------------------------------------- layer catalogue (core)
CREATE OR REPLACE TABLE igp_core.layer_catalog
OPTIONS (description = 'What each table is, where it came from, and whether it is real, derived or synthetic. Read by the agent to find data.')
AS
SELECT * FROM UNNEST([
  STRUCT('igp_core.subzones' AS table_name, 'Sub-region boundaries' AS title, 'public' AS kind,
         'Queenstown subzones (URA Master Plan 2019). Seven are demo sub-regions (is_subregion).' AS description,
         'URA via data.gov.sg' AS source, TRUE AS agent_readable),
  ('igp_core.blocks', 'HDB blocks', 'public',
   'HDB blocks with footprint, address, year completed, dwelling units and unit mix. No resident data.',
   'HDB via data.gov.sg', TRUE),
  ('igp_core.facilities', 'Community touchpoints', 'public',
   'Eldercare services, CHAS clinics, family service centres, social service agencies, community clubs and community gardens, with address and contact where published. No opening hours.',
   'MOH, MSF, PA, NParks via data.gov.sg', TRUE),
  ('igp_core.facility_places', 'Google Maps place IDs of facilities', 'reference',
   'The Google Maps place matched to a facility. IDs only; opening hours are fetched live by the page and are not stored.',
   'matched with the Places API by pipeline/05c_match_google_places.py', TRUE),
  ('igp_core.centres', 'Assigned eldercare centres', 'demo assumption',
   'One centre per sub-region. Derived by rule from public layers; two are stand-in facilities. Not an official assignment.',
   'derived from igp_core.facilities', TRUE),
  ('igp_core.census_age', 'Census 2020 residents by age band', 'public',
   'Residents per sub-region in six age bands. All dwelling types.',
   'SingStat Census of Population 2020 via data.gov.sg', TRUE),
  ('igp_core.census_hdb', 'Census 2020 residents in HDB flats', 'public',
   'Residents living in HDB flats per sub-region.',
   'SingStat Census of Population 2020 via data.gov.sg', TRUE),
  ('igp_core.census_sex', 'Census 2020 residents by sex and age band', 'public',
   'Residents per sub-region by sex (female, male) in six age bands. All dwelling types.',
   'SingStat Census of Population 2020 via data.gov.sg', TRUE),
  ('igp_derived.walk_matrix', 'Walking distance, block to centre', 'derived',
   'Shortest walking distance in metres from each residential block to each of the seven centres.',
   'computed over the OpenStreetMap footpath and road network', TRUE),
  ('igp_derived.walk_nodes', 'Walking network nodes', 'derived',
   'Nodes of the walking network.', 'OpenStreetMap (ODbL)', TRUE),
  ('igp_derived.walk_edges', 'Walking network edges', 'derived',
   'Edges of the walking network with length in metres.', 'OpenStreetMap (ODbL)', TRUE),
  ('igp_agency.block_demographics', 'Residents by block (SYNTHETIC)', 'synthetic',
   'Fabricated residents by age band, women and men, seniors living alone, a profile of seniors (limited mobility, dementia, financial assistance, not enrolled with a centre) and households (total, rental, with children) per block. Reachable only through Geo Analytics API recipes, which return aggregates.',
   'generated by pipeline/05_synth_demographics.py', FALSE),
  ('igp_mock.facility_hours', 'Facility opening hours (MOCK)', 'mock',
   'Made-up opening hours per facility and day of the week. Stands in for place opening hours from Google Maps Platform.',
   'generated by pipeline/05b_mock_maps_data.py', TRUE),
  ('igp_mock.transport_routes', 'Transport routes to hospitals (line from OpenStreetMap roads)', 'mock',
   'Fourteen routes from each assigned eldercare centre to Alexandra Hospital and National University Hospital, with distance and free-flow time.',
   'computed over OpenStreetMap roads by pipeline/05b_mock_maps_data.py', TRUE),
  ('igp_mock.historical_travel_time', 'Road travel times by hour (MOCK)', 'mock',
   'Made-up hourly travel times per route for 28 days. Stands in for Roads Management Insights; same column names as its historical_travel_time table.',
   'generated by pipeline/05b_mock_maps_data.py', TRUE)
]);
