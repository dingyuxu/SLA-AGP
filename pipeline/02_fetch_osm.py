#!/usr/bin/env python3
"""Fetch the OpenStreetMap ways that make up the walking network around the sub-regions.

OpenStreetMap is used here as a stand-in for SLA OneMap routing: OneMap's routing and search
APIs need a registered account token, which this demo does not have. Data (c) OpenStreetMap
contributors, ODbL.

Usage: python3 pipeline/02_fetch_osm.py [--force]
"""
import json
import sys
import time
import urllib.parse
import urllib.request

import config
import geo

OUT = config.RAW / "osm_highways.json"


def study_bbox():
    features = json.loads((config.RAW / "subzone_mp2019.geojson").read_text(encoding="utf-8"))["features"]
    geoms = [
        f["geometry"]
        for f in features
        if f["properties"]["PLN_AREA_N"] == config.PLANNING_AREA and f["properties"]["SUBZONE_N"] in config.SUBREGIONS
    ]
    if len(geoms) != len(config.SUBREGIONS):
        sys.exit(f"expected {len(config.SUBREGIONS)} sub-region polygons, found {len(geoms)}")
    w, s, e, n = geo.bbox_of(geoms)
    m = config.OSM_MARGIN_DEG
    return (s - m, w - m, n + m, e + m)  # Overpass order: south, west, north, east


def main():
    if OUT.exists() and "--force" not in sys.argv:
        print(f"have  {OUT.name} {OUT.stat().st_size:,d} B")
        return
    s, w, n, e = study_bbox()
    query = f'[out:json][timeout:180];way["highway"]({s:.6f},{w:.6f},{n:.6f},{e:.6f});out body;>;out skel qt;'
    body = urllib.parse.urlencode({"data": query}).encode()
    last_error = None
    for url in config.OVERPASS_URLS:
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "sla-igp-demo/0.1 (internal demo)"})
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=240) as r:
                raw = r.read()
            data = json.loads(raw)
            ways = sum(1 for el in data["elements"] if el["type"] == "way")
            nodes = sum(1 for el in data["elements"] if el["type"] == "node")
            if ways == 0:
                raise RuntimeError("no ways returned")
            data["_fetch"] = {"endpoint": url, "bbox_swne": [s, w, n, e], "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            OUT.write_text(json.dumps(data), encoding="utf-8")
            print(f"saved {OUT.name}: {ways:,d} ways, {nodes:,d} nodes, {len(raw):,d} B in {time.time() - t0:.1f}s from {url}")
            print(f"      OSM base timestamp: {data.get('osm3s', {}).get('timestamp_osm_base')}")
            return
        except Exception as ex:  # noqa: BLE001 - try the next mirror
            last_error = ex
            print(f"      {url}: {ex!r}")
    sys.exit(f"all Overpass endpoints failed: {last_error!r}")


if __name__ == "__main__":
    main()
