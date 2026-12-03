#!/usr/bin/env python3
"""Checks for the Geo Analytics API recipes, run against the real BigQuery data.

Each check recomputes a recipe's answer a second, independent way:
  * walking distances  - a naive edge-relaxation loop instead of Dijkstra
  * catchment totals   - a BigQuery SUM over the reached block ids
  * centre mismatch    - plain Python over the in-memory matrix instead of the SQL
  * facility gap       - compared with the precomputed block-to-centre matrix; the opening-hours
                         filter against a BigQuery query over the mock hours
  * transport          - the recipe's own SQL run in BigQuery against the in-memory result
plus unit checks of the small-cell rule (including women and men) on hand-made numbers.

Usage (from the repository root):
  export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<account>)
  PROJECT_ID=dingyuxu-geospatial .venv/bin/python tests/test_recipes.py
"""
import math
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "services" / "geo_api"))

from google.cloud import bigquery  # noqa: E402

import recipes  # noqa: E402
from store import AGE_BANDS, COUNT_FIELDS, SEX_SPLITS, Store  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    if not ok:
        failures.append(name)


class FakeStore:
    """Just enough of Store for _aggregate."""

    def __init__(self, rows):
        self.demographics = rows


def demo_row(**kw):
    row = {f: 0 for f in COUNT_FIELDS}
    row.update(kw)
    row["residents_total"] = sum(row[b] for b in AGE_BANDS)
    row["seniors_65_plus"] = row["age_65_74"] + row["age_75_plus"]
    # women and men: taken as given, the rest of each total goes to men
    for total, female, male in SEX_SPLITS:
        row[male] = row[total] - row[female]
    return row


def test_small_cells():
    print("small-cell rule")
    k = recipes.MIN_CELL
    # nothing small: nothing withheld
    t, w = recipes._aggregate(FakeStore({"a": demo_row(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=9, seniors_living_alone=7)}), ["a"])
    check("no small counts -> nothing withheld", w == [] and t["residents_total"] == 121)
    # one small band: a second band must go too, and seniors_65_plus because 75+ is one of its parts
    t, w = recipes._aggregate(FakeStore({"a": demo_row(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=k - 1, seniors_living_alone=7)}), ["a"])
    shown = [b for b in AGE_BANDS if t[b] is not None]
    check("one small band -> two bands withheld", t["age_75_plus"] is None and len(shown) == len(AGE_BANDS) - 2, f"withheld {w}")
    check("small senior band -> seniors_65_plus withheld", t["seniors_65_plus"] is None)
    check("withheld band cannot be recovered from the total", t["residents_total"] - sum(t[b] for b in shown) != k - 1)
    # zero is not a small count
    t, w = recipes._aggregate(FakeStore({"a": demo_row(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=0)}), ["a"])
    check("zero is reported, not withheld", t["age_75_plus"] == 0 and t["seniors_living_alone"] == 0 and w == [])
    # small living-alone count on its own
    t, w = recipes._aggregate(FakeStore({"a": demo_row(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=9, seniors_living_alone=k - 1)}), ["a"])
    check("small seniors_living_alone -> withheld with its women and men, nothing else",
          w == ["seniors_living_alone", "seniors_living_alone_female", "seniors_living_alone_male"], f"withheld {w}")
    # women and men
    base = dict(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=9)
    t, w = recipes._aggregate(FakeStore({"a": demo_row(**base, seniors_living_alone=12, residents_female=70, seniors_65_plus_female=13, seniors_living_alone_female=7)}), ["a"])
    check("women and men both large -> both shown", w == [] and t["seniors_living_alone_female"] == 7 and t["seniors_living_alone_male"] == 5 and t["residents_male"] == 51)
    t, w = recipes._aggregate(FakeStore({"a": demo_row(**base, seniors_living_alone=12, residents_female=70, seniors_65_plus_female=13, seniors_living_alone_female=k + 4)}), ["a"])
    check("one of women / men small -> both withheld, the total stays",
          t["seniors_living_alone"] == 12 and t["seniors_living_alone_female"] is None and t["seniors_living_alone_male"] is None, f"withheld {w}")
    t, w = recipes._aggregate(FakeStore({"a": demo_row(**base, seniors_living_alone=12, residents_female=70, seniors_65_plus_female=13, seniors_living_alone_female=12)}), ["a"])
    check("all women, no men -> both shown (zero is not a small count)", w == [] and t["seniors_living_alone_male"] == 0)
    t, w = recipes._aggregate(FakeStore({"a": demo_row(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=k - 1, residents_female=60, seniors_65_plus_female=9)}), ["a"])
    check("a withheld total takes its women and men with it", t["seniors_65_plus"] is None and t["seniors_65_plus_female"] is None and t["seniors_65_plus_male"] is None
          and t["residents_female"] == 60, f"withheld {w}")
    # sums across blocks
    rows = {"a": demo_row(age_65_74=3, age_75_plus=2, seniors_living_alone=2), "b": demo_row(age_65_74=4, age_75_plus=5, seniors_living_alone=3)}
    t, w = recipes._aggregate(FakeStore(rows), ["a", "b"])
    check("counts are summed over blocks before the rule applies", t["age_65_74"] == 7 and t["age_75_plus"] == 7 and t["seniors_living_alone"] == 5 and w == [])


def naive_distances(graph, sources, cutoff):
    """Label-correcting relaxation: no heap, no shared code with walknet's Dijkstra."""
    dist = {}
    for node, d0 in sources:
        if d0 <= cutoff and d0 < dist.get(node, math.inf):
            dist[node] = d0
    changed = True
    while changed:
        changed = False
        for u in list(dist):
            du = dist[u]
            for v, length in graph.adj[u]:
                nd = du + length
                if nd <= cutoff and nd < dist.get(v, math.inf) - 1e-9:
                    dist[v] = nd
                    changed = True
    return dist


def test_catchment(store):
    print("walking_catchment")
    sites = recipes.candidate_sites(store)["sites"]
    check("five candidate sites, in five different sub-regions", len(sites) == 5 and len({s["subregion"] for s in sites}) == 5,
          ", ".join(f"{s['id']} {s['subregion']} {s['nearest_centre_walk_m']:.0f} m" for s in sites))
    r300 = recipes.walking_catchment(store, sites, 300)["sites"]
    r500 = recipes.walking_catchment(store, sites, 500)["sites"]
    for a, b in zip(r300, r500):
        ids300, ids500 = {x["block_id"] for x in a["blocks"]}, {x["block_id"] for x in b["blocks"]}
        check(f"{a['id']}: 300 m catchment is inside the 500 m one and within the radius",
              ids300 <= ids500 and all(x["walk_m"] <= 300 for x in a["blocks"]), f"{len(ids300)} / {len(ids500)} blocks")

    # independent shortest paths for the first site
    s = sites[0]
    access = store.graph.access_points(s["lon"], s["lat"], recipes.POINT_ACCESS_RADIUS_M)
    naive = naive_distances(store.graph, access, 300)
    fast = store.graph.distances_from(access, cutoff_m=300)
    worst = max(abs(naive[n] - fast[n]) for n in naive) if naive else 0
    check("Dijkstra agrees with a naive relaxation on every reached node", set(naive) == set(fast) and worst < 1e-6, f"{len(fast)} nodes, max difference {worst:.2e} m")

    # the site sits on a block, so that block must be reached at (almost) zero distance
    home = min(store.blocks.values(), key=lambda b: (b["lon"] - s["lon"]) ** 2 + (b["lat"] - s["lat"]) ** 2)
    first = r300[0]["blocks"][0] if r300[0]["blocks"] else None
    check("the block under the site is reached first, a few metres away", first is not None and first["block_id"] == home["block_id"] and first["walk_m"] < 25, str(first))

    # totals against BigQuery
    for site in r300[:2]:
        ids = [x["block_id"] for x in site["blocks"]]
        job = store.client.query(
            f"SELECT {', '.join(f'IFNULL(SUM({f}), 0) AS {f}' for f in COUNT_FIELDS)}, IFNULL(SUM(b.total_dwelling_units), 0) AS units "
            "FROM igp_agency.block_demographics d JOIN igp_core.blocks b USING (block_id) WHERE block_id IN UNNEST(@ids)",
            job_config=bigquery.QueryJobConfig(query_parameters=[bigquery.ArrayQueryParameter("ids", "STRING", ids)]))
        truth = dict(list(job.result())[0])
        same = all(site["population"][f] == truth[f] for f in COUNT_FIELDS if f not in site["suppressed"])
        hidden_ok = all(0 < truth[f] for f in site["suppressed"])
        check(f"{site['id']}: totals equal a BigQuery SUM over the same blocks", same and hidden_ok and site["dwelling_units"] == truth["units"],
              f"{len(ids)} blocks, residents {truth['residents_total']}, living alone {truth['seniors_living_alone']}, withheld {site['suppressed']}")

    try:
        recipes.walking_catchment(store, [{"lon": 103.95, "lat": 1.35}], 300)
        check("a site outside the study area is rejected", False)
    except recipes.RecipeError:
        check("a site outside the study area is rejected", True)


def test_mismatch(store):
    print("centre_mismatch")
    for gain in (0, 100):
        r = recipes.centre_mismatch(store, gain)
        expect = {}
        for block_id, row in store.matrix.items():
            home = store.blocks[block_id]["subregion"]
            own = row[store.centre_of[home]]
            nearest_id = min(row, key=lambda c: (row[c], c))
            best = store.centres[nearest_id]["subregion"] if (nearest_id != store.centre_of[home] and own - row[nearest_id] >= gain) else home
            cell = expect.setdefault((home, best), [0, 0])
            cell[0] += 1
            cell[1] += store.demographics[block_id]["seniors_living_alone"]
        got = {(c["home_subregion"], c["served_best_by"]): c for c in r["cells"]}
        ok = set(got) == set(expect)
        for key, (blocks, alone) in expect.items():
            c = got.get(key)
            if not c or c["blocks"] != blocks:
                ok = False
            elif 0 < alone < recipes.MIN_CELL:
                ok = ok and c["suppressed"] and c["seniors_living_alone"] is None
            else:
                ok = ok and not c["suppressed"] and c["seniors_living_alone"] == alone
        moved = sum(a for (h, b), (_, a) in expect.items() if h != b)
        total = sum(a for _, a in expect.values())
        check(f"min_gain_m={gain}: SQL cells equal a plain-Python recomputation", ok, f"{len(expect)} cells, {moved} of {total} seniors living alone nearer another centre")
        flags = {b["block_id"]: b["is_mismatch"] for b in r["blocks"]}
        want = sum(blocks for (h, b), (blocks, _) in expect.items() if h != b)
        check(f"min_gain_m={gain}: per-block flags match the cells", len(flags) == len(store.blocks) and sum(flags.values()) == want, f"{want} blocks flagged")
    stricter = sum(b["is_mismatch"] for b in recipes.centre_mismatch(store, 100)["blocks"])
    looser = sum(b["is_mismatch"] for b in recipes.centre_mismatch(store, 0)["blocks"])
    check("a larger min_gain_m never flags more blocks", stricter <= looser, f"{looser} -> {stricter}")


def test_facility_gap(store):
    print("facility_gap")
    r = recipes.facility_gap(store, "eldercare", 400)
    real_centres = [c["centre_id"] for c in store.centres.values() if c["source_layer"] == "eldercare"]
    worst, equal = 0.0, 0
    for b in r["blocks"]:
        via_matrix = min(store.matrix[b["block_id"]][c] for c in real_centres)
        worst = max(worst, b["nearest_m"] - via_matrix)
        equal += abs(b["nearest_m"] - via_matrix) < 0.2
    check("distance to the nearest eldercare facility never exceeds the matrix distance to an eldercare centre", worst < 0.2,
          f"{len(real_centres)} centres come from the eldercare layer; equal for {equal} of {len(r['blocks'])} blocks")
    tot = sum(x["blocks"] for x in r["subregions"])
    beyond = sum(x["blocks_beyond"] for x in r["subregions"])
    check("sub-region rows cover every block once", tot == len(store.blocks) and beyond == sum(b["beyond"] for b in r["blocks"]), f"{beyond} of {tot} blocks beyond 400 m")
    near = recipes.facility_gap(store, "eldercare", 3000)
    check("with a very large radius no block is beyond", sum(x["blocks_beyond"] for x in near["subregions"]) == 0)
    try:
        recipes.facility_gap(store, "nonsense", 400)
        check("an unknown layer is rejected", False)
    except recipes.RecipeError:
        check("an unknown layer is rejected", True)

    # women and men add up
    ok = all(x["seniors_living_alone_female"] + x["seniors_living_alone_male"] == x["seniors_living_alone"] for x in r["subregions"]
             if None not in (x["seniors_living_alone"], x["seniors_living_alone_female"], x["seniors_living_alone_male"]))
    ok_beyond = all(x["seniors_living_alone_beyond_female"] + x["seniors_living_alone_beyond_male"] == x["seniors_living_alone_beyond"] for x in r["subregions"]
                    if None not in (x["seniors_living_alone_beyond"], x["seniors_living_alone_beyond_female"], x["seniors_living_alone_beyond_male"]))
    check("women plus men equal the seniors living alone, in total and beyond reach", ok and ok_beyond,
          f"beyond 400 m: {sum(x['seniors_living_alone_beyond_female'] or 0 for x in r['subregions'])} women, {sum(x['seniors_living_alone_beyond_male'] or 0 for x in r['subregions'])} men")

    # opening hours (mock): the open set recomputed in BigQuery, and the effect on the gap
    check("open_at defaults to any time and matches the result without the argument",
          recipes.facility_gap(store, "eldercare", 400, "any")["subregions"] == r["subregions"] and not r["opening_hours_are_mock"])
    slots = {"weekday_day": (3, "10:30:00"), "weekday_evening": (3, "19:30:00"), "saturday_morning": (6, "10:30:00"), "sunday_morning": (7, "10:30:00")}
    check("the recipe and this test know the same time slots", set(slots) | {"any"} == set(recipes.OPEN_AT))
    for layer in ("eldercare", "clinic"):
        any_time = recipes.facility_gap(store, layer, 400)
        for slot, (day, at) in slots.items():
            got = recipes.facility_gap(store, layer, 400, slot)
            job = store.client.query(
                "SELECT ARRAY_AGG(facility_id ORDER BY facility_id) AS ids FROM igp_mock.facility_hours "
                "WHERE layer = @layer AND day_of_week = @day AND is_open AND open_time <= CAST(@at AS TIME) AND CAST(@at AS TIME) < close_time",
                job_config=bigquery.QueryJobConfig(query_parameters=[bigquery.ScalarQueryParameter("layer", "STRING", layer),
                                                                     bigquery.ScalarQueryParameter("day", "INT64", day),
                                                                     bigquery.ScalarQueryParameter("at", "STRING", at)]))
            truth = list(list(job.result())[0]["ids"] or [])
            beyond_any = {b["block_id"] for b in any_time["blocks"] if b["beyond"]}
            beyond_slot = {b["block_id"] for b in got["blocks"] if b["beyond"]}
            check(f"{layer} / {slot}: open facilities equal a BigQuery query; no block gains reach when fewer are open",
                  got["open_facility_ids"] == truth and got["facility_count"] == len(truth) and beyond_any <= beyond_slot and got["opening_hours_are_mock"],
                  f"{len(truth)} of {got['facility_count_all_hours']} open, blocks beyond {len(beyond_any)} -> {len(beyond_slot)}")
    none_open = recipes.facility_gap(store, "family_service", 400, "sunday_morning")
    check("a layer with nothing open leaves every block beyond reach", none_open["facility_count"] == 0 and all(b["beyond"] for b in none_open["blocks"]))
    try:
        recipes.facility_gap(store, "eldercare", 400, "midnight")
        check("an unknown open_at is rejected", False)
    except recipes.RecipeError:
        check("an unknown open_at is rejected", True)


def test_groups(store):
    print("resident groups (profile of seniors and households)")
    k = recipes.MIN_CELL
    base = dict(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=9)   # 21 seniors
    t, w = recipes._aggregate(FakeStore({"a": demo_row(**base, seniors_mobility_limited=8, households_total=50, households_rental=10)}), ["a"])
    check("a group and the rest of its total both large -> shown", w == [] and t["seniors_mobility_limited"] == 8 and t["households_rental"] == 10)
    t, w = recipes._aggregate(FakeStore({"a": demo_row(**base, seniors_mobility_limited=k - 1, households_total=50)}), ["a"])
    check("a small group is withheld; its total stays", t["seniors_mobility_limited"] is None and t["seniors_65_plus"] == 21, f"withheld {w}")
    t, w = recipes._aggregate(FakeStore({"a": demo_row(**base, seniors_not_enrolled=21 - (k - 1), households_total=50, households_rental=50)}), ["a"])
    check("a group is withheld when the rest of its total is small; a group equal to its total is shown",
          t["seniors_not_enrolled"] is None and t["households_rental"] == 50, f"withheld {w}")
    t, w = recipes._aggregate(FakeStore({"a": demo_row(age_0_19=20, age_20_39=30, age_40_59=40, age_60_64=10, age_65_74=12, age_75_plus=k - 1, seniors_dementia=6)}), ["a"])
    check("a withheld total takes its groups with it", t["seniors_65_plus"] is None and t["seniors_dementia"] is None)

    default = recipes.facility_gap(store, "eldercare", 400)
    explicit = recipes.facility_gap(store, "eldercare", 400, "any", "seniors_living_alone")
    check("the default group is seniors living alone, and its group figures equal the seniors-living-alone figures",
          default["subregions"] == explicit["subregions"] and default["parameters"]["group"] == "seniors_living_alone"
          and all(x["group_total"] == x["seniors_living_alone"] and x["group_beyond"] == x["seniors_living_alone_beyond"] and x["group_share_beyond"] == x["share_beyond"]
                  for x in default["subregions"]))
    beyond_ids = [b["block_id"] for b in default["blocks"] if b["beyond"]]
    for group in recipes.GROUPS:
        r = recipes.facility_gap(store, "eldercare", 400, "any", group)
        job = store.client.query(
            f"SELECT b.subzone_name AS subregion, SUM(d.{group}) AS total, SUM(IF(d.block_id IN UNNEST(@beyond), d.{group}, 0)) AS beyond "
            "FROM igp_agency.block_demographics d JOIN igp_core.blocks b USING (block_id) WHERE b.residential AND b.is_subregion GROUP BY 1",
            job_config=bigquery.QueryJobConfig(query_parameters=[bigquery.ArrayQueryParameter("beyond", "STRING", beyond_ids)]))
        truth = {row["subregion"]: row for row in job.result()}
        same = [b["block_id"] for b in r["blocks"] if b["beyond"]] == beyond_ids and all(
            (x["group_total"] == truth[x["subregion"]]["total"] if x["group_total"] is not None else "group_total" in x["suppressed"])
            and (x["group_beyond"] == truth[x["subregion"]]["beyond"] if x["group_beyond"] is not None else "group_beyond" in x["suppressed"])
            for x in r["subregions"])
        check(f"{group}: per sub-region totals and beyond-reach counts equal a BigQuery SUM", same and r["parameters"]["group_label"] == recipes.GROUPS[group][0],
              f"{sum(x['group_beyond'] or 0 for x in r['subregions'])} of {sum(x['group_total'] or 0 for x in r['subregions'])} {recipes.GROUPS[group][0]} beyond 400 m; "
              f"withheld cells {sum(len([f for f in x['suppressed'] if f.startswith('group')]) for x in r['subregions'])}")
    try:
        recipes.facility_gap(store, "eldercare", 400, "any", "everyone")
        check("an unknown group is rejected", False)
    except recipes.RecipeError:
        check("an unknown group is rejected", True)
    site = recipes.walking_catchment(store, recipes.candidate_sites(store)["sites"][:1], 400)["sites"][0]["population"]
    check("a catchment reports the profile of seniors and the households",
          all(site[g] is None or 0 <= site[g] <= site[t] for g, t in recipes.SUBGROUPS if site[t] is not None) and site["households_total"] > 0,
          ", ".join(f"{g} {site[g]}" for g, _ in recipes.SUBGROUPS) + f", households {site['households_total']}")


def test_catchment_sex(store):
    print("walking_catchment: women and men")
    sites = recipes.candidate_sites(store)["sites"]
    for site in recipes.walking_catchment(store, sites, 400)["sites"]:
        p = site["population"]
        ok = all(p[f] + p[m] == p[t] for t, f, m in SEX_SPLITS if None not in (p[t], p[f], p[m]))
        hidden = all((p[f] is None) == (p[m] is None) for _, f, m in SEX_SPLITS)
        check(f"{site['id']}: women plus men equal each total; never just one of the two withheld", ok and hidden,
              f"residents {p['residents_female']} + {p['residents_male']}, 65+ {p['seniors_65_plus_female']} + {p['seniors_65_plus_male']}, "
              f"alone {p['seniors_living_alone_female']} + {p['seniors_living_alone_male']}")


def test_transport(store):
    print("transport_reliability (mock travel times)")
    hours_of = {"weekday_am_peak": (False, [7, 8]), "weekday_midday": (False, [11, 12, 13]), "weekday_pm_peak": (False, [17, 18]),
                "weekday_evening": (False, [20, 21]), "weekend_day": (True, list(range(10, 18)))}
    check("the recipe and this test know the same time windows", set(hours_of) == set(recipes.PERIODS))
    results = {}
    for period, (weekend, hours) in hours_of.items():
        r = results[period] = recipes.transport_reliability(store, period, 5)
        job = store.client.query(r["sql"], job_config=bigquery.QueryJobConfig(query_parameters=[
            bigquery.ArrayQueryParameter("hours", "INT64", hours), bigquery.ScalarQueryParameter("weekend", "BOOL", weekend),
            bigquery.ScalarQueryParameter("slack_min", "FLOAT64", 5)]))
        truth = {row["selected_route_id"]: row for row in job.result()}
        differ = [x["route_id"] for x in r["routes"] if x["route_id"] not in truth or not (
            x["runs"] == truth[x["route_id"]]["runs"] and x["late_runs"] == truth[x["route_id"]]["late_runs"]
            and abs(x["typical_min"] - truth[x["route_id"]]["typical_s"] / 60) < 0.051 and abs(x["bad_day_min"] - truth[x["route_id"]]["bad_day_s"] / 60) < 0.051)]
        same = len(truth) == len(r["routes"]) == 14 and not differ
        order = all(x["free_flow_min"] <= x["typical_min"] <= x["bad_day_min"] for x in r["routes"])
        c = r["summary"]
        check(f"{period}: every route equals the recipe's SQL run in BigQuery; free-flow <= typical <= bad day", same and order and r["travel_times_are_mock"],
              f"{r['routes'][0]['runs']} runs per route; {c['reliable']} reliable, {c['at_risk']} at risk, {c['unreliable']} unreliable" + (f"; DIFFER: {differ}" if differ else ""))
    late = {p: sum(x["late_runs"] / x["runs"] for x in r["routes"]) for p, r in results.items()}
    check("peak windows have more late runs than midday", late["weekday_am_peak"] > late["weekday_midday"] and late["weekday_pm_peak"] > late["weekday_midday"],
          ", ".join(f"{p} {v / 14:.0%}" for p, v in late.items()))
    strict = recipes.transport_reliability(store, "weekday_pm_peak", 0)
    loose = recipes.transport_reliability(store, "weekday_pm_peak", 30)
    check("more slack never makes more runs late", all(a["late_runs"] >= b["late_runs"] >= c["late_runs"] for a, b, c in
                                                      zip(strict["routes"], results["weekday_pm_peak"]["routes"], loose["routes"])))
    try:
        recipes.transport_reliability(store, "rush", 5)
        check("an unknown period is rejected", False)
    except recipes.RecipeError:
        check("an unknown period is rejected", True)


def main():
    test_small_cells()
    store = Store(os.environ["PROJECT_ID"], os.environ.get("BQ_LOCATION", "asia-southeast1"))
    store.ensure_loaded()
    print(f"store: {len(store.blocks)} blocks, {len(store.graph.adj):,d} nodes, {store.graph.edge_count:,d} edges")
    test_catchment(store)
    test_mismatch(store)
    test_facility_gap(store)
    test_groups(store)
    test_catchment_sex(store)
    test_transport(store)
    print(f"\n{'ALL CHECKS PASSED' if not failures else str(len(failures)) + ' CHECK(S) FAILED: ' + '; '.join(failures)}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
