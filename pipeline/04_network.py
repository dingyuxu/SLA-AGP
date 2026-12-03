#!/usr/bin/env python3
"""Build the walking network and the block-to-centre walking-distance matrix.

Input : data/raw/osm_highways.json, data/build/blocks.ndjson, data/build/centres.ndjson
Output: data/build/walk_nodes.ndjson   node_id, lon, lat
        data/build/walk_edges.ndjson   u, v, length_m, highway, osm_way_id
        data/build/block_access.ndjson block_id, node_id, snap_m   (several nodes per block)
        data/build/centre_access.ndjson centre_id, node_id, snap_m
        data/build/walk_matrix.ndjson  block_id, centre_id, walk_m, straight_m

walk_m = the shortest of: (metres from the building to one of its access nodes)
                        + (shortest path over the network)
                        + (metres from one of the centre's access nodes to the centre).
See BLOCK_ACCESS_MARGIN_M in config.py for how buildings connect to the network.

Standard library only. Usage: python3 pipeline/04_network.py
"""
import json
import statistics
import sys

import config
import geo

sys.path.insert(0, str(config.ROOT / "services" / "geo_api"))
import walknet  # noqa: E402  (shared with the Geo Analytics API)


def read_ndjson(name):
    return [json.loads(line) for line in open(config.BUILD / name, encoding="utf-8")]


def write_ndjson(name, rows):
    with open(config.BUILD / name, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    print(f"wrote {name:22s} {len(rows):7,d} rows")


def walkable(tags):
    if tags.get("highway") not in config.WALKABLE_HIGHWAYS:
        return False
    foot = tags.get("foot")
    if foot == "no":
        return False
    if tags.get("access") in ("private", "no") and foot not in ("yes", "designated", "permissive"):
        return False
    return True


def main():
    osm = json.loads((config.RAW / "osm_highways.json").read_text(encoding="utf-8"))
    coords = {el["id"]: (el["lon"], el["lat"]) for el in osm["elements"] if el["type"] == "node"}
    ways = [el for el in osm["elements"] if el["type"] == "way" and walkable(el.get("tags", {}))]
    print(f"OSM ways: {sum(1 for el in osm['elements'] if el['type'] == 'way'):,d} total, {len(ways):,d} walkable")

    # ---- edges, with long segments split so nearest-node snapping is accurate -------------
    node_xy = {}          # our node id -> (lon, lat)
    osm_to_id = {}        # OSM node id -> our node id
    edges = []            # (u, v, length_m, highway, osm_way_id)
    seen_pairs = set()

    def node_for_osm(osm_id):
        if osm_id not in osm_to_id:
            osm_to_id[osm_id] = len(node_xy)
            node_xy[osm_to_id[osm_id]] = coords[osm_id]
        return osm_to_id[osm_id]

    def add_edge(u, v, highway, way_id):
        if u == v or (min(u, v), max(u, v)) in seen_pairs:
            return
        seen_pairs.add((min(u, v), max(u, v)))
        (x0, y0), (x1, y1) = node_xy[u], node_xy[v]
        edges.append((u, v, walknet.haversine_m(x0, y0, x1, y1), highway, way_id))

    for way in ways:
        refs = [r for r in way["nodes"] if r in coords]
        for a, b in zip(refs, refs[1:]):
            u, v = node_for_osm(a), node_for_osm(b)
            (x0, y0), (x1, y1) = node_xy[u], node_xy[v]
            pieces = max(1, int(walknet.haversine_m(x0, y0, x1, y1) // config.DENSIFY_MAX_M) + 1)
            prev = u
            for k in range(1, pieces):
                mid = len(node_xy)
                t = k / pieces
                node_xy[mid] = (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
                add_edge(prev, mid, way["tags"]["highway"], way["id"])
                prev = mid
            add_edge(prev, v, way["tags"]["highway"], way["id"])

    graph = walknet.WalkGraph(((i, x, y) for i, (x, y) in node_xy.items()), ((u, v, m) for u, v, m, _, _ in edges))
    component = set(graph.largest_component())
    kept_edges = [e for e in edges if e[0] in component]
    total_km = sum(e[2] for e in edges) / 1000
    kept_km = sum(e[2] for e in kept_edges) / 1000
    print(f"graph: {len(node_xy):,d} nodes, {len(edges):,d} edges, {total_km:.1f} km")
    print(f"largest connected component: {len(component):,d} nodes, {len(kept_edges):,d} edges, {kept_km:.1f} km ({kept_km / total_km:.1%} of length)")

    # Renumber the kept nodes 0..N-1.
    renumber = {old: new for new, old in enumerate(sorted(component))}
    nodes_out = [{"node_id": renumber[i], "lon": round(node_xy[i][0], 7), "lat": round(node_xy[i][1], 7)} for i in sorted(component)]
    edges_out = [{"u": renumber[u], "v": renumber[v], "length_m": round(m, 2), "highway": hw, "osm_way_id": wid} for u, v, m, hw, wid in kept_edges]
    graph = walknet.WalkGraph(((n["node_id"], n["lon"], n["lat"]) for n in nodes_out), ((e["u"], e["v"], e["length_m"]) for e in edges_out))

    # ---- access points --------------------------------------------------------------------
    blocks = [b for b in read_ndjson("blocks.ndjson") if b["residential"] and b["is_subregion"]]
    centres = read_ndjson("centres.ndjson")
    block_access, centre_access, fallback = [], [], 0
    footprint = {b["block_id"]: json.loads(b["geojson"]) for b in blocks}
    for b in blocks:
        geom = footprint[b["block_id"]]
        w, s, e, n = geo.bbox_of([geom])
        reach = walknet.haversine_m(w, s, e, n) / 2 + config.BLOCK_ACCESS_MARGIN_M
        near = [(node, geo.distance_to_geometry_m(geom, graph.lon[node], graph.lat[node])) for node, _ in graph.nodes_within(b["lon"], b["lat"], reach)]
        near = [(node, d) for node, d in near if d <= config.BLOCK_ACCESS_MARGIN_M]
        if not near:  # no network node close to the building: link the nearest one
            node, _ = graph.nearest_node(b["lon"], b["lat"])
            near = [(node, geo.distance_to_geometry_m(geom, graph.lon[node], graph.lat[node]))]
            fallback += 1
        block_access += [{"block_id": b["block_id"], "node_id": node, "snap_m": round(d, 1)} for node, d in near]
    for c in centres:
        centre_access += [{"centre_id": c["centre_id"], "node_id": node, "snap_m": round(d, 1)} for node, d in graph.access_points(c["lon"], c["lat"], config.POINT_ACCESS_RADIUS_M)]
    per_block = [sum(1 for a in block_access if a["block_id"] == b["block_id"]) for b in blocks]
    print(f"block access nodes: median {statistics.median(per_block):.0f} per block, min {min(per_block)}, max {max(per_block)}; {fallback} blocks linked by nearest node only")
    print("centre access nodes:", {c["centre_id"]: sum(1 for a in centre_access if a["centre_id"] == c["centre_id"]) for c in centres})

    # ---- matrix ---------------------------------------------------------------------------
    matrix, unreachable = [], 0
    b_access = {}
    for a in block_access:
        b_access.setdefault(a["block_id"], []).append((a["node_id"], a["snap_m"]))
    for c in centres:
        dist = graph.distances_from([(a["node_id"], a["snap_m"]) for a in centre_access if a["centre_id"] == c["centre_id"]])
        for b in blocks:
            options = [dist[node] + snap for node, snap in b_access[b["block_id"]] if node in dist]
            if not options:
                unreachable += 1
                continue
            matrix.append({
                "block_id": b["block_id"],
                "centre_id": c["centre_id"],
                "walk_m": round(min(options), 1),
                # straight line from the centre to the nearest point of the building
                "straight_m": round(geo.distance_to_geometry_m(footprint[b["block_id"]], c["lon"], c["lat"]), 1),
            })
    if unreachable:
        sys.exit(f"{unreachable} block-centre pairs are not connected by the network")
    ratios = [m["walk_m"] / m["straight_m"] for m in matrix if m["straight_m"] > 50]
    shorter = [m for m in matrix if m["walk_m"] < m["straight_m"] - 2.0]
    print(f"matrix: {len(matrix):,d} pairs ({len(blocks)} blocks x {len(centres)} centres)")
    print(f"detour factor walk/straight: median {statistics.median(ratios):.2f}, p5 {sorted(ratios)[int(len(ratios) * 0.05)]:.2f}, p95 {sorted(ratios)[int(len(ratios) * 0.95)]:.2f}, max {max(ratios):.2f}")
    if shorter:
        sys.exit(f"{len(shorter)} pairs have a walking distance shorter than the straight line: {shorter[:3]}")

    write_ndjson("walk_nodes.ndjson", nodes_out)
    write_ndjson("walk_edges.ndjson", edges_out)
    write_ndjson("block_access.ndjson", block_access)
    write_ndjson("centre_access.ndjson", centre_access)
    write_ndjson("walk_matrix.ndjson", matrix)
    write_ndjson("network_meta.ndjson", [{
        "source": "OpenStreetMap via Overpass API (ODbL), stand-in for SLA OneMap routing",
        "osm_base_timestamp": osm.get("osm3s", {}).get("timestamp_osm_base"),
        "nodes": len(nodes_out),
        "edges": len(edges_out),
        "length_km": round(kept_km, 1),
        "densify_max_m": config.DENSIFY_MAX_M,
        "block_access_margin_m": config.BLOCK_ACCESS_MARGIN_M,
        "point_access_radius_m": config.POINT_ACCESS_RADIUS_M,
    }])


if __name__ == "__main__":
    main()
