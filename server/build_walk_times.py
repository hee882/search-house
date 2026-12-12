"""단지 좌표와 단지→가까운 역 도보 시간을 미리 계산해 precomputed.db 에 저장한다.

매달 GitHub Actions 에서 돈다 (설계 1단계: 도어투도어 출퇴근의 '단지→역' 구간).
  1. 최근 12개월 실거래에 나온 아파트 단지 목록을 뽑는다.
  2. 좌표가 없는 단지만 카카오 주소 검색으로 좌표를 구한다 (KAKAO_REST_API_KEY 필요).
  3. 역마다 주변 보행 도로망을 Overpass(OpenStreetMap)에서 받아, 그 역을 가까운 역으로 둔
     단지들까지 도보 시간을 한 번에 계산한다.

사용:
  python server/build_walk_times.py                 # 좌표 + 도보 시간 전체
  python server/build_walk_times.py --geocode-only  # 좌표만
  python server/build_walk_times.py --limit-stations 20
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import deal_store  # noqa: E402
from lib.walk import (nearest_stations, overpass_query, build_graph, walk_from_station,  # noqa: E402
                      haversine_m, overpass_post, OVERPASS_URLS)

load_dotenv()

BASE = os.path.dirname(os.path.abspath(__file__))
DEAL_DB_PATH = os.path.join(BASE, "data", "search_house.db")
PRECOMPUTED_DB_PATH = os.getenv("PRECOMPUTED_DB_PATH") or os.path.join(BASE, "data", "precomputed.db")
STATIONS_PATH = os.path.join(BASE, "data", "stations.json")
REGIONS_PATH = os.path.join(BASE, "data", "region_codes.json")
OVERPASS_URL = os.getenv("OVERPASS_URL", "https://overpass-api.de/api/interpreter")
KAKAO_ADDRESS_URL = "https://dapi.kakao.com/v2/local/search/address.json"

NEAREST_K = 3
STATION_RADIUS_M = 2000
OVERPASS_PAUSE_SECONDS = 2  # 공용 Overpass 서버 이용 수칙(과도한 연속 요청 금지)
# 공용 Overpass 는 하루 다운로드량에 한도가 있어 한 번에 다 받지 않는다.
# 매일 밤 최대 MAX_STATIONS_PER_RUN 역씩, REFRESH_DAYS 가 지난 역부터 받아 한 달 주기로 한 바퀴 돈다.
MAX_STATIONS_PER_RUN = 250
# 이만큼 연달아 도로망을 못 받으면 서버가 막힌 것으로 보고, 남은 역은 이번엔 추정치로만 채운다
MAX_CONSECUTIVE_FETCH_FAILURES = 5
# 공용 Overpass 는 IP 당 동시 처리 슬롯이 2개라, 실패하면 슬롯이 풀릴 때까지 기다렸다 이어 받는다.
# (12/11 실행: 쉬지 않고 이어 묻다가 80역에서 연속 실패로 멈춤)
FAILURE_BACKOFF_SECONDS = 60
REFRESH_DAYS = 30
ROUTE_MARGIN_M = 300


def ensure_schema(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS complex_coords (
            complex_key TEXT PRIMARY KEY,
            apt_name TEXT NOT NULL,
            dong_name TEXT NOT NULL,
            city_code TEXT NOT NULL,
            lat REAL,
            lng REAL,
            source TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS walk_times (
            complex_key TEXT NOT NULL,
            station_name TEXT NOT NULL,
            station_line TEXT,
            walk_min INTEGER NOT NULL,
            walk_m INTEGER NOT NULL,
            method TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (complex_key, station_name)
        );
        """
    )


def complex_key(apt_seq, city_code, dong_name, apt_name):
    """단지 식별자. 국토부 단지 일련번호가 있으면 그것을, 없으면 지역·동·이름 조합을 쓴다."""
    return apt_seq if apt_seq else f"{city_code}_{dong_name}_{apt_name}"


def load_complexes(conn, min_month_index):
    """최근 실거래에 나온 단지 목록: {key: {apt_name, dong_name, city_code, jibun}}."""
    rows = conn.execute(
        """
        SELECT MAX(apt_seq), city_code, dong_name, apt_name, MAX(jibun)
        FROM rent_transactions
        WHERE deal_year * 12 + deal_month >= ?
        -- 예전 달은 단지 일련번호·지번 없이 저장돼 있어 이름으로 묶고 값이 있는 행에서 가져온다
        GROUP BY city_code, dong_name, apt_name
        """,
        (min_month_index,),
    ).fetchall()
    complexes = {}
    for apt_seq, city_code, dong_name, apt_name, jibun in rows:
        key = complex_key(apt_seq, city_code, dong_name, apt_name)
        complexes.setdefault(key, {
            "apt_name": apt_name, "dong_name": dong_name, "city_code": str(city_code), "jibun": jibun,
        })
    return complexes


def code_to_region(regions):
    """{'11680': '서울 강남구', ...}"""
    return {code: f"{province} {city}" for province, cities in regions.items() for city, code in cities.items()}


def address_query(info, regions_by_code):
    region = regions_by_code.get(info["city_code"], "")
    parts = [region, info["dong_name"], info.get("jibun") or ""]
    return " ".join(p for p in parts if p).strip()


def parse_address_response(data):
    docs = data.get("documents") or []
    if not docs:
        return None
    return float(docs[0]["y"]), float(docs[0]["x"])


def geocode_missing(pre_conn, complexes, regions_by_code, api_key, session=None, pause=0.05):
    """좌표가 없는 단지만 카카오 주소 검색으로 채운다. 반환: 새로 채운 수."""
    if not api_key:
        print("KAKAO_REST_API_KEY 가 없어 좌표 단계를 건너뜁니다.")
        return 0
    known = {row[0] for row in pre_conn.execute("SELECT complex_key FROM complex_coords WHERE lat IS NOT NULL")}
    session = session or requests.Session()
    headers = {"Authorization": f"KakaoAK {api_key.strip()}"}
    filled = 0
    for key, info in complexes.items():
        if key in known or not info.get("jibun"):
            continue
        query = address_query(info, regions_by_code)
        try:
            res = session.get(KAKAO_ADDRESS_URL, headers=headers, params={"query": query}, timeout=5)
        except requests.RequestException as e:
            print(f"  - geocode 실패 {query}: {type(e).__name__}")
            continue
        if res.status_code == 429:
            print("카카오 일일 한도에 걸려 좌표 단계를 멈춥니다. 다음 실행에서 이어서 채웁니다.")
            break
        if res.status_code != 200:
            print(f"  - geocode HTTP {res.status_code}: {query}")
            continue
        coord = parse_address_response(res.json())
        pre_conn.execute(
            """INSERT OR REPLACE INTO complex_coords
               (complex_key, apt_name, dong_name, city_code, lat, lng, source, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'kakao_address', ?)""",
            (key, info["apt_name"], info["dong_name"], info["city_code"],
             coord[0] if coord else None, coord[1] if coord else None, datetime.now().isoformat(timespec="seconds")),
        )
        if coord:
            filled += 1
        if filled and filled % 200 == 0:
            pre_conn.commit()
        time.sleep(pause)
    pre_conn.commit()
    return filled


def assign_to_stations(coords, stations):
    """단지별 가까운 역을 찾아 역 이름 기준으로 묶는다: {station_name: (station, {key: (lat, lng)})}."""
    groups = {}
    for key, (lat, lng) in coords.items():
        for st, _ in nearest_stations(lat, lng, stations, k=NEAREST_K, max_m=STATION_RADIUS_M):
            groups.setdefault(st["name"], (st, {}))[1][key] = (lat, lng)
    return groups


def fetch_walk_graph(station, radius_m, session=None):
    query = overpass_query(station["lat"], station["lng"], radius_m)
    urls = (OVERPASS_URL,) + tuple(u for u in OVERPASS_URLS if u != OVERPASS_URL)
    return build_graph(overpass_post(query, session=session, urls=urls, timeout=120))


def stations_due(pre_conn, names, now, refresh_days=REFRESH_DAYS):
    """다시 계산할 역 (앞에서부터 먼저).

    1) 아직 없는 역 2) 도로망을 못 받아 추정치만 있는 역 3) refresh_days 가 지난 역 (오래된 순).
    추정치만 있는 역을 30일 동안 그대로 두면 Overpass 가 막혔던 날의 값이 한 달 남는다(2026-12-10).
    """
    last = {}
    has_road = set()
    for station, updated, method in pre_conn.execute(
            "SELECT station_name, MIN(updated_at), method FROM walk_times GROUP BY station_name, method"):
        last[station] = min(updated, last.get(station, updated))
        if method == "osm":
            has_road.add(station)
    cutoff = (now - timedelta(days=refresh_days)).isoformat(timespec="seconds")

    def rank(name):
        if name not in last:
            return (0, "", name)
        if name not in has_road:
            return (1, last[name], name)
        return (2, last[name], name)

    due = [n for n in names if n not in last or n not in has_road or last[n] < cutoff]
    return sorted(due, key=rank)


def compute_walk_times(pre_conn, stations, limit_stations=MAX_STATIONS_PER_RUN, fetch=fetch_walk_graph,
                       pause=OVERPASS_PAUSE_SECONDS, now=None):
    coords = {k: (lat, lng) for k, lat, lng in pre_conn.execute(
        "SELECT complex_key, lat, lng FROM complex_coords WHERE lat IS NOT NULL")}
    groups = assign_to_stations(coords, stations)
    now = now or datetime.now()
    names = stations_due(pre_conn, sorted(groups), now)
    if limit_stations:
        names = names[:limit_stations]
    stamp = now.isoformat(timespec="seconds")
    written = 0
    failures = 0
    for i, name in enumerate(names, 1):
        station, targets = groups[name]
        # 이 역에 묶인 단지 중 가장 먼 곳 + 여유만큼만 받아 다운로드량을 줄인다
        radius = max(haversine_m(station["lat"], station["lng"], lat, lng) for lat, lng in targets.values())
        nodes, adj = {}, {}
        if failures < MAX_CONSECUTIVE_FETCH_FAILURES:
            try:
                nodes, adj = fetch(station, radius + ROUTE_MARGIN_M)
                failures = 0
            except Exception as e:  # 도로망을 못 받으면 추정치로라도 채운다 (다음 실행에서 다시 시도)
                failures += 1
                print(f"  - {name}: 도로망 실패({type(e).__name__}: {str(e)[:200]}), 추정치 사용")
                if failures == MAX_CONSECUTIVE_FETCH_FAILURES:
                    print(f"::warning::Overpass 가 {failures}번 연달아 실패해 이번 실행의 남은 역은 추정치로만 채웁니다")
                elif pause:
                    time.sleep(FAILURE_BACKOFF_SECONDS * failures)
        for key, (minutes, meters, method) in walk_from_station(nodes, adj, station, targets).items():
            pre_conn.execute(
                """INSERT OR REPLACE INTO walk_times
                   (complex_key, station_name, station_line, walk_min, walk_m, method, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (key, name, station.get("line"), minutes, meters, method, stamp),
            )
            written += 1
        pre_conn.commit()
        print(f"[{i}/{len(names)}] {name}: 단지 {len(targets)}곳")
        if pause and failures < MAX_CONSECUTIVE_FETCH_FAILURES:
            time.sleep(pause)
    return written


def main(argv=None):
    parser = argparse.ArgumentParser(description="단지 좌표·도보 시간 미리 계산")
    parser.add_argument("--geocode-only", action="store_true")
    parser.add_argument("--limit-stations", type=int, default=MAX_STATIONS_PER_RUN,
                        help=f"이번 실행에서 도보 시간을 계산할 최대 역 수 (기본 {MAX_STATIONS_PER_RUN})")
    args = parser.parse_args(argv)

    now = datetime.now()
    deal_conn = deal_store.connect(DEAL_DB_PATH)
    complexes = load_complexes(deal_conn, now.year * 12 + now.month - 12)
    deal_conn.close()

    with open(REGIONS_PATH, encoding="utf-8") as f:
        regions_by_code = code_to_region(json.load(f))
    with open(STATIONS_PATH, encoding="utf-8") as f:
        stations = json.load(f)

    pre_conn = sqlite3.connect(PRECOMPUTED_DB_PATH)
    try:
        ensure_schema(pre_conn)
        filled = geocode_missing(pre_conn, complexes, regions_by_code, os.getenv("KAKAO_REST_API_KEY"))
        print(f"단지 {len(complexes)}곳 중 좌표 새로 채움 {filled}곳")
        if not args.geocode_only:
            written = compute_walk_times(pre_conn, stations, args.limit_stations)
            print(f"도보 시간 {written}건 저장")
    finally:
        pre_conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
