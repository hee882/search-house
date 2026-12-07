"""수도권 전철 역→역 소요시간 그래프 (OpenStreetMap 노선 relation 기반).

노선별 정차역 순서는 OSM 의 route relation 에서 가져오고, 구간 시간은 역간 거리를
노선 표정속도(정차 시간을 포함한 평균 속도)로 나눠 구한다. 표정속도 값은 초기 추정치이며,
카카오 대중교통 API 대조(validate_transit.py) 결과로 보정한다.
"""
import heapq
import math
import re

from lib.walk import haversine_m

# 노선 이름에 들어 있는 단어 → 표정속도(km/h). 위에서부터 먼저 맞는 값을 쓴다. 초기 추정치.
LINE_SPEED_KMH = (
    ("GTX", 80.0),
    ("공항철도", 55.0),
    ("AREX", 55.0),
    ("신분당", 50.0),
    ("경의", 40.0),
    ("중앙", 40.0),
    ("경춘", 45.0),
    ("수인", 38.0),
    ("분당", 38.0),
    ("1호선", 38.0),
    ("경강", 45.0),
    ("서해", 45.0),
)
DEFAULT_SPEED_KMH = 33.0
BOARD_WAIT_MIN = 3.0   # 처음 탈 때 평균 대기 (출근 시간대 배차 약 6분의 절반)
TRANSFER_MIN = 6.0     # 갈아탈 때 걷기 + 대기

# 출퇴근에 쓰지 않는 장거리 열차는 그래프에서 뺀다
EXCLUDED_ROUTE = re.compile(r"KTX|SRT|ITX|무궁화|새마을|누리로|Mugunghwa|Saemaeul")
STOP_ROLES = {"stop", "stop_entry_only", "stop_exit_only"}


def normalize_station_name(name):
    """'강남역', '강남 (Gangnam)', '서울역(1호선)' → '강남', '강남', '서울'."""
    if not name:
        return ""
    base = re.split(r"[(\[（]", name, maxsplit=1)[0].strip()
    if base.endswith("역") and len(base) > 1:
        base = base[:-1]
    return base.replace(" ", "")


def line_speed_kmh(route_name):
    for keyword, speed in LINE_SPEED_KMH:
        if keyword in (route_name or ""):
            return speed
    return DEFAULT_SPEED_KMH


def segment_minutes(lat1, lng1, lat2, lng2, speed_kmh):
    return haversine_m(lat1, lng1, lat2, lng2) / 1000 / speed_kmh * 60


def overpass_routes_query(bbox):
    south, west, north, east = bbox
    return (
        f'[out:json][timeout:180];'
        f'relation["type"="route"]["route"~"^(subway|light_rail|train|monorail)$"]({south},{west},{north},{east})->.r;'
        f'.r out body;node(r.r)->.n;.n out body;'
    )


def parse_routes(overpass_json, known_names):
    """Overpass 응답 → [(노선 이름, [(역 이름, lat, lng), ...])].

    stations.json 에 있는 역(known_names, 정규화 이름)만 남긴다. 장거리 열차와 역이 2개 미만인
    노선은 뺀다. 같은 역이 연달아 나오면(상·하행 정차 위치) 하나로 합친다.
    """
    nodes = {}
    relations = []
    for el in overpass_json.get("elements", []):
        if el.get("type") == "node":
            nodes[el["id"]] = el
        elif el.get("type") == "relation":
            relations.append(el)

    routes = []
    for rel in relations:
        tags = rel.get("tags", {})
        name = tags.get("name") or tags.get("ref") or ""
        if EXCLUDED_ROUTE.search(name):
            continue
        stops = []
        for member in rel.get("members", []):
            if member.get("type") != "node" or member.get("role") not in STOP_ROLES:
                continue
            node = nodes.get(member.get("ref"))
            if not node:
                continue
            station = normalize_station_name(node.get("tags", {}).get("name"))
            if station not in known_names:
                continue
            if stops and stops[-1][0] == station:
                continue
            stops.append((station, node["lat"], node["lon"]))
        if len(stops) >= 2:
            routes.append((name, stops))
    return routes


def build_graph(routes):
    """노드 = (역 이름, 노선 이름). 같은 노선 인접 역은 양방향, 같은 역의 다른 노선끼리는 환승 간선."""
    adj = {}
    by_station = {}
    for name, stops in routes:
        speed = line_speed_kmh(name)
        for (a, alat, alng), (b, blat, blng) in zip(stops, stops[1:]):
            minutes = segment_minutes(alat, alng, blat, blng, speed)
            for u, v in (((a, name), (b, name)), ((b, name), (a, name))):
                adj.setdefault(u, {})
                # 같은 노선 relation 이 방향별로 두 개 있어도 더 짧은 값 하나만 둔다
                adj[u][v] = min(adj[u].get(v, math.inf), minutes)
            by_station.setdefault(a, set()).add((a, name))
            by_station.setdefault(b, set()).add((b, name))
    for nodes in by_station.values():
        for u in nodes:
            for v in nodes:
                if u != v and u[1] != v[1]:
                    adj.setdefault(u, {})[v] = min(adj[u].get(v, math.inf), TRANSFER_MIN)
    return adj, by_station


def times_from(adj, by_station, origin):
    """origin 역에서 모든 역까지 (분, 환승 횟수). 첫 대기 시간 포함, 출발역은 0분."""
    best = {}
    heap = [(BOARD_WAIT_MIN, 0, node) for node in by_station.get(origin, ())]
    heapq.heapify(heap)
    seen = {}
    while heap:
        minutes, transfers, node = heapq.heappop(heap)
        if node in seen and seen[node] <= minutes:
            continue
        seen[node] = minutes
        station = node[0]
        if station not in best or minutes < best[station][0]:
            best[station] = (minutes, transfers)
        for nxt, w in adj.get(node, {}).items():
            extra = 1 if nxt[1] != node[1] else 0
            heapq.heappush(heap, (minutes + w, transfers + extra, nxt))
    best[origin] = (0.0, 0)
    return best
