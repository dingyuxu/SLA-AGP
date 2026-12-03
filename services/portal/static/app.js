"use strict";
/* Agentic AI Geospatial Platform (AGP) demo portal. Plain JavaScript, no build step.
   Everything shown comes from the Geo Analytics API (through /api/geo) or from the agent
   (through /api/chat). Text from data or from the model is always inserted as text, never as HTML. */
(function () {
  var BANDS = [["age_0_19", "0–19"], ["age_20_39", "20–39"], ["age_40_59", "40–59"],
               ["age_60_64", "60–64"], ["age_65_74", "65–74"], ["age_75_plus", "75+"]];
  var LAYER_LABELS = {
    eldercare: "Eldercare services", clinic: "CHAS clinics", family_service: "Family service centres",
    social_service_agency: "Social service agencies", community_club: "Community clubs", community_garden: "Community gardens"
  };
  var LAYER_PHRASE = {
    eldercare: "eldercare services", clinic: "CHAS clinics", family_service: "family service centres",
    social_service_agency: "social service agencies", community_club: "community clubs", community_garden: "community gardens"
  };
  var COLOR = { block: "#b9c2cd", accent: "#d9480f", accentSoft: "#f3b08e", query: "#6f42c1", beyond: "#c92a2a",
                flagged: "#c92a2a", sql: "#0b7285", centre: "#1b7f4b", facility: "#1a5fb4" };
  var RAMP = ["#fff5eb", "#fdd0a2", "#fd8d3c", "#d94801", "#7f2704"];
  var STATUS = { reliable: { color: "#2b8a3e", label: "Reliable" }, at_risk: { color: "#e67700", label: "At risk" }, unreliable: { color: "#c92a2a", label: "Unreliable" } };
  var SUGGESTIONS = [
    "How many seniors living alone are closer to another sub-region's centre than to their own?",
    "Who lives within 400 m walking distance of Blk 18 Ghim Moh Road?",
    "Which sub-region has the fewest clinics per 1,000 seniors?",
    "List the five oldest HDB blocks and their sub-regions.",
    "Which sub-regions have the most seniors living alone beyond a 400 m walk of an eldercare service?",
    "How many community gardens does each sub-region have, and how many seniors living alone are beyond a 300 m walk of one?",
    "Which sub-regions have seniors living alone beyond a 400 m walk of an eldercare service that is open on weekday evenings?",
    "How reliable is the drive from each eldercare centre to hospital in the weekday evening peak?",
    "Which sub-regions have the most seniors with limited mobility beyond a 400 m walk of an eldercare service?",
    "What is the profile of the seniors living within 400 m walking distance of Blk 18 Ghim Moh Road?"
  ];

  var S = {
    tab: "planning", config: null, meta: null, map: null, mapReady: false,
    blocks: {}, centres: {}, subregionBounds: {}, facilities: null,
    sites: [], defaultSites: [], results: {}, active: null, markers: {},
    query: null, gaps: null, resources: null, transport: null, routeActive: null, destMarkers: [], sqlBlocks: null,
    sessionId: null, busy: false,
    notice: null   // a standing map message (for example: basemap unavailable); shown whenever no other message is
  };

  /* ------------------------------------------------------------------ small helpers */
  function $(id) { return document.getElementById(id); }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "class") { node.className = attrs[k]; }
      else if (k === "text") { node.textContent = attrs[k]; }
      else if (k.slice(0, 2) === "on") { node.addEventListener(k.slice(2), attrs[k]); }
      else { node.setAttribute(k, attrs[k]); }
    });
    (children || []).forEach(function (c) { if (c) { node.appendChild(typeof c === "string" ? document.createTextNode(c) : c); } });
    return node;
  }

  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }

  /* A withheld count arrives as null: show it as "<5" (the reporting threshold), never as 0. */
  function fmt(n, minCell) {
    if (n === null || n === undefined) { return "<" + (minCell || (S.meta && S.meta.min_cell) || 5); }
    return Number(n).toLocaleString("en-SG");
  }
  function pct(x) { return (x === null || x === undefined) ? "–" : (x * 100).toFixed(1) + "%"; }
  function titleCase(s) { return String(s).toLowerCase().replace(/(^|[\s-])([a-z])/g, function (m, a, b) { return a + b.toUpperCase(); }); }

  /* Every call is read-only, so a call that fails on the server side is tried again, twice at most.
     The analysis service can drop a call while it starts after an idle period. */
  function api(path, body, attempt) {
    var opts = body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {};
    attempt = attempt || 0;
    return fetch("/api/geo/" + path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (r.status >= 500 && attempt < 2) {
          return new Promise(function (resolve) { setTimeout(resolve, 1500 * (attempt + 1)); }).then(function () { return api(path, body, attempt + 1); });
        }
        if (!r.ok) {
          var detail = data && data.detail;
          if (Array.isArray(detail)) { detail = detail.map(function (d) { return d.msg; }).join("; "); }
          throw new Error(detail || ("request failed with HTTP " + r.status));
        }
        return data;
      });
    });
  }

  function status(message) {
    var box = $("map-status");
    message = message || S.notice;
    if (!message) { box.hidden = true; return; }
    box.textContent = message;
    box.hidden = false;
  }

  function fc(features) { return { type: "FeatureCollection", features: features || [] }; }

  function bboxOf(geometry) {
    var w = Infinity, s = Infinity, e = -Infinity, n = -Infinity;
    (function walk(c) {
      if (typeof c[0] === "number") { w = Math.min(w, c[0]); e = Math.max(e, c[0]); s = Math.min(s, c[1]); n = Math.max(n, c[1]); }
      else { c.forEach(walk); }
    })(geometry.coordinates);
    return [w, s, e, n];
  }

  /* ------------------------------------------------------------------ map */
  /* Google roadmap (Map Tiles API). A tile session lasts about two weeks; it is kept for this
     browser tab and reused until an hour before it expires. */
  function googleSession(base) {
    var cached = null;
    try { cached = JSON.parse(sessionStorage.getItem("geospace-gmaps") || "null"); } catch (e) { cached = null; }
    if (cached && cached.origin === base.origin && cached.expiry * 1000 - Date.now() > 3600 * 1000) { return Promise.resolve(cached.session); }
    return fetch(base.origin + "/v1/createSession?key=" + encodeURIComponent(base.key), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(base.session)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok || !j.session) { throw new Error((j.error && j.error.message) || ("HTTP " + r.status)); }
        sessionStorage.setItem("geospace-gmaps", JSON.stringify({ origin: base.origin, session: j.session, expiry: Number(j.expiry) }));
        return j.session;
      });
    });
  }

  /* The Google Maps logo and the data attribution for the current view, kept together at the
     bottom left and apart from the attribution of our own layers (Map Tiles API policies). */
  function googleAttribution(base, token) {
    var text = el("span", { class: "gmaps-copyright", text: "Map data \u00a9" + new Date().getFullYear() + " Google" });
    var box = el("div", { class: "maplibregl-ctrl gmaps-attrib" }, [el("img", { src: "vendor/google-maps-logo.svg", alt: "Google Maps", height: "18" }), text]);
    var timer = null;
    function update() {
      clearTimeout(timer);
      timer = setTimeout(function () {
        var b = S.map.getBounds(), zoom = Math.min(base.maxzoom, Math.round(S.map.getZoom()) + 1);   // the zoom of the 256 px tiles on screen
        fetch(base.origin + "/tile/v1/viewport?session=" + encodeURIComponent(token) + "&key=" + encodeURIComponent(base.key) + "&zoom=" + zoom +
          "&north=" + b.getNorth() + "&south=" + b.getSouth() + "&east=" + b.getEast() + "&west=" + b.getWest())
          .then(function (r) { return r.ok ? r.json() : null; })
          .then(function (j) { if (j && j.copyright) { text.textContent = j.copyright; } })
          .catch(function () { /* the default attribution stays */ });
      }, 500);
    }
    return { onAdd: function (map) { map.on("moveend", update); update(); return box; },
             onRemove: function (map) { clearTimeout(timer); map.off("moveend", update); box.remove(); } };
  }

  function initMap() {
    var base = S.config.basemap;
    var google = !!(base && base.provider === "google");
    var session = !google ? Promise.resolve(null) : googleSession(base).catch(function (e) {
      S.notice = "Google Maps basemap is not available (" + e.message + "). The data layers are shown without a basemap.";
      status(null);
      return null;
    });
    return session.then(function (token) {
      var style = { version: 8, sources: {}, layers: [{ id: "bg", type: "background", paint: { "background-color": "#eef1f4" } }] };
      if (google && token) {
        style.sources.basemap = { type: "raster", tileSize: 256, maxzoom: base.maxzoom,
          tiles: [base.origin + "/v1/2dtiles/{z}/{x}/{y}?session=" + encodeURIComponent(token) + "&key=" + encodeURIComponent(base.key)] };
        style.layers.push({ id: "basemap", type: "raster", source: "basemap" });   // shown as served: no opacity or colour change
      } else if (base && !google) {
        style.sources.basemap = { type: "raster", tiles: base.tiles, tileSize: 256, maxzoom: base.maxzoom, attribution: base.attribution };
        if (base.minzoom) { style.sources.basemap.minzoom = base.minzoom; }
        // OneMap is shown as served; the OpenStreetMap tiles are muted so the data layers stand out.
        style.layers.push({ id: "basemap", type: "raster", source: "basemap", paint: base.as_served ? {} : { "raster-opacity": 0.8, "raster-saturation": -0.5 } });
      }
      S.map = new maplibregl.Map({
        container: "map", style: style, center: [103.7965, 1.3025], zoom: 14, minZoom: 11, maxZoom: 19,
        attributionControl: { compact: false, customAttribution: (google && token ? "Overlay layers: " : "Layers: ") +
          "data.gov.sg (URA, HDB, MOH, MSF, PA, NParks, SingStat) · Walking and road network © OpenStreetMap contributors" }
      });
      if (base && base.name === "OneMap") { $("map").parentNode.classList.add("onemap"); }   // room for its longer attribution (style.css)
      S.map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
      S.map.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");
      if (google && token) {
        $("map").parentNode.classList.add("gmaps");   // layout rules for the logo and the two attributions (style.css)
        S.map.addControl(googleAttribution(base, token), "bottom-left");
        var warned = false;
        S.map.on("error", function (e) {   // for example a session that the key no longer matches
          if (warned || e.sourceId !== "basemap") { return; }
          warned = true;
          sessionStorage.removeItem("geospace-gmaps");
          S.notice = "Google Maps tiles could not be loaded (" + ((e.error && e.error.message) || "unknown error") + "). Reload the page to try again.";
          status(null);
        });
      }
      return new Promise(function (resolve) { S.map.on("load", resolve); });
    });
  }

  function addLayers(layers) {
    var map = S.map;
    map.addSource("subregions", { type: "geojson", data: layers.subregions });
    map.addSource("blocks", { type: "geojson", data: layers.blocks });
    map.addSource("network", { type: "geojson", data: fc() });
    map.addSource("flows", { type: "geojson", data: fc() });
    map.addSource("facilities", { type: "geojson", data: fc() });
    map.addSource("routes", { type: "geojson", data: fc() });
    map.addSource("centres", { type: "geojson", data: layers.centres });

    map.addLayer({ id: "subregions-fill", type: "fill", source: "subregions", paint: { "fill-color": "#ffffff", "fill-opacity": 0.15 } });
    map.addLayer({ id: "subregions-line", type: "line", source: "subregions", paint: { "line-color": "#34495e", "line-width": 1.5, "line-dasharray": [3, 2] } });
    map.addLayer({ id: "blocks-fill", type: "fill", source: "blocks", paint: { "fill-color": COLOR.block, "fill-opacity": 0.9 } });
    map.addLayer({ id: "blocks-line", type: "line", source: "blocks", paint: { "line-color": "#6b7785", "line-width": 0.5 } });
    map.addLayer({ id: "network-line", type: "line", source: "network", layout: { "line-cap": "round" },
      paint: { "line-color": ["get", "color"], "line-width": ["get", "width"], "line-opacity": 0.9 } });
    map.addLayer({ id: "flows-line", type: "line", source: "flows", paint: { "line-color": COLOR.flagged, "line-width": 1.2, "line-opacity": 0.7 } });
    map.addLayer({ id: "routes-casing", type: "line", source: "routes", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#ffffff", "line-width": ["+", ["get", "width"], 2.5], "line-opacity": 0.9 } });
    map.addLayer({ id: "routes-line", type: "line", source: "routes", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": ["get", "color"], "line-width": ["get", "width"], "line-opacity": 0.95 } });
    map.addLayer({ id: "centres-circle", type: "circle", source: "centres",
      paint: { "circle-radius": 8, "circle-color": ["case", ["boolean", ["get", "is_stand_in"], false], "#ffffff", COLOR.centre],
               "circle-stroke-color": COLOR.centre, "circle-stroke-width": 3 } });
    // Facilities are drawn above the centres: most eldercare services are also an assigned centre, and the
    // facility dot carries the open / closed state. Closed at the chosen time (mock opening hours) = hollow.
    map.addLayer({ id: "facilities-circle", type: "circle", source: "facilities",
      paint: { "circle-radius": 5.5, "circle-color": ["case", ["boolean", ["get", "closed"], false], "#ffffff", COLOR.facility],
               "circle-stroke-color": ["case", ["boolean", ["get", "closed"], false], "#5c6670", "#ffffff"], "circle-stroke-width": 2 } });

    layers.subregions.features.forEach(function (f) {
      var b = bboxOf(f.geometry);
      S.subregionBounds[f.properties.name] = b;
      new maplibregl.Marker({ element: el("div", { class: "zone-label", text: titleCase(f.properties.name) }) })
        .setLngLat([(b[0] + b[2]) / 2, (b[1] + b[3]) / 2]).addTo(map);
    });
    layers.blocks.features.forEach(function (f) {
      var b = bboxOf(f.geometry);
      S.blocks[f.properties.block_id] = { props: f.properties, centre: [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2] };
    });
    layers.centres.features.forEach(function (f) { S.centres[f.properties.centre_id] = { props: f.properties, lngLat: f.geometry.coordinates }; });

    popupOn("blocks-fill", function (p) {
      return [p.address, titleCase(p.subregion) + " · built " + p.year_completed, p.total_dwelling_units + " dwelling units, " + p.max_floor_lvl + " storeys"];
    });
    popupOn("facilities-circle", facilityLines, placeHours);
    popupOn("routes-line", function (p) {
      return [p.name, p.distance_km + " km by road · free-flow " + p.free_flow_min + " min", p.window + ": typical " + p.typical_min + " min, bad day " + p.bad_day_min + " min",
              Math.round(p.late_share * 100) + "% of runs late · " + p.status_label + " (mock travel times)"];
    });
    popupOn("centres-circle", function (p) {
      return [p.name, "Assigned centre for " + titleCase(p.subregion) + (p.is_stand_in ? " (stand-in)" : ""), p.address, p.assignment_basis];
    }, function (p, body) {   // a centre is one of the facilities: its real opening hours are looked up under that facility
      placeHours({ facility_id: p.source_facility_id, google_place_id: p.google_place_id, name: p.name, address: p.address, postal_code: p.postal_code }, body);
    });
    // One click opens one pop-up, for the topmost thing under the pointer: a facility, else a centre, else a route,
    // else a block. (A handler per layer opened a pop-up for each, one on top of the other.)
    map.on("click", function (e) {
      ["facilities-circle", "centres-circle", "routes-line", "blocks-fill"].some(function (layerId) {
        var hit = POPUPS[layerId] ? map.queryRenderedFeatures(e.point, { layers: [layerId] }) : [];
        if (!hit.length) { return false; }
        showPopup(e.lngLat, POPUPS[layerId].lines(hit[0].properties), hit[0].properties, POPUPS[layerId].extra);
        return true;
      });
    });
    var all = layers.subregions.features.map(function (f) { return bboxOf(f.geometry); });
    map.fitBounds([[Math.min.apply(null, all.map(function (b) { return b[0]; })), Math.min.apply(null, all.map(function (b) { return b[1]; }))],
                   [Math.max.apply(null, all.map(function (b) { return b[2]; })), Math.max.apply(null, all.map(function (b) { return b[3]; }))]],
                  { padding: 30, duration: 0 });
    S.allBounds = [Math.min.apply(null, all.map(function (b) { return b[0]; })), Math.min.apply(null, all.map(function (b) { return b[1]; })),
                   Math.max.apply(null, all.map(function (b) { return b[2]; })), Math.max.apply(null, all.map(function (b) { return b[3]; }))];
    S.mapReady = true;
  }

  function facilityLines(p) {
    return [p.name, [p.address, p.building].filter(Boolean).join(", ") || null, p.phone ? "Tel " + p.phone : null,
            (LAYER_LABELS[p.layer] || p.layer) + " · " + p.source_dataset + " (" + p.source_last_updated + ")",
            p.open_note || null];
  }

  /* Where the hours cannot be shown in the pop-up (a basemap that is not Google's, or no matched place): a plain
     link that opens Google Maps in a new tab, searching for the facility by the register's own name and address.
     Nothing from Google is fetched or shown here, and the stored place ID is not used. */
  function hoursLink(p, body) {
    if (!p.name || p.layer === "community_garden") { return; }
    var query = [p.name, p.address, p.building, "Singapore" + (p.postal_code ? " " + p.postal_code : "")].filter(Boolean).join(", ");
    body.appendChild(el("div", { class: "place-link" }, [
      el("a", { href: "https://www.google.com/maps/search/?api=1&query=" + encodeURIComponent(query), target: "_blank", rel: "noopener noreferrer",
                text: "Look up opening hours on Google Maps \u2197" }),
      el("div", { class: "popup-row", text: "Opens in a new tab, searching by the name and address in the public register." })]));
  }

  /* Real opening hours of a facility, asked from Google Maps when its pop-up opens. Shown only on the Google
     basemap; kept only in this pop-up (not stored, not used by the analysis, not sent to the assistant). */
  function placeHours(p, body) {
    if (!S.config.place_hours || !p.google_place_id) { hoursLink(p, body); return; }
    var status = el("div", { class: "popup-row", text: "Loading…" });
    var box = el("div", { class: "place-hours", "data-state": "loading" }, [
      el("div", { class: "place-hours-head" }, ["Opening hours, live from ", el("span", { class: "gmaps-text", translate: "no", text: "Google Maps" })]), status]);
    body.appendChild(box);
    fetch("/api/places/hours?facility_id=" + encodeURIComponent(p.facility_id))
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        box.removeChild(status);
        if (!res.ok) {
          box.setAttribute("data-state", "error");
          box.appendChild(el("div", { class: "popup-row", text: "Could not load the opening hours (" + (res.j.detail || "request failed") + ")." }));
          return;
        }
        var j = res.j;
        if (j.name) { box.appendChild(el("div", { class: "popup-row", text: "Listed as: " + j.name })); }
        if (j.business_status && j.business_status !== "OPERATIONAL") {
          box.appendChild(el("div", { class: "popup-row", text: j.business_status === "CLOSED_PERMANENTLY" ? "Marked as permanently closed" : "Marked as temporarily closed" }));
        }
        if (j.weekday_descriptions.length) { j.weekday_descriptions.forEach(function (d) { box.appendChild(el("div", { class: "place-hours-day", text: d })); }); }
        else { box.appendChild(el("div", { class: "popup-row", text: "No opening hours listed for this place." })); }
        (j.attributions || []).forEach(function (a) { if (a.provider) { box.appendChild(el("div", { class: "popup-row", text: "Data: " + a.provider })); } });
        if (j.maps_uri && /^https:\/\//.test(j.maps_uri)) { box.appendChild(el("a", { href: j.maps_uri, target: "_blank", rel: "noopener", text: "View on Google Maps" })); }
        box.setAttribute("data-state", "done");
      })
      .catch(function (e) {
        if (status.parentNode === box) { box.removeChild(status); }
        box.setAttribute("data-state", "error");
        box.appendChild(el("div", { class: "popup-row", text: "Could not load the opening hours (" + e.message + ")." }));
      });
  }

  function showPopup(lngLat, rows, props, extra) {
    var body = el("div", {}, rows.filter(Boolean).map(function (t, i) { return el("div", { class: i === 0 ? "popup-title" : "popup-row", text: String(t) }); }));
    if (extra) { extra(props, body); }
    return new maplibregl.Popup({ closeButton: true, maxWidth: "280px" }).setLngLat(lngLat).setDOMContent(body).addTo(S.map);
  }

  var POPUPS = {};   // layer id -> what its pop-up shows; opened by the single click handler in addLayers

  function popupOn(layerId, lines, extra) {
    POPUPS[layerId] = { lines: lines, extra: extra };
    S.map.on("mouseenter", layerId, function () { S.map.getCanvas().style.cursor = "pointer"; });
    S.map.on("mouseleave", layerId, function () { S.map.getCanvas().style.cursor = ""; });
  }

  /* colours: {id: colour}. An empty mapping falls back to one plain colour. */
  function paintBy(layerId, property, key, mapping, fallback) {
    var ids = Object.keys(mapping);
    if (!ids.length) { S.map.setPaintProperty(layerId, property, fallback); return; }
    var expr = ["match", ["get", key]];
    ids.forEach(function (id) { expr.push(id, mapping[id]); });
    expr.push(fallback);
    S.map.setPaintProperty(layerId, property, expr);
  }

  function setLegend(rows) {
    var box = $("legend");
    clear(box);
    rows.forEach(function (r) {
      var sw = el("span", { class: "swatch" + (r.shape ? " " + r.shape : "") });
      sw.style.background = r.color;
      if (r.hollow) { sw.style.background = "#fff"; sw.style.borderColor = r.color; sw.style.borderWidth = "2px"; }
      box.appendChild(el("div", {}, [sw, r.label]));
    });
  }

  /* A result that covers every sub-region is shown on the whole study area, wherever the map was before. */
  function fitAll() { if (S.allBounds) { S.map.fitBounds([[S.allBounds[0], S.allBounds[1]], [S.allBounds[2], S.allBounds[3]]], { padding: 30, duration: 500 }); } }

  function fit(bounds) { S.map.fitBounds([[bounds[0], bounds[1]], [bounds[2], bounds[3]]], { padding: 60, maxZoom: 16.5, duration: 500 }); }

  /* ------------------------------------------------------------------ tabs */
  function showTab(name, keepData) {
    S.tab = name;
    Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (t) { t.setAttribute("aria-selected", String(t.getAttribute("data-tab") === name)); });
    ["planning", "resources", "gaps", "transport"].forEach(function (n) { $("pane-" + n).hidden = n !== name; });
    if (!S.mapReady) { return; }
    S.sqlBlocks = null;
    Object.keys(S.markers).forEach(function (id) { S.markers[id].getElement().style.display = name === "planning" ? "" : "none"; });
    if (name !== "transport") {   // routes and hospitals belong to the transport tab only
      S.map.getSource("routes").setData(fc());
      S.destMarkers.forEach(function (m) { m.remove(); });
      S.destMarkers = [];
    }
    if (name === "planning") { drawPlanning(); }
    else if (name === "resources") { if (keepData && S.resources) { drawResources(); } else { loadResources(); } }
    else if (name === "transport") { if (keepData && S.transport) { drawTransport(); } else { loadTransport(); } }
    else { if (keepData && S.gaps) { drawGaps(); } else { loadGaps(); } }
  }

  /* ------------------------------------------------------------------ use case 1: service planning */
  function radius() { return Number($("planning-radius").value); }

  function placeMarkers() {
    Object.keys(S.markers).forEach(function (id) { S.markers[id].remove(); });
    S.markers = {};
    S.sites.forEach(function (site) {
      var node = el("div", { class: "site-marker", text: site.id, title: site.name + " (drag to move)" });
      var marker = new maplibregl.Marker({ element: node, draggable: true }).setLngLat([site.lon, site.lat]).addTo(S.map);
      node.addEventListener("mouseenter", function () { setActive(site.id); });
      marker.on("dragend", function () {
        var p = marker.getLngLat();
        site.lon = Number(p.lng.toFixed(6)); site.lat = Number(p.lat.toFixed(6));
        site.name = "Custom location"; site.subregion = null; site.moved = true;
        runCatchments([site]).then(function () { setActive(site.id); });
      });
      S.markers[site.id] = marker;
    });
    if (S.query) {
      var q = el("div", { class: "site-marker query", text: "Q", title: S.query.site.name || "Location from chat" });
      S.markers.Q = new maplibregl.Marker({ element: q }).setLngLat([S.query.site.lon, S.query.site.lat]).addTo(S.map);
      q.addEventListener("mouseenter", function () { setActive("Q"); });
    }
  }

  function runCatchments(sites) {
    var body = { sites: sites.map(function (s) { return { id: s.id, name: s.name, lon: s.lon, lat: s.lat }; }), radius_m: radius() };
    return api("v1/recipes/walking_catchment", body).then(function (res) {
      res.sites.forEach(function (r) { S.results[r.id] = r; });
      status(null);
      if (S.tab === "planning") { drawPlanning(); }
    }).catch(function (e) {
      status("Catchment failed: " + e.message);
      sites.forEach(function (s) { delete S.results[s.id]; });
      if (S.tab === "planning") { drawPlanning(); }
    });
  }

  function setActive(id) {
    if (S.active === id) { return; }
    S.active = id;
    if (S.tab === "planning") { drawPlanning(); }
  }

  function planningEntries() {
    var list = S.sites.map(function (s) { return { id: s.id, site: s, result: S.results[s.id], query: false }; });
    if (S.query) { list.unshift({ id: "Q", site: S.query.site, result: S.query.result, query: true }); }
    return list;
  }

  function drawPlanning() {
    var entries = planningEntries();
    var colours = {}, lines = [];
    entries.forEach(function (e) {
      if (!e.result) { return; }
      var active = e.id === S.active;
      e.result.blocks.forEach(function (b) { if (active || !colours[b.block_id]) { colours[b.block_id] = active ? (e.query ? COLOR.query : COLOR.accent) : COLOR.accentSoft; } });
      lines.push({ type: "Feature", geometry: e.result.network,
                   properties: { color: active ? (e.query ? COLOR.query : COLOR.accent) : COLOR.accentSoft, width: active ? 3 : 1.5, order: active ? 1 : 0 } });
    });
    lines.sort(function (a, b) { return a.properties.order - b.properties.order; });
    S.map.getSource("network").setData(fc(lines));
    S.map.getSource("flows").setData(fc());
    S.map.getSource("facilities").setData(fc());
    paintBy("blocks-fill", "fill-color", "block_id", colours, COLOR.block);
    S.map.setPaintProperty("subregions-fill", "fill-color", "#ffffff");
    S.map.setPaintProperty("subregions-fill", "fill-opacity", 0.15);
    setLegend([
      { color: COLOR.accent, label: "Blocks and paths within reach of the highlighted site" },
      { color: COLOR.accentSoft, label: "Within reach of another site" },
      { color: COLOR.block, label: "Other residential blocks" },
      { color: COLOR.centre, shape: "dot", label: "Existing eldercare centre (hollow = stand-in)" }
    ]);

    var box = $("planning-cards");
    clear(box);
    entries.forEach(function (e) { box.appendChild(siteCard(e)); });
  }

  function siteCard(e) {
    var r = e.result, site = e.site;
    var card = el("div", { class: "card" + (e.id === S.active ? " active" : ""), onmouseenter: function () { setActive(e.id); } });
    var badge = el("span", { class: "badge", text: e.id });
    if (e.query) { badge.style.background = COLOR.query; }
    card.appendChild(el("div", { class: "card-head" }, [badge, el("span", { class: "card-title", text: site.name || "Location" }),
      el("span", { class: "card-sub", text: e.query ? "from chat" : (site.subregion ? titleCase(site.subregion) : "") })]));
    if (!r) { card.appendChild(el("div", { class: "card-sub", text: "No result. Move the marker onto the study area." })); return card; }
    var p = r.population, min = S.meta.min_cell;
    card.appendChild(el("div", { class: "stats" }, [
      stat(fmt(r.block_count), "blocks"), stat(fmt(p.residents_total, min), "residents"),
      stat(fmt(p.seniors_65_plus, min), "aged 65+"), stat(fmt(p.seniors_living_alone, min), "seniors alone")]));
    var max = Math.max.apply(null, BANDS.map(function (b) { return p[b[0]] || 0; }).concat([1]));
    var bands = el("div", { class: "bands" });
    BANDS.forEach(function (b) {
      var v = p[b[0]], bar = el("i");
      bar.style.width = (v ? Math.round(100 * v / max) : 0) + "%";
      bands.appendChild(el("div", { class: "band" + (b[0] === "age_65_74" || b[0] === "age_75_plus" ? " senior" : "") },
        [el("span", { text: b[1] }), el("div", { class: "bar" }, [bar]), el("span", { class: "num", text: fmt(v, min) })]));
    });
    if (p.residents_female !== undefined) {   // women and men as ring charts (synthetic, like the other resident figures)
      var rings = el("div", { class: "sex-rings" });
      [["Residents", "residents"], ["Aged 65+", "seniors_65_plus"], ["Seniors alone", "seniors_living_alone"]].forEach(function (g) {
        var f = p[g[1] + "_female"], m = p[g[1] + "_male"];
        if (known(f, m)) {
          rings.appendChild(donut(g[0], [{ label: "Women", value: f, color: SEX.female }, { label: "Men", value: m, color: SEX.male }], true));
        } else {   // a withheld count: no ring is drawn from it
          rings.appendChild(el("div", { class: "donut-wrap" }, [el("div", { class: "donut none" }), el("div", {}, [el("div", { class: "donut-title", text: g[0] }),
            el("div", { class: "donut-item", text: "Women " + fmt(f, min) }), el("div", { class: "donut-item", text: "Men " + fmt(m, min) })])]));
        }
      });
      bands.appendChild(el("div", { class: "card-part", text: "Women and men" }));
      bands.appendChild(rings);
    }
    if (p.seniors_mobility_limited !== undefined) {   // profile of seniors and households as bars (synthetic, assumptions only)
      // One ring per group, each a share of the same whole. The groups overlap, so they cannot be slices of one pie.
      var bars = function (title, base, rows, color) {
        bands.appendChild(el("div", { class: "card-part", text: title }));
        bands.appendChild(el("div", { class: "share-rings" }, rows.map(function (row) { return shareRing(row[0], p[row[1]], base, color, min); })));
      };
      bars("Of the " + fmt(p.seniors_65_plus, min) + " aged 65+", p.seniors_65_plus, [["Not enrolled", "seniors_not_enrolled"], ["Limited mobility", "seniors_mobility_limited"],
        ["Dementia", "seniors_dementia"], ["On assistance", "seniors_low_income"]], COLOR.accent);
      bars("Of the " + fmt(p.households_total, min) + " households", p.households_total, [["In rental flats", "households_rental"], ["With children", "households_with_children"]], COLOR.facility);
      bands.appendChild(el("div", { class: "card-sub", text: "Not enrolled: with any eldercare centre. On assistance: financial assistance. Groups overlap." }));
    }
    bands.appendChild(el("div", { class: "card-sub", text: r.dwelling_units.toLocaleString("en-SG") + " dwelling units within " + r.radius_m + " m on foot" +
      (r.off_network ? " · no footpath near this point" : "") }));
    card.appendChild(bands);
    return card;
  }

  function stat(value, label) { return el("div", { class: "stat" }, [el("b", { text: value }), el("span", { text: label })]); }

  function resetSites() {
    S.sites = S.defaultSites.map(function (s) { return Object.assign({}, s); });
    S.results = {}; S.query = null; S.active = S.sites[0] && S.sites[0].id;
    placeMarkers();
    return runCatchments(S.sites);
  }

  function shareLink() {
    var sites = S.sites.map(function (s) { return s.lon.toFixed(6) + "," + s.lat.toFixed(6); }).join("|");
    var url = location.origin + location.pathname + "#tab=planning&r=" + radius() + "&sites=" + sites;
    var done = function () { $("planning-share").textContent = "Link copied"; setTimeout(function () { $("planning-share").textContent = "Copy share link"; }, 1800); };
    if (navigator.clipboard && navigator.clipboard.writeText) { navigator.clipboard.writeText(url).then(done, function () { window.prompt("Copy this link", url); }); }
    else { window.prompt("Copy this link", url); }
  }

  function readHash() {
    var out = {};
    location.hash.replace(/^#/, "").split("&").forEach(function (kv) { var i = kv.indexOf("="); if (i > 0) { out[kv.slice(0, i)] = decodeURIComponent(kv.slice(i + 1)); } });
    return out;
  }

  /* ------------------------------------------------------------------ use case 2: community resources */
  function loadResources() {
    var body = { layer: $("resources-layer").value, radius_m: Number($("resources-radius").value), open_at: $("resources-open").value || "any",
                 group: $("resources-group").value || "seniors_living_alone" };
    return Promise.all([
      api("v1/recipes/facility_gap", body),
      S.facilities ? Promise.resolve(S.facilities) : api("v1/layers/facilities").then(function (d) { S.facilities = d; return d; })
    ]).then(function (res) { S.resources = res[0]; status(null); if (S.tab === "resources") { drawResources(); } })
      .catch(function (e) { status("Facility analysis failed: " + e.message); });
  }

  function drawResources() {
    var r = S.resources, layer = r.parameters.layer, colours = {};
    var timed = !!r.opening_hours_are_mock, open = {};
    (r.open_facility_ids || []).forEach(function (id) { open[id] = true; });
    r.blocks.forEach(function (b) { if (b.beyond) { colours[b.block_id] = COLOR.beyond; } });
    paintBy("blocks-fill", "fill-color", "block_id", colours, COLOR.block);
    S.map.getSource("network").setData(fc());
    S.map.getSource("flows").setData(fc());
    S.shownFacilities = (S.facilities ? S.facilities.features : []).filter(function (f) { return f.properties.layer === layer; }).map(function (f) {
      if (!timed) { return f; }
      var isOpen = !!open[f.properties.facility_id];
      return { type: "Feature", geometry: f.geometry, properties: Object.assign({}, f.properties,
        { closed: !isOpen, open_note: "Demo filter: " + (isOpen ? "open on " : "closed on ") + r.parameters.open_at_label + " (mock opening hours)" }) };
    });
    S.map.getSource("facilities").setData(fc(S.shownFacilities));
    S.map.setPaintProperty("subregions-fill", "fill-color", "#ffffff");
    S.map.setPaintProperty("subregions-fill", "fill-opacity", 0.15);
    var name = LAYER_LABELS[layer] || layer;
    setLegend((timed ? [
      { color: COLOR.facility, shape: "dot", label: name + " open on " + r.parameters.open_at_label + " (mock hours)" },
      { color: "#8a94a0", shape: "dot", hollow: true, label: "Closed at that time" }
    ] : [{ color: COLOR.facility, shape: "dot", label: name }]).concat([
      { color: COLOR.beyond, label: "Blocks more than " + r.parameters.radius_m + " m on foot from the nearest " + (timed ? "open " : "") + "one" },
      { color: COLOR.block, label: "Blocks within reach" },
      { color: COLOR.centre, shape: "dot", label: "Assigned eldercare centre" }
    ]));

    var min = r.min_cell;
    function total(key) { return r.subregions.reduce(function (a, x) { return a + (x[key] || 0); }, 0); }
    function anyHidden(key) { return r.subregions.some(function (x) { return x[key] === null; }); }
    // The resident group that is counted. Older results carry only the default group, seniors living alone.
    var isAlone = (r.parameters.group || "seniors_living_alone") === "seniors_living_alone", phrase = r.parameters.group_label || "seniors living alone";
    var kTotal = r.parameters.group ? "group_total" : "seniors_living_alone", kBeyond = r.parameters.group ? "group_beyond" : "seniors_living_alone_beyond";
    var kShare = r.parameters.group ? "group_share_beyond" : "share_beyond";
    var beyond = total(kBeyond), alone = total(kTotal);
    var sum = $("resources-summary");
    clear(sum);
    var which = timed ? r.facility_count + " " + (LAYER_PHRASE[layer] || layer) + " open on " + r.parameters.open_at_label + " (" + r.facility_count_all_hours + " in total)"
                      : r.facility_count + " " + (LAYER_PHRASE[layer] || layer);
    sum.appendChild(el("div", {}, [el("b", { text: (anyHidden(kBeyond) ? "at least " : "") + fmt(beyond) }), " of " + (anyHidden(kTotal) ? "at least " : "") + fmt(alone) +
      " " + phrase + " are more than " + r.parameters.radius_m + " m on foot from the nearest of the " + which + "."]));
    // Pie charts are drawn only from complete figures: when a count is withheld the totals are lower bounds and stay as text.
    if (!anyHidden(kBeyond) && !anyHidden(kTotal) && alone > 0) {
      sum.appendChild(donut("All seven sub-regions", [{ label: "Beyond reach", value: beyond, color: COLOR.beyond }, { label: "Within reach", value: alone - beyond, color: GREY }]));
    }
    if (isAlone && r.subregions[0].seniors_living_alone_beyond_female !== undefined && beyond > 0) {
      var approx = anyHidden("seniors_living_alone_beyond_female") || anyHidden("seniors_living_alone_beyond_male");
      if (!approx) {
        sum.appendChild(donut("Of those beyond reach", [{ label: "Women", value: total("seniors_living_alone_beyond_female"), color: SEX.female },
          { label: "Men", value: total("seniors_living_alone_beyond_male"), color: SEX.male }]));
      } else {
        sum.appendChild(el("div", { class: "card-sub", text: "Of these: at least " + fmt(total("seniors_living_alone_beyond_female")) + " women and at least " +
          fmt(total("seniors_living_alone_beyond_male")) + " men." }));
      }
    }
    if (timed) { sum.appendChild(el("div", { class: "card-sub" }, [el("span", { class: "tag mock", text: "mock hours" }), " Opening hours are made up for the demo; they are not the facilities' real hours."])); }

    var rows = r.subregions.map(function (x) {
      var split = !isAlone || x.seniors_living_alone_beyond_female === undefined || !x.seniors_living_alone_beyond ? null
        : "W " + fmt(x.seniors_living_alone_beyond_female, min) + " · M " + fmt(x.seniors_living_alone_beyond_male, min);
      return { key: x.subregion, cells: [titleCase(x.subregion), timed ? x.facilities + " of " + x.facilities_all_hours : fmt(x.facilities),
        x.facilities_per_1000_seniors === null ? "–" : x.facilities_per_1000_seniors.toFixed(2),
        fmt(x[kTotal], min), { text: fmt(x[kBeyond], min), sub: split }] };
    });
    shareRings($("resources-shares"), "Share beyond reach, by sub-region", r.subregions.map(function (x) {
      return { name: x.subregion, value: x[kBeyond], base: x[kTotal], count: fmt(x[kBeyond], min) + " of " + fmt(x[kTotal], min) };
    }), COLOR.beyond, min);
    renderTable($("resources-table"), ["Sub-region", timed ? "Open" : "Facilities", "Per 1,000 aged 65+", r.parameters.group_short || "Seniors alone", "Beyond reach"], rows);
    $("resources-table").appendChild(el("p", { class: "fine", text: "Per 1,000 aged 65+ uses the Census 2020 count for the sub-region (a real figure). Resident and household figures, in total and beyond reach (W women, M men), are synthetic." }));
  }

  /* ------------------------------------------------------------------ transport: road travel times (mock) */
  function loadTransport() {
    return api("v1/recipes/transport_reliability", { period: $("transport-period").value || "weekday_am_peak", slack_min: 5 })
      .then(function (res) { S.transport = res; S.routeActive = null; status(null); if (S.tab === "transport") { drawTransport(); } })
      .catch(function (e) { status("Transport analysis failed: " + e.message); });
  }

  function drawTransport() {
    var r = S.transport, order = { reliable: 0, at_risk: 1, unreliable: 2 };
    paintBy("blocks-fill", "fill-color", "block_id", {}, COLOR.block);
    S.map.setPaintProperty("subregions-fill", "fill-color", "#ffffff");
    S.map.setPaintProperty("subregions-fill", "fill-opacity", 0.15);
    S.map.getSource("network").setData(fc());
    S.map.getSource("flows").setData(fc());
    S.map.getSource("facilities").setData(fc());
    var lines = r.routes.map(function (x) {
      var active = x.route_id === S.routeActive;
      return { type: "Feature", geometry: x.geometry, properties: { name: x.name, color: STATUS[x.status].color, width: active ? 6 : (S.routeActive ? 2 : 3.5),
        order: (active ? 10 : 0) + order[x.status], distance_km: x.distance_km, free_flow_min: x.free_flow_min, typical_min: x.typical_min, bad_day_min: x.bad_day_min,
        late_share: x.late_share, status_label: STATUS[x.status].label, window: r.parameters.period_label } };
    });
    lines.sort(function (a, b) { return a.properties.order - b.properties.order; });   // the worst routes, and the selected one, are drawn on top
    S.map.getSource("routes").setData(fc(lines));
    S.destMarkers.forEach(function (m) { m.remove(); });
    S.destMarkers = r.destinations.map(function (d) {
      return new maplibregl.Marker({ element: el("div", { class: "dest-marker" }, [el("i", { text: "H" }), d.name]), anchor: "left", offset: [-9, 0] }).setLngLat([d.lon, d.lat]).addTo(S.map);
    });
    setLegend([
      { color: STATUS.reliable.color, shape: "line", label: "Route: reliable (at most 10% of runs late)" },
      { color: STATUS.at_risk.color, shape: "line", label: "At risk (up to 30% late)" },
      { color: STATUS.unreliable.color, shape: "line", label: "Unreliable (more than 30% late)" },
      { color: COLOR.centre, shape: "dot", label: "Eldercare centre (start of the route)" },
      { color: "#c92a2a", label: "H  Hospital · travel times are mock data" }
    ]);

    var c = r.summary, sum = $("transport-summary");
    clear(sum);
    sum.appendChild(el("div", {}, [el("b", { text: fmt(c.unreliable) }), " of " + c.routes + " routes are unreliable and " + c.at_risk + " at risk in the " + r.parameters.period_label + "."]));
    sum.appendChild(el("div", { class: "card-sub" }, [el("span", { class: "tag mock", text: "mock travel times" }), " Made up for the demo; stands in for Roads Management Insights."]));

    var rows = r.routes.map(function (x) {
      var g = x.geometry.coordinates, w = Infinity, so = Infinity, e = -Infinity, n = -Infinity;
      g.forEach(function (pt) { w = Math.min(w, pt[0]); e = Math.max(e, pt[0]); so = Math.min(so, pt[1]); n = Math.max(n, pt[1]); });
      return { key: x.origin_subregion, title: x.name, bounds: [w, so, e, n], selected: x.route_id === S.routeActive,
        onclick: function () { S.routeActive = S.routeActive === x.route_id ? null : x.route_id; drawTransport(); },
        cells: [titleCase(x.origin_subregion), x.destination_id, x.free_flow_min.toFixed(1), x.typical_min.toFixed(1), x.bad_day_min.toFixed(1),
                { text: Math.round(x.late_share * 100) + "%", cls: "status-" + x.status, sub: STATUS[x.status].label }] };
    });
    renderTable($("transport-table"), ["From", "To", "Free-flow", "Typical", "Bad day", "Late runs"], rows);
    $("transport-table").appendChild(el("p", { class: "fine", text: r.destinations.map(function (d) { return d.id + " = " + d.name; }).join(" · ") + ". Each route starts at the sub-region's assigned eldercare centre." }));
    $("transport-sql").textContent = r.sql;
  }

  /* ------------------------------------------------------------------ use case 3: service gaps */
  function loadGaps() {
    return api("v1/recipes/centre_mismatch", { min_gain_m: Number($("gaps-gain").value) })
      .then(function (res) { S.gaps = res; status(null); if (S.tab === "gaps") { drawGaps(); } })
      .catch(function (e) { status("Service-gap analysis failed: " + e.message); });
  }

  function rampColor(share) {
    if (share === null || share === undefined) { return "#ffffff"; }
    var i = share <= 0 ? 0 : share < 0.05 ? 1 : share < 0.15 ? 2 : share < 0.25 ? 3 : 4;
    return RAMP[i];
  }

  function drawGaps() {
    var r = S.gaps, min = r.min_cell, colours = {}, zone = {}, flows = [];
    r.blocks.forEach(function (b) {
      if (!b.is_mismatch) { return; }
      colours[b.block_id] = COLOR.flagged;
      var from = S.blocks[b.block_id], to = S.centres[b.nearest_centre_id];
      if (from && to) { flows.push({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: [from.centre, to.lngLat] } }); }
    });
    r.subregions.forEach(function (x) { zone[x.subregion] = rampColor(x.share_nearer_elsewhere); });
    paintBy("blocks-fill", "fill-color", "block_id", colours, COLOR.block);
    paintBy("subregions-fill", "fill-color", "name", zone, "#ffffff");
    S.map.setPaintProperty("subregions-fill", "fill-opacity", 0.55);
    S.map.getSource("network").setData(fc());
    S.map.getSource("facilities").setData(fc());
    S.map.getSource("flows").setData(fc(flows));
    setLegend([
      { color: COLOR.flagged, label: "Blocks closer to another sub-region's centre" },
      { color: COLOR.flagged, shape: "line", label: "Line to the nearer centre" },
      { color: RAMP[0], label: "Share of seniors living alone affected: none" },
      { color: RAMP[1], label: "under 5%" },
      { color: RAMP[2], label: "5% to 15%" }, { color: RAMP[3], label: "15% to 25%" }, { color: RAMP[4], label: "25% or more" },
      { color: COLOR.centre, shape: "dot", label: "Assigned centre (hollow = stand-in)" }
    ]);

    var moved = r.subregions.reduce(function (a, x) { return a + x.seniors_nearer_elsewhere; }, 0);
    var alone = r.subregions.reduce(function (a, x) { return a + x.seniors_living_alone; }, 0);
    var lower = r.subregions.some(function (x) { return x.totals_are_lower_bounds; });
    var sum = $("gaps-summary");
    clear(sum);
    sum.appendChild(el("div", {}, [el("b", { text: (lower ? "at least " : "") + fmt(moved) }), " of " + fmt(alone) + " seniors living alone (" + pct(alone ? moved / alone : null) +
      ") are closer on foot to another sub-region's centre" + (r.parameters.min_gain_m > 0 ? " by " + r.parameters.min_gain_m + " m or more." : ".")]));
    if (!lower && alone > 0) {   // with a withheld count the totals are lower bounds: no pie is drawn from them
      sum.appendChild(donut("All seven sub-regions", [{ label: "Another centre is closer", value: moved, color: COLOR.flagged }, { label: "Own centre is nearest", value: alone - moved, color: GREY }]));
    }
    shareRings($("gaps-shares"), "Share closer to another centre, by sub-region", r.subregions.map(function (x) {
      return { name: x.subregion, value: x.seniors_nearer_elsewhere, base: x.seniors_living_alone, atLeast: x.totals_are_lower_bounds, tag: x.centre_is_stand_in ? "stand-in" : null,
               count: (x.totals_are_lower_bounds ? "\u2265 " : "") + fmt(x.seniors_nearer_elsewhere) + " of " + fmt(x.seniors_living_alone) };
    }), COLOR.flagged, min);

    var rows = r.subregions.map(function (x) {
      return { key: x.subregion, stand: x.centre_is_stand_in, cells: [titleCase(x.subregion), fmt(x.seniors_living_alone), (x.totals_are_lower_bounds ? "≥ " : "") + fmt(x.seniors_nearer_elsewhere),
        fmt(x.blocks_nearer_elsewhere) + " / " + fmt(x.blocks)] };
    });
    renderTable($("gaps-table"), ["Sub-region", "Seniors alone", "Closer elsewhere", "Blocks"], rows);

    var flowsBox = $("gaps-flows");
    var cells = r.cells.filter(function (c) { return c.home_subregion !== c.served_best_by; });
    renderTable(flowsBox, ["Home sub-region", "Nearer centre is in", "Seniors alone", "Blocks"], cells.map(function (c) {
      return { key: c.home_subregion, cells: [titleCase(c.home_subregion), titleCase(c.served_best_by), fmt(c.seniors_living_alone, min), fmt(c.blocks)] };
    }));
    if (!cells.length) { flowsBox.appendChild(el("p", { class: "fine", text: "No block is closer to another sub-region's centre with this setting." })); }
    $("gaps-sql").textContent = r.sql.cells;
  }

  /* One share ring per sub-region, largest share first; a click zooms to the sub-region. items: [{ name, value, base, count, atLeast, tag }]. */
  function shareRings(box, title, items, color, min) {
    clear(box);
    var part = function (it) { return known(it.value, it.base) && it.base > 0 ? it.value / it.base : -1; };
    box.appendChild(el("div", { class: "card-part", text: title }));
    box.appendChild(el("div", { class: "share-rings wide" }, items.slice().sort(function (a, b) { return part(b) - part(a); }).map(function (it) {
      return shareRing(titleCase(it.name), it.value, it.base, color, min, { count: it.count, atLeast: it.atLeast, tag: it.tag, title: "Zoom to " + titleCase(it.name),
        onclick: function () { if (S.subregionBounds[it.name]) { fit(S.subregionBounds[it.name]); } } });
    })));
  }

  function renderTable(box, headers, rows) {
    clear(box);
    var tbody = el("tbody");
    rows.forEach(function (row) {
      // A cell is plain text, or { text, sub, cls }: a second small line and a class for the cell.
      var tr = el("tr", { class: "clickable" + (row.selected ? " selected" : ""), title: row.title || ("Zoom to " + titleCase(row.key)),
        onclick: function () {
          var b = row.bounds || S.subregionBounds[row.key];
          if (b) { fit(b); }
          if (row.onclick) { row.onclick(); }
        } },
        row.cells.map(function (c) {
          if (c === null || typeof c !== "object") { return el("td", { text: String(c) }); }
          return el("td", { class: c.cls || "" }, [String(c.text), c.sub ? el("span", { class: "cell-sub", text: c.sub }) : null]);
        }));
      if (row.stand) { tr.firstChild.appendChild(el("span", { class: "tag", text: "stand-in centre", title: "The public eldercare layer has no service here; a placeholder facility is used." })); }
      tbody.appendChild(tr);
    });
    box.appendChild(el("table", {}, [el("thead", {}, [el("tr", {}, headers.map(function (h) { return el("th", { text: h }); }))]), tbody]));
  }

  /* ------------------------------------------------------------------ chat */
  /* Minimal Markdown to DOM: paragraphs, #-headings, bullet lists, pipe tables, **bold**, *italic*, `code`. */
  function inline(text, parent) {
    // A backslash-escaped asterisk (the model writes footnote marks as \* and \*\*) is a plain asterisk, not emphasis.
    // It is held as a placeholder while the emphasis is parsed. Other escaped marks just lose the backslash.
    // A <br> the model writes inside a table cell becomes a real line break (placeholder \u0002); no other HTML is interpreted.
    text = text.replace(/\\\*/g, "\u0001").replace(/\\([_#`~])/g, "$1").replace(/<br\s*\/?>/gi, "\u0002");
    function put(node, s) {
      s.replace(/\u0001/g, "*").split("\u0002").forEach(function (piece, n) {
        if (n) { node.appendChild(document.createElement("br")); }
        if (piece) { node.appendChild(document.createTextNode(piece)); }
      });
      return node;
    }
    var re = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g, last = 0, m;
    while ((m = re.exec(text)) !== null) {
      if (m.index > last) { put(parent, text.slice(last, m.index)); }
      var t = m[0];
      if (t.slice(0, 2) === "**") { parent.appendChild(put(el("strong"), t.slice(2, -2))); }
      else if (t[0] === "`") { parent.appendChild(put(el("code"), t.slice(1, -1))); }
      else { parent.appendChild(put(el("em"), t.slice(1, -1))); }
      last = m.index + t.length;
    }
    if (last < text.length) { put(parent, text.slice(last)); }
    return parent;
  }

  function markdown(text, box) {
    clear(box);
    var lines = text.split("\n"), i = 0, para = [];
    function flush() { if (para.length) { box.appendChild(inline(para.join(" "), el("p"))); para = []; } }
    while (i < lines.length) {
      var line = lines[i].replace(/\s+$/, "");
      if (/^\s*\|.*\|\s*$/.test(line)) {
        flush();
        var rows = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { rows.push(lines[i].trim().replace(/^\||\|$/g, "").split("|").map(function (c) { return c.trim(); })); i++; }
        var body = rows.filter(function (r) { return !r.every(function (c) { return /^:?-{2,}:?$/.test(c); }); });
        var table = el("table");
        body.forEach(function (r, n) { table.appendChild(el("tr", {}, r.map(function (c) { return inline(c, el(n === 0 ? "th" : "td")); }))); });
        box.appendChild(el("div", { class: "table-scroll" }, [table]));
        continue;
      }
      if (/^\s*[-*]\s+/.test(line)) {
        flush();
        var ul = el("ul");
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) { ul.appendChild(inline(lines[i].replace(/^\s*[-*]\s+/, ""), el("li"))); i++; }
        box.appendChild(ul);
        continue;
      }
      if (/^#{1,6}\s+/.test(line)) { flush(); box.appendChild(inline(line.replace(/^#{1,6}\s+/, ""), el("h4"))); }
      else if (/^\s*(-{3,}|\*{3,})\s*$/.test(line) || line === "") { flush(); }
      else { para.push(line.trim()); }
      i++;
    }
    flush();
  }

  /* ------------------------------------------------------------------ charts in the chat */
  /* Every chart is drawn from the recipe result itself (the payload that also drives the map), never from the
     model's text, so a chart cannot show a figure the analysis did not return. A withheld count has no bar. */
  var GREY = "#cfd5dc", SEX = { female: "#0b7285", male: "#e67700" };

  function cap(t) { return t.charAt(0).toUpperCase() + t.slice(1); }
  function share(x) { return Math.round(100 * x) + "%"; }

  function chartBox(title, children, note, mock) {
    var head = el("div", { class: "chart-title" }, [title, mock ? el("span", { class: "tag mock", text: mock }) : null]);
    var box = el("div", { class: "chart" }, [head].concat(children));
    if (note) { box.appendChild(el("div", { class: "chart-note", text: note })); }
    return box;
  }

  /* One bar: { label, sub, width (0 to 1 of the track), color, inner (0 to 1 of the bar), innerColor, text }. */
  function chartRow(o) {
    var bar = el("i");
    bar.style.width = (100 * Math.max(0, Math.min(1, o.width || 0))).toFixed(1) + "%";
    bar.style.background = o.color;
    if (o.inner !== undefined && o.inner !== null) {
      var part = el("b");
      part.style.width = (100 * Math.max(0, Math.min(1, o.inner))).toFixed(1) + "%";
      part.style.background = o.innerColor;
      bar.appendChild(part);
    }
    return el("div", { class: "chart-row" }, [
      el("span", { class: "chart-label" }, [o.label, o.sub ? el("small", { text: o.sub }) : null]),
      el("div", { class: "chart-bar" }, [bar]),
      el("span", { class: "chart-value", text: o.text })]);
  }

  function chartKey(items) {
    return el("div", { class: "chart-key" }, items.map(function (it) {
      var sw = el("span", { class: "swatch" });
      sw.style.background = it[0];
      return el("span", {}, [sw, it[1]]);
    }));
  }

  /* A ring chart for parts of a whole: parts = [{ label, value, color }], every value known.
     compact: the legend gives the counts only (the shares are read off the ring), for narrow columns. */
  function donut(title, parts, compact) {
    var total = parts.reduce(function (a, p) { return a + p.value; }, 0), at = 0, stops = [];
    parts.forEach(function (p) {
      var to = at + (total ? 360 * p.value / total : 0);
      stops.push(p.color + " " + at.toFixed(1) + "deg " + to.toFixed(1) + "deg");
      at = to;
    });
    var ring = el("div", { class: "donut", role: "img", "aria-label": title + ": " + parts.map(function (p) { return p.label + " " + fmt(p.value); }).join(", ") });
    ring.style.background = total ? "conic-gradient(" + stops.join(", ") + ")" : GREY;
    var legend = parts.map(function (p) {
      var sw = el("span", { class: "swatch" });
      sw.style.background = p.color;
      return el("div", { class: "donut-item" }, [sw, p.label + " ", el("b", { text: fmt(p.value) }), total && !compact ? " (" + share(p.value / total) + ")" : ""]);
    });
    return el("div", { class: "donut-wrap" }, [ring, el("div", {}, [el("div", { class: "donut-title", text: title })].concat(legend))]);
  }

  /* A ring for one share of a whole: value out of base, with the share in the middle. A withheld value draws an empty ring. */
  function shareRing(label, value, base, color, min, o) {
    o = o || {};
    var ok = known(value, base) && base > 0, part = ok ? value / base : 0, turn = (360 * part).toFixed(1);
    var ring = el("div", { class: "donut" + (ok ? "" : " none"), role: "img", "aria-label": label + ": " + (ok ? fmt(value) + " of " + fmt(base) + ", " + share(part) : "withheld") });
    if (ok) { ring.style.background = "conic-gradient(" + color + " 0deg " + turn + "deg, " + GREY + " " + turn + "deg 360deg)"; }
    var node = el("div", { class: "share-ring" + (o.onclick ? " clickable" : "") }, [
      el("div", { class: "share-dial" }, [ring, el("span", { class: "share-pct", text: ok ? (o.atLeast ? "\u2265" : "") + share(part) : "\u2013" })]),
      el("div", { class: "share-label" }, [label, o.tag ? el("span", { class: "tag", text: o.tag }) : null]),
      el("div", { class: "share-count", text: o.count || fmt(value, min) })]);
    if (o.onclick) { node.addEventListener("click", o.onclick); node.title = o.title || ""; }
    return node;
  }

  function known() { return Array.prototype.every.call(arguments, function (v) { return v !== null && v !== undefined; }); }

  function catchmentCharts(r) {
    var p = r.population, min = S.meta.min_cell, out = [];
    var max = Math.max.apply(null, BANDS.map(function (b) { return p[b[0]] || 0; }).concat([1]));
    out.push(chartBox("Residents by age, within " + r.radius_m + " m on foot of " + (r.name || "the location"), BANDS.map(function (b) {
      return chartRow({ label: b[1], width: (p[b[0]] || 0) / max, color: b[0] === "age_65_74" || b[0] === "age_75_plus" ? COLOR.accent : COLOR.facility, text: fmt(p[b[0]], min) });
    }), fmt(p.residents_total, min) + " residents in " + fmt(r.block_count) + " blocks. Orange: aged 65 and over."));
    var rings = [];
    [["All residents", "residents"], ["Aged 65+", "seniors_65_plus"], ["Seniors living alone", "seniors_living_alone"]].forEach(function (g) {
      if (known(p[g[1] + "_female"], p[g[1] + "_male"])) {
        rings.push(donut(g[0], [{ label: "Women", value: p[g[1] + "_female"], color: SEX.female }, { label: "Men", value: p[g[1] + "_male"], color: SEX.male }]));
      }
    });
    if (rings.length) { out.push(chartBox("Women and men", rings)); }
    if (p.seniors_mobility_limited !== undefined && p.seniors_65_plus) {
      out.push(chartBox("Of the " + fmt(p.seniors_65_plus) + " residents aged 65+", [el("div", { class: "share-rings" }, [
        ["Not enrolled", "seniors_not_enrolled"], ["Limited mobility", "seniors_mobility_limited"], ["Dementia", "seniors_dementia"],
        ["On assistance", "seniors_low_income"], ["Living alone", "seniors_living_alone"]].map(function (row) {
        return shareRing(row[0], p[row[1]], p.seniors_65_plus, COLOR.accent, min);
      }))], "Not enrolled: with any eldercare centre. On assistance: financial assistance. Shares are of the residents aged 65+; the groups overlap, so they do not add up."));
    }
    return out;
  }

  function gapCharts(r) {
    var min = r.min_cell, layer = r.parameters.layer, timed = !!r.opening_hours_are_mock, grouped = !!r.parameters.group;
    var kTotal = grouped ? "group_total" : "seniors_living_alone", kBeyond = grouped ? "group_beyond" : "seniors_living_alone_beyond";
    var phrase = r.parameters.group_label || "seniors living alone", place = LAYER_PHRASE[layer] || layer;
    var rows = r.subregions.slice().sort(function (a, b) { return (b[kBeyond] || 0) - (a[kBeyond] || 0); });
    var max = Math.max.apply(null, rows.map(function (x) { return x[kTotal] || 0; }).concat([1]));
    var out = [chartBox(cap(phrase) + " more than " + r.parameters.radius_m + " m on foot from " + place + (timed ? " open on " + r.parameters.open_at_label : ""), rows.map(function (x) {
      return chartRow({ label: titleCase(x.subregion), sub: timed ? x.facilities + " of " + x.facilities_all_hours + " open" : x.facilities + (x.facilities === 1 ? " facility" : " facilities"),
        width: (x[kTotal] || 0) / max, color: GREY, inner: known(x[kBeyond]) && x[kTotal] ? x[kBeyond] / x[kTotal] : null, innerColor: COLOR.beyond,
        text: fmt(x[kBeyond], min) + " of " + fmt(x[kTotal], min) });
    }).concat([chartKey([[COLOR.beyond, "beyond reach"], [GREY, "within reach"]])]), null, timed ? "mock hours" : null)];
    if (!grouped || /^seniors/.test(r.parameters.group)) {
      var most = Math.max.apply(null, r.subregions.map(function (x) { return x.facilities_per_1000_seniors || 0; }).concat([0.01]));
      out.push(chartBox(cap(place) + (timed ? " open at that time," : "") + " per 1,000 residents aged 65+", r.subregions.map(function (x) {
        var v = x.facilities_per_1000_seniors;
        return chartRow({ label: titleCase(x.subregion), width: (v || 0) / most, color: COLOR.facility, text: known(v) ? v.toFixed(2) : "–" });
      }), "Residents aged 65+ are the Census 2020 count for the sub-region (a real figure).", timed ? "mock hours" : null));
    }
    return out;
  }

  function mismatchCharts(r) {
    var moved = r.subregions.reduce(function (a, x) { return a + x.seniors_nearer_elsewhere; }, 0);
    var alone = r.subregions.reduce(function (a, x) { return a + x.seniors_living_alone; }, 0);
    var lower = r.subregions.some(function (x) { return x.totals_are_lower_bounds; });
    var rows = r.subregions.slice().sort(function (a, b) { return b.seniors_nearer_elsewhere - a.seniors_nearer_elsewhere; });
    var max = Math.max.apply(null, rows.map(function (x) { return x.seniors_living_alone; }).concat([1]));
    var by = r.parameters.min_gain_m > 0 ? ", by " + r.parameters.min_gain_m + " m or more" : "";
    return [
      chartBox("Seniors living alone: which centre is nearest on foot" + by, [donut("All seven sub-regions", [
        { label: "Another sub-region's centre", value: moved, color: COLOR.flagged }, { label: "Their own centre", value: alone - moved, color: GREY }])],
        lower ? "Some small counts are withheld, so these are lower bounds." : null),
      chartBox("Closer to another sub-region's centre, by home sub-region", rows.map(function (x) {
        return chartRow({ label: titleCase(x.subregion), sub: x.centre_is_stand_in ? "stand-in centre" : null, width: x.seniors_living_alone / max, color: GREY,
          inner: x.seniors_living_alone ? x.seniors_nearer_elsewhere / x.seniors_living_alone : 0, innerColor: COLOR.flagged,
          text: (x.totals_are_lower_bounds ? "≥ " : "") + fmt(x.seniors_nearer_elsewhere) + " of " + fmt(x.seniors_living_alone) });
      }).concat([chartKey([[COLOR.flagged, "closer to another centre"], [GREY, "own centre is nearest"]])]))
    ];
  }

  function transportCharts(r) {
    var c = r.summary, rows = r.routes.slice().sort(function (a, b) { return b.late_share - a.late_share; });
    return [
      chartBox("Routes in the " + r.parameters.period_label, [donut(c.routes + " routes to hospital", ["reliable", "at_risk", "unreliable"].map(function (k) {
        return { label: STATUS[k].label, value: c[k], color: STATUS[k].color };
      }))], null, "mock travel times"),
      chartBox("Share of late runs, and typical minutes", rows.map(function (x) {
        return chartRow({ label: titleCase(x.origin_subregion), sub: "to " + x.destination_id, width: x.late_share, color: STATUS[x.status].color,
          text: share(x.late_share) + " · " + x.typical_min.toFixed(1) + " min" });
      }), r.destinations.map(function (d) { return d.id + " = " + d.name; }).join(" · ") + ". Late: more than " + r.parameters.slack_min + " min over the free-flow time.", "mock travel times")
    ];
  }

  /* The charts for one recipe result, placed under the answer it belongs to. */
  function showCharts(ev, answer) {
    var p = ev.payload, list = ev.kind === "catchment" ? catchmentCharts(p.sites[0]) : ev.kind === "facility_gap" ? gapCharts(p)
      : ev.kind === "mismatch" ? mismatchCharts(p) : ev.kind === "transport" ? transportCharts(p) : [];
    if (!list.length) { return; }
    var holder = answer.nextSibling && answer.nextSibling.className === "charts" ? answer.nextSibling : null;
    if (!holder) { holder = el("div", { class: "charts" }); answer.parentNode.insertBefore(holder, answer.nextSibling); }
    list.forEach(function (node) { holder.appendChild(node); });
  }

  function addMessage(kind, text) {
    var node = el("div", { class: "msg " + kind });
    if (text) { node.textContent = text; }
    $("chat-log").appendChild(node);
    $("chat-log").scrollTop = $("chat-log").scrollHeight;
    return node;
  }

  function onUi(ev, anchor) {
    var p = ev.payload;
    if (ev.kind === "catchment") {
      var r = p.sites[0];
      S.query = { site: { id: "Q", name: r.name || "Location from chat", lon: r.lon, lat: r.lat }, result: r };
      S.active = "Q";
      setSelect("planning-radius", r.radius_m, r.radius_m + " m");
      showTab("planning");
      placeMarkers();
      runCatchments(S.sites);   // keep the candidate sites at the same walking distance as the chat result
      S.map.flyTo({ center: [r.lon, r.lat], zoom: 16, duration: 600 });
    } else if (ev.kind === "mismatch") {
      S.gaps = p; setSelect("gaps-gain", p.parameters.min_gain_m, p.parameters.min_gain_m + " m"); showTab("gaps", true); fitAll();
    } else if (ev.kind === "facility_gap") {
      S.resources = p; setSelect("resources-layer", p.parameters.layer, LAYER_LABELS[p.parameters.layer] || p.parameters.layer);
      setSelect("resources-radius", p.parameters.radius_m, p.parameters.radius_m + " m");
      setSelect("resources-open", p.parameters.open_at || "any", p.parameters.open_at_label || "any time");
      setSelect("resources-group", p.parameters.group || "seniors_living_alone", p.parameters.group_label || "seniors living alone");
      (S.facilities ? Promise.resolve() : api("v1/layers/facilities").then(function (d) { S.facilities = d; })).then(function () { showTab("resources", true); fitAll(); });
    } else if (ev.kind === "transport") {
      S.transport = p; S.routeActive = null;
      setSelect("transport-period", p.parameters.period, p.parameters.period_label);
      showTab("transport", true); fitAll();
    } else if (ev.kind === "sql") {
      var wrap = el("details", { class: "sql" }, [el("summary", { text: "Query result: " + p.row_count + " rows" + (p.truncated ? " (first 100)" : "") })]);
      wrap.appendChild(el("pre", { text: p.sql }));
      var t = el("table");
      t.appendChild(el("tr", {}, p.columns.map(function (c) { return el("th", { text: c }); })));
      p.rows.slice(0, 30).forEach(function (row) { t.appendChild(el("tr", {}, p.columns.map(function (c) { var v = row[c]; return el("td", { text: v === null ? "" : (typeof v === "object" ? JSON.stringify(v) : String(v)) }); }))); });
      wrap.appendChild(el("div", { class: "table-scroll" }, [t]));
      anchor.parentNode.insertBefore(wrap, anchor);
      if (p.columns.indexOf("block_id") >= 0) {
        var colours = {};
        p.rows.forEach(function (row) { if (S.blocks[row.block_id]) { colours[row.block_id] = COLOR.sql; } });
        if (Object.keys(colours).length) {
          S.sqlBlocks = colours;
          paintBy("blocks-fill", "fill-color", "block_id", colours, COLOR.block);
          setLegend([{ color: COLOR.sql, label: "Blocks returned by the last query" }, { color: COLOR.block, label: "Other residential blocks" }]);
        }
      }
    }
  }

  function setSelect(id, value, label) {
    var sel = $(id), v = String(value);
    if (!Array.prototype.some.call(sel.options, function (o) { return o.value === v; })) { sel.appendChild(el("option", { value: v, text: label })); }
    sel.value = v;
  }

  function send(message) {
    if (S.busy || !message.trim()) { return; }
    S.busy = true;
    $("chat-send").disabled = true;
    $("chat-samples").open = false;   // folded while an answer is on screen; the sample questions stay one click away
    var asked = addMessage("user", message);
    var answer = addMessage("assistant"), text = "", tools = {};
    answer.textContent = "…";

    function handle(ev) {
      if (ev.type === "text") { text += ev.text; markdown(text, answer); }
      else if (ev.type === "tool_call") {
        var args = Object.keys(ev.args || {}).map(function (k) { var v = ev.args[k]; v = typeof v === "string" && v.length > 70 ? v.slice(0, 70) + "…" : v; return k + ": " + (typeof v === "string" ? v : JSON.stringify(v)); }).join(", ");
        var chip = el("div", { class: "tool" }, [el("code", { text: ev.name + "(" + args + ")" })]);
        answer.parentNode.insertBefore(chip, answer);
        (tools[ev.name] = tools[ev.name] || []).push(chip);
      } else if (ev.type === "tool_result") {
        var c = (tools[ev.name] || []).shift();
        if (c) { c.className = "tool " + (ev.ok ? "ok" : "bad"); c.appendChild(document.createTextNode(" → " + ev.summary)); }
      } else if (ev.type === "ui") {
        try { onUi(ev, answer); } catch (e) { status("Could not show the result on the map: " + e.message); }
        try { showCharts(ev, answer); } catch (e) { status("Could not draw the chart: " + e.message); }
      }
      else if (ev.type === "error") { addMessage("error", ev.message); }
      $("chat-log").scrollTop = $("chat-log").scrollHeight;
    }

    function finish() {
      if (!text) { answer.parentNode.removeChild(answer); }
      // The answer and its charts are usually taller than the panel: finish with the question at the top, so it reads from the start.
      var log = $("chat-log");
      log.scrollTop += asked.getBoundingClientRect().top - log.getBoundingClientRect().top - 4;
      S.busy = false;
      $("chat-send").disabled = false;
      $("chat-input").focus();
    }

    fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message: message, session_id: S.sessionId }) })
      .then(function (r) {
        if (!r.ok || !r.body) { throw new Error("chat request failed with HTTP " + r.status); }
        var reader = r.body.getReader(), decoder = new TextDecoder(), buffer = "";
        function pump() {
          return reader.read().then(function (chunk) {
            if (chunk.done) { return; }
            buffer += decoder.decode(chunk.value, { stream: true });
            var parts = buffer.split("\n\n");
            buffer = parts.pop();
            parts.forEach(function (block) {
              block.split("\n").forEach(function (line) {
                if (line.slice(0, 6) !== "data: ") { return; }
                var ev;
                try { ev = JSON.parse(line.slice(6)); } catch (e) { return; }
                handle(ev);
              });
            });
            return pump();
          });
        }
        return pump();
      })
      .catch(function (e) { addMessage("error", e.message); })
      .then(finish);
  }

  /* ------------------------------------------------------------------ about dialog */
  function fillAbout() {
    var box = $("about-body"), m = S.meta;
    clear(box);
    box.appendChild(el("ul", {}, m.notes.map(function (n) { return el("li", { text: n }); })));
    var t = el("table", {}, [el("tr", {}, ["Data", "Kind", "Source"].map(function (h) { return el("th", { text: h }); }))]);
    m.catalog.forEach(function (c) { t.appendChild(el("tr", {}, [el("td", { text: c.title }), el("td", { text: c.kind }), el("td", { text: c.source })])); });
    box.appendChild(t);
    box.appendChild(el("p", { class: "fine", text: "Walking network: " + m.network.source + ", " + m.network.length_km + " km, data as of " + String(m.network.osm_base_timestamp).slice(0, 10) +
      ". Counts from 1 to " + (m.min_cell - 1) + " are withheld and shown as <" + m.min_cell + "." }));
  }

  /* ------------------------------------------------------------------ start */
  function start() {
    S.sessionId = sessionStorage.getItem("geospace-session");
    if (!S.sessionId) {
      S.sessionId = "s" + Array.prototype.map.call(crypto.getRandomValues(new Uint8Array(12)), function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
      sessionStorage.setItem("geospace-session", S.sessionId);
    }
    Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (t) { t.addEventListener("click", function () { showTab(t.getAttribute("data-tab")); }); });
    $("planning-radius").addEventListener("change", function () { runCatchments(S.sites); if (S.query) { S.query = null; placeMarkers(); } });
    $("planning-reset").addEventListener("click", resetSites);
    $("planning-share").addEventListener("click", shareLink);
    $("resources-layer").addEventListener("change", loadResources);
    $("resources-radius").addEventListener("change", loadResources);
    $("resources-open").addEventListener("change", loadResources);
    $("resources-group").addEventListener("change", loadResources);
    $("transport-period").addEventListener("change", loadTransport);
    $("gaps-gain").addEventListener("change", loadGaps);
    $("about-btn").addEventListener("click", function () { $("about").showModal(); });
    $("chat-form").addEventListener("submit", function (e) { e.preventDefault(); var v = $("chat-input").value; $("chat-input").value = ""; send(v); });
    $("chat-input").addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("chat-form").requestSubmit(); } });
    SUGGESTIONS.forEach(function (q) { $("chat-suggestions").appendChild(el("button", { class: "suggestion", type: "button", text: q, onclick: function () { send(q); } })); });
    showTab("planning");

    fetch("/api/config").then(function (r) { return r.json(); }).then(function (cfg) {
      S.config = cfg;
      $("user").textContent = cfg.user;
      $("chat-model").textContent = "Model: " + cfg.model + " on the " + cfg.model_location + " endpoint. Answers use verified recipes first; every figure comes from a tool result.";
      // One call goes first. After an idle period it starts the analysis service; a burst of parallel
      // calls at that moment has been dropped by the platform (1 Dec 2026).
      var map = initMap();
      return api("v1/meta").then(function (meta) {
        return Promise.all([map, meta, api("v1/layers/subregions"), api("v1/layers/blocks"), api("v1/layers/centres"), api("v1/recipes/candidate_sites")]);
      });
    }).then(function (res) {
      S.meta = res[1];
      addLayers({ subregions: res[2], blocks: res[3], centres: res[4] });
      fillAbout();
      S.meta.facility_layers.forEach(function (l) { $("resources-layer").appendChild(el("option", { value: l, text: LAYER_LABELS[l] || l })); });
      $("resources-layer").value = "eldercare";
      $("resources-live-note").hidden = !S.config.place_hours;
      $("resources-link-note").hidden = !!S.config.place_hours;
      function sentence(t) { return t.charAt(0).toUpperCase() + t.slice(1); }
      (S.meta.resident_groups || [{ id: "seniors_living_alone", label: "seniors living alone" }]).forEach(function (o) { $("resources-group").appendChild(el("option", { value: o.id, text: sentence(o.label) })); });
      (S.meta.open_at_options || [{ id: "any", label: "any time" }]).forEach(function (o) { $("resources-open").appendChild(el("option", { value: o.id, text: sentence(o.label) })); });
      (S.meta.transport_periods || []).forEach(function (o) { $("transport-period").appendChild(el("option", { value: o.id, text: sentence(o.label) })); });
      $("planning-rule").textContent = "Starting sites: " + res[5].rule;
      S.defaultSites = res[5].sites;
      S.sites = S.defaultSites.map(function (s) { return Object.assign({}, s); });
      var h = readHash();
      if (h.r && ["200", "300", "400", "500"].indexOf(h.r) >= 0) { $("planning-radius").value = h.r; }
      if (h.sites) {
        h.sites.split("|").slice(0, S.sites.length).forEach(function (pair, i) {
          var xy = pair.split(",").map(Number);
          if (xy.length === 2 && isFinite(xy[0]) && isFinite(xy[1]) && (xy[0] !== S.sites[i].lon || xy[1] !== S.sites[i].lat)) {
            S.sites[i].lon = xy[0]; S.sites[i].lat = xy[1]; S.sites[i].name = "Custom location"; S.sites[i].subregion = null;
          }
        });
      }
      S.active = S.sites[0].id;
      placeMarkers();
      return runCatchments(S.sites);
    }).then(function () {
      if (["resources", "gaps", "transport"].indexOf(readHash().tab) >= 0) { showTab(readHash().tab); }
    }).catch(function (e) { status("Could not load the demo data: " + e.message); });
  }

  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", start); } else { start(); }
  window.__geospace = S;   // read-only handle for debugging and for tests/browser_check.py
})();
