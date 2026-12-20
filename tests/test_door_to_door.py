"""대중교통 도어투도어: 미리 계산한 단지→역 도보 + 역→역 + 회사 쪽 도보."""
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "server", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import build_transit_times as btt
import build_walk_times as bwt
import main
from lib import precomputed, walk
from test_server_runtime import DISTRICT_CENTERS, DONG_COORDS, create_rent_db, rent_rows, reset_runtime_state

WORK = (37.5665, 126.9780)
STATIONS = [
    {"name": "역삼역", "lat": 37.5006, "lng": 127.0364, "line": "2호선"},
    {"name": "선릉역", "lat": 37.5045, "lng": 127.0490, "line": "2호선"},
    {"name": "시청역", "lat": 37.5657, "lng": 126.9769, "line": "1호선,2호선"},
]


def make_precomputed(path):
    conn = sqlite3.connect(path)
    bwt.ensure_schema(conn)
    btt.ensure_schema(conn)
    conn.execute("INSERT INTO complex_coords VALUES ('K1','가단지','역삼동','11680',37.5010,127.0390,'k','t')")
    conn.executemany("INSERT INTO walk_times VALUES (?,?,?,?,?,?,?)", [
        ("K1", "역삼역", "2호선", 4, 300, "osm", "t"),
        ("K1", "선릉역", "2호선", 12, 900, "osm", "t"),
    ])
    conn.executemany("INSERT INTO station_times VALUES (?,?,?,?,?)", [
        ("역삼", "시청", 25.0, 0, "t"),
        ("선릉", "시청", 22.0, 0, "t"),
    ])
    conn.commit()
    conn.close()


class DoorToDoorUnitTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "pre.db")
        make_precomputed(self.path)
        self.store = precomputed.PrecomputedStore(self.path)

    def test_picks_fastest_station_combination(self):
        walks = precomputed.work_walks(*WORK, STATIONS)
        self.assertEqual(set(walks), {"시청"})
        minutes, detail = precomputed.door_to_door(self.store, "K1", walks)
        # 역삼: 4 + 25 = 29, 선릉: 12 + 22 = 34 → 역삼
        self.assertEqual(detail["home_station"], "역삼")
        self.assertEqual(minutes, 29 + walks["시청"])

    def test_none_when_data_missing(self):
        self.assertIsNone(precomputed.door_to_door(self.store, "없는단지", {"시청": 2}))
        self.assertIsNone(precomputed.door_to_door(self.store, "K1", {}))
        self.assertIsNone(precomputed.door_to_door(self.store, None, {"시청": 2}))
        self.assertIsNone(precomputed.door_to_door(self.store, "K1", {"부산": 2}))

    def test_missing_file_is_harmless(self):
        store = precomputed.PrecomputedStore(str(Path(self._tmp.name) / "none.db"))
        self.assertFalse(store.available())
        self.assertIsNone(store.complex("11680", "역삼동", "가단지"))
        self.assertIsNone(precomputed.door_to_door(store, "K1", {"시청": 2}))

    def test_store_is_read_only(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.store._conn().execute("DELETE FROM walk_times")


class OptimizeDoorToDoorTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        reset_runtime_state()
        self.addCleanup(reset_runtime_state)
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        db = str(Path(self._tmp.name) / "deals.db")
        create_rent_db(db, rent_rows("가단지", "역삼동", [30000, 30000, 30000])
                       + rent_rows("나단지", "역삼동", [31000, 31000, 31000]))
        pre = str(Path(self._tmp.name) / "pre.db")
        make_precomputed(pre)
        for target, value in (
            ("DB_PATH", db), ("CACHE_DB_PATH", str(Path(self._tmp.name) / "cache.db")),
            ("DONG_COORDS", DONG_COORDS), ("DISTRICT_CENTERS", DISTRICT_CENTERS),
            ("RENT_HAS_CONTRACT_TYPE", False), ("STATIONS_DATA", STATIONS),
            ("PRECOMPUTED", precomputed.PrecomputedStore(pre)),
        ):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _optimize(self, transport):
        payload = {"user1": {"workplace": {"lat": WORK[0], "lng": WORK[1], "name": "시청"}, "salary": 6000,
                             "transport": transport},
                   "mode": "single", "resident_type": "jeonse", "housing_ratio": 0.3, "min_area": 40, "max_area": 85}
        response = self.client.post("/api/optimize", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return {item["name"]: item for item in response.json()["results"]}

    def test_public_uses_precomputed_door_to_door_without_api(self):
        with mock.patch.object(main, "get_precise_coordinates", return_value=(None, None)) as geocode, \
                mock.patch.object(main, "get_kakao_commute", return_value=(99, 1.0, True)) as commute:
            results = self._optimize("public")

        ga = results["가단지"]
        walk_work = precomputed.work_walks(*WORK, STATIONS)["시청"]
        self.assertEqual(ga["commute_morning_1"], 29 + walk_work)
        self.assertEqual(ga["commute_detail_1"]["home_station"], "역삼")
        self.assertTrue(ga["coord_precise"])
        self.assertEqual((ga["lat"], ga["lng"]), (37.5010, 127.0390))
        # 가단지는 API 를 전혀 부르지 않고, 데이터가 없는 나단지만 기존 방식으로 계산한다
        self.assertEqual(geocode.call_count, 1)
        self.assertEqual(commute.call_count, 2)
        self.assertIsNone(results["나단지"]["commute_detail_1"])
        self.assertEqual(results["나단지"]["commute_morning_1"], 99)
        # 사전계산 도어투도어도 표정속도·도보 추정을 포함하므로 추정으로 표시한다
        self.assertTrue(ga["commute_estimated_1"])
        self.assertEqual(ga["commute_source_1"], "precomputed")
        self.assertTrue(results["나단지"]["commute_estimated_1"])
        self.assertEqual(results["나단지"]["commute_source_1"], "estimate")

    def test_car_still_uses_routing(self):
        with mock.patch.object(main, "get_precise_coordinates", return_value=(None, None)), \
                mock.patch.object(main, "get_kakao_commute", return_value=(40, 1.0, False)) as commute, \
                mock.patch.object(main, "is_realtime_routing_available", return_value=False):
            results = self._optimize("car")
        self.assertEqual(commute.call_count, 4)
        self.assertIsNone(results["가단지"]["commute_detail_1"])
        self.assertEqual(results["가단지"]["commute_morning_1"], 40)
        self.assertFalse(results["가단지"]["commute_estimated_1"])
        self.assertEqual(results["가단지"]["commute_source_1"], "kakao_api")
