"""수도권 전철 역→역 소요시간을 미리 계산해 precomputed.db 의 station_times 에 저장하고,
카카오 대중교통 API 로 표본 50쌍을 대조한다 (설계 1단계: 도어투도어의 '역→역' 구간).

사용:
  python server/build_transit_times.py            # 30일이 지났으면 다시 계산 + 대조
  python server/build_transit_times.py --force    # 바로 다시 계산
  python server/build_transit_times.py --validate-only
"""
import argparse
import json
import os
import random
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib.walk import OVERPASS_URLS as WALK_OVERPASS_URLS, overpass_post  # noqa: E402
from lib.transit import GRAPH_VERSION  # noqa: E402
from lib.transit import (normalize_station_name, overpass_routes_query, parse_routes,  # noqa: E402
                         build_graph, times_from)

load_dotenv()

BASE = os.path.dirname(os.path.abspath(__file__))
PRECOMPUTED_DB_PATH = os.getenv("PRECOMPUTED_DB_PATH") or os.path.join(BASE, "data", "precomputed.db")
STATIONS_PATH = os.path.join(BASE, "data", "stations.json")
OVERPASS_URL = os.getenv("OVERPASS_URL", "https://overpass-api.de/api/interpreter")
# 주 서버가 바쁘면(429·504·시간 초과 안내) 다른 공개 서버로 다시 묻는다
OVERPASS_URLS = (OVERPASS_URL,) + tuple(u for u in WALK_OVERPASS_URLS if u != OVERPASS_URL)
KAKAO_TRANSIT_URL = "https://dapi.kakao.com/v2/routing/publictraffic"
CAPITAL_BBOX = (36.9, 126.3, 38.2, 127.9)  # 남, 서, 북, 동
REFRESH_DAYS = 30
SAMPLE_PAIRS = 60
# 대조는 실제 출퇴근 거리대만 본다. 60분이 넘으면 카카오가 버스·급행을 섞어 비교가 흐려진다
SAMPLE_MIN_MINUTES, SAMPLE_MAX_MINUTES = 15, 60
PASS_MARGIN_MIN = 5      # 설계 기준: 오차 5분 이내
PASS_TARGET_SHARE = 0.8  # 설계 기준: 80% 이상


def ensure_schema(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS station_times (
            from_station TEXT NOT NULL,
            to_station TEXT NOT NULL,
            minutes REAL NOT NULL,
            transfers INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (from_station, to_station)
        );
        CREATE TABLE IF NOT EXISTS transit_validation (
            checked_at TEXT NOT NULL,
            from_station TEXT NOT NULL,
            to_station TEXT NOT NULL,
            graph_minutes REAL NOT NULL,
            kakao_minutes REAL NOT NULL,
            mode TEXT,  -- 카카오 경로 종류: rail(전철만) · bus(버스 포함) · unknown
            PRIMARY KEY (checked_at, from_station, to_station)
        );
        CREATE TABLE IF NOT EXISTS transit_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        -- 노선별 정차역 순서. 속도·대기 시간 보정을 Overpass 없이 다시 계산·검증할 수 있게 남긴다
        CREATE TABLE IF NOT EXISTS transit_routes (
            route TEXT NOT NULL,
            seq INTEGER NOT NULL,
            station TEXT NOT NULL,
            lat REAL NOT NULL,
            lng REAL NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (route, seq)
        );
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(transit_validation)")}
    if "mode" not in columns:
        conn.execute("ALTER TABLE transit_validation ADD COLUMN mode TEXT")


def load_stations():
    with open(STATIONS_PATH, encoding="utf-8") as f:
        stations = json.load(f)
    by_name = {}
    for st in stations:
        by_name.setdefault(normalize_station_name(st["name"]), st)
    return by_name


def is_fresh(conn, now, refresh_days=REFRESH_DAYS):
    """역→역 표와 노선 원본이 모두 있고 refresh_days 안에 만들어졌으면 True."""
    if conn.execute("SELECT COUNT(*) FROM transit_routes").fetchone()[0] == 0:
        return False
    row = conn.execute("SELECT MIN(updated_at) FROM station_times").fetchone()
    return bool(row and row[0] and row[0] >= (now - timedelta(days=refresh_days)).isoformat(timespec="seconds"))


def fetch_routes(session=None, attempts=2, pause=30):
    """수도권 전철 노선 relation 과 정차 node 를 받는다.

    Overpass 는 시간 초과 때도 HTTP 200 에 빈 elements 와 remark 를 돌려준다. 그걸 성공으로 보면
    역→역 표가 0건으로 저장되고 실행은 '성공'으로 끝난다(2026-12-10). 노선이 하나도 없으면 실패로 보고
    서버를 바꿔 다시 묻고, 끝내 못 받으면 예외로 알린다.
    """
    query = overpass_routes_query(CAPITAL_BBOX)
    errors = []
    for attempt in range(attempts):
        if attempt and pause:
            time.sleep(pause)
        try:
            data = overpass_post(query, session=session, urls=OVERPASS_URLS, timeout=300, pause=pause)
        except RuntimeError as exc:
            errors.append(str(exc))
            continue
        if any(el.get("type") == "relation" for el in data.get("elements", [])):
            return data
        errors.append("노선 relation 0개")
    raise RuntimeError("Overpass 노선 조회 실패: " + " | ".join(errors))


def write_routes(conn, routes, now):
    """parse_routes 결과를 그대로 남긴다 (노선 이름이 겹치면 뒤에 #2 를 붙여 구분)."""
    stamp = now.isoformat(timespec="seconds")
    conn.execute("DELETE FROM transit_routes")
    seen = {}
    for name, stops in routes:
        seen[name] = seen.get(name, 0) + 1
        key = name if seen[name] == 1 else f"{name}#{seen[name]}"
        conn.executemany("INSERT INTO transit_routes VALUES (?, ?, ?, ?, ?, ?)",
                         [(key, i, st, lat, lng, stamp) for i, (st, lat, lng) in enumerate(stops)])
    conn.commit()


def load_routes(conn):
    """write_routes 로 남긴 노선 → parse_routes 와 같은 모양."""
    routes = {}
    for key, station, lat, lng in conn.execute(
            "SELECT route, station, lat, lng FROM transit_routes ORDER BY route, seq"):
        routes.setdefault(key, []).append((station, lat, lng))
    return [(key.split("#")[0], stops) for key, stops in routes.items()]


def set_graph_version(conn, version):
    conn.execute("INSERT OR REPLACE INTO transit_meta VALUES ('graph_version', ?)", (version,))
    conn.commit()


def needs_rebuild(conn):
    """저장된 노선은 있는데 역→역 표가 예전 계산 규칙으로 만들어졌으면 True."""
    if conn.execute("SELECT COUNT(*) FROM transit_routes").fetchone()[0] == 0:
        return False
    row = conn.execute("SELECT value FROM transit_meta WHERE key = 'graph_version'").fetchone()
    return not row or row[0] != GRAPH_VERSION


def rebuild_from_db(conn, now):
    """남겨 둔 노선으로 역→역 표만 다시 만든다 (속도·대기 시간 보정을 바꾼 뒤, 네트워크 없이)."""
    adj, by_station = build_graph(load_routes(conn))
    rows = write_station_times(conn, adj, by_station, now)
    set_graph_version(conn, GRAPH_VERSION)
    return rows


def write_station_times(conn, adj, by_station, now):
    stamp = now.isoformat(timespec="seconds")
    conn.execute("DELETE FROM station_times")
    rows = 0
    for origin in sorted(by_station):
        for dest, (minutes, transfers) in times_from(adj, by_station, origin).items():
            conn.execute("INSERT INTO station_times VALUES (?, ?, ?, ?, ?)",
                         (origin, dest, round(minutes, 1), transfers, stamp))
            rows += 1
    conn.commit()
    return rows


def sample_pairs(conn, count=SAMPLE_PAIRS, seed=None):
    """대조할 역 쌍: 출퇴근 거리대(15~60분)에서 무작위로, 아직 대조 안 한 쌍부터.

    매일 밤 새 쌍이 쌓여야 보정에 쓸 표본이 늘어난다.
    """
    rows = conn.execute(
        "SELECT st.from_station, st.to_station, st.minutes, "
        "EXISTS (SELECT 1 FROM transit_validation v "
        "        WHERE v.from_station = st.from_station AND v.to_station = st.to_station) "
        "FROM station_times st WHERE st.minutes BETWEEN ? AND ?",
        (SAMPLE_MIN_MINUTES, SAMPLE_MAX_MINUTES),
    ).fetchall()
    rng = random.Random(seed)
    fresh = [r[:3] for r in rows if not r[3]]
    seen = [r[:3] for r in rows if r[3]]
    picked = rng.sample(fresh, min(count, len(fresh)))
    if len(picked) < count:
        picked += rng.sample(seen, min(count - len(picked), len(seen)))
    return picked


_MODE_KEYS = ("type", "vehicle", "mode")
_BUS_WORDS = ("BUS", "버스")
_RAIL_WORDS = ("SUBWAY", "TRAIN", "RAIL", "METRO", "지하철", "전철")


def _mode_strings(node):
    """경로 JSON 안에서 이름에 type·vehicle·mode 가 든 키의 문자열 값을 모은다."""
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and any(k in key.lower() for k in _MODE_KEYS):
                yield value.upper()
            else:
                yield from _mode_strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _mode_strings(item)


def route_mode(route):
    """카카오 경로 하나가 전철만 타는지(rail), 버스를 섞는지(bus), 알 수 없는지(unknown)."""
    values = list(_mode_strings(route))
    if any(w in v for v in values for w in _BUS_WORDS):
        return "bus"
    if any(w in v for v in values for w in _RAIL_WORDS):
        return "rail"
    return "unknown"


def kakao_transit_route(session, api_key, origin, dest):
    """카카오 대중교통 경로 → (분, 종류). 전철만 타는 경로가 있으면 그걸, 없으면 첫 경로. 실패하면 None.

    역→역 표는 전철만 계산하므로, 버스 섞인 경로와 비교하면 오차가 커 보인다 (2026-12-29 대조 분석).
    """
    try:
        res = session.get(
            KAKAO_TRANSIT_URL,
            headers={"Authorization": f"KakaoAK {api_key.strip()}"},
            params={"start_x": origin["lng"], "start_y": origin["lat"], "end_x": dest["lng"], "end_y": dest["lat"]},
            timeout=10,
        )
    except requests.RequestException:
        # 한 쌍이 시간 초과돼도 대조 전체가 죽지 않게 한다 (2026-12-12 실행이 대조 단계에서 실패로 끝남)
        return None
    if res.status_code != 200:
        return None
    routes = res.json().get("routes") or []
    timed = [(r, (r.get("properties") or {}).get("totalTime")) for r in routes]
    timed = [(r, t) for r, t in timed if isinstance(t, (int, float))]
    if not timed:
        return None
    for route, seconds in timed:
        if route_mode(route) == "rail":
            return seconds / 60, "rail"
    route, seconds = timed[0]
    return seconds / 60, route_mode(route)


def kakao_transit_minutes(session, api_key, origin, dest):
    """카카오 대중교통 경로 소요시간(분). 실패하면 None."""
    found = kakao_transit_route(session, api_key, origin, dest)
    return found[0] if found else None


def summarize(results):
    """results: [(graph_min, kakao_min)] → (대조 수, 5분 안 비율, 평균 오차)."""
    if not results:
        return 0, 0.0, 0.0
    errors = [abs(g - k) for g, k in results]
    within = sum(e <= PASS_MARGIN_MIN for e in errors) / len(errors)
    return len(results), within, sum(errors) / len(errors)


def validate(conn, stations_by_name, api_key, now, session=None, seed=None, pause=0.2):
    if not api_key:
        print("KAKAO_REST_API_KEY 가 없어 대조를 건너뜁니다.")
        return None
    session = session or requests.Session()
    stamp = now.isoformat(timespec="seconds")
    results = []
    rail = []
    for origin, dest, graph_min in sample_pairs(conn, seed=seed):
        found = kakao_transit_route(session, api_key, stations_by_name[origin], stations_by_name[dest])
        if found is None:
            continue
        kakao_min, mode = found
        conn.execute(
            "INSERT OR REPLACE INTO transit_validation "
            "(checked_at, from_station, to_station, graph_minutes, kakao_minutes, mode) VALUES (?, ?, ?, ?, ?, ?)",
            (stamp, origin, dest, graph_min, round(kakao_min, 1), mode))
        results.append((graph_min, kakao_min))
        if mode == "rail":
            rail.append((graph_min, kakao_min))
        time.sleep(pause)
    conn.commit()
    count, within, mean_err = summarize(results)
    verdict = "통과" if count and within >= PASS_TARGET_SHARE else "미달"
    print(f"대조 {count}쌍: 5분 안 {within:.0%}, 평균 오차 {mean_err:.1f}분 → 기준(80%) {verdict}")
    r_count, r_within, r_err = summarize(rail)
    print(f"  그중 카카오도 전철만 탄 {r_count}쌍: 5분 안 {r_within:.0%}, 평균 오차 {r_err:.1f}분")
    return count, within, mean_err


def main(argv=None):
    parser = argparse.ArgumentParser(description="역→역 소요시간 미리 계산 + 카카오 대조")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--rebuild-from-db", action="store_true",
                        help="Overpass 없이 남겨 둔 노선으로 역→역 표만 다시 계산 (보정값을 바꾼 뒤)")
    args = parser.parse_args(argv)

    now = datetime.now()
    stations_by_name = load_stations()
    conn = sqlite3.connect(PRECOMPUTED_DB_PATH)
    try:
        ensure_schema(conn)
        if args.rebuild_from_db:
            rows = rebuild_from_db(conn, now)
            print(f"남겨 둔 노선으로 역→역 {rows}건 다시 계산")
        elif not args.validate_only:
            if is_fresh(conn, now) and not args.force:
                if not needs_rebuild(conn):
                    # 표는 그대로 두고 카카오 대조만 매일 쌓는다 (하루 60건, 무료 한도 안)
                    print("역→역 시간이 30일 안에 계산돼 있어 표는 그대로 두고 대조만 합니다.")
                    validate(conn, stations_by_name, os.getenv("KAKAO_REST_API_KEY"), now)
                    return 0
                rows = rebuild_from_db(conn, now)
                print(f"계산 규칙이 바뀌어({GRAPH_VERSION}) 저장된 노선으로 역→역 {rows}건 다시 계산")
                validate(conn, stations_by_name, os.getenv("KAKAO_REST_API_KEY"), now)
                return 0
            data = fetch_routes()
            routes = parse_routes(data, stations_by_name)
            relations = sum(1 for el in data.get("elements", []) if el.get("type") == "relation")
            print(f"Overpass 노선 relation {relations}개 → 쓸 수 있는 노선 {len(routes)}개")
            if not routes:
                print("::error::역→역 노선을 하나도 못 만들었습니다 (역 이름·정차 역할 확인 필요). 기존 표를 지우지 않습니다.")
                return 1
            write_routes(conn, routes, now)
            adj, by_station = build_graph(routes)
            rows = write_station_times(conn, adj, by_station, now)
            set_graph_version(conn, GRAPH_VERSION)
            print(f"노선 {len(routes)}개, 역 {len(by_station)}곳, 역→역 {rows}건 저장")
        validate(conn, stations_by_name, os.getenv("KAKAO_REST_API_KEY"), now)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
