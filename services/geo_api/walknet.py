"""Walking-network graph: nearest-node lookup and shortest paths (standard library only).

Used by the offline pipeline (walking-distance matrix) and by the Geo Analytics API (walking
catchments), so both compute distances the same way.
"""
import heapq
import math

EARTH_R = 6371008.8


def haversine_m(lon1, lat1, lon2, lat2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(a))


class WalkGraph:
    """Undirected graph with node coordinates and a grid index for nearest-node queries."""

    CELL_DEG = 0.0005  # about 55 m

    def __init__(self, nodes, edges):
        """nodes: iterable of (node_id, lon, lat); edges: iterable of (u, v, length_m)."""
        self.lon, self.lat = {}, {}
        for node_id, lon, lat in nodes:
            self.lon[node_id] = lon
            self.lat[node_id] = lat
        self.adj = {node_id: [] for node_id in self.lon}
        self.edge_count = 0
        for u, v, length in edges:
            self.adj[u].append((v, length))
            self.adj[v].append((u, length))
            self.edge_count += 1
        self.grid = {}
        for node_id in self.lon:
            self.grid.setdefault(self._cell(self.lon[node_id], self.lat[node_id]), []).append(node_id)

    def _cell(self, lon, lat):
        return (int(math.floor(lon / self.CELL_DEG)), int(math.floor(lat / self.CELL_DEG)))

    def nearest_node(self, lon, lat, max_rings=40):
        """Return (node_id, distance_m) of the closest node, or (None, inf) if none within reach.

        Searches grid cells in growing square rings. Once a candidate is found, one more ring is
        searched, because a nearer node can sit in a neighbouring cell.
        """
        cx, cy = self._cell(lon, lat)
        best, best_d, found_ring = None, math.inf, None
        for ring in range(max_rings + 1):
            if found_ring is not None and ring > found_ring + 1:
                break
            for ix in range(cx - ring, cx + ring + 1):
                for iy in range(cy - ring, cy + ring + 1):
                    if max(abs(ix - cx), abs(iy - cy)) != ring:
                        continue
                    for node_id in self.grid.get((ix, iy), ()):
                        d = haversine_m(lon, lat, self.lon[node_id], self.lat[node_id])
                        if d < best_d:
                            best, best_d = node_id, d
            if best is not None and found_ring is None:
                found_ring = ring
        return best, best_d

    def nodes_within(self, lon, lat, radius_m):
        """All nodes within radius_m of a point, as [(node_id, distance_m)]."""
        cx, cy = self._cell(lon, lat)
        # One grid cell is about 55 m; add a ring of slack for the cell the point sits in.
        rings = int(radius_m / (self.CELL_DEG * 111_000)) + 1
        out = []
        for ix in range(cx - rings, cx + rings + 1):
            for iy in range(cy - rings, cy + rings + 1):
                for node_id in self.grid.get((ix, iy), ()):
                    d = haversine_m(lon, lat, self.lon[node_id], self.lat[node_id])
                    if d <= radius_m:
                        out.append((node_id, d))
        return out

    def access_points(self, lon, lat, radius_m):
        """Network nodes a person at this point can step onto: all within radius_m, else the nearest."""
        found = self.nodes_within(lon, lat, radius_m)
        if found:
            return found
        node, d = self.nearest_node(lon, lat)
        return [(node, d)] if node is not None else []

    def distances_from(self, sources, cutoff_m=None):
        """Dijkstra from one node, or from several with a head start each.

        sources: a node id, or an iterable of (node_id, initial_metres).
        Returns {node_id: metres} for nodes within cutoff_m (all reachable nodes if None).
        """
        if isinstance(sources, int):
            sources = [(sources, 0.0)]
        dist, heap = {}, []
        for node_id, d0 in sources:
            if cutoff_m is not None and d0 > cutoff_m:
                continue
            if d0 < dist.get(node_id, math.inf):
                dist[node_id] = d0
                heap.append((d0, node_id))
        heapq.heapify(heap)
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, math.inf):
                continue
            for v, length in self.adj[u]:
                nd = d + length
                if cutoff_m is not None and nd > cutoff_m:
                    continue
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    heapq.heappush(heap, (nd, v))
        return dist

    def reached_edges(self, dist):
        """Edges whose two ends were both reached, as [[lon, lat], [lon, lat]] segments."""
        segments = []
        for u in dist:
            for v, _ in self.adj[u]:
                if u < v and v in dist:
                    segments.append([[self.lon[u], self.lat[u]], [self.lon[v], self.lat[v]]])
        return segments

    def largest_component(self):
        seen, best = set(), []
        for start in self.adj:
            if start in seen:
                continue
            comp, stack = [], [start]
            seen.add(start)
            while stack:
                u = stack.pop()
                comp.append(u)
                for v, _ in self.adj[u]:
                    if v not in seen:
                        seen.add(v)
                        stack.append(v)
            if len(comp) > len(best):
                best = comp
        return best
