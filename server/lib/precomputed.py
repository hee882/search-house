"""미리 계산한 출퇴근 데이터(precomputed.db) 조회와 대중교통 도어투도어 시간 계산.

집 → (도보) → 단지 근처 역 → (전철) → 회사 근처 역 → (도보) → 회사
  - 단지→역 도보, 역→역 시간: build_walk_times.py / build_transit_times.py 가 미리 계산
  - 회사→역 도보: 지금은 직선거리 × 우회 계수 추정 (카카오 도보 API 연동은 다음 단계)
파일이 없거나 해당 단지 데이터가 없으면 None 을 돌려 호출한 쪽이 기존 추정치를 쓰게 한다.
"""
import os
import sqlite3
import threading

from lib.transit import normalize_station_name
from lib.walk import estimate_walk, nearest_stations

WORK_STATION_K = 3
WORK_STATION_MAX_M = 2000


class PrecomputedStore:
    def __init__(self, path):
        self.path = path
        self._local = threading.local()

    def available(self):
        return bool(self.path) and os.path.exists(self.path)

    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # 읽기 전용으로 열어 서버가 미리 계산한 파일을 바꾸지 않게 한다
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            self._local.conn = conn
        return conn

    def _query(self, sql, params):
        if not self.available():
            return []
        try:
            return self._conn().execute(sql, params).fetchall()
        except sqlite3.Error:
            return []

    def complex(self, city_code, dong_name, apt_name):
        rows = self._query(
            "SELECT complex_key, lat, lng FROM complex_coords WHERE city_code = ? AND dong_name = ? AND apt_name = ?",
            (str(city_code), dong_name, apt_name),
        )
        return rows[0] if rows else None

    def home_walks(self, complex_key):
        return self._query("SELECT station_name, walk_min FROM walk_times WHERE complex_key = ?", (complex_key,))

    def station_minutes(self, from_stations, to_stations):
        if not from_stations or not to_stations:
            return []
        q_from = ",".join("?" * len(from_stations))
        q_to = ",".join("?" * len(to_stations))
        return self._query(
            f"SELECT from_station, to_station, minutes, transfers FROM station_times "
            f"WHERE from_station IN ({q_from}) AND to_station IN ({q_to})",
            (*from_stations, *to_stations),
        )


def work_walks(w_lat, w_lng, stations):
    """회사 근처 역과 도보 분 (추정): {정규화 역 이름: 분}."""
    walks = {}
    for st, _ in nearest_stations(w_lat, w_lng, stations, k=WORK_STATION_K, max_m=WORK_STATION_MAX_M):
        minutes, _ = estimate_walk(w_lat, w_lng, st["lat"], st["lng"])
        walks[normalize_station_name(st["name"])] = minutes
    return walks


def door_to_door(store, complex_key, work_station_walks):
    """대중교통 도어투도어 (분, 내역). 계산할 수 없으면 None."""
    if not complex_key or not work_station_walks:
        return None
    home = {normalize_station_name(name): minutes for name, minutes in store.home_walks(complex_key)}
    if not home:
        return None
    best = None
    for from_st, to_st, ride, transfers in store.station_minutes(list(home), list(work_station_walks)):
        total = home[from_st] + ride + work_station_walks[to_st]
        if best is None or total < best[0]:
            best = (total, {"home_station": from_st, "work_station": to_st, "walk_home": home[from_st],
                            "ride": round(ride), "walk_work": work_station_walks[to_st], "transfers": transfers})
    if best is None:
        return None
    return round(best[0]), best[1]
