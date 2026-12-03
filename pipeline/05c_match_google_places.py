#!/usr/bin/env python3
"""Match the public facility register to Google Maps places and keep ONLY the place IDs.

Why only IDs: the Google Maps Platform terms do not allow Places content (names, addresses,
opening hours, coordinates) to be stored; the place ID is the one value that may be kept. The
portal uses the stored ID to fetch a facility's opening hours live when a user opens it on the
Google basemap. Nothing else from Google is written to disk by this script, and it prints counts
only.

How a facility is matched:
  1. Text Search (New) for "<name> <address>", restricted to a box of about 165 m around the
     facility's own coordinates (data.gov.sg). If nothing is accepted, a second search for the
     name alone in the same box.
  2. A result is accepted when its Google name shares enough distinctive words with the register
     name (NAME_MATCH). The Google name is compared in memory and then discarded.
Community gardens are left out: they are not places with opening hours.

Billing: the search asks for the name and the opening hours of each result (to count how many
matched places have hours), which is the Text Search Enterprise SKU. About 90 to 180 requests.

Input : data/build/facilities.ndjson
Output: data/build/facility_places.ndjson   facility_id, google_place_id, match_method, matched_on

Needs the Places API (New) enabled and a token:
  export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<account>)
Standard library only. Usage: python3 pipeline/05c_match_google_places.py
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import config

LAYERS = ["eldercare", "clinic", "family_service", "social_service_agency", "community_club"]
BOX_DEG = 0.0015          # about 165 m each way
NAME_MATCH = 0.5          # share of the distinctive words of the shorter name found in the other
GENERIC = {"the", "of", "and", "at", "for", "pte", "ltd", "llp", "singapore", "centre", "center", "clinic", "clinics", "medical", "family",
           "service", "services", "surgery", "care", "senior", "seniors", "activity", "community", "club", "cc", "branch", "blk", "block"}
URL = "https://places.googleapis.com/v1/places:searchText"
FIELDS = "places.id,places.displayName,places.regularOpeningHours.weekdayDescriptions"


def read_ndjson(name):
    return [json.loads(line) for line in open(config.BUILD / name, encoding="utf-8")]


def words(text):
    return {w for w in re.sub(r"[^a-z0-9]+", " ", (text or "").lower().replace("&", " and ")).split() if w}


def similarity(ours, theirs):
    """Share of the shorter name's distinctive words that the other name has (all words if none is distinctive)."""
    a, b = words(ours), words(theirs)
    da, db = a - GENERIC, b - GENERIC
    if da and db:
        a, b = da, db
    if not a or not b:
        return 0.0
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    return len(small & large) / len(small)


def search(token, query, lon, lat):
    body = {"textQuery": query, "pageSize": 5, "regionCode": "SG", "languageCode": "en",
            "locationRestriction": {"rectangle": {"low": {"latitude": lat - BOX_DEG, "longitude": lon - BOX_DEG},
                                                  "high": {"latitude": lat + BOX_DEG, "longitude": lon + BOX_DEG}}}}
    for attempt in range(4):
        req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": f"Bearer {token}", "X-Goog-User-Project": config.PROJECT_ID, "Content-Type": "application/json",
            "X-Goog-FieldMask": FIELDS, "X-Goog-Maps-Solution-ID": "gmp_git_agentskills_v1"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r).get("places", [])
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            sys.exit(f"Places API returned {e.code}: {e.read().decode()[:300]}")
    return []


def main():
    config.require_project()
    token = os.environ.get("GOOGLE_OAUTH_ACCESS_TOKEN")
    if not token:
        sys.exit("set GOOGLE_OAUTH_ACCESS_TOKEN (see the docstring)")
    facilities = sorted((f for f in read_ndjson("facilities.ndjson") if f["layer"] in LAYERS), key=lambda f: f["facility_id"])
    today = datetime.date.today().isoformat()
    rows, stats, requests = [], {layer: [0, 0, 0] for layer in LAYERS}, 0   # per layer: facilities, matched, matched with opening hours
    for f in facilities:
        stats[f["layer"]][0] += 1
        best = None
        for method, query in (("name and address", f"{f['name']} {f['address'] or ''} Singapore {f['postal_code'] or ''}"), ("name only", f"{f['name']} Singapore")):
            requests += 1
            scored = [(similarity(f["name"], (p.get("displayName") or {}).get("text")), p) for p in search(token, query.strip(), f["lon"], f["lat"])]
            scored = [s for s in scored if s[0] >= NAME_MATCH]
            if scored:
                best = (method, max(scored, key=lambda s: s[0])[1])
                break
            time.sleep(0.05)
        if best:
            method, place = best
            stats[f["layer"]][1] += 1
            stats[f["layer"]][2] += bool((place.get("regularOpeningHours") or {}).get("weekdayDescriptions"))
            rows.append({"facility_id": f["facility_id"], "google_place_id": place["id"], "match_method": f"{method}, within 165 m of the register location", "matched_on": today})
    with open(config.BUILD / "facility_places.ndjson", "w", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row) + "\n")
    for layer, (n, matched, hours) in stats.items():
        print(f"  {layer:22s} {n:3d} facilities: {matched:3d} matched to a Google Maps place, {hours:3d} of those have opening hours")
    total = [sum(s[i] for s in stats.values()) for i in range(3)]
    print(f"wrote facility_places.ndjson {len(rows)} rows (place IDs only); {total[1]} of {total[0]} matched, {total[2]} with opening hours; {requests} search requests")
    if len({r["google_place_id"] for r in rows}) != len(rows):
        print(f"  note: {len(rows) - len({r['google_place_id'] for r in rows})} facilities share a place with another facility")


if __name__ == "__main__":
    main()
