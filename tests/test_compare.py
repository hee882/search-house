"""후보 단지 비교(/api/compare)와 단지 이름 검색(/api/complexes/search)."""
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "server", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import main
from lib import precomputed
from test_door_to_door import STATIONS, WORK, make_precomputed
from test_server_runtime import (CITY_CODE, DISTRICT_CENTERS, DONG_COORDS, create_rent_db,
                                 create_transactions_db, rent_rows, reset_runtime_state)

USER = {"workplace": {"lat": WORK[0], "lng": WORK[1], "name": "시청"}, "salary": 6000, "transport": "public"}


def ref(name, dong="역삼동", city=CITY_CODE):
    return {"name": name, "dong": dong, "city_code": city}


class CompareTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        reset_runtime_state()
        self.addCleanup(reset_runtime_state)
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        db = str(Path(self._tmp.name) / "deals.db")
        create_rent_db(db, rent_rows("가단지", "역삼동", [30000] * 3)
                       + rent_rows("나단지", "역삼동", [90000] * 3)
                       + rent_rows("드문단지", "역삼동", [30000]))
        now = datetime.now()
        create_transactions_db(db, [
            (i, CITY_CODE, "가단지", "역삼동", 59.0, 100000, now.year, now.month, 1, None, 0) for i in range(1, 5)
        ])
        pre = str(Path(self._tmp.name) / "pre.db")
        make_precomputed(pre)
        for target, value in (
            ("DB_PATH", db), ("CACHE_DB_PATH", str(Path(self._tmp.name) / "cache.db")),
            ("DONG_COORDS", DONG_COORDS), ("DISTRICT_CENTERS", DISTRICT_CENTERS),
            ("RENT_HAS_CONTRACT_TYPE", False), ("STATIONS_DATA", STATIONS),
            ("PRECOMPUTED", precomputed.PrecomputedStore(pre)),
            ("REGION_NAMES", {CITY_CODE: "서울 강남구"}),
        ):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _compare(self, complexes, **extra):
        payload = {"user1": USER, "mode": "single", "resident_type": "jeonse", "housing_ratio": 0.3,
                   "min_area": 40, "max_area": 85, "available_cash": 20000, "complexes": complexes, **extra}
        return self.client.post("/api/compare", json=payload)

    def test_keeps_user_order_ranks_and_flags_budget(self):
        with mock.patch.object(main, "get_precise_coordinates", return_value=(None, None)), \
                mock.patch.object(main, "get_kakao_commute", return_value=(50, 1.0, False)):
            response = self._compare([ref("나단지"), ref("가단지")])
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        names = [item["name"] for item in body["results"]]
        self.assertEqual(names, ["나단지", "가단지"])  # 고른 순서 유지
        by_name = {item["name"]: item for item in body["results"]}
        self.assertEqual(by_name["가단지"]["rank"], 1)
        self.assertEqual(by_name["나단지"]["rank"], 2)
        # 예산을 넘어도 빼지 않고 표시만 한다
        self.assertTrue(by_name["나단지"]["over_budget"])
        self.assertFalse(by_name["가단지"]["over_budget"])
        self.assertEqual(by_name["가단지"]["commute_detail_1"]["home_station"], "역삼")
        self.assertEqual(body["missing"], [])
        self.assertEqual(body["meta"]["monthly_budget"], main._monthly_budget(main.CompareRequest(
            user1=USER, resident_type="jeonse", housing_ratio=0.3, complexes=[ref("가단지")])))

    def test_reports_missing_and_dedupes(self):
        with mock.patch.object(main, "get_precise_coordinates", return_value=(None, None)), \
                mock.patch.object(main, "get_kakao_commute", return_value=(50, 1.0, False)):
            response = self._compare([ref("가단지"), ref("가단지"), ref("드문단지"), ref("없는단지", city="41135")])
        body = response.json()
        self.assertEqual([item["name"] for item in body["results"]], ["가단지"])
        self.assertEqual([m["name"] for m in body["missing"]], ["드문단지", "없는단지"])

    def test_validation(self):
        self.assertEqual(self._compare([]).status_code, 422)
        self.assertEqual(self._compare([ref(f"단지{i}") for i in range(6)]).status_code, 422)
        self.assertEqual(self._compare([ref("가단지", city="1168")]).status_code, 422)

    def test_search_merges_tables_and_orders_by_deals(self):
        response = self.client.get("/api/complexes/search", params={"q": "단지"})
        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()
        self.assertEqual(rows[0], {"name": "가단지", "dong": "역삼동", "city_code": CITY_CODE,
                                   "region": "서울 강남구", "deals": 7})
        self.assertEqual({r["name"] for r in rows}, {"가단지", "나단지", "드문단지"})

    def test_search_escapes_wildcards_and_validates(self):
        self.assertEqual(self.client.get("/api/complexes/search", params={"q": "%%"}).json(), [])
        self.assertEqual(self.client.get("/api/complexes/search", params={"q": "가"}).status_code, 422)
        self.assertEqual(self.client.get("/api/complexes/search", params={"q": "  가 "}).json(), [])
