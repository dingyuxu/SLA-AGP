#!/usr/bin/env python3
"""Drive the portal in headless Chrome and check what a user would see.

Uses the Chrome DevTools Protocol directly (no Selenium/Playwright needed): loads the page,
waits for the map and the recipes, clicks through the three tabs, optionally asks the agent a
question, and saves screenshots. Fails on JavaScript errors or missing content.

Usage:
  .venv/bin/python tests/browser_check.py [--url http://127.0.0.1:8080/] [--out DIR] [--chat]
                                          [--cookie NAME=VALUE]   (for a deployed, IAP-protected URL)
"""
import argparse
import asyncio
import base64
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import websockets

failures = []


def check(name, ok, detail=""):
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail != "" else ""))
    if not ok:
        failures.append(name)


class Page:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.pending = {}
        self.console = []      # (level, text)
        self.exceptions = []
        self.failed_requests = []

    async def reader(self):
        async for raw in self.ws:
            msg = json.loads(raw)
            if "id" in msg and msg["id"] in self.pending:
                self.pending.pop(msg["id"]).set_result(msg)
            elif msg.get("method") == "Runtime.consoleAPICalled":
                p = msg["params"]
                self.console.append((p["type"], " ".join(str(a.get("value", a.get("description", ""))) for a in p["args"])))
            elif msg.get("method") == "Runtime.exceptionThrown":
                d = msg["params"]["exceptionDetails"]
                self.exceptions.append(d.get("exception", {}).get("description") or d.get("text"))
            elif msg.get("method") == "Network.loadingFailed":
                # The map cancels tile requests it no longer needs when the view moves; that is not a failure.
                if not msg["params"].get("canceled") and msg["params"].get("errorText") != "net::ERR_ABORTED":
                    self.failed_requests.append(msg["params"].get("errorText"))
            elif msg.get("method") == "Network.responseReceived":
                r = msg["params"]["response"]
                if r["status"] >= 400:
                    self.failed_requests.append(f"{r['status']} {r['url'][:120]}")

    async def send(self, method, **params):
        self.next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = fut
        await self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        msg = await asyncio.wait_for(fut, 60)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg["result"]

    async def js(self, expression):
        r = await self.send("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise RuntimeError(f"JS error in {expression[:80]}: {r['exceptionDetails'].get('exception', {}).get('description')}")
        return r["result"].get("value")

    async def wait_for(self, expression, timeout=40, what=None):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if await self.js(expression):
                    return True
            except RuntimeError:
                pass
            await asyncio.sleep(0.3)
        print(f"      timed out waiting for: {what or expression}")
        return False

    async def screenshot(self, path):
        r = await self.send("Page.captureScreenshot", format="png")
        pathlib.Path(path).write_bytes(base64.b64decode(r["data"]))
        print(f"      screenshot {path}")


RENDERED = "window.__geospace.map.queryRenderedFeatures({layers:['%s']}).length"
IDLE = "window.__geospace.mapReady && window.__geospace.map.loaded() && window.__geospace.map.areTilesLoaded()"


# What the charts under the latest answer show.
CHARTS_OF_LAST = ("(() => { const c = Array.from(document.querySelectorAll('.msg.assistant + .charts')).pop(); if (!c) return {boxes: 0, rows: 0, rings: 0, bars: 0, text: '', first: ''}; "
                  "return {boxes: c.querySelectorAll('.chart').length, rows: c.querySelectorAll('.chart-row').length, rings: c.querySelectorAll('.donut').length, "
                  "bars: Array.from(c.querySelectorAll('.chart-bar i')).filter(b => b.getBoundingClientRect().width > 0).length, text: c.innerText, "
                  "first: ((c.querySelector('.chart-row .chart-label') || {}).innerText || '')}; })()")


# The pie charts of a left-hand tab: use as PIES % (tab, tab, tab).
PIES = ("(() => { const sum = document.getElementById('%s-summary'), box = document.getElementById('%s-shares'), r = box.querySelectorAll('.share-ring'); "
        "return {summaryPies: sum.querySelectorAll('.donut').length, summary: sum.innerText.replace(/\\s+/g, ' '), rings: r.length, "
        "first: r.length ? r[0].innerText.replace(/\\s+/g, ' ') : '', headers: Array.from(document.querySelectorAll('#%s-table th')).map(h => h.textContent), "
        "wide: box.scrollWidth > box.clientWidth + 1}; })()")

# The link to Google Maps in the open pop-up (shown where opening hours cannot be).
LINK_IN_POPUP = ("(() => { const p = document.querySelector('.maplibregl-popup'), a = p ? p.querySelectorAll('.place-link a') : []; const x = a[0]; "
                 "return {n: a.length, hours: !!document.querySelector('.place-hours'), href: x ? x.href : '', target: x ? x.target : '', rel: x ? x.rel : '', "
                 "query: x ? new URL(x.href).searchParams.get('query') : ''}; })()")


async def click_first(page, candidates_js):
    """Click, with real mouse events, the first candidate whose spot on the map is not covered by a marker or panel.

    candidates_js: JavaScript for a list of {id, name, at: [lon, lat]}. Returns the clicked candidate, or None.
    """
    spots = await page.js(
        "(() => { const m = window.__geospace.map, r = m.getCanvas().getBoundingClientRect(); return (" + candidates_js + ").map(c => { const p = m.project(c.at), x = r.left + p.x, y = r.top + p.y, "
        "top = document.elementFromPoint(x, y); return Object.assign({x: x, y: y, clear: !!top && top.tagName === 'CANVAS'}, c); }); })()")
    for spot in spots:
        if not spot["clear"]:
            continue
        await page.send("Input.dispatchMouseEvent", type="mouseMoved", x=spot["x"], y=spot["y"])
        await page.send("Input.dispatchMouseEvent", type="mousePressed", x=spot["x"], y=spot["y"], button="left", clickCount=1)
        await page.send("Input.dispatchMouseEvent", type="mouseReleased", x=spot["x"], y=spot["y"], button="left", clickCount=1)
        return spot
    return None


async def run(args, port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as r:
        target = next(t for t in json.load(r) if t["type"] == "page")
    async with websockets.connect(target["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024) as ws:
        page = Page(ws)
        reader = asyncio.create_task(page.reader())
        for domain in ("Runtime", "Page", "Network"):
            await page.send(f"{domain}.enable")
        await page.send("Emulation.setDeviceMetricsOverride", width=1680, height=980, deviceScaleFactor=1, mobile=False)
        if args.cookie:
            name, value = args.cookie.split("=", 1)
            await page.send("Network.setCookie", name=name, value=value, url=args.url)
        await page.send("Page.navigate", url=args.url)

        print("page load")
        check("five site cards appear", await page.wait_for("document.querySelectorAll('#planning-cards .card').length === 5", what="site cards"))
        check("map finishes loading tiles and layers", await page.wait_for(IDLE, 60, "map idle"))
        await asyncio.sleep(1.5)
        n_blocks = await page.js(RENDERED % "blocks-fill")
        n_zones = await page.js(RENDERED % "subregions-line")
        n_centres = await page.js(RENDERED % "centres-circle")
        n_net = await page.js(RENDERED % "network-line")
        check("block footprints are drawn", n_blocks > 100, f"{n_blocks} rendered features")
        check("sub-region outlines, centres and catchment paths are drawn", n_zones > 0 and n_centres == 7 and n_net > 0, f"zones {n_zones}, centres {n_centres}, paths {n_net}")
        cards = await page.js("Array.from(document.querySelectorAll('#planning-cards .card')).map(c => c.innerText.replace(/\\n+/g,' | '))")
        check("each card shows numbers", all(any(ch.isdigit() for ch in c) for c in cards), cards[0][:110])
        names = await page.js("({title: document.title, brand: document.querySelector('.brand-name').textContent, chat: document.querySelector('.panel.right h2').textContent, "
                              "old: /geospace/i.test(document.body.innerText + document.title), wraps: document.querySelector('.brand-name').getClientRects().length > 1, "
                              "barH: Math.round(document.querySelector('.topbar').getBoundingClientRect().height)})")
        check("the app is named Agentic AI Geospatial Platform (AGP) in the header, the tab title and the chat panel; the old name is not shown",
              names["brand"] == "Agentic AI Geospatial Platform (AGP)" and names["title"].startswith("Agentic AI Geospatial Platform (AGP)") and names["chat"] == "Ask AGP" and not names["old"], str(names))
        notice = (await page.js("document.getElementById('about-btn').innerText")).strip()
        about = (await page.js("document.getElementById('about-body').innerText")).lower()
        check("the 'Data details' button is shown, and its dialog says which data is synthetic and which is mock",
              notice == "Data details" and "synthetic" in about and "mock" in about, notice)
        p1 = await page.js("window.__geospace.results.S1.population")
        card = await page.js("(() => { const c = document.querySelector('#planning-cards .card.active'), r = c.querySelector('.sex-rings'); return {"
                             "rings: r ? r.querySelectorAll('.donut').length : 0, ringsShown: !!r && r.checkVisibility(), ringText: r ? r.innerText.replace(/\\s+/g, ' ') : '', "
                             "rows: c.querySelectorAll('.share-ring').length, drawn: c.querySelectorAll('.share-ring .donut:not(.none)').length, "
                             "rowText: Array.from(c.querySelectorAll('.share-ring')).map(x => x.innerText.replace(/\\s+/g, ' ')).join(' | '), tables: c.querySelectorAll('table').length, "
                             "wide: c.scrollWidth > c.clientWidth + 1}; })()")
        check("the highlighted card shows women and men as three ring charts, with the recipe's figures",
              card["rings"] == 3 and card["ringsShown"] and all(f"{p1[k]:,}" in card["ringText"] for k in ("residents_female", "residents_male", "seniors_65_plus_female",
              "seniors_65_plus_male", "seniors_living_alone_female", "seniors_living_alone_male")) and p1["residents_female"] + p1["residents_male"] == p1["residents_total"], card["ringText"][:200])
        pct = f"{round(100 * p1['seniors_not_enrolled'] / p1['seniors_65_plus'])}% Not enrolled {p1['seniors_not_enrolled']:,}"
        check("the highlighted card shows the seniors' profile and the households as share rings with the recipe's figures, and no text table",
              card["rows"] == 6 and card["tables"] == 0 and not card["wide"] and card["drawn"] == 6 and pct in card["rowText"] and all(f" {p1[k]:,}" in card["rowText"] for k in
              ("seniors_mobility_limited", "seniors_dementia", "seniors_low_income", "households_rental", "households_with_children")), f"expected {pct!r} in: {card['rowText'][:260]}")
        check("basemap and data attribution are shown", "OpenStreetMap" in await page.js("document.querySelector('.maplibregl-ctrl-attrib').innerText"))
        if await page.js("(window.__geospace.config.basemap || {}).name === 'OneMap'"):
            om = await page.js("(() => { const a = document.querySelector('.maplibregl-ctrl-attrib'), i = a.querySelector('img'), m = window.__geospace.map; "
                               "return {text: a.innerText, logo: i ? i.src : '', logoH: i ? Math.round(i.getBoundingClientRect().height) : 0, "
                               "links: Array.from(a.querySelectorAll('a')).map(x => x.href), opacity: m.getPaintProperty('basemap', 'raster-opacity'), "
                               "saturation: m.getPaintProperty('basemap', 'raster-saturation'), tiles: performance.getEntriesByType('resource').filter(e => e.name.includes('/maps/tiles/Default/')).length, "
                               "google: !!document.querySelector('.gmaps-attrib'), hours: !!window.__geospace.config.place_hours}; })()")
            check("OneMap basemap: the logo and the attribution OneMap asks for are shown, with links to OneMap and SLA",
                  om["logo"].endswith("/web-assets/images/logo/om_logo.png") and om["logoH"] == 20 and "OneMap" in om["text"] and "contributors" in om["text"] and "Singapore Land Authority" in om["text"]
                  and "https://www.onemap.gov.sg/" in om["links"] and "https://www.sla.gov.sg/" in om["links"], str(om)[:300])
            gap = await page.js("(() => { const l = document.getElementById('legend').getBoundingClientRect(), a = document.querySelector('.maplibregl-ctrl-attrib').getBoundingClientRect(); "
                                "return {legendBottom: Math.round(l.bottom), attributionTop: Math.round(a.top), overlapX: l.right > a.left && a.right > l.left}; })()")
            check("the legend does not cover the attribution line", not gap["overlapX"] or gap["legendBottom"] <= gap["attributionTop"], str(gap))
            check("OneMap tiles are loaded and shown as served; no Google logo, and Google opening hours are off",
                  om["tiles"] > 8 and om.get("opacity") in (None, 1) and om.get("saturation") in (None, 0) and not om["google"] and not om["hours"],
                  str({k: om.get(k) for k in ("tiles", "opacity", "saturation", "google", "hours")}))
        if await page.js("(window.__geospace.config.basemap || {}).provider === 'google'"):
            g = await page.js("(() => { const b = document.querySelector('.gmaps-attrib'), i = b && b.querySelector('img'); if (!i) return null; "
                              "return {alt: i.alt, natural: i.naturalWidth, h: i.getBoundingClientRect().height, text: b.innerText}; })()")
            check("Google Maps logo and data attribution are shown", bool(g) and g["alt"] == "Google Maps" and g["natural"] > 0 and 16 <= g["h"] <= 19 and "Google" in g["text"], str(g))
            n_tiles = await page.js("performance.getEntriesByType('resource').filter(e => e.name.includes('/v1/2dtiles/')).length")
            warning = await page.js("document.getElementById('map-status').hidden ? '' : document.getElementById('map-status').textContent")
            check("Google basemap tiles are loaded and no map warning is shown", n_tiles > 8 and not warning, f"{n_tiles} tiles; warning: {warning!r}")
        await page.screenshot(args.out / "1_planning.png")

        print("a click on a green centre dot (service planning tab)")
        # Only the Google basemap needs a facility that has a Google Maps place; elsewhere the pop-up links out for every
        # facility, and a deployment that skipped pipeline/05c_match_google_places.py has no place IDs at all.
        centres = "Object.values(window.__geospace.centres).filter(c => !window.__geospace.config.place_hours || c.props.google_place_id).map(c => ({id: c.props.centre_id, name: c.props.name, at: c.lngLat}))"
        target = await click_first(page, centres)
        check("a centre can be clicked on the map (on the Google basemap: one with a Google Maps place)", target is not None, str(target)[:160])
        await asyncio.sleep(0.6)
        popups = await page.js("Array.from(document.querySelectorAll('.maplibregl-popup')).map(p => p.innerText.replace(/\\s+/g, ' '))")
        check("one click opens exactly one pop-up, for the centre", bool(target) and len(popups) == 1 and target["name"] in popups[0] and "Assigned centre" in popups[0], str(popups)[:200])
        if await page.js("!!window.__geospace.config.place_hours"):
            check("the centre's pop-up loads opening hours from Google Maps", await page.wait_for("(document.querySelector('.place-hours') || {dataset: {}}).dataset.state === 'done'", 20, "opening hours")
                  and await page.js("document.querySelectorAll('.place-hours-day').length === 7"))
            await page.screenshot(args.out / "1b_centre_hours.png")
        else:
            link = await page.js(LINK_IN_POPUP)
            check("without the Google basemap the centre's pop-up shows no Google content, only a link that opens Google Maps in a new tab",
                  not link["hours"] and link["n"] == 1 and link["href"].startswith("https://www.google.com/maps/search/?api=1&query=") and link["target"] == "_blank"
                  and "noopener" in link["rel"] and target["name"].split(" (")[0] in link["query"] and "Singapore" in link["query"] and "ChIJ" not in link["href"], str(link)[:300])
        await page.js("document.querySelectorAll('.maplibregl-popup').forEach(p => p.remove())")

        print("use case 1: change walking distance")
        before = await page.js("window.__geospace.results.S1.block_count")
        await page.js("(() => { const s = document.getElementById('planning-radius'); s.value = '500'; s.dispatchEvent(new Event('change')); })()")
        check("500 m reaches more blocks than 300 m", await page.wait_for(f"window.__geospace.results.S1.radius_m === 500 && window.__geospace.results.S1.block_count > {before}"),
              f"{before} -> {await page.js('window.__geospace.results.S1.block_count')}")
        await page.js("(() => { const s = document.getElementById('planning-radius'); s.value = '300'; s.dispatchEvent(new Event('change')); })()")
        await page.wait_for("window.__geospace.results.S1.radius_m === 300")

        print("use case 3: service gaps")
        await page.js("document.querySelector('.tab[data-tab=gaps]').click()")
        check("gap table lists seven sub-regions", await page.wait_for("document.querySelectorAll('#gaps-table tbody tr').length === 7", what="gaps table"))
        await page.wait_for(IDLE, 30)
        await asyncio.sleep(1.0)
        summary = await page.js("document.getElementById('gaps-summary').innerText")
        flows = await page.js(RENDERED % "flows-line")
        check("summary states how many seniors are closer to another centre", "seniors living alone" in summary, summary[:120])
        check("lines to the nearer centre are drawn", flows > 0, f"{flows} rendered")
        pies = await page.js(PIES % ("gaps", "gaps", "gaps"))
        want = await page.js("(() => { const s = window.__geospace.gaps.subregions, moved = s.reduce((a, x) => a + x.seniors_nearer_elsewhere, 0), alone = s.reduce((a, x) => a + x.seniors_living_alone, 0), "
                             "top = s.slice().sort((a, b) => b.share_nearer_elsewhere - a.share_nearer_elsewhere)[0]; return {moved: moved.toLocaleString('en-SG'), rest: (alone - moved).toLocaleString('en-SG'), "
                             "top: top.subregion, pct: Math.round(100 * top.share_nearer_elsewhere) + '%', count: top.seniors_nearer_elsewhere + ' of ' + top.seniors_living_alone}; })()")
        check("service gaps: a pie for the whole area and one ring per sub-region, largest share first, with the recipe's figures; the table has no Share column",
              pies["summaryPies"] == 1 and want["moved"] in pies["summary"] and want["rest"] in pies["summary"] and pies["rings"] == 7 and pies["first"].upper().startswith(want["pct"] + " " + want["top"])
              and want["count"] in pies["first"] and "Share" not in pies["headers"] and not pies["wide"], f"expected {want}; first ring {pies['first']!r}; headers {pies['headers']}")
        await page.js("document.querySelector('#gaps-shares .share-ring').click()")
        await asyncio.sleep(0.9)
        check("clicking a ring zooms the map to that sub-region", await page.js("window.__geospace.map.getZoom()") > 14.3, f"zoom {await page.js('window.__geospace.map.getZoom()'):.2f}")
        check("the SQL behind the result is shown", "walk_matrix" in await page.js("document.getElementById('gaps-sql').textContent"))
        await page.screenshot(args.out / "3_gaps.png")

        print("use case 2: community resources")
        await page.js("document.querySelector('.tab[data-tab=resources]').click()")
        check("resources table lists seven sub-regions", await page.wait_for("document.querySelectorAll('#resources-table tbody tr').length === 7", what="resources table"))
        await page.wait_for(IDLE, 30)
        await asyncio.sleep(1.0)
        pies = await page.js(PIES % ("resources", "resources", "resources"))
        want = await page.js("(() => { const s = window.__geospace.resources.subregions, b = s.reduce((a, x) => a + x.group_beyond, 0), t = s.reduce((a, x) => a + x.group_total, 0), "
                             "w = s.reduce((a, x) => a + x.seniors_living_alone_beyond_female, 0), top = s.slice().sort((a, c) => c.group_share_beyond - a.group_share_beyond)[0]; "
                             "return {beyond: b.toLocaleString('en-SG'), within: (t - b).toLocaleString('en-SG'), women: w.toLocaleString('en-SG'), pct: Math.round(100 * top.group_share_beyond) + '%', "
                             "count: top.group_beyond + ' of ' + top.group_total}; })()")
        check("community resources: pies for beyond / within reach and for women / men, and one ring per sub-region with the recipe's figures; the table has no Share column",
              pies["summaryPies"] == 2 and all(want[k] in pies["summary"] for k in ("beyond", "within", "women")) and pies["rings"] == 7 and pies["first"].startswith(want["pct"])
              and want["count"] in pies["first"] and "Share" not in pies["headers"] and not pies["wide"], f"expected {want}; first ring {pies['first']!r}; headers {pies['headers']}")
        fac = await page.js(RENDERED % "facilities-circle")
        check("facility points are drawn", fac > 0, f"{fac} rendered")
        await page.js("(() => { const s = document.getElementById('resources-layer'); s.value = 'clinic'; s.dispatchEvent(new Event('change')); })()")
        check("switching to clinics reloads the analysis", await page.wait_for("window.__geospace.resources && window.__geospace.resources.parameters.layer === 'clinic'"))
        await page.wait_for(IDLE, 30)
        await asyncio.sleep(1.0)
        await page.screenshot(args.out / "2_resources.png")

        print("use case 2 with opening hours (mock)")
        await page.js("(() => { const s = document.getElementById('resources-layer'); s.value = 'eldercare'; s.dispatchEvent(new Event('change')); })()")
        await page.wait_for("window.__geospace.resources && window.__geospace.resources.parameters.layer === 'eldercare' && window.__geospace.resources.parameters.open_at === 'any'")
        any_time = await page.js("(() => { const r = window.__geospace.resources; return {n: r.facility_count, beyond: r.blocks.filter(b => b.beyond).length}; })()")
        options = await page.js("Array.from(document.getElementById('resources-open').options).map(o => o.value)")
        check("the 'Open at' filter offers any time, a weekday, a weekday evening and both weekend mornings",
              options == ["any", "weekday_day", "weekday_evening", "saturday_morning", "sunday_morning"], str(options))
        await page.js("(() => { const s = document.getElementById('resources-open'); s.value = 'weekday_evening'; s.dispatchEvent(new Event('change')); })()")
        check("choosing a weekday evening reloads the analysis", await page.wait_for("window.__geospace.resources && window.__geospace.resources.parameters.open_at === 'weekday_evening'"))
        await page.wait_for(IDLE, 30)
        await asyncio.sleep(1.0)
        evening = await page.js("(() => { const r = window.__geospace.resources; return {n: r.facility_count, all: r.facility_count_all_hours, beyond: r.blocks.filter(b => b.beyond).length}; })()")
        text = await page.js("document.getElementById('resources-summary').innerText")
        drawn = await page.js("(() => { const f = window.__geospace.map.querySourceFeatures('facilities'); const ids = {}; f.forEach(x => { ids[x.properties.facility_id] = x.properties.closed; }); "
                              "const v = Object.values(ids); return {open: v.filter(c => !c).length, closed: v.filter(c => c).length}; })()")
        check("fewer eldercare services are open in the evening and more blocks are beyond reach",
              evening["all"] == any_time["n"] and evening["n"] < evening["all"] and evening["beyond"] > any_time["beyond"], f"any time {any_time}, evening {evening}")
        check("the summary names the time, says the hours are mock, and gives women and men",
              "weekday at 19:30" in text and "mock" in text.lower() and "women" in text.lower() and "men" in text.lower(), text.replace("\n", " | ")[:260])
        check("closed facilities are drawn differently from open ones", drawn["open"] + drawn["closed"] > 0 and drawn["closed"] > 0, str(drawn))
        legend = await page.js("document.getElementById('legend').innerText")
        check("the legend explains open and closed", "Closed at that time" in legend and "mock hours" in legend, legend.replace("\n", " | ")[:200])
        await page.screenshot(args.out / "2b_resources_evening.png")
        await page.js("(() => { const s = document.getElementById('resources-open'); s.value = 'any'; s.dispatchEvent(new Event('change')); })()")
        await page.wait_for("window.__geospace.resources && window.__geospace.resources.parameters.open_at === 'any'")

        print("a click on a facility: one pop-up, with real opening hours on the Google basemap")
        live = await page.js("!!window.__geospace.config.place_hours")
        note = await page.js("document.getElementById('resources-live-note').checkVisibility()")
        with_place = "window.__geospace.shownFacilities.filter(x => !window.__geospace.config.place_hours || x.properties.google_place_id).map(x => ({id: x.properties.facility_id, name: x.properties.name, at: x.geometry.coordinates}))"
        target = await click_first(page, with_place)
        check("an eldercare facility can be clicked on the map (on the Google basemap: one with a Google Maps place)", target is not None, str(target)[:160])
        await asyncio.sleep(0.6)
        popups = await page.js("Array.from(document.querySelectorAll('.maplibregl-popup')).map(p => (p.querySelector('.popup-title') || {}).textContent)")
        check("one click opens exactly one pop-up, for the facility", bool(target) and popups == [target["name"]], str(popups))
        if live:
            check("the pop-up loads opening hours from Google Maps", await page.wait_for("(document.querySelector('.place-hours') || {dataset: {}}).dataset.state === 'done'", 20, "opening hours"))
            popup = await page.js("(() => { const b = document.querySelector('.place-hours'); return {text: b.innerText, days: b.querySelectorAll('.place-hours-day').length, "
                                  "link: (b.querySelector('a') || {}).href || ''}; })()")
            check("it shows seven days, the name Google lists, a link to Google Maps, and says the source is Google Maps",
                  popup["days"] == 7 and "Listed as:" in popup["text"] and popup["link"].startswith("https://") and "live from Google Maps" in popup["text"].replace("\n", " ") and note, str(popup)[:300])
            stored = await page.js("JSON.stringify(Object.assign({}, sessionStorage)) + JSON.stringify(Object.assign({}, localStorage))")
            check("the page keeps nothing from Google Maps in browser storage", "Monday" not in stored and "place-hours" not in stored)
            await page.screenshot(args.out / "2d_facility_hours.png")
        else:
            await asyncio.sleep(0.5)
            link = await page.js(LINK_IN_POPUP)
            asked = await page.js("performance.getEntriesByType('resource').filter(e => /places|googleapis|google\\.com/.test(e.name)).length")
            check("without the Google basemap the facility's pop-up shows no Google content and asks Google for nothing; it links to Google Maps by the register's name and address",
                  not link["hours"] and asked == 0 and link["n"] == 1 and link["href"].startswith("https://www.google.com/maps/search/?api=1&query=") and link["target"] == "_blank"
                  and target["name"] in link["query"] and "ChIJ" not in link["href"] and await page.js("document.getElementById('resources-link-note').checkVisibility()"), str(link)[:300])
            status = await page.js(f"fetch('/api/places/hours?facility_id=' + encodeURIComponent({json.dumps(target['id'] if target else 'x')})).then(r => r.status)")
            check("the server refuses to serve Google opening hours when the basemap is not Google's", status == 404 and not note, f"HTTP {status}")
            await asyncio.sleep(0.3)
            page.failed_requests[:] = [e for e in page.failed_requests if "/api/places/hours" not in str(e)]   # the refusal just above is expected
        await page.js("document.querySelectorAll('.maplibregl-popup').forEach(p => p.remove())")

        print("use case 2 with another resident group")
        groups = await page.js("Array.from(document.getElementById('resources-group').options).map(o => o.value)")
        check("the 'Resident group' filter offers eight groups, seniors living alone first", len(groups) == 8 and groups[0] == "seniors_living_alone", str(groups))
        alone = await page.js("document.getElementById('resources-summary').innerText")
        await page.js("(() => { const s = document.getElementById('resources-group'); s.value = 'seniors_mobility_limited'; s.dispatchEvent(new Event('change')); })()")
        check("choosing seniors with limited mobility reloads the analysis", await page.wait_for("window.__geospace.resources && window.__geospace.resources.parameters.group === 'seniors_mobility_limited'"))
        await asyncio.sleep(0.8)
        text = await page.js("document.getElementById('resources-summary').innerText")
        head = await page.js("Array.from(document.querySelectorAll('#resources-table th')).map(h => h.textContent)")
        rows = await page.js("window.__geospace.resources.subregions.map(x => [x.group_total, x.group_beyond])")
        check("the summary and the table now count seniors with limited mobility", "seniors with limited mobility" in text and "seniors living alone" in alone
              and "Limited mobility" in head and all(t is None or b is None or b <= t for t, b in rows), text.replace("\n", " | ")[:200])
        await page.screenshot(args.out / "2c_resources_group.png")
        await page.js("(() => { const s = document.getElementById('resources-group'); s.value = 'seniors_living_alone'; s.dispatchEvent(new Event('change')); })()")
        await page.wait_for("window.__geospace.resources && window.__geospace.resources.parameters.group === 'seniors_living_alone'")

        print("transport (mock travel times)")
        await page.js("document.querySelector('.tab[data-tab=transport]').click()")
        check("the transport table lists fourteen routes", await page.wait_for("document.querySelectorAll('#transport-table tbody tr').length === 14", what="transport table"))
        await page.wait_for(IDLE, 30)
        await asyncio.sleep(1.0)
        routes = await page.js(RENDERED % "routes-line")
        hospitals = await page.js("Array.from(document.querySelectorAll('.dest-marker')).map(m => m.innerText.replace(/\\s+/g, ' ').trim())")
        text = await page.js("document.getElementById('pane-transport').innerText")
        check("route lines and both hospitals are drawn", routes > 0 and len(hospitals) == 2 and any("Alexandra" in h for h in hospitals) and any("National University" in h for h in hospitals),
              f"{routes} rendered; {hospitals}")
        check("the panel says the travel times are mock and names Roads Management Insights", "mock" in text.lower() and "Roads Management Insights" in text)
        check("the SQL behind the result is shown", "historical_travel_time" in await page.js("document.getElementById('transport-sql').textContent"))
        am = await page.js("window.__geospace.transport.summary")
        await page.js("(() => { const s = document.getElementById('transport-period'); s.value = 'weekday_midday'; s.dispatchEvent(new Event('change')); })()")
        check("choosing midday reloads the analysis", await page.wait_for("window.__geospace.transport && window.__geospace.transport.parameters.period === 'weekday_midday'"))
        mid = await page.js("window.__geospace.transport.summary")
        check("fewer routes are unreliable at midday than in the morning peak", mid["unreliable"] < am["unreliable"], f"morning peak {am}, midday {mid}")
        await page.js("(() => { const s = document.getElementById('transport-period'); s.value = 'weekday_am_peak'; s.dispatchEvent(new Event('change')); })()")
        await page.wait_for("window.__geospace.transport && window.__geospace.transport.parameters.period === 'weekday_am_peak'")
        await page.js("document.querySelector('#transport-table tbody tr').click()")
        check("clicking a row highlights its route", await page.js("!!window.__geospace.routeActive && document.querySelectorAll('#transport-table tr.selected').length === 1"))
        await page.wait_for(IDLE, 30)
        await asyncio.sleep(1.2)
        await page.screenshot(args.out / "4b_transport.png")
        await page.js("document.querySelector('.tab[data-tab=planning]').click()")
        await asyncio.sleep(0.5)
        check("leaving the tab removes the routes and hospitals from the map",
              await page.js("window.__geospace.map.querySourceFeatures('routes').length === 0 && document.querySelectorAll('.dest-marker').length === 0"))

        if args.chat:
            print("chat")
            samples = "(() => { const d = document.getElementById('chat-samples'), b = d.querySelectorAll('.suggestion'); return {open: d.open, n: b.length, shown: b.length ? b[0].checkVisibility() : false}; })()"
            s0 = await page.js(samples)
            check("ten sample questions are shown before the first question", s0 == {"open": True, "n": 10, "shown": True}, str(s0))
            q = "Who lives within 400 m walking distance of Blk 18 Ghim Moh Road?"
            await page.js(f"(() => {{ document.getElementById('chat-input').value = {json.dumps(q)}; document.getElementById('chat-form').requestSubmit(); }})()")
            check("the agent answers", await page.wait_for("!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > 0", 150, "chat answer"))
            answer = await page.js("(document.querySelector('.msg.assistant') || {}).innerText || ''")
            tools = await page.js("Array.from(document.querySelectorAll('.tool')).map(t => t.innerText)")
            errors = await page.js("Array.from(document.querySelectorAll('.msg.error')).map(t => t.innerText)")
            check("it used the catchment recipe", any("walking_catchment" in t for t in tools), "; ".join(t[:70] for t in tools))
            check("no error message in the chat", not errors, str(errors)[:200])
            check("the answer contains figures", any(ch.isdigit() for ch in answer), answer[:160].replace("\n", " "))
            chart = await page.js(CHARTS_OF_LAST)
            top = await page.js("(() => { const l = document.getElementById('chat-log'), u = Array.from(document.querySelectorAll('.msg.user')).pop(); return Math.round(u.getBoundingClientRect().top - l.getBoundingClientRect().top); })()")
            check("when the answer is complete the chat shows it from the question down", 0 <= top <= 12, f"question is {top} px below the top of the chat")
            pop = await page.js("window.__geospace.query.result.population")
            check("under the answer: age bars, women / men rings and the seniors' profile, with the recipe's own figures",
                  chart["boxes"] == 3 and chart["rows"] == 6 and chart["rings"] == 8 and all(f"{pop[k]:,}" in chart["text"] for k in
                  ("age_0_19", "age_75_plus", "residents_female", "seniors_65_plus_male", "seniors_not_enrolled", "seniors_dementia")) and chart["bars"] >= 5, str(chart)[:260])
            check("the map switched to the planning tab with the chat location", await page.js("window.__geospace.tab === 'planning' && !!window.__geospace.query && !!window.__geospace.markers.Q"))
            await page.wait_for(IDLE, 30)
            await asyncio.sleep(1.5)
            await page.screenshot(args.out / "4_chat.png")

            print("chat: sample questions after an answer")
            s1 = await page.js(samples)
            check("after an answer the sample questions are folded, not removed", s1 == {"open": False, "n": 10, "shown": False}
                  and await page.js("document.querySelector('#chat-samples summary').getBoundingClientRect().height > 0"), str(s1))
            await page.js("document.querySelector('#chat-samples summary').click()")
            s2 = await page.js(samples)
            check("one click on 'Sample questions' shows them again", s2 == {"open": True, "n": 10, "shown": True}, str(s2))
            label = await page.js("(() => { const b = document.querySelectorAll('#chat-suggestions .suggestion')[2], t = b.textContent; b.click(); return t; })()")
            check("clicking a sample question asks it", await page.wait_for("!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > 1", 150, "second chat answer"), label)
            second = await page.js("Array.from(document.querySelectorAll('.msg.assistant')).pop().innerText")
            users = await page.js("Array.from(document.querySelectorAll('.msg.user')).map(m => m.innerText)")
            check("the second answer is about the sample question", len(users) == 2 and users[1].strip() == label.strip() and "Commonwealth" in second,
                  f"questions shown: {users}; clicked: {label!r}; answer: {second[:80]!r}")
            check("no error message in the chat after the second question", not await page.js("document.querySelectorAll('.msg.error').length"))
            await page.screenshot(args.out / "5_chat_second.png")

            print("chat: community and health sample questions")
            for idx, layer, radius in ((4, "eldercare", "400"), (5, "community_garden", "300")):
                before = await page.js("document.querySelectorAll('.msg.assistant').length")
                await page.js("(() => { const d = document.getElementById('chat-samples'); if (!d.open) { d.querySelector('summary').click(); } })()")
                label = await page.js(f"(() => {{ const b = document.querySelectorAll('#chat-suggestions .suggestion')[{idx}], t = b.textContent; b.click(); return t; }})()")
                check(f"sample question {idx + 1} is answered", await page.wait_for(f"!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > {before}", 150, "chat answer"), label)
                await page.wait_for(IDLE, 30)
                await asyncio.sleep(1.0)
                state = await page.js("(() => { const g = window.__geospace; return {tab: g.tab, layer: document.getElementById('resources-layer').value, radius: document.getElementById('resources-radius').value, rows: g.resources ? g.resources.subregions.length : 0}; })()")
                check(f"sample question {idx + 1} opens the resources tab on {layer} at {radius} m", state == {"tab": "resources", "layer": layer, "radius": radius, "rows": 7}, str(state))
                answer = await page.js("Array.from(document.querySelectorAll('.msg.assistant')).pop().innerText")
                chart = await page.js(CHARTS_OF_LAST)
                want = await page.js("(() => { const r = window.__geospace.resources.subregions.slice().sort((a, b) => b.group_beyond - a.group_beyond)[0]; return {name: r.subregion, text: r.group_beyond.toLocaleString('en-SG') + ' of ' + r.group_total.toLocaleString('en-SG')}; })()")
                check(f"sample question {idx + 1}: the chart has a bar per sub-region, worst first, with the recipe's figures; the text does not shorten 'seniors living alone' to SLA",
                      chart["rows"] == 14 and chart["first"].upper().startswith(want["name"]) and want["text"] in chart["text"] and want["name"] == "TANGLIN HALT" and "SLA" not in answer,
                      f"first row {chart['first']!r}, expected {want}; answer: {answer[:90]!r}")
                check(f"sample question {idx + 1}: no error message in the chat", not await page.js("document.querySelectorAll('.msg.error').length"))
                await page.screenshot(args.out / f"6_chat_sample_{idx + 1}.png")

            print("chat: opening-hours and transport sample questions (mock data)")
            before = await page.js("document.querySelectorAll('.msg.assistant').length")
            await page.js("(() => { const d = document.getElementById('chat-samples'); if (!d.open) { d.querySelector('summary').click(); } })()")
            label = await page.js("(() => { const b = document.querySelectorAll('#chat-suggestions .suggestion')[6], t = b.textContent; b.click(); return t; })()")
            check("sample question 7 (opening hours) is answered", await page.wait_for(f"!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > {before}", 150, "chat answer"), label)
            await page.wait_for(IDLE, 30)
            await asyncio.sleep(1.0)
            state = await page.js("(() => { const g = window.__geospace; return {tab: g.tab, layer: document.getElementById('resources-layer').value, radius: document.getElementById('resources-radius').value, "
                                  "open: document.getElementById('resources-open').value}; })()")
            check("it opens the resources tab on eldercare, 400 m, weekday evening", state == {"tab": "resources", "layer": "eldercare", "radius": "400", "open": "weekday_evening"}, str(state))
            answer = await page.js("Array.from(document.querySelectorAll('.msg.assistant')).pop().innerText")
            check("the answer says the opening hours are mock", "mock" in answer.lower() and "SLA" not in answer, answer[:140].replace("\n", " "))
            check("no error message in the chat", not await page.js("document.querySelectorAll('.msg.error').length"))
            await page.screenshot(args.out / "7_chat_hours.png")

            before = await page.js("document.querySelectorAll('.msg.assistant').length")
            await page.js("(() => { const d = document.getElementById('chat-samples'); if (!d.open) { d.querySelector('summary').click(); } })()")
            label = await page.js("(() => { const b = document.querySelectorAll('#chat-suggestions .suggestion')[7], t = b.textContent; b.click(); return t; })()")
            check("sample question 8 (transport) is answered", await page.wait_for(f"!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > {before}", 150, "chat answer"), label)
            await page.wait_for(IDLE, 30)
            await asyncio.sleep(1.0)
            state = await page.js("(() => { const g = window.__geospace; return {tab: g.tab, period: document.getElementById('transport-period').value, rows: document.querySelectorAll('#transport-table tbody tr').length}; })()")
            check("it opens the transport tab on the weekday evening peak", state == {"tab": "transport", "period": "weekday_pm_peak", "rows": 14}, str(state))
            answer = await page.js("Array.from(document.querySelectorAll('.msg.assistant')).pop().innerText")
            check("the answer says the travel times are mock", "mock" in answer.lower(), answer[:140].replace("\n", " "))
            shape = await page.js("(() => { const a = Array.from(document.querySelectorAll('.msg.assistant')), all = a.map(m => m.innerText).join(' '); "
                                  "const cols = Math.max(0, ...Array.from(document.querySelectorAll('.msg.assistant table tr')).map(r => r.children.length)); "
                                  "return {tags: /<\\/?[a-z]+\\s*\\/?>/i.test(all), cols: cols, zoom: window.__geospace.map.getZoom()}; })()")
            print("chat: resident-profile sample questions")
            before = await page.js("document.querySelectorAll('.msg.assistant').length")
            await page.js("(() => { const d = document.getElementById('chat-samples'); if (!d.open) { d.querySelector('summary').click(); } })()")
            label = await page.js("(() => { const b = document.querySelectorAll('#chat-suggestions .suggestion')[8], t = b.textContent; b.click(); return t; })()")
            check("sample question 9 (limited mobility) is answered", await page.wait_for(f"!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > {before}", 150, "chat answer"), label)
            await page.wait_for(IDLE, 30)
            await asyncio.sleep(1.0)
            state = await page.js("(() => { const g = window.__geospace; return {tab: g.tab, layer: document.getElementById('resources-layer').value, radius: document.getElementById('resources-radius').value, "
                                  "open: document.getElementById('resources-open').value, group: document.getElementById('resources-group').value}; })()")
            check("it opens the resources tab on eldercare, 400 m, any time, seniors with limited mobility",
                  state == {"tab": "resources", "layer": "eldercare", "radius": "400", "open": "any", "group": "seniors_mobility_limited"}, str(state))
            answer = await page.js("Array.from(document.querySelectorAll('.msg.assistant')).pop().innerText")
            check("the answer is about limited mobility and says the figures are synthetic", "mobility" in answer.lower() and "synthetic" in answer.lower() and "SLA" not in answer, answer[:140].replace("\n", " "))
            await page.screenshot(args.out / "9_chat_mobility.png")

            before = await page.js("document.querySelectorAll('.msg.assistant').length")
            await page.js("(() => { const d = document.getElementById('chat-samples'); if (!d.open) { d.querySelector('summary').click(); } })()")
            label = await page.js("(() => { const b = document.querySelectorAll('#chat-suggestions .suggestion')[9], t = b.textContent; b.click(); return t; })()")
            check("sample question 10 (profile of seniors) is answered", await page.wait_for(f"!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > {before}", 150, "chat answer"), label)
            await page.wait_for(IDLE, 30)
            await asyncio.sleep(1.0)
            answer = await page.js("Array.from(document.querySelectorAll('.msg.assistant')).pop().innerText")
            want = await page.js("(() => { const p = window.__geospace.query && window.__geospace.query.result.population; return p ? [p.seniors_mobility_limited, p.seniors_dementia, p.seniors_low_income, p.seniors_not_enrolled] : null; })()")
            chart = await page.js(CHARTS_OF_LAST)
            check("the chart under the answer gives the catchment's figures for mobility, dementia, assistance and enrolment; the answer says they are synthetic",
                  bool(want) and all(f"{v:,}" in chart["text"] for v in want) and "synthetic" in answer.lower() and await page.js("window.__geospace.tab === 'planning'"),
                  f"expected {want}; chart: {chart['text'][:160]!r}; answer: {answer[:100]!r}")
            check("no error message in the chat", not await page.js("document.querySelectorAll('.msg.error').length"))
            await page.screenshot(args.out / "10_chat_profile.png")

            print("chat: service-gap sample question (charts)")
            before = await page.js("document.querySelectorAll('.msg.assistant').length")
            await page.js("(() => { const d = document.getElementById('chat-samples'); if (!d.open) { d.querySelector('summary').click(); } })()")
            label = await page.js("(() => { const b = document.querySelectorAll('#chat-suggestions .suggestion')[0], t = b.textContent; b.click(); return t; })()")
            check("sample question 1 (closer to another centre) is answered", await page.wait_for(f"!window.__geospace.busy && document.querySelectorAll('.msg.assistant').length > {before}", 150, "chat answer"), label)
            await page.wait_for(IDLE, 30)
            await asyncio.sleep(1.0)
            chart = await page.js(CHARTS_OF_LAST)
            want = await page.js("(() => { const s = window.__geospace.gaps.subregions, moved = s.reduce((a, x) => a + x.seniors_nearer_elsewhere, 0), alone = s.reduce((a, x) => a + x.seniors_living_alone, 0), "
                                 "top = s.slice().sort((a, b) => b.seniors_nearer_elsewhere - a.seniors_nearer_elsewhere)[0]; "
                                 "return {tab: window.__geospace.tab, moved: moved.toLocaleString('en-SG'), rest: (alone - moved).toLocaleString('en-SG'), top: top.subregion, "
                                 "row: top.seniors_nearer_elsewhere.toLocaleString('en-SG') + ' of ' + top.seniors_living_alone.toLocaleString('en-SG')}; })()")
            check("it opens the service-gaps tab; the ring shows the split and there is a bar per sub-region, worst first, with the recipe's figures",
                  want["tab"] == "gaps" and chart["boxes"] == 2 and chart["rings"] == 1 and chart["rows"] == 7 and want["moved"] in chart["text"] and want["rest"] in chart["text"]
                  and want["row"] in chart["text"] and chart["first"].upper().startswith(want["top"]), f"expected {want}; chart: {chart['text'][:200]!r}")
            check("no error message in the chat", not await page.js("document.querySelectorAll('.msg.error').length"))
            await page.screenshot(args.out / "11_chat_gaps.png")
            shape_all = await page.js("(() => { const a = Array.from(document.querySelectorAll('.msg.assistant')), all = a.map(m => m.innerText).join(' '); "
                                  "const cols = Math.max(0, ...Array.from(document.querySelectorAll('.msg.assistant table tr')).map(r => r.children.length)); "
                                  "return {tags: /<\\/?[a-z]+\\s*\\/?>/i.test(all), cols: cols}; })()")
            check("no HTML tags are shown as text in any answer (all ten questions)", not shape_all["tags"] and shape_all["cols"] <= 6, str(shape_all))
            counts = await page.js("(() => ({answers: document.querySelectorAll('.msg.assistant').length, charted: document.querySelectorAll('.msg.assistant + .charts').length, "
                                   "tables: document.querySelectorAll('.msg.assistant table').length, rings: document.querySelectorAll('.charts .donut').length, "
                                   "tableAfter: Array.from(document.querySelectorAll('.msg.assistant')).filter(m => m.querySelector('table')).map(m => { let u = m.previousElementSibling; while (u && !u.classList.contains('user')) u = u.previousElementSibling; return u ? u.innerText.slice(0, 50) : '?'; }), "
                                   "mockTags: document.querySelectorAll('.charts .tag.mock').length, wide: Array.from(document.querySelectorAll('.charts')).filter(c => c.scrollWidth > c.clientWidth + 1).length}))()")
            check("every recipe answer has charts under it, none wider than the panel; mock data is tagged in the charts",
                  counts["answers"] == 9 and counts["charted"] == 9 and counts["wide"] == 0 and counts["mockTags"] >= 4, str(counts))
            check("the answers no longer repeat the figures as text tables", counts["tables"] == 0, str(counts))
            check("no HTML tags are shown as text in any answer, and chat tables have at most six columns", not shape["tags"] and shape["cols"] <= 6, str(shape))
            check("the map shows the whole study area for the transport answer", shape["zoom"] < 14.6, f"zoom {shape['zoom']:.2f}")
            check("no error message in the chat", not await page.js("document.querySelectorAll('.msg.error').length"))
            await page.screenshot(args.out / "8_chat_transport.png")

        errors = [t for lvl, t in page.console if lvl == "error"]
        check("no JavaScript exceptions", not page.exceptions, "; ".join(str(e)[:160] for e in page.exceptions[:3]))
        check("no console errors", not errors, "; ".join(e[:160] for e in errors[:3]))
        check("no failed requests", not page.failed_requests, "; ".join(str(e) for e in page.failed_requests[:4]))
        reader.cancel()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080/")
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("data/screenshots"))
    ap.add_argument("--chat", action="store_true")
    ap.add_argument("--cookie")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        sys.exit("google-chrome not found")
    profile = tempfile.mkdtemp(prefix="igp-chrome-")
    port = 9333
    proc = subprocess.Popen([
        chrome, "--headless=new", f"--remote-debugging-port={port}", "--remote-allow-origins=*", f"--user-data-dir={profile}",
        "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-background-networking", "--disable-sync",
        "--password-store=basic", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist",
        "--hide-scrollbars", "--window-size=1680,980", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2).read()
                break
            except OSError:
                time.sleep(0.5)
        else:
            sys.exit("Chrome did not open its debugging port")
        asyncio.run(run(args, port))
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)
    print(f"\n{'ALL CHECKS PASSED' if not failures else str(len(failures)) + ' CHECK(S) FAILED: ' + '; '.join(failures)}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
