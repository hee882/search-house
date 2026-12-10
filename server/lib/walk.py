"""단지→역 도보 시간 계산 (OpenStreetMap 보행 도로망 + 다익스트라).

외부 라이브러리 없이 돈다. 도로망은 Overpass API 응답(JSON)을 그대로 받아 그래프로 만든다.
도로망을 못 받으면 직선거리에 우회 계수를 곱한 추정치를 쓰고, 결과에 그 사실(method)을 남긴다.
"""
import heapq
import math
import time

WALK_METERS_PER_MIN = 75  # 시속 4.5km
DETOUR_FACTOR = 1.3       # 도로망이 없을 때 직선거리 대비 실제 보행 거리 비율(추정)
EARTH_RADIUS_M = 6_371_000

# 사람이 걸을 수 있는 도로. 고속도로·자동차 전용도로는 뺀다.
WALKABLE_HIGHWAYS = (
    "footway", "pedestrian", "path", "steps", "living_street", "residential", "service",
    "unclassified", "tertiary", "tertiary_link", "secondary", "secondary_link",
    "primary", "primary_link", "track", "corridor",
)


def haversine_m(lat1, lng1, lat2, lng2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def nearest_stations(lat, lng, stations, k=3, max_m=2000):
    """직선거리로 가까운 역 k곳. stations: [{'name','lat','lng','line'}, ...]. 같은 이름 역은 한 번만."""
    seen = {}
    for st in stations:
        d = haversine_m(lat, lng, st["lat"], st["lng"])
        if d <= max_m and (st["name"] not in seen or d < seen[st["name"]][0]):
            seen[st["name"]] = (d, st)
    ranked = sorted(seen.values(), key=lambda item: item[0])
    return [(st, d) for d, st in ranked[:k]]


OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
# 공용 Overpass 서버는 기본 python-requests 식별자를 막거나 낮은 순위로 둔다. 누가 묻는지 밝힌다.
OVERPASS_HEADERS = {"User-Agent": "SearchHouse/1.0 (+https://github.com/hee882/search-house)"}


def overpass_post(query, session=None, urls=OVERPASS_URLS, timeout=180, pause=5):
    """Overpass 질의를 서버를 바꿔 가며 보낸다. 모두 실패하면 RuntimeError.

    Overpass 는 시간 초과·과부하 때도 HTTP 200 에 빈 elements 와 remark 를 준다.
    그건 실패로 보고 다음 서버로 넘긴다. remark 없는 빈 결과는 정말로 없는 것이라 그대로 돌려준다.
    """
    if session is None:
        import requests
        session = requests.Session()
    errors = []
    for i, url in enumerate(urls):
        if i and pause:
            time.sleep(pause)
        try:
            res = session.post(url, data={"data": query}, timeout=timeout, headers=OVERPASS_HEADERS)
            res.raise_for_status()
            data = res.json()
        except Exception as exc:  # noqa: BLE001 - 서버마다 실패 모양이 달라 모두 다음 서버로 넘긴다
            errors.append(f"{url}: {type(exc).__name__} {exc}")
            continue
        if not data.get("elements") and data.get("remark"):
            errors.append(f"{url}: {data['remark']}")
            continue
        return data
    raise RuntimeError("Overpass 실패: " + " | ".join(errors))


def overpass_query(lat, lng, radius_m):
    """역 주변 보행 도로망을 받는 Overpass QL."""
    kinds = "|".join(WALKABLE_HIGHWAYS)
    return (
        f'[out:json][timeout:60];way["highway"~"^({kinds})$"]["foot"!="no"]'
        f'(around:{int(radius_m)},{lat:.6f},{lng:.6f});(._;>;);out skel qt;'
    )


def build_graph(overpass_json):
    """Overpass 응답 → (노드 좌표 dict, 인접 리스트 dict). 간선 가중치는 미터."""
    nodes = {}
    ways = []
    for el in overpass_json.get("elements", []):
        if el.get("type") == "node":
            nodes[el["id"]] = (el["lat"], el["lon"])
        elif el.get("type") == "way":
            ways.append(el.get("nodes", []))
    adj = {}
    for way in ways:
        for a, b in zip(way, way[1:]):
            if a not in nodes or b not in nodes:
                continue
            d = haversine_m(*nodes[a], *nodes[b])
            adj.setdefault(a, []).append((b, d))
            adj.setdefault(b, []).append((a, d))
    # 간선이 없는 노드는 길찾기에 쓸 수 없다
    nodes = {nid: coord for nid, coord in nodes.items() if nid in adj}
    return nodes, adj


def nearest_node(nodes, lat, lng, max_m=200):
    """좌표에서 가장 가까운 도로 노드와 그 거리. max_m 안에 없으면 (None, None)."""
    best, best_d = None, None
    for nid, (nlat, nlng) in nodes.items():
        d = haversine_m(lat, lng, nlat, nlng)
        if best_d is None or d < best_d:
            best, best_d = nid, d
    if best is None or best_d > max_m:
        return None, None
    return best, best_d


def shortest_distances(adj, source, limit_m=3000):
    """source 에서 limit_m 안의 모든 노드까지 최단거리(미터)."""
    dist = {source: 0.0}
    heap = [(0.0, source)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf) or d > limit_m:
            continue
        for nxt, w in adj.get(node, ()):
            nd = d + w
            if nd < dist.get(nxt, math.inf):
                dist[nxt] = nd
                heapq.heappush(heap, (nd, nxt))
    return dist


def estimate_walk(lat1, lng1, lat2, lng2):
    """도로망 없이 직선거리 × 우회 계수로 추정한 (분, 미터)."""
    meters = haversine_m(lat1, lng1, lat2, lng2) * DETOUR_FACTOR
    return max(1, round(meters / WALK_METERS_PER_MIN)), round(meters)


def walk_from_station(nodes, adj, station, targets):
    """한 역에서 여러 단지까지 도보 (분, 미터, method).

    targets: {key: (lat, lng)}. 역에서 한 번만 다익스트라를 돌리고 단지마다 가장 가까운 노드로 읽는다.
    도로망에 붙일 수 없거나 경로가 끊긴 단지는 추정치로 채운다.
    """
    results = {}
    src, src_gap = nearest_node(nodes, station["lat"], station["lng"]) if nodes else (None, None)
    dist = shortest_distances(adj, src) if src is not None else {}
    for key, (lat, lng) in targets.items():
        dst, dst_gap = nearest_node(nodes, lat, lng) if dist else (None, None)
        if dst is not None and dst in dist:
            # 도로 노드까지 붙는 짧은 구간(건물 입구·역 출구)은 직선으로 더한다
            meters = dist[dst] + src_gap + dst_gap
            results[key] = (max(1, round(meters / WALK_METERS_PER_MIN)), round(meters), "osm")
        else:
            minutes, meters = estimate_walk(lat, lng, station["lat"], station["lng"])
            results[key] = (minutes, meters, "estimate")
    return results
