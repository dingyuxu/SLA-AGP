#!/usr/bin/env python3
"""Generate SYNTHETIC block-level demographics for the demo.

Real block-level resident counts (and "seniors living alone") are agency data that the demo
does not have. This script fabricates plausible numbers so that the three use cases have
something to aggregate. They are NOT statistics and must not be quoted as such.

What is real: the sub-region totals the blocks are fitted to.
  * Census of Population 2020: residents living in HDB flats, per subzone.
  * Census of Population 2020: age distribution of all residents, per subzone.
  * Census of Population 2020: males and females by age group, per subzone.
  * HDB Property Information: dwelling units and unit mix per block.
What is made up: how those totals are split across blocks, and everything about living alone.

Model (deterministic; change SYNTH_SEED in config.py to get another draw):
  1. Residents per block: the subzone's HDB residents are shared out in proportion to
     dwelling units, with small flats counted as smaller households.
  2. Age bands per block: the subzone's age distribution, tilted towards older bands in blocks
     with many small or rental flats, then rescaled (iterative proportional fitting) so block
     totals and subzone age totals are both respected, then rounded.
  3. Seniors living alone: a share of the block's residents aged 65+, higher where there are
     more 1-2 room rental flats and studio apartments, plus a little noise.
  4. Women and men (added 1 Dec 2026; steps 1 to 3 and their figures are unchanged): in each
     sub-region and age band, the Census 2020 share of females is applied to the band's HDB
     residents and the resulting number of women is shared out over the blocks in proportion
     to the band. Seniors living alone are split by the block's share of women aged 65+,
     tilted towards women (SEX_ALONE_ODDS) plus a little noise. The Census has no figure for
     living alone by sex at this level, so that split is an assumption.
  5. Profile of seniors and households (added 1 Dec 2026; steps 1 to 4 and their figures are
     unchanged). NO real figure stands behind any of these; every rate is an assumption chosen
     to look plausible, plus a little noise per block:
       seniors with limited mobility      more where more of the block's seniors are 75+
       seniors living with dementia       more where more of the block's seniors are 75+
       seniors on financial assistance    more in blocks with rental and small flats
       seniors not enrolled with any      more the farther the block is on foot from the nearest
         eldercare centre                 assigned centre
       households                         dwelling units times an occupancy of about 96%
       households in rental flats         households times the block's share of rental units
                                          (HDB Property Information, a real unit mix)
       households with children           from the block's residents aged 0 to 19

Output: data/build/block_demographics.ndjson
        data/build/census_sex.ndjson   REAL Census 2020 residents by sub-region, sex and age band
Standard library only. Usage: python3 pipeline/05_synth_demographics.py
"""
import csv
import json
import random
import sys

import config

BANDS = ["age_0_19", "age_20_39", "age_40_59", "age_60_64", "age_65_74", "age_75_plus"]
MODEL_VERSION = "synthetic-v3"   # v1 + women and men (v2) + profile of seniors and households (v3); earlier fields are unchanged

# Census 2020 five-year age groups in each band (same mapping as pipeline/03_prepare.py).
BAND_GROUPS = {
    "age_0_19": ["0_4", "5_9", "10_14", "15_19"],
    "age_20_39": ["20_24", "25_29", "30_34", "35_39"],
    "age_40_59": ["40_44", "45_49", "50_54", "55_59"],
    "age_60_64": ["60_64"],
    "age_65_74": ["65_69", "70_74"],
    "age_75_plus": ["75_79", "80_84", "85_89", "90andOver"],
}
SENIOR = ("age_65_74", "age_75_plus")
# Step 4: odds that a senior living alone is a woman, relative to the block's share of women aged 65+.
SEX_ALONE_ODDS, SEX_ALONE_NOISE = 1.25, 0.05

# How strongly the share of small flats in a block shifts its age mix (step 2).
TILT = {"age_0_19": -0.5, "age_20_39": -0.3, "age_40_59": -0.2, "age_60_64": 0.4, "age_65_74": 1.0, "age_75_plus": 1.4}
# Step 3: share of residents aged 65+ who live alone = BASE + SLOPE * small-flat share +/- NOISE.
ALONE_BASE, ALONE_SLOPE, ALONE_NOISE = 0.08, 0.30, 0.03


def read_ndjson(name):
    return [json.loads(line) for line in open(config.BUILD / name, encoding="utf-8")]


def census_by_sex():
    """REAL figures: {sub-region: {"female" | "male": {"residents_total": n, band: n, ...}}} from the Census 2020 table."""
    rows = list(csv.reader(open(config.RAW / "census2020_subzone_age_sex.csv", encoding="utf-8-sig")))
    header, out, inside = rows[0], {}, False
    for r in rows[1:]:
        label = r[0].strip()
        if label.endswith("- Total"):
            inside = label.upper() == f"{config.PLANNING_AREA} - TOTAL"
            continue
        if inside and label.upper() in config.SUBREGIONS:
            raw = dict(zip(header[1:], r[1:]))

            def number(key):
                value = (raw[key] or "").strip().replace(",", "")
                return 0 if value in ("", "-", "na") else int(float(value))

            out[label.upper()] = {
                sex: {"residents_total": number(f"{prefix}_Total"),
                      **{band: sum(number(f"{prefix}_{g}") for g in groups) for band, groups in BAND_GROUPS.items()}}
                for sex, prefix in (("female", "Females"), ("male", "Males"))}
    missing = set(config.SUBREGIONS) - set(out)
    if missing:
        sys.exit(f"census table has no rows for {sorted(missing)}")
    return out


def apportion(total, weights):
    """Largest-remainder rounding: non-negative integers that sum exactly to total."""
    s = sum(weights)
    if s <= 0:
        return [0] * len(weights)
    exact = [total * w / s for w in weights]
    out = [int(x) for x in exact]
    order = sorted(range(len(weights)), key=lambda i: exact[i] - out[i], reverse=True)
    for i in order[: total - sum(out)]:
        out[i] += 1
    return out


def main():
    blocks = [b for b in read_ndjson("blocks.ndjson") if b["residential"] and b["is_subregion"]]
    census_age = {r["subregion"]: r for r in read_ndjson("census_age.ndjson")}
    census_hdb = {r["subregion"]: r for r in read_ndjson("census_hdb.ndjson")}
    census_sex = census_by_sex()
    nearest_centre_m = {}   # block -> walking distance to the nearest assigned centre (step 5)
    for m in read_ndjson("walk_matrix.ndjson"):
        nearest_centre_m[m["block_id"]] = min(m["walk_m"], nearest_centre_m.get(m["block_id"], float("inf")))
    rows = []

    for zone in config.SUBREGIONS:
        zb = sorted((b for b in blocks if b["subzone_name"] == zone), key=lambda b: b["block_id"])
        if not zb:
            sys.exit(f"no residential blocks in {zone}")
        small = [(b["units_rental_1_2_room"] + b["units_sold_studio"] + b["units_sold_1_2_room"]) / b["total_dwelling_units"] for b in zb]

        # 1. residents per block
        hdb_residents = census_hdb[zone]["residents_hdb"]
        pop = apportion(hdb_residents, [b["total_dwelling_units"] * (1 - 0.4 * q) for b, q in zip(zb, small)])

        # 2. age bands: subzone age mix scaled to HDB residents, then fitted to both margins
        target = apportion(hdb_residents, [census_age[zone][band] for band in BANDS])
        share = [t / hdb_residents for t in target]
        m = [[p * share[j] * max(0.1, 1 + TILT[band] * q) for j, band in enumerate(BANDS)] for p, q in zip(pop, small)]
        for _ in range(50):
            for i, row in enumerate(m):
                rs = sum(row)
                if rs > 0:
                    m[i] = [x * pop[i] / rs for x in row]
            for j in range(len(BANDS)):
                cs = sum(row[j] for row in m)
                if cs > 0:
                    f = target[j] / cs
                    for row in m:
                        row[j] *= f
        ages = [apportion(pop[i], m[i]) for i in range(len(zb))]

        # 4. women per block and age band (see the docstring)
        women = [[0] * len(BANDS) for _ in zb]
        for j, band in enumerate(BANDS):
            f, m = census_sex[zone]["female"][band], census_sex[zone]["male"][band]
            zone_women = round(target[j] * f / (f + m)) if f + m else 0
            for i, n in enumerate(apportion(min(zone_women, sum(a[j] for a in ages)), [a[j] for a in ages])):
                women[i][j] = n
        if any(w > a for wr, ar in zip(women, ages) for w, a in zip(wr, ar)):
            sys.exit(f"{zone}: more women than residents in an age band")

        # 3. seniors living alone
        for b, q, p, a, w in zip(zb, small, pop, ages, women):
            seniors = a[BANDS.index("age_65_74")] + a[BANDS.index("age_75_plus")]
            rental_studio = (b["units_rental_1_2_room"] + b["units_sold_studio"]) / b["total_dwelling_units"]
            noise = random.Random(f"{config.SYNTH_SEED}:{b['block_id']}").uniform(-ALONE_NOISE, ALONE_NOISE)
            rate = min(0.6, max(0.02, ALONE_BASE + ALONE_SLOPE * rental_studio + noise))
            row = {"block_id": b["block_id"], "subregion": zone, "residents_total": p}
            row.update(dict(zip(BANDS, a)))
            alone = round(seniors * rate)
            # step 4, continued: totals by sex, and seniors living alone by sex
            women_total = sum(w)
            women_65 = sum(w[BANDS.index(band)] for band in SENIOR)
            men_65 = seniors - women_65
            share = women_65 / seniors if seniors else 0.0
            tilted = SEX_ALONE_ODDS * share / (SEX_ALONE_ODDS * share + (1 - share)) if seniors else 0.0
            tilted += random.Random(f"{config.SYNTH_SEED}:sex:{b['block_id']}").uniform(-SEX_ALONE_NOISE, SEX_ALONE_NOISE)
            women_alone = min(women_65, alone, max(0, alone - men_65, round(alone * tilted)))
            row.update({"seniors_65_plus": seniors, "seniors_living_alone": alone,
                        "residents_female": women_total, "residents_male": p - women_total,
                        "seniors_65_plus_female": women_65, "seniors_65_plus_male": men_65,
                        "seniors_living_alone_female": women_alone, "seniors_living_alone_male": alone - women_alone})

            # step 5: profile of seniors and households (assumptions only, see the docstring)
            def noisy(key, base, low, high, noise):
                return min(high, max(low, base + random.Random(f"{config.SYNTH_SEED}:{key}:{b['block_id']}").uniform(-noise, noise)))

            share75 = a[BANDS.index("age_75_plus")] / seniors if seniors else 0.0
            units = b["total_dwelling_units"]
            households = min(p, max(alone, round(units * noisy("occupancy", 0.96, 0.90, 1.0, 0.03))))
            row.update({
                "seniors_mobility_limited": round(seniors * noisy("mobility", 0.10 + 0.22 * share75, 0.02, 0.60, 0.03)),
                "seniors_dementia": round(seniors * noisy("dementia", 0.03 + 0.14 * share75, 0.0, 0.40, 0.015)),
                "seniors_low_income": round(seniors * noisy("assistance", 0.05 + 0.40 * rental_studio + 0.08 * q, 0.01, 0.80, 0.02)),
                "seniors_not_enrolled": round(seniors * noisy("enrolment", 0.45 + 0.35 * min(1.0, nearest_centre_m[b["block_id"]] / 800.0), 0.20, 0.95, 0.05)),
                "households_total": households,
                "households_rental": round(households * (b["units_rental_1_2_room"] + b["units_rental_other"]) / units),
                "households_with_children": max(0, min(households - alone, round(a[BANDS.index("age_0_19")] / 1.6 * noisy("children", 1.0, 0.8, 1.2, 0.1)))),
                "is_synthetic": True, "model_version": MODEL_VERSION})
            rows.append(row)

        got = [sum(r[band] for r in rows if r["subregion"] == zone) for band in BANDS]
        alone = sum(r["seniors_living_alone"] for r in rows if r["subregion"] == zone)
        s65 = sum(r["seniors_65_plus"] for r in rows if r["subregion"] == zone)
        worst = max(abs(g - t) for g, t in zip(got, target))
        print(f"{zone:15s} blocks {len(zb):3d}  residents {sum(pop):6d} (census HDB {hdb_residents:6d})  65+ {s65:5d}  living alone {alone:4d} ({alone / s65:.1%})  max band error vs target {worst}")
        zr = [r for r in rows if r["subregion"] == zone]
        cf, cm = census_sex[zone]["female"]["residents_total"], census_sex[zone]["male"]["residents_total"]
        print(f"{'':15s} women {sum(r['residents_female'] for r in zr) / sum(pop):.1%} of residents (census {cf / (cf + cm):.1%}); "
              f"of 65+ {sum(r['seniors_65_plus_female'] for r in zr) / s65:.1%}; of seniors living alone {sum(r['seniors_living_alone_female'] for r in zr) / alone:.1%}")
        if sum(pop) != hdb_residents:
            sys.exit(f"{zone}: block totals do not sum to the census figure")

    with open(config.BUILD / "block_demographics.ndjson", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    with open(config.BUILD / "census_sex.ndjson", "w", encoding="utf-8") as f:
        for zone in config.SUBREGIONS:
            for sex in ("female", "male"):
                f.write(json.dumps({"subregion": zone, "sex": sex, **census_sex[zone][sex]}) + "\n")
    print(f"wrote census_sex.ndjson {2 * len(config.SUBREGIONS)} rows (real Census 2020 figures)")
    for r in rows:
        ok = (r["residents_female"] + r["residents_male"] == r["residents_total"]
              and r["seniors_65_plus_female"] + r["seniors_65_plus_male"] == r["seniors_65_plus"]
              and r["seniors_living_alone_female"] + r["seniors_living_alone_male"] == r["seniors_living_alone"]
              and 0 <= r["seniors_living_alone_female"] <= r["seniors_65_plus_female"] <= r["residents_female"]
              and 0 <= r["seniors_living_alone_male"] <= r["seniors_65_plus_male"] <= r["residents_male"])
        if not ok:
            sys.exit(f"block {r['block_id']}: the split into women and men is inconsistent: {r}")
        if not (all(0 <= r[f] <= r["seniors_65_plus"] for f in ("seniors_mobility_limited", "seniors_dementia", "seniors_low_income", "seniors_not_enrolled"))
                and r["seniors_living_alone"] <= r["households_total"] <= r["residents_total"]
                and 0 <= r["households_rental"] <= r["households_total"] and 0 <= r["households_with_children"] <= r["households_total"]):
            sys.exit(f"block {r['block_id']}: the profile of seniors and households is inconsistent: {r}")
    total65 = sum(r["seniors_65_plus"] for r in rows)
    for f in ("seniors_mobility_limited", "seniors_dementia", "seniors_low_income", "seniors_not_enrolled"):
        print(f"  {f:26s} {sum(r[f] for r in rows):6,d} ({sum(r[f] for r in rows) / total65:.1%} of residents aged 65+)")
    hh = sum(r["households_total"] for r in rows)
    print(f"  households {hh:,d} ({sum(r['residents_total'] for r in rows) / hh:.2f} residents each); in rental flats {sum(r['households_rental'] for r in rows):,d}; "
          f"with children {sum(r['households_with_children'] for r in rows):,d}")
    print(f"wrote block_demographics.ndjson {len(rows)} rows; residents {sum(r['residents_total'] for r in rows):,d}; 65+ {total65:,d}; living alone {sum(r['seniors_living_alone'] for r in rows):,d} ({sum(r['seniors_living_alone'] for r in rows) / total65:.1%})")


if __name__ == "__main__":
    main()
