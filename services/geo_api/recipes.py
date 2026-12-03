"""Analysis recipes: the single implementation of the demo's business logic.

Every recipe is deterministic. Figures that come from igp_agency (SYNTHETIC block-level
demographics) leave this module only as aggregates, and any count from 1 to MIN_CELL - 1 is
withheld (returned as null and listed under "suppressed").
"""
import concurrent.futures
import json
import os
import threading
import time

from google.cloud import bigquery

from store import AGE_BANDS, COUNT_FIELDS, SEX_SPLITS, SUBGROUPS

MIN_CELL = int(os.environ.get("MIN_CELL", "5"))
POINT_ACCESS_RADIUS_M = 40.0   # same value as pipeline/config.py
OFF_NETWORK_M = 150.0          # a site farther than this from any footpath is flagged

SYNTHETIC_NOTE = ("Resident figures are SYNTHETIC: fabricated per block and fitted to Census 2020 "
                  "sub-region totals. They illustrate the analysis and are not statistics.")
NETWORK_NOTE = ("Walking distances use the OpenStreetMap network as a stand-in for SLA OneMap routing. "
                "Where OSM has no footpath between blocks, distances are overstated.")
SEX_NOTE = ("The split into women and men is SYNTHETIC too: fitted to the Census 2020 share of females by age band in each "
            "sub-region; how seniors living alone divide between women and men is an assumption.")
PROFILE_NOTE = ("The profile of seniors (limited mobility, dementia, financial assistance, not enrolled with an eldercare centre) and "
                "the household figures (households, in rental flats, with children) are SYNTHETIC and rest on assumptions only: "
                "no real figure stands behind them.")
HOURS_NOTE = ("Opening hours are MOCK data: made up per facility type to stand in for place opening hours from "
              "Google Maps Platform. They are not the facilities' real hours.")
TRANSPORT_NOTE = ("Road travel times are MOCK data: made up per route and hour to stand in for Roads Management Insights. "
                  "Route lines and free-flow times are computed over OpenStreetMap roads without one-way or turn rules.")

# Resident groups facility_gap can count: field -> (phrase, short table header).
GROUPS = {
    "seniors_living_alone": ("seniors living alone", "Seniors alone"),
    "seniors_65_plus": ("residents aged 65 and over", "Aged 65+"),
    "seniors_mobility_limited": ("seniors with limited mobility", "Limited mobility"),
    "seniors_dementia": ("seniors living with dementia", "Dementia"),
    "seniors_low_income": ("seniors on financial assistance", "On assistance"),
    "seniors_not_enrolled": ("seniors not enrolled with any eldercare centre", "Not enrolled"),
    "households_with_children": ("households with children", "With children"),
    "households_rental": ("households in rental flats", "Rental"),
}

# Opening-hours filter of facility_gap: slot -> (label, day of the week with 1 = Monday, minutes after midnight).
OPEN_AT = {
    "any": ("any time (opening hours ignored)", None, None),
    "weekday_day": ("a weekday at 10:30", 3, 10 * 60 + 30),
    "weekday_evening": ("a weekday at 19:30", 3, 19 * 60 + 30),
    "saturday_morning": ("Saturday at 10:30", 6, 10 * 60 + 30),
    "sunday_morning": ("Sunday at 10:30", 7, 10 * 60 + 30),
}

# Time windows of transport_reliability: period -> (label, weekend?, local hours of the hourly records).
PERIODS = {
    "weekday_am_peak": ("weekday morning peak, 07:00 to 09:00", False, (7, 8)),
    "weekday_midday": ("weekday midday, 11:00 to 14:00", False, (11, 12, 13)),
    "weekday_pm_peak": ("weekday evening peak, 17:00 to 19:00", False, (17, 18)),
    "weekday_evening": ("weekday late evening, 20:00 to 22:00", False, (20, 21)),
    "weekend_day": ("weekend daytime, 10:00 to 18:00", True, tuple(range(10, 18))),
}
LATE_OK, LATE_RISK = 0.10, 0.30   # share of late runs up to which a route is "reliable" / "at risk"


class RecipeError(ValueError):
    """A request the recipe cannot serve; reported to the caller as HTTP 422."""


def _aggregate(store, block_ids):
    """Sum the demographic counts over blocks and withhold small cells.

    Primary rule: a count from 1 to MIN_CELL - 1 is withheld.
    Secondary rule: a withheld age band must not be recoverable by subtraction, so
      * if exactly one age band is withheld, the smallest other non-zero band is withheld too
        (otherwise total minus the other bands gives it away);
      * seniors_65_plus is withheld when exactly one of its two bands is;
      * for each total that is split into women and men: if the total is withheld, both parts are
        (they would add up to it); if exactly one part is withheld, so is the other (the total
        minus the shown part would give it away);
      * for each group that is part of a total (seniors with limited mobility are part of the
        seniors, rental households part of the households): the group is withheld when its total
        is, and when the rest of the total (total minus group) is itself a small count.
    The threshold is on counts of people only. It does not stop someone differencing two
    overlapping requests; a production deployment would add query auditing for that.
    """
    totals = {f: 0 for f in COUNT_FIELDS}
    for block_id in block_ids:
        d = store.demographics[block_id]
        for f in COUNT_FIELDS:
            totals[f] += d[f]
    withheld = {f for f, v in totals.items() if 0 < v < MIN_CELL}
    bands = [b for b in AGE_BANDS if b in withheld]
    if len(bands) == 1:
        others = [b for b in AGE_BANDS if b not in withheld and totals[b] > 0]
        if others:
            withheld.add(min(others, key=lambda b: totals[b]))
    if len(withheld & {"age_65_74", "age_75_plus"}) == 1:
        withheld.add("seniors_65_plus")
    for total, female, male in SEX_SPLITS:
        if total in withheld or len(withheld & {female, male}) == 1:
            withheld.update((female, male))
    for group, total in SUBGROUPS:
        if total in withheld or 0 < totals[total] - totals[group] < MIN_CELL:
            withheld.add(group)
    for f in withheld:
        totals[f] = None
    return totals, sorted(withheld)


def _check_point(store, lon, lat):
    w, s, e, n = store.bounds
    if not (w <= lon <= e and s <= lat <= n):
        raise RecipeError(f"point ({lon:.5f}, {lat:.5f}) is outside the study area "
                          f"(lon {w:.4f}..{e:.4f}, lat {s:.4f}..{n:.4f})")


def _block_distance(store, dist, block_id):
    """Shortest distance to a block given node distances, or None if no access node was reached."""
    options = [dist[node] + snap for node, snap in store.block_access[block_id] if node in dist]
    return min(options) if options else None


# --------------------------------------------------------------------------- use case 1
def walking_catchment(store, sites, radius_m):
    """Residents within radius_m walking distance of each site."""
    out = []
    for site in sites:
        lon, lat = site["lon"], site["lat"]
        _check_point(store, lon, lat)
        access = store.graph.access_points(lon, lat, POINT_ACCESS_RADIUS_M)
        nearest_m = min(d for _, d in access)
        dist = store.graph.distances_from(access, cutoff_m=radius_m)
        reached = []
        for block_id in store.blocks:
            d = _block_distance(store, dist, block_id)
            if d is not None and d <= radius_m:
                reached.append((block_id, d))
        reached.sort(key=lambda x: x[1])
        population, suppressed = _aggregate(store, [b for b, _ in reached])
        by_subregion = {}
        for block_id, _ in reached:
            z = store.blocks[block_id]["subregion"]
            by_subregion[z] = by_subregion.get(z, 0) + 1
        out.append({
            "id": site.get("id"),
            "name": site.get("name"),
            "lon": lon,
            "lat": lat,
            "radius_m": radius_m,
            "nearest_path_m": round(nearest_m, 1),
            "off_network": nearest_m > OFF_NETWORK_M,
            "block_count": len(reached),
            "dwelling_units": sum(store.blocks[b]["total_dwelling_units"] for b, _ in reached),
            "blocks_by_subregion": by_subregion,
            "blocks": [{"block_id": b, "address": store.blocks[b]["address"], "walk_m": round(d, 1)} for b, d in reached],
            "population": population,
            "suppressed": suppressed,
            "network": {"type": "MultiLineString",
                        "coordinates": [[[round(x, 6), round(y, 6)] for x, y in seg] for seg in store.graph.reached_edges(dist)]},
        })
    return {
        "recipe": "walking_catchment",
        "method": ("Shortest paths over the walking network from each site, cut off at the radius. "
                   "A block counts as reached when any network node within 20 m of its footprint is within the radius. "
                   "Resident counts are summed over the reached blocks."),
        "min_cell": MIN_CELL,
        "notes": [SYNTHETIC_NOTE, SEX_NOTE, PROFILE_NOTE, NETWORK_NOTE],
        "sites": out,
    }


def candidate_sites(store, count=5):
    """Illustrative candidate sites for use case 1.

    Rule: in each sub-region take the residential block that is farthest on foot from every
    existing centre; keep the `count` sub-regions where that distance is largest.
    """
    worst = {}
    for block_id, row in store.matrix.items():
        nearest = min(row.values())
        z = store.blocks[block_id]["subregion"]
        if z not in worst or nearest > worst[z][1]:
            worst[z] = (block_id, nearest)
    picks = sorted(worst.items(), key=lambda kv: -kv[1][1])[:count]
    sites = []
    for i, (zone, (block_id, nearest)) in enumerate(picks, 1):
        b = store.blocks[block_id]
        sites.append({"id": f"S{i}", "name": f"Near {b['address'].title()}", "subregion": zone,
                      "lon": b["lon"], "lat": b["lat"], "nearest_centre_walk_m": round(nearest, 1)})
    return {"rule": "The residential block farthest on foot from any existing centre, one per sub-region; "
                    f"the {count} sub-regions with the largest such distance. Illustrative only: drag the markers to test other locations.",
            "sites": sites}


# --------------------------------------------------------------------------- use case 3
MISMATCH_CELLS_SQL = """
-- Seniors living alone whose nearest centre on foot is not the one assigned to their sub-region.
-- @min_gain_m: only count a block if the other centre is closer by at least this many metres.
-- @min_cell:   counts from 1 to @min_cell - 1 are withheld.
WITH own AS (
  SELECT b.block_id, b.subzone_name AS home_subregion, m.centre_id AS own_centre_id, m.walk_m AS own_walk_m
  FROM igp_core.blocks AS b
  JOIN igp_core.centres AS c ON c.subregion = b.subzone_name
  JOIN igp_derived.walk_matrix AS m ON m.block_id = b.block_id AND m.centre_id = c.centre_id
  WHERE b.residential AND b.is_subregion
),
nearest AS (
  SELECT block_id, centre_id AS nearest_centre_id, walk_m AS nearest_walk_m
  FROM igp_derived.walk_matrix
  QUALIFY ROW_NUMBER() OVER (PARTITION BY block_id ORDER BY walk_m, centre_id) = 1
),
per_block AS (
  SELECT o.home_subregion,
         IF(n.nearest_centre_id != o.own_centre_id AND o.own_walk_m - n.nearest_walk_m >= @min_gain_m,
            nc.subregion, o.home_subregion) AS served_best_by,
         d.seniors_living_alone
  FROM own AS o
  JOIN nearest AS n USING (block_id)
  JOIN igp_core.centres AS nc ON nc.centre_id = n.nearest_centre_id
  JOIN igp_agency.block_demographics AS d USING (block_id)
)
SELECT home_subregion,
       served_best_by,
       COUNT(*) AS blocks,
       IF(SUM(seniors_living_alone) BETWEEN 1 AND @min_cell - 1, NULL, SUM(seniors_living_alone)) AS seniors_living_alone,
       SUM(seniors_living_alone) BETWEEN 1 AND @min_cell - 1 AS suppressed
FROM per_block
GROUP BY home_subregion, served_best_by
ORDER BY home_subregion, served_best_by
"""

MISMATCH_BLOCKS_SQL = """
-- Per block: distance to its assigned centre and to its nearest centre. Public geometry only.
WITH own AS (
  SELECT b.block_id, c.centre_id AS own_centre_id, m.walk_m AS own_walk_m
  FROM igp_core.blocks AS b
  JOIN igp_core.centres AS c ON c.subregion = b.subzone_name
  JOIN igp_derived.walk_matrix AS m ON m.block_id = b.block_id AND m.centre_id = c.centre_id
  WHERE b.residential AND b.is_subregion
),
nearest AS (
  SELECT block_id, centre_id AS nearest_centre_id, walk_m AS nearest_walk_m
  FROM igp_derived.walk_matrix
  QUALIFY ROW_NUMBER() OVER (PARTITION BY block_id ORDER BY walk_m, centre_id) = 1
)
SELECT o.block_id, o.own_centre_id, ROUND(o.own_walk_m, 1) AS own_walk_m,
       n.nearest_centre_id, ROUND(n.nearest_walk_m, 1) AS nearest_walk_m,
       (n.nearest_centre_id != o.own_centre_id AND o.own_walk_m - n.nearest_walk_m >= @min_gain_m) AS is_mismatch
FROM own AS o JOIN nearest AS n USING (block_id)
ORDER BY o.block_id
"""

_mismatch_cache = {}
_mismatch_lock = threading.Lock()
MISMATCH_TTL_S = 600


def centre_mismatch(store, min_gain_m):
    """Seniors living alone who are closer on foot to another sub-region's centre than to their own."""
    key = round(float(min_gain_m), 1)
    with _mismatch_lock:
        hit = _mismatch_cache.get(key)
        if hit and time.time() - hit[0] < MISMATCH_TTL_S:
            return hit[1]

    def run(sql, params):
        job = store.client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params, maximum_bytes_billed=200 * 1024 * 1024))
        return [dict(r) for r in job.result()], job.total_bytes_processed

    gain = bigquery.ScalarQueryParameter("min_gain_m", "FLOAT64", key)
    cell = bigquery.ScalarQueryParameter("min_cell", "INT64", MIN_CELL)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_cells = pool.submit(run, MISMATCH_CELLS_SQL, [gain, cell])
        f_blocks = pool.submit(run, MISMATCH_BLOCKS_SQL, [gain])
        cells, bytes_cells = f_cells.result()
        blocks, bytes_blocks = f_blocks.result()

    summary = {}
    for s in store.subregions:
        summary[s["name"]] = {"subregion": s["name"], "centre_id": store.centre_of[s["name"]],
                              "centre_name": store.centres[store.centre_of[s["name"]]]["name"],
                              "centre_is_stand_in": store.centres[store.centre_of[s["name"]]]["is_stand_in"],
                              "blocks": 0, "blocks_nearer_elsewhere": 0,
                              "seniors_living_alone": 0, "seniors_nearer_elsewhere": 0, "totals_are_lower_bounds": False}
    for c in cells:
        row = summary[c["home_subregion"]]
        elsewhere = c["served_best_by"] != c["home_subregion"]
        row["blocks"] += c["blocks"]
        if elsewhere:
            row["blocks_nearer_elsewhere"] += c["blocks"]
        if c["suppressed"]:
            # An exact row total would give a withheld cell away, so it is left out of the totals.
            row["totals_are_lower_bounds"] = True
            continue
        row["seniors_living_alone"] += c["seniors_living_alone"]
        if elsewhere:
            row["seniors_nearer_elsewhere"] += c["seniors_living_alone"]
    for row in summary.values():
        row["share_nearer_elsewhere"] = (round(row["seniors_nearer_elsewhere"] / row["seniors_living_alone"], 4)
                                         if row["seniors_living_alone"] else None)

    result = {
        "recipe": "centre_mismatch",
        "parameters": {"min_gain_m": key},
        "method": ("For every residential block, compare the walking distance to the centre assigned to its sub-region "
                   "with the distance to the nearest of all seven centres. Seniors living alone are summed by home "
                   "sub-region and by the sub-region whose centre is nearest."),
        "min_cell": MIN_CELL,
        "notes": [SYNTHETIC_NOTE, NETWORK_NOTE,
                  "Centre assignment is a demo assumption; the centres for DOVER and TANGLIN HALT are stand-in facilities."],
        "subregions": list(summary.values()),
        "cells": [{"home_subregion": c["home_subregion"], "served_best_by": c["served_best_by"], "blocks": c["blocks"],
                   "seniors_living_alone": c["seniors_living_alone"], "suppressed": c["suppressed"]} for c in cells],
        "blocks": blocks,
        "sql": {"cells": MISMATCH_CELLS_SQL.strip(), "blocks": MISMATCH_BLOCKS_SQL.strip()},
        "bytes_processed": bytes_cells + bytes_blocks,
    }
    with _mismatch_lock:
        _mismatch_cache[key] = (time.time(), result)
    return result


# --------------------------------------------------------------------------- use case 2
def _is_open(store, facility_id, open_at):
    _, day, minute = OPEN_AT[open_at]
    if day is None:
        return True
    hours = store.hours.get(facility_id, {}).get(day)
    return hours is not None and hours[0] <= minute < hours[1]


def facility_gap(store, layer, radius_m, open_at="any", group="seniors_living_alone"):
    """Per sub-region: facilities of one layer, and the residents of one group beyond radius_m of the nearest.

    open_at restricts the layer to the facilities open at that time (MOCK opening hours).
    group is the resident group that is counted (GROUPS); seniors living alone are always reported as well.
    """
    if group not in GROUPS:
        raise RecipeError(f"unknown group '{group}'; choose one of {list(GROUPS)}")
    layers = sorted({f["layer"] for f in store.facilities})
    if layer not in layers:
        raise RecipeError(f"unknown layer '{layer}'; choose one of {layers}")
    if open_at not in OPEN_AT:
        raise RecipeError(f"unknown open_at '{open_at}'; choose one of {list(OPEN_AT)}")
    in_layer = [f for f in store.facilities if f["layer"] == layer]
    facilities = [f for f in in_layer if _is_open(store, f["facility_id"], open_at)]
    sources = []
    for f in facilities:
        sources += store.graph.access_points(f["lon"], f["lat"], POINT_ACCESS_RADIUS_M)
    dist = store.graph.distances_from(sources) if sources else {}   # distance to the nearest (open) facility of this layer

    per_block, by_zone = [], {}
    for block_id, b in store.blocks.items():
        d = _block_distance(store, dist, block_id)
        beyond = d is None or d > radius_m
        per_block.append({"block_id": block_id, "nearest_m": None if d is None else round(d, 1), "beyond": beyond})
        z = by_zone.setdefault(b["subregion"], {"all": [], "beyond": []})
        z["all"].append(block_id)
        if beyond:
            z["beyond"].append(block_id)

    shown = ("seniors_living_alone", "seniors_living_alone_female", "seniors_living_alone_male")
    rows = []
    for s in store.subregions:
        z = by_zone[s["name"]]
        everyone, sup_all = _aggregate(store, z["all"])
        beyond, sup_beyond = _aggregate(store, z["beyond"])
        n_fac = sum(1 for f in facilities if f["subzone"] == s["name"])
        alone, alone_beyond = everyone["seniors_living_alone"], beyond["seniors_living_alone"]
        g_all, g_beyond = everyone[group], beyond[group]
        census_65 = s["census_residents_65_plus"]   # real figure: Census 2020, all dwelling types
        rows.append({
            "subregion": s["name"],
            "facilities": n_fac,
            "facilities_all_hours": sum(1 for f in in_layer if f["subzone"] == s["name"]),
            "census_residents_65_plus": census_65,
            "facilities_per_1000_seniors": round(1000 * n_fac / census_65, 2) if census_65 else None,
            "blocks": len(z["all"]),
            "blocks_beyond": len(z["beyond"]),
            "seniors_living_alone": alone,
            "seniors_living_alone_female": everyone["seniors_living_alone_female"],
            "seniors_living_alone_male": everyone["seniors_living_alone_male"],
            "seniors_living_alone_beyond": alone_beyond,
            "seniors_living_alone_beyond_female": beyond["seniors_living_alone_female"],
            "seniors_living_alone_beyond_male": beyond["seniors_living_alone_male"],
            "share_beyond": round(alone_beyond / alone, 4) if alone and alone_beyond is not None else None,
            "group_total": g_all,
            "group_beyond": g_beyond,
            "group_share_beyond": round(g_beyond / g_all, 4) if g_all and g_beyond is not None else None,
            "suppressed": sorted({f for f in sup_all if f in shown} | {f.replace("alone", "alone_beyond") for f in sup_beyond if f in shown}
                                 | ({"group_total"} if group in sup_all else set()) | ({"group_beyond"} if group in sup_beyond else set())),
        })
    hours_note = HOURS_NOTE if open_at != "any" else ("Opening hours were ignored for this result. The demo also holds MOCK opening hours "
                                                    "(not real) to show evening and weekend gaps: set open_at.")
    return {
        "recipe": "facility_gap",
        "parameters": {"layer": layer, "radius_m": radius_m, "open_at": open_at, "open_at_label": OPEN_AT[open_at][0],
                       "group": group, "group_label": GROUPS[group][0], "group_short": GROUPS[group][1]},
        "method": ("One shortest-path search from all facilities of the layer" + (" that are open at the chosen time" if open_at != "any" else "") +
                   " gives every block its walking distance to the nearest one. The chosen resident group in blocks beyond the radius is summed "
                   "per sub-region. Facilities per 1,000 seniors uses the Census 2020 count of residents aged 65 and over (a real figure)."),
        "min_cell": MIN_CELL,
        "notes": [SYNTHETIC_NOTE, SEX_NOTE, *([PROFILE_NOTE] if group not in ("seniors_living_alone", "seniors_65_plus") else []), NETWORK_NOTE, hours_note],
        "facility_count": len(facilities),
        "facility_count_all_hours": len(in_layer),
        "open_facility_ids": sorted(f["facility_id"] for f in facilities),
        "opening_hours_are_mock": open_at != "any",
        "subregions": rows,
        "blocks": per_block,
    }


# --------------------------------------------------------------------------- transport (mock travel times)
TRANSPORT_SQL = """
-- Travel time per route in one time window, from the hourly records.
-- @hours: local hours of the window; @weekend: weekend or weekday; @slack_min: minutes over free-flow that still count as on time.
-- The table is MOCK data with the column names of the Roads Management Insights table historical_travel_time.
WITH runs AS (
  SELECT selected_route_id, duration_in_seconds, static_duration_in_seconds
  FROM igp_mock.historical_travel_time
  WHERE EXTRACT(HOUR FROM record_time AT TIME ZONE 'Asia/Singapore') IN UNNEST(@hours)
    AND (EXTRACT(DAYOFWEEK FROM record_time AT TIME ZONE 'Asia/Singapore') IN (1, 7)) = @weekend
),
ranked AS (
  SELECT *,
         ROW_NUMBER() OVER (PARTITION BY selected_route_id ORDER BY duration_in_seconds) AS position,
         COUNT(*) OVER (PARTITION BY selected_route_id) AS runs
  FROM runs
)
SELECT
  selected_route_id,
  ANY_VALUE(runs) AS runs,
  -- nearest-rank percentiles: the run at position ceil(runs x 50 / 100) and ceil(runs x 90 / 100)
  MAX(IF(position = CAST(CEIL(runs * 50 / 100) AS INT64), duration_in_seconds, NULL)) AS typical_s,
  MAX(IF(position = CAST(CEIL(runs * 90 / 100) AS INT64), duration_in_seconds, NULL)) AS bad_day_s,
  COUNTIF(duration_in_seconds > static_duration_in_seconds + 60 * @slack_min) AS late_runs
FROM ranked
GROUP BY selected_route_id
ORDER BY selected_route_id
"""


def _rank(sorted_values, percent):
    """Nearest-rank percentile: the smallest value with at least `percent` % of the values at or below it.

    Integer arithmetic on purpose: 0.9 * 40 is 36.00000000000001 in floating point, which rounds up to the wrong rank.
    """
    return sorted_values[max(0, -(-len(sorted_values) * percent // 100) - 1)]


def transport_reliability(store, period, slack_min=5):
    """Per route: free-flow, typical and bad-day travel time in one time window, and the share of late runs."""
    if period not in PERIODS:
        raise RecipeError(f"unknown period '{period}'; choose one of {list(PERIODS)}")
    label, weekend, hours = PERIODS[period]
    routes, counts = [], {"reliable": 0, "at_risk": 0, "unreliable": 0}
    for r in store.routes:
        static = r["static_duration_in_seconds"]
        runs = sorted(sec for is_weekend, hour, sec in store.travel[r["selected_route_id"]] if is_weekend == weekend and hour in hours)
        if not runs:
            raise RecipeError(f"no travel-time records for {r['selected_route_id']} in {period}")
        late = sum(1 for sec in runs if sec > static + 60 * slack_min)
        share = late / len(runs)
        status = "reliable" if share <= LATE_OK else "at_risk" if share <= LATE_RISK else "unreliable"
        counts[status] += 1
        routes.append({
            "route_id": r["selected_route_id"],
            "name": r["display_name"],
            "origin_subregion": r["origin_subregion"],
            "origin_name": r["origin_name"],
            "destination_id": r["destination_id"],
            "destination_name": r["destination_name"],
            "distance_km": round(r["distance_m"] / 1000, 2),
            "free_flow_min": round(static / 60, 1),
            "typical_min": round(_rank(runs, 50) / 60, 1),
            "bad_day_min": round(_rank(runs, 90) / 60, 1),
            "runs": len(runs),
            "late_runs": late,
            "late_share": round(share, 4),
            "status": status,
            "geometry": json.loads(r["geojson"]),
        })
    destinations = {}
    for r in store.routes:
        destinations[r["destination_id"]] = {"id": r["destination_id"], "name": r["destination_name"], "lon": r["destination_lon"], "lat": r["destination_lat"]}
    return {
        "recipe": "transport_reliability",
        "parameters": {"period": period, "period_label": label, "slack_min": slack_min},
        "method": ("For every route, the hourly travel-time records that fall in the time window are collected. Typical is the median "
                   "and bad day is the 90th percentile (nearest rank). A run is late when it takes more than the free-flow time plus the "
                   f"slack. A route is reliable when at most {LATE_OK:.0%} of runs are late, at risk up to {LATE_RISK:.0%}, unreliable above."),
        "notes": [TRANSPORT_NOTE],
        "travel_times_are_mock": True,
        "summary": {"routes": len(routes), **counts},
        "destinations": list(destinations.values()),
        "routes": routes,
        "sql": TRANSPORT_SQL.strip(),
    }
