"""Small geometry helpers (standard library only).

Coordinates are WGS84 lon/lat. Distances use the haversine formula; over the few kilometres of
the study area the error against an ellipsoidal calculation is far below the 15 m edge length.
"""
import math

EARTH_R = 6371008.8  # mean Earth radius in metres


def haversine_m(lon1, lat1, lon2, lat2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


def ring_signed_area(ring):
    """Shoelace area in degree units. Positive = counter-clockwise."""
    s = 0.0
    for i in range(len(ring) - 1):
        s += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
    return s / 2.0


def polygons_of(geom):
    """Return a list of polygons (each a list of rings) for Polygon / MultiPolygon."""
    if geom["type"] == "Polygon":
        return [geom["coordinates"]]
    if geom["type"] == "MultiPolygon":
        return geom["coordinates"]
    raise ValueError(f"not an areal geometry: {geom['type']}")


def normalise_polygon_geometry(geom):
    """Drop Z values and wind rings per RFC 7946 (exterior CCW, holes CW).

    BigQuery reads GeoJSON polygons by ring orientation, so a clockwise exterior ring would be
    interpreted as "the whole globe except this polygon".
    """
    out = []
    for poly in polygons_of(geom):
        rings = []
        for i, ring in enumerate(poly):
            r = [[float(c[0]), float(c[1])] for c in ring]
            if r[0] != r[-1]:
                r.append(r[0])
            ccw = ring_signed_area(r) > 0
            if (i == 0 and not ccw) or (i > 0 and ccw):
                r.reverse()
            rings.append(r)
        out.append(rings)
    if len(out) == 1:
        return {"type": "Polygon", "coordinates": out[0]}
    return {"type": "MultiPolygon", "coordinates": out}


def _ring_contains(ring, x, y):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def geometry_contains(geom, x, y):
    for poly in polygons_of(geom):
        if _ring_contains(poly[0], x, y) and not any(_ring_contains(h, x, y) for h in poly[1:]):
            return True
    return False


def polygon_centroid(geom):
    """Area-weighted centroid of the exterior rings (holes ignored; fine for building footprints)."""
    ax = ay = a_sum = 0.0
    for poly in polygons_of(geom):
        ring = poly[0]
        a = cx = cy = 0.0
        for i in range(len(ring) - 1):
            x0, y0 = ring[i][0], ring[i][1]
            x1, y1 = ring[i + 1][0], ring[i + 1][1]
            cross = x0 * y1 - x1 * y0
            a += cross
            cx += (x0 + x1) * cross
            cy += (y0 + y1) * cross
        if a == 0:
            continue
        a *= 0.5
        ax += cx / 6.0
        ay += cy / 6.0
        a_sum += a
    if a_sum == 0:
        ring = polygons_of(geom)[0][0]
        return (sum(c[0] for c in ring) / len(ring), sum(c[1] for c in ring) / len(ring))
    return (ax / a_sum, ay / a_sum)


def bbox_of(geoms):
    xs, ys = [], []
    for g in geoms:
        for poly in polygons_of(g):
            for c in poly[0]:
                xs.append(c[0])
                ys.append(c[1])
    return (min(xs), min(ys), max(xs), max(ys))


def _to_local_m(lon, lat, lat0):
    """Equirectangular projection to metres; accurate to centimetres over a few hundred metres."""
    return (math.radians(lon) * math.cos(math.radians(lat0)) * EARTH_R, math.radians(lat) * EARTH_R)


def distance_to_geometry_m(geom, lon, lat):
    """Metres from a point to a polygon geometry: 0 inside, else the distance to its outline."""
    if geometry_contains(geom, lon, lat):
        return 0.0
    px, py = _to_local_m(lon, lat, lat)
    best = math.inf
    for poly in polygons_of(geom):
        for ring in poly:
            for i in range(len(ring) - 1):
                ax, ay = _to_local_m(ring[i][0], ring[i][1], lat)
                bx, by = _to_local_m(ring[i + 1][0], ring[i + 1][1], lat)
                dx, dy = bx - ax, by - ay
                seg2 = dx * dx + dy * dy
                t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
                if d < best:
                    best = d
    return best
