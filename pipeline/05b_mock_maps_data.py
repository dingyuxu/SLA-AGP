#!/usr/bin/env python3
"""Generate MOCK data that stands in for two Google Maps Platform sources the demo does not have.

Nothing written by this script is real. It exists so the demo can show what the analysis looks
like once the real sources are connected.

  1. Opening hours per facility  (stands in for place opening hours from Google Maps Platform).
     The public data.gov.sg facility layers have no opening hours. The hours here are made up
     from one simple pattern per facility type; which facilities open in the evening or at the
     weekend is decided by a hash of the facility id.

  2. Road travel times per route (stands in for Roads Management Insights).
     Fourteen routes: from each sub-region's assigned eldercare centre to two hospitals.
     The route line and its free-flow time are computed over the roads in the OpenStreetMap
     extract (two-way, no turn rules: a plausible line, not a navigation result). The hourly
     travel times are made up: free-flow time multiplied by a time-of-day congestion pattern,
     a per-route sensitivity and random noise. The travel-time rows use the column names of
     the Roads Management Insights BigQuery table `historical_travel_time`
     (selected_route_id, display_name, record_time, duration_in_seconds,
     static_duration_in_seconds) so the recipe would read the real table the same way.

Deterministic: the same inputs and MOCK_SEED give the same files.

Input : data/build/facilities.ndjson, centres.ndjson, walk_nodes.ndjson, walk_edges.ndjson
Output: data/build/mock_facility_hours.ndjson   one row per facility and day of the week
        data/build/mock_transport_routes.ndjson one row per route, with its line
        data/build/mock_travel_time.ndjson      one row per route and hour, 28 days

Standard library only. Usage: python3 pipeline/05b_mock_maps_data.py
"""
import datetime
import hashlib
import heapq
import json
import math
import random
import sys

import config
import geo

MOCK_SEED = 20261201
MODEL_VERSION = "mock-v1"

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# Opening-hours pattern per facility layer. Times are local (Singapore).
#   weekday: (open, close) Monday to Friday
#   evening: share of facilities that stay open until `evening_close` on weekdays
#   saturday / sunday: (share of facilities open, open, close)
HOURS = {
    "eldercare": {"weekday": ("08:30", "17:30"), "evening": 1 / 3, "evening_close": "21:00",
                  "saturday": (1 / 2, "09:00", "17:00"), "sunday": (1 / 6, "09:00", "13:00")},
    "clinic": {"weekday": ("08:30", "17:00"), "evening": 0.60, "evening_close": "21:00",
               "saturday": (0.85, "08:30", "13:00"), "sunday": (0.25, "09:00", "12:30")},
    "family_service": {"weekday": ("09:00", "18:00"), "evening": 0.0, "evening_close": "21:00",
                       "saturday": (0.0, "09:00", "13:00"), "sunday": (0.0, "09:00", "13:00")},
    "social_service_agency": {"weekday": ("09:00", "18:00"), "evening": 0.10, "evening_close": "21:00",
                              "saturday": (0.20, "09:00", "13:00"), "sunday": (0.0, "09:00", "13:00")},
    "community_club": {"weekday": ("10:00", "22:00"), "evening": 0.0, "evening_close": "22:00",
                       "saturday": (1.0, "10:00", "22:00"), "sunday": (1.0, "10:00", "22:00")},
    "community_garden": {"weekday": ("07:00", "19:00"), "evening": 0.0, "evening_close": "19:00",
                         "saturday": (1.0, "07:00", "19:00"), "sunday": (1.0, "07:00", "19:00")},
}

# Destinations of the transport routes. Real places; coordinates are the OpenStreetMap feature
# centres as returned by the Overpass API on 1 Dec 2026.
DESTINATIONS = [
    {"id": "AH", "name": "Alexandra Hospital", "lon": 103.8011777, "lat": 1.2868961, "osm": "way/109104578"},
    {"id": "NUH", "name": "National University Hospital", "lon": 103.7831533, "lat": 1.2943464, "osm": "way/238933465"},
]

# Roads a vehicle can use, with an assumed free-flow speed in km/h. Footpaths are left out.
ROAD_SPEED_KMH = {
    "primary": 50, "primary_link": 40, "secondary": 50, "secondary_link": 40, "tertiary": 40, "tertiary_link": 30,
    "unclassified": 30, "residential": 30, "living_street": 15, "service": 15,
}
STOP_OVERHEAD_S = 90          # pulling out and pulling in, added once per trip
MAX_SNAP_M = 250              # an end point must be this close to a road

# Travel-time pattern: extra time over free-flow, as a fraction, by local hour.
WEEKDAY = {6: 0.05, 7: 0.35, 8: 0.60, 9: 0.40, 10: 0.15, 11: 0.10, 12: 0.15, 13: 0.12, 14: 0.10, 15: 0.15, 16: 0.25,
           17: 0.50, 18: 0.65, 19: 0.40, 20: 0.15, 21: 0.05, 22: 0.00}
WEEKEND = {6: 0.00, 7: 0.02, 8: 0.05, 9: 0.10, 10: 0.18, 11: 0.22, 12: 0.25, 13: 0.25, 14: 0.22, 15: 0.22, 16: 0.22,
           17: 0.25, 18: 0.25, 19: 0.20, 20: 0.12, 21: 0.06, 22: 0.02}
FIRST_DAY = datetime.date(2026, 11, 2)   # a Monday
N_DAYS = 28
SGT = datetime.timezone(datetime.timedelta(hours=8))


def read_ndjson(name):
    return [json.loads(line) for line in open(config.BUILD / name, encoding="utf-8")]


def write_ndjson(name, rows):
    with open(config.BUILD / name, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {name:30s} {len(rows):6,d} rows")


def unit(*parts):
    """A number in [0, 1) that depends only on MOCK_SEED and the parts."""
    digest = hashlib.sha256(":".join([str(MOCK_SEED), *map(str, parts)]).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2 ** 64


# ----------------------------------------------------------------------------- opening hours
def facility_hours(facilities):
    rows = []
    for layer, rule in HOURS.items():
        members = sorted((f for f in facilities if f["layer"] == layer), key=lambda f: f["facility_id"])

        def chosen(salt, share):
            """The round(share * n) facilities with the smallest hash for this salt."""
            ranked = sorted(members, key=lambda f: unit("hours", salt, f["facility_id"]))
            return {f["facility_id"] for f in ranked[: round(share * len(members))]}

        evening = chosen("evening", rule["evening"])
        saturday = chosen("saturday", rule["saturday"][0])
        sunday = chosen("sunday", rule["sunday"][0])
        for f in members:
            for i, day in enumerate(DAYS, 1):
                if i <= 5:
                    opens, closes = rule["weekday"][0], rule["evening_close"] if f["facility_id"] in evening else rule["weekday"][1]
                elif i == 6:
                    opens, closes = rule["saturday"][1:] if f["facility_id"] in saturday else (None, None)
                else:
                    opens, closes = rule["sunday"][1:] if f["facility_id"] in sunday else (None, None)
                rows.append({"facility_id": f["facility_id"], "layer": layer, "day_of_week": i, "day_name": day,
                             "is_open": opens is not None,
                             "open_time": f"{opens}:00" if opens else None, "close_time": f"{closes}:00" if closes else None,
                             "is_mock": True, "model_version": MODEL_VERSION})
    known = {f["layer"] for f in facilities}
    if known - set(HOURS):
        sys.exit(f"no opening-hours pattern for layers {sorted(known - set(HOURS))}")
    def open_count(layer, day, at):
        return sum(1 for r in rows if r["layer"] == layer and r["day_of_week"] == day and r["is_open"] and r["open_time"] <= at < r["close_time"])

    for layer in HOURS:
        n = sum(1 for f in facilities if f["layer"] == layer)
        print(f"  {layer:22s} {n:3d} facilities: open Wed 10:30 {open_count(layer, 3, '10:30:00'):2d}, Wed 19:30 {open_count(layer, 3, '19:30:00'):2d}, "
              f"Sat 15:00 {open_count(layer, 6, '15:00:00'):2d}, Sun 10:30 {open_count(layer, 7, '10:30:00'):2d}")
    return rows


# ----------------------------------------------------------------------------- road routes
def road_graph():
    nodes = {n["node_id"]: (n["lon"], n["lat"]) for n in read_ndjson("walk_nodes.ndjson")}
    adj = {}
    for e in read_ndjson("walk_edges.ndjson"):
        speed = ROAD_SPEED_KMH.get(e["highway"])
        if speed is None:
            continue
        seconds = e["length_m"] / (speed / 3.6)
        adj.setdefault(e["u"], []).append((e["v"], seconds, e["length_m"]))
        adj.setdefault(e["v"], []).append((e["u"], seconds, e["length_m"]))
    # Keep the largest connected piece: car parks and driveways that OSM does not join to a street
    # would otherwise capture an end point and leave it with no route.
    seen, best = set(), []
    for start in adj:
        if start in seen:
            continue
        piece, stack = [], [start]
        seen.add(start)
        while stack:
            u = stack.pop()
            piece.append(u)
            for v, _, _ in adj[u]:
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        if len(piece) > len(best):
            best = piece
    keep = set(best)
    return nodes, {u: edges for u, edges in adj.items() if u in keep}


def nearest_road_node(nodes, adj, lon, lat):
    best, best_d = None, math.inf
    for node_id in adj:
        x, y = nodes[node_id]
        if abs(x - lon) > 0.004 or abs(y - lat) > 0.004:
            continue
        d = geo.haversine_m(lon, lat, x, y)
        if d < best_d:
            best, best_d = node_id, d
    return best, best_d


def fastest_path(adj, source, target):
    """Dijkstra on travel time. Returns (seconds, metres, [node ids]) or None."""
    best = {source: 0.0}
    prev = {}
    heap = [(0.0, source)]
    while heap:
        t, u = heapq.heappop(heap)
        if u == target:
            break
        if t > best.get(u, math.inf):
            continue
        for v, seconds, metres in adj[u]:
            nt = t + seconds
            if nt < best.get(v, math.inf):
                best[v] = nt
                prev[v] = (u, metres)
                heapq.heappush(heap, (nt, v))
    if target not in best:
        return None
    path, metres, node = [target], 0.0, target
    while node != source:
        node, m = prev[node]
        metres += m
        path.append(node)
    return best[target], metres, path[::-1]


def transport_routes(centres):
    nodes, adj = road_graph()
    print(f"  road graph: {len(adj):,d} nodes on drivable roads")
    routes = []
    for c in sorted(centres, key=lambda c: c["subregion"]):
        a, a_snap = nearest_road_node(nodes, adj, c["lon"], c["lat"])
        for d in DESTINATIONS:
            b, b_snap = nearest_road_node(nodes, adj, d["lon"], d["lat"])
            if a is None or b is None or a_snap > MAX_SNAP_M or b_snap > MAX_SNAP_M:
                sys.exit(f"no road within {MAX_SNAP_M} m of {c['name']} ({a_snap:.0f} m) or {d['name']} ({b_snap:.0f} m)")
            found = fastest_path(adj, a, b)
            if found is None:
                sys.exit(f"no road route from {c['name']} to {d['name']}")
            seconds, metres, path = found
            line = [[c["lon"], c["lat"]]] + [[round(nodes[n][0], 6), round(nodes[n][1], 6)] for n in path] + [[d["lon"], d["lat"]]]
            straight = geo.haversine_m(c["lon"], c["lat"], d["lon"], d["lat"])
            routes.append({
                "selected_route_id": f"{c['centre_id']}-TO-{d['id']}",
                "display_name": f"{c['name']} to {d['name']}",
                "origin_centre_id": c["centre_id"], "origin_subregion": c["subregion"], "origin_name": c["name"],
                "destination_id": d["id"], "destination_name": d["name"], "destination_lon": d["lon"], "destination_lat": d["lat"],
                "distance_m": round(metres + a_snap + b_snap, 1), "straight_m": round(straight, 1),
                "static_duration_in_seconds": round(seconds + STOP_OVERHEAD_S, 1),
                "geojson": json.dumps({"type": "LineString", "coordinates": line}),
                "is_mock": True, "model_version": MODEL_VERSION,
            })
            r = routes[-1]
            print(f"  {r['selected_route_id']:28s} {r['distance_m'] / 1000:5.2f} km by road ({straight / 1000:4.2f} km straight), "
                  f"free-flow {r['static_duration_in_seconds'] / 60:4.1f} min")
            if metres + a_snap + b_snap < straight - 1:
                sys.exit("a road route is shorter than the straight line")
    return routes


# ----------------------------------------------------------------------------- travel times
def travel_times(routes):
    rows = []
    for r in routes:
        rid = r["selected_route_id"]
        rng = random.Random(f"{MOCK_SEED}:tt:{rid}")
        sensitivity = 0.6 + 0.9 * unit("sensitivity", rid)        # how much this route feels congestion
        morning = 0.7 + 0.6 * unit("morning", rid)                # above 1: worse in the morning, below 1: worse in the evening
        static = r["static_duration_in_seconds"]
        for day in range(N_DAYS):
            date = FIRST_DAY + datetime.timedelta(days=day)
            weekend = date.weekday() >= 5
            day_factor = math.exp(rng.gauss(0, 0.08))             # some days are slower throughout
            for hour, extra in sorted((WEEKEND if weekend else WEEKDAY).items()):
                lean = 1.0 if weekend else (morning if hour < 12 else 2 - morning)
                factor = (1 + sensitivity * extra * lean) * day_factor * math.exp(rng.gauss(0, 0.06))
                if extra >= 0.25 and rng.random() < 0.03:         # an incident on the way
                    factor *= rng.uniform(1.4, 2.0)
                local = datetime.datetime(date.year, date.month, date.day, hour, tzinfo=SGT)
                rows.append({"selected_route_id": rid, "display_name": r["display_name"],
                             "record_time": local.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "duration_in_seconds": round(max(static, static * factor), 1),
                             "static_duration_in_seconds": static, "is_mock": True})
    return rows


def main():
    if FIRST_DAY.weekday() != 0:
        sys.exit("FIRST_DAY must be a Monday")
    print("opening hours (MOCK)")
    write_ndjson("mock_facility_hours.ndjson", facility_hours(read_ndjson("facilities.ndjson")))
    print("transport routes (line and free-flow time from OpenStreetMap roads; travel times MOCK)")
    routes = transport_routes(read_ndjson("centres.ndjson"))
    write_ndjson("mock_transport_routes.ndjson", routes)
    write_ndjson("mock_travel_time.ndjson", travel_times(routes))


if __name__ == "__main__":
    main()
