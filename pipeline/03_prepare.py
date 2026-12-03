#!/usr/bin/env python3
"""Turn the raw public datasets into clean staging files for BigQuery (newline-delimited JSON).

Outputs in data/build/:
  subzones.ndjson       Queenstown subzones (URA Master Plan 2019), flagged if a demo sub-region
  blocks.ndjson         HDB blocks: footprint + HDB Property Information (unit mix), with sub-region
  facilities.ndjson     community touchpoints from six public layers, one schema
  centres.ndjson        one "assigned eldercare centre" per sub-region (see ASSIGNMENT RULE below)
  census_age.ndjson     Census 2020 residents by sub-region and age band
  census_hdb.ndjson     Census 2020 residents living in HDB flats by sub-region

ASSIGNMENT RULE (a demo assumption, not an official assignment):
  The proposal assumes each sub-region has one assigned eldercare centre. No such assignment is
  published, so the demo derives one: the eldercare service located inside the sub-region
  (public MOH "Eldercare Services" layer; if several, prefer a senior activity centre, then by
  name). Where the layer has no eldercare service in a sub-region, a stand-in facility is used
  and flagged is_stand_in = true (community club first, then family service centre).

Standard library only. Usage: python3 pipeline/03_prepare.py
"""
import collections
import csv
import json
import re
import sys

import config
import geo

AGE_BANDS = {
    "age_0_19": ["0_4", "5_9", "10_14", "15_19"],
    "age_20_39": ["20_24", "25_29", "30_34", "35_39"],
    "age_40_59": ["40_44", "45_49", "50_54", "55_59"],
    "age_60_64": ["60_64"],
    "age_65_74": ["65_69", "70_74"],
    "age_75_plus": ["75_79", "80_84", "85_89", "90andOver"],
}

# layer key -> (raw file, attribute names for name / block / street / building / postal / phone / url)
FACILITY_LAYERS = {
    "eldercare": ("eldercare_services", "NAME", "ADDRESSBLOCKHOUSENUMBER", "ADDRESSSTREETNAME", "ADDRESSBUILDINGNAME", "ADDRESSPOSTALCODE", None, "HYPERLINK"),
    "clinic": ("chas_clinics", "HCI_NAME", "BLK_HSE_NO", "STREET_NAME", "BUILDING_NAME", "POSTAL_CD", "HCI_TEL", None),
    "family_service": ("family_services", "NAME", "ADDRESSBLOCKHOUSENUMBER", "ADDRESSSTREETNAME", "ADDRESSBUILDINGNAME", "ADDRESSPOSTALCODE", "TELEPHONE", "HYPERLINK"),
    "social_service_agency": ("social_service_agencies", "NAME", "ADDRESSBLOCKHOUSENUMBER", "ADDRESSSTREETNAME", "ADDRESSBUILDINGNAME", "ADDRESSPOSTALCODE", None, "HYPERLINK"),
    "community_club": ("community_clubs", "NAME", "ADDRESSBLOCKHOUSENUMBER", "ADDRESSSTREETNAME", "ADDRESSBUILDINGNAME", "ADDRESSPOSTALCODE", None, "HYPERLINK"),
    "community_garden": ("community_in_bloom", "GARDEN_NAME", None, None, None, None, None, None),
}


def load_features(key):
    return json.loads((config.RAW / f"{key}.geojson").read_text(encoding="utf-8"))["features"]


def attributes(feature):
    """Some data.gov.sg layers are converted from KML and keep attributes in an HTML table."""
    props = dict(feature.get("properties") or {})
    html = props.get("Description")
    if isinstance(html, str) and "<th>" in html:
        props.update(dict(re.findall(r"<th>([^<]*)</th>\s*<td>([^<]*)</td>", html)))
    return props


def clean(value):
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text if text and text.lower() not in ("null", "na", "n.a.", "-") else None


def write_ndjson(name, rows):
    config.BUILD.mkdir(parents=True, exist_ok=True)
    path = config.BUILD / name
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"wrote {name:22s} {len(rows):5d} rows")


def census_section(file_key):
    """Rows of the 'Queenstown' section of a Census 2020 planning-area/subzone table."""
    rows = list(csv.reader(open(config.RAW / f"{file_key}.csv", encoding="utf-8-sig")))
    header, out, inside = rows[0], {}, False
    for r in rows[1:]:
        label = r[0].strip()
        if label.endswith("- Total"):
            inside = label.upper() == f"{config.PLANNING_AREA} - TOTAL"
            continue
        if inside:
            out[label.upper()] = dict(zip(header[1:], r[1:]))
    return out


def number(value):
    value = (value or "").strip().replace(",", "")
    return 0 if value in ("", "-", "na") else int(float(value))


def main():
    manifest = json.loads((config.RAW / "manifest.json").read_text())

    # ---- subzones -------------------------------------------------------------------------
    subzone_features = [f for f in load_features("subzone_mp2019") if f["properties"]["PLN_AREA_N"] == config.PLANNING_AREA]
    missing = set(config.SUBREGIONS) - {f["properties"]["SUBZONE_N"] for f in subzone_features}
    if missing:
        sys.exit(f"sub-regions missing from the subzone layer: {missing}")
    w, s, e, n = geo.bbox_of([f["geometry"] for f in subzone_features])

    def subzone_at(lon, lat):
        if not (w <= lon <= e and s <= lat <= n):
            return None
        for f in subzone_features:
            if geo.geometry_contains(f["geometry"], lon, lat):
                return f["properties"]["SUBZONE_N"]
        return None

    write_ndjson("subzones.ndjson", [
        {
            "subzone_code": f["properties"]["SUBZONE_C"],
            "subzone_name": f["properties"]["SUBZONE_N"],
            "planning_area": f["properties"]["PLN_AREA_N"],
            "is_subregion": f["properties"]["SUBZONE_N"] in config.SUBREGIONS,
            "source_area_m2": float(f["properties"]["SHAPE.AREA"]),
            "geojson": json.dumps(geo.normalise_polygon_geometry(f["geometry"])),
        }
        for f in sorted(subzone_features, key=lambda f: f["properties"]["SUBZONE_N"])
    ])

    # ---- HDB blocks: footprint <-> property information -----------------------------------
    footprints = []
    for f in load_features("hdb_existing_building"):
        lon, lat = geo.polygon_centroid(f["geometry"])
        zone = subzone_at(lon, lat)
        if zone:
            footprints.append({"p": f["properties"], "geom": f["geometry"], "lon": lon, "lat": lat, "subzone": zone})
    prop_rows = [r for r in csv.DictReader(open(config.RAW / "hdb_property_information.csv", encoding="utf-8-sig")) if r["bldg_contract_town"] == "QT"]

    # The footprint layer identifies streets by code, the property table by name. Match the two
    # by the overlap of their block-number sets (greedy, largest overlap first).
    by_code, by_street = collections.defaultdict(set), collections.defaultdict(set)
    for fp in footprints:
        by_code[fp["p"]["ST_COD"]].add(fp["p"]["BLK_NO"])
    for r in prop_rows:
        by_street[r["street"]].add(r["blk_no"])
    pairs = sorted(((len(cb & sb), c, st) for c, cb in by_code.items() for st, sb in by_street.items() if cb & sb), reverse=True)
    code_to_street, used = {}, set()
    for overlap, code, street in pairs:
        if code not in code_to_street and street not in used:
            code_to_street[code] = street
            used.add(street)
    # Guard against a wrong street match: every accepted pairing must cover at least 90% of the
    # code's blocks, and the street name must start with the same letter as the street code.
    for code, street in code_to_street.items():
        cover = len(by_code[code] & by_street[street]) / len(by_code[code])
        if cover < 0.9 or street[0] != code[0]:
            sys.exit(f"suspicious street match {code} -> {street} (cover {cover:.0%})")

    prop_by_key = {(r["blk_no"], r["street"]): r for r in prop_rows}
    blocks, unmatched = [], []
    for fp in footprints:
        p = fp["p"]
        r = prop_by_key.get((p["BLK_NO"], code_to_street.get(p["ST_COD"])))
        if r is None:
            unmatched.append((p["BLK_NO"], p["ST_COD"]))
            continue
        blocks.append({
            "block_id": str(p["POSTAL_COD"]),
            "blk_no": r["blk_no"],
            "street": r["street"],
            "address": f"BLK {r['blk_no']} {r['street']}",
            "postal_code": str(p["POSTAL_COD"]),
            "subzone_name": fp["subzone"],
            "is_subregion": fp["subzone"] in config.SUBREGIONS,
            "residential": r["residential"] == "Y",
            "year_completed": int(r["year_completed"]),
            "max_floor_lvl": int(r["max_floor_lvl"]),
            "total_dwelling_units": int(r["total_dwelling_units"]),
            "units_rental_1_2_room": int(r["1room_rental"]) + int(r["2room_rental"]),
            "units_rental_other": int(r["3room_rental"]) + int(r["other_room_rental"]),
            "units_sold_studio": int(r["studio_apartment_sold"]),
            "units_sold_1_2_room": int(r["1room_sold"]) + int(r["2room_sold"]),
            "units_sold_3_room": int(r["3room_sold"]),
            "units_sold_4_room": int(r["4room_sold"]),
            "units_sold_5_room_exec": int(r["5room_sold"]) + int(r["exec_sold"]) + int(r["multigen_sold"]),
            "lon": round(fp["lon"], 7),
            "lat": round(fp["lat"], 7),
            "geojson": json.dumps(geo.normalise_polygon_geometry(fp["geom"])),
        })
    if len({b["block_id"] for b in blocks}) != len(blocks):
        sys.exit("block_id (postal code) is not unique")
    blocks.sort(key=lambda b: b["block_id"])
    write_ndjson("blocks.ndjson", blocks)
    print(f"      footprints in Queenstown: {len(footprints)}, matched to property rows: {len(blocks)}, unmatched footprints: {unmatched}")
    print(f"      property rows (town QT): {len(prop_rows)}, residential blocks: {sum(b['residential'] for b in blocks)}, dwelling units: {sum(b['total_dwelling_units'] for b in blocks if b['residential']):,d}")

    # ---- facilities -----------------------------------------------------------------------
    facilities = []
    for layer, (file_key, k_name, k_blk, k_street, k_bldg, k_postal, k_phone, k_url) in FACILITY_LAYERS.items():
        src = manifest[file_key]
        count = 0
        for i, f in enumerate(load_features(file_key)):
            if f["geometry"]["type"] != "Point":
                continue
            lon, lat = float(f["geometry"]["coordinates"][0]), float(f["geometry"]["coordinates"][1])
            zone = subzone_at(lon, lat)
            if not zone:
                continue
            a = attributes(f)
            street = " ".join(x for x in (clean(a.get(k_blk)) if k_blk else None, clean(a.get(k_street)) if k_street else None) if x) or None
            count += 1
            facilities.append({
                "facility_id": f"{layer}-{i:04d}",
                "layer": layer,
                "name": clean(a.get(k_name)) or "(unnamed)",
                "address": street,
                "building": clean(a.get(k_bldg)) if k_bldg else None,
                "postal_code": clean(a.get(k_postal)) if k_postal else None,
                "phone": clean(a.get(k_phone)) if k_phone else None,
                "website": clean(a.get(k_url)) if k_url else None,
                "subzone_name": zone,
                "is_subregion": zone in config.SUBREGIONS,
                "lon": round(lon, 7),
                "lat": round(lat, 7),
                "source_dataset": src["title"],
                "source_last_updated": src["last_updated"][:10],
            })
        print(f"      {layer:22s} {count:3d} in Queenstown planning area")
    write_ndjson("facilities.ndjson", facilities)

    # ---- assigned centre per sub-region (demo assumption) ----------------------------------
    def in_zone(layer, zone):
        return sorted((f for f in facilities if f["layer"] == layer and f["subzone_name"] == zone), key=lambda f: f["name"])

    centres = []
    for zone in config.SUBREGIONS:
        eldercare = in_zone("eldercare", zone)
        if eldercare:
            activity = [f for f in eldercare if re.search(r"activity centre|\bSAC\b", f["name"], re.I)]
            pick, stand_in = (activity or eldercare)[0], False
            basis = "Eldercare service located in the sub-region (public MOH Eldercare Services layer)"
            if len(eldercare) > 1:
                basis += f"; chosen from {len(eldercare)} candidates, senior activity centre preferred"
        else:
            candidates = in_zone("community_club", zone) or in_zone("family_service", zone)
            if not candidates:
                sys.exit(f"no stand-in facility available for {zone}")
            pick, stand_in = candidates[0], True
            basis = f"STAND-IN: the public eldercare layer has no service in this sub-region; using a {pick['layer'].replace('_', ' ')} as a placeholder location"
        centres.append({
            "centre_id": "C-" + zone.replace(" ", "-"),
            "subregion": zone,
            "name": pick["name"],
            "address": pick["address"],
            "postal_code": pick["postal_code"],
            "source_layer": pick["layer"],
            "source_facility_id": pick["facility_id"],
            "is_stand_in": stand_in,
            "assignment_basis": basis,
            "lon": pick["lon"],
            "lat": pick["lat"],
        })
    write_ndjson("centres.ndjson", centres)
    for c in centres:
        print(f"      {c['subregion']:15s} -> {c['name'][:52]:52s} {'[stand-in]' if c['is_stand_in'] else ''}")

    # ---- census ---------------------------------------------------------------------------
    age = census_section("census2020_subzone_age_sex")
    hdb = census_section("census2020_subzone_dwelling")
    age_rows, hdb_rows = [], []
    for zone in config.SUBREGIONS:
        if zone not in age or zone not in hdb:
            sys.exit(f"{zone} missing from a census table")
        row = {"subregion": zone, "residents_total": number(age[zone]["Total_Total"])}
        for band, groups in AGE_BANDS.items():
            row[band] = sum(number(age[zone][f"Total_{g}"]) for g in groups)
        age_rows.append(row)
        hdb_rows.append({
            "subregion": zone,
            "residents_total": number(hdb[zone]["Total"]),
            "residents_hdb": number(hdb[zone]["HDBDwellings_Total"]),
            "residents_hdb_1_2_room": number(hdb[zone]["HDBDwellings_1_and2_RoomFlats1"]),
        })
    write_ndjson("census_age.ndjson", age_rows)
    write_ndjson("census_hdb.ndjson", hdb_rows)
    for a, h in zip(age_rows, hdb_rows):
        bands = sum(a[b] for b in AGE_BANDS)
        print(f"      {a['subregion']:15s} residents {a['residents_total']:6d} (bands sum {bands:6d})  in HDB {h['residents_hdb']:6d}  65+ {a['age_65_74'] + a['age_75_plus']:5d}")


if __name__ == "__main__":
    main()
