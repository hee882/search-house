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
# 갈아탈 때 걷기 + 대기. 2026-12-13 카카오 대조 50쌍으로 맞춤: 6분 → 4분 (15~60분 거리 5분 안 59% → 68%)
TRANSFER_MIN = 4.0
# 역→역 계산 규칙이 바뀌면 올린다. 저장된 노선으로 표를 다시 계산하게 된다 (Overpass 다시 안 받음)
GRAPH_VERSION = "2026-12-13-family-transfer4"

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


UNNAMED_STOP_MATCH_M = 300  # 이름 없는 정차 위치를 가장 가까운 역으로 볼 최대 거리


def _resolve_station(node, known):
    """정차 node → 알려진 역 이름(정규화) 또는 None.

    OSM 정차 위치(stop_position)는 이름이 없는 경우가 많다. known 이 {이름: {lat, lng}} 이면
    300m 안의 가장 가까운 역으로 맞춘다.
    """
    station = normalize_station_name(node.get("tags", {}).get("name"))
    if station in known:
        return station
    if not isinstance(known, dict):
        return None
    best, best_m = None, UNNAMED_STOP_MATCH_M
    for name, info in known.items():
        if not isinstance(info, dict) or info.get("lat") is None:
            continue
        meters = haversine_m(node["lat"], node["lon"], info["lat"], info["lng"])
        if meters <= best_m:
            best, best_m = name, meters
    return best


def parse_routes(overpass_json, known):
    """Overpass 응답 → [(노선 이름, [(역 이름, lat, lng), ...])].

    known 은 정규화한 역 이름 집합, 또는 {이름: {lat, lng}} (이름 없는 정차 위치를 좌표로 맞출 때).
    아는 역만 남기고, 장거리 열차와 역이 2개 미만인 노선은 뺀다. 같은 역이 연달아 나오면 하나로 합친다.
    정차 역할(stop*)이 있는 relation 은 그것만 쓰고, 없으면(예전 방식 relation) 모든 node 멤버를 쓴다.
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
        node_members = [m for m in rel.get("members", []) if m.get("type") == "node"]
        stop_members = [m for m in node_members if m.get("role") in STOP_ROLES]
        stops = []
        for member in stop_members or node_members:
            node = nodes.get(member.get("ref"))
            if not node:
                continue
            station = _resolve_station(node, known)
            if station is None:
                continue
            if stops and stops[-1][0] == station:
                continue
            stops.append((station, node["lat"], node["lon"]))
        if len(stops) >= 2:
            routes.append((name, stops))
    return routes


def route_family(name):
    """'서울 지하철 5호선: 방화 → 마천' → '서울 지하철 5호선'. 급행은 따로 ('… 급행').

    OSM 은 같은 노선도 방향·운행 계통마다 relation 이 따로 있다. 그대로 노선으로 쓰면 지선이나
    계통이 갈리는 역마다 '환승'이 생겨 시간이 부풀었다(2026-12-13 대조에서 확인).
    """
    base = (name or "").split(":", 1)[0].strip()
    words = base.split()
    if words and words[-1] == "계통":   # '1호선 경인·경원 계통' → '1호선'
        words = words[:-2]
    elif words and words[-1].endswith("계통"):
        words = words[:-1]
    base = " ".join(words)
    if "급행" in (name or "") and "급행" not in base:
        base = f"{base} 급행"
    return base


def build_graph(routes):
    """노드 = (역 이름, 노선 계열). 같은 노선 인접 역은 양방향, 같은 역의 다른 노선끼리는 환승 간선."""
    adj = {}
    by_station = {}
    for route_name, stops in routes:
        speed = line_speed_kmh(route_name)
        name = route_family(route_name)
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
