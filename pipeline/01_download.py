#!/usr/bin/env python3
"""Download the public source datasets for the demo from data.gov.sg.

Every dataset is public open data (Singapore Open Data Licence). Nothing here needs
credentials. A manifest with dataset id, title, last-updated date, size and SHA-256
is written next to the files so the demo's provenance can be shown.

Usage: python3 pipeline/01_download.py            (re-uses files already downloaded)
       python3 pipeline/01_download.py --force    (download again)
"""
import hashlib
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"

# key -> (dataset id, file extension). Keys become file names and BigQuery staging names.
DATASETS = {
    # Boundaries
    "subzone_mp2019": ("d_8594ae9ff96d0c708bc2af633048edfb", "geojson"),
    "electoral_2025": ("d_7ddf956dfc1c59080bf95bba1c58a5d2", "geojson"),
    # Housing
    "hdb_existing_building": ("d_16b157c52ed637edd6ba1232e026258d", "geojson"),
    "hdb_property_information": ("d_17f5382f26140b1fdae0ba2ef6239d2f", "csv"),
    # Population (Census of Population 2020, by subzone)
    "census2020_subzone_age_sex": ("d_d95ae740c0f8961a0b10435836660ce0", "csv"),
    "census2020_subzone_dwelling": ("d_7f243956483d5901f237e6f87b096636", "csv"),
    # Community touchpoints (use case 2)
    "eldercare_services": ("d_f0fd1b3643ed8bd34bd403dedd7c1533", "geojson"),
    "chas_clinics": ("d_548c33ea2d99e29ec63a7cc9edcccedc", "geojson"),
    "family_services": ("d_add23c06f7267e799185c79ccaa2099b", "geojson"),
    "social_service_agencies": ("d_736e30b5a0111242dfde98d7b32cfda2", "geojson"),
    "community_clubs": ("d_9de02d3fb33d96da1855f4fbef549a0f", "geojson"),
    "community_in_bloom": ("d_f91a8b057cfb2bebf2e531ad8061e1c1", "geojson"),
}

UA = {"User-Agent": "sla-igp-demo/0.1 (internal demo; data.gov.sg open data)"}
META = "https://api-production.data.gov.sg/v2/public/api/datasets/{}/metadata"
POLL = "https://api-open.data.gov.sg/v1/public/api/datasets/{}/poll-download"


def open_with_backoff(url, timeout):
    """GET with polite retries: data.gov.sg rate-limits anonymous clients (HTTP 429).

    Honours Retry-After when the server sends it; otherwise backs off 10 s, 20 s, 40 s...
    """
    delay = 10
    for attempt in range(7):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 6:
                raise
            wait = int(e.headers.get("Retry-After") or delay)
            print(f"      rate limited (429); waiting {wait}s", flush=True)
            time.sleep(wait)
            delay = min(delay * 2, 120)


def get_json(url):
    with open_with_backoff(url, 60) as r:
        return json.load(r)


def download_url(dataset_id):
    """The poll endpoint returns a short-lived signed URL once the file is ready."""
    for _ in range(20):
        d = get_json(POLL.format(dataset_id))
        url = (d.get("data") or {}).get("url")
        if url:
            return url
        time.sleep(3)
    raise RuntimeError(f"{dataset_id}: no download URL after polling: {d}")


def main():
    force = "--force" in sys.argv
    RAW.mkdir(parents=True, exist_ok=True)
    manifest_path = RAW / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}

    for key, (dataset_id, ext) in DATASETS.items():
        dest = RAW / f"{key}.{ext}"
        if dest.exists() and not force and key in manifest:
            print(f"have  {key:28s} {dest.stat().st_size:>10,d} B")
            continue
        meta = get_json(META.format(dataset_id)).get("data", {})
        time.sleep(2)
        with open_with_backoff(download_url(dataset_id), 300) as r:
            body = r.read()
        dest.write_bytes(body)
        manifest[key] = {
            "dataset_id": dataset_id,
            "title": meta.get("name"),
            "agency": meta.get("managedBy"),
            "last_updated": meta.get("lastUpdatedAt"),
            "source_page": f"https://data.gov.sg/datasets/{dataset_id}/view",
            "file": dest.name,
            "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        print(f"saved {key:28s} {len(body):>10,d} B  {meta.get('name')}", flush=True)
        time.sleep(3)

    missing = [k for k in DATASETS if not (RAW / f"{k}.{DATASETS[k][1]}").exists()]
    if missing:
        sys.exit(f"missing after download: {missing}")
    print(f"ok: {len(DATASETS)} datasets in {RAW}")


if __name__ == "__main__":
    main()
