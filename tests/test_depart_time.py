"""출발 시각 기준 출퇴근 계산 (설계 1단계: 자차 출발 시각 선택 + 시간대별 소요시간)."""
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import main
from lib import kakao_api
from test_server_runtime import (
    DISTRICT_CENTERS, DONG_COORDS, create_rent_db, rent_rows, reset_runtime_state,
)


class SnapToQuarterTests(TestCase):
    def test_keeps_quarter_hours(self):
        self.assertEqual(main.snap_to_quarter("07:30"), "0730")
        self.assertEqual(main.snap_to_quarter("18:00"), "1800")

    def test_rounds_down_to_previous_quarter(self):
        self.assertEqual(main.snap_to_quarter("07:44"), "0730")
        self.assertEqual(main.snap_to_quarter("23:59"), "2345")
        self.assertEqual(main.snap_to_quarter("00:14"), "0000")


class DepartureStampTests(TestCase):
    def test_uses_next_monday_date(self):
        # 2026-12-08 은 화요일 → 다음 월요일은 12-14
        self.assertEqual(main.departure_stamp(datetime(2026, 12, 8, 10, 0), "0730"), "202612140730")

    def test_monday_moves_to_following_week(self):
        # 월요일 당일 아침 시각은 이미 지났을 수 있으므로 다음 주 월요일을 쓴다
        self.assertEqual(main.departure_stamp(datetime(2026, 12, 7, 6, 0), "0800"), "202612140800")


class SlotTimesTests(TestCase):
    def test_returns_thirty_minutes_before_and_after(self):
        self.assertEqual(main.slot_times("0730"), ["0700", "0730", "0800"])

    def test_drops_slots_outside_the_day(self):
        self.assertEqual(main.slot_times("0015"), ["0015", "0045"])
        self.assertEqual(main.slot_times("2345"), ["2315", "2345"])


class ProfileValidationTests(TestCase):
    def _profile(self, **extra):
        data = {"workplace": {"lat": 37.5, "lng": 127.0, "name": "Office"}, "salary": 5000, "transport": "car"}
        data.update(extra)
        return main.UserProfile(**data)

    def test_defaults_match_previous_behaviour_window(self):
        profile = self._profile()
        self.assertEqual(profile.depart_morning, "07:30")
        self.assertEqual(profile.depart_evening, "18:00")

    def test_rejects_malformed_times(self):
        for bad in ("7:30", "24:00", "07:60", "0730", "", "07:30; DROP"):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    self._profile(depart_morning=bad)


class OptimizeDepartTimeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        reset_runtime_state()
        self.addCleanup(reset_runtime_state)
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = str(Path(self._tmp.name) / "deals.db")
        self.cache_path = str(Path(self._tmp.name) / "cache.db")
        create_rent_db(
            self.db_path,
            rent_rows("가단지", "역삼동", [30000, 30000, 30000])
            + rent_rows("나단지", "역삼동", [31000, 31000, 31000]),
        )
        for target, value in (
            ("DB_PATH", self.db_path),
            ("CACHE_DB_PATH", self.cache_path),
            ("DONG_COORDS", DONG_COORDS),
            ("DISTRICT_CENTERS", DISTRICT_CENTERS),
            ("RENT_HAS_CONTRACT_TYPE", False),
        ):
            patcher = mock.patch.object(main, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(main, "get_precise_coordinates", return_value=(None, None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _optimize(self, transport="car", **profile):
        user = {"workplace": {"lat": 37.5665, "lng": 126.9780, "name": "Office"},
                "salary": 6000, "transport": transport}
        user.update(profile)
        payload = {"user1": user, "mode": "single", "resident_type": "jeonse",
                   "housing_ratio": 0.3, "min_area": 40, "max_area": 85}
        response = self.client.post("/api/optimize", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def _fake_commute(db_path, from_lat, from_lng, to_lat, to_lng, transport_mode="car",
                      departure_time=None, goal_arrive_time=None):
        # 출발 시각(HHMM)에 따라 값이 달라지게 해서 어느 시각이 쓰였는지 결과로 확인한다
        hhmm = int(departure_time[8:12])
        return hhmm // 10, 10.0, False

    def test_commute_uses_selected_departure_times(self):
        with mock.patch.object(main, "get_kakao_commute", side_effect=self._fake_commute) as commute, \
                mock.patch.object(main, "is_realtime_routing_available", return_value=False):
            payload = self._optimize(depart_morning="07:00", depart_evening="19:15")

        stamps = {call.kwargs["departure_time"][8:12] for call in commute.call_args_list}
        self.assertEqual(stamps, {"0700", "1915"})
        for call in commute.call_args_list:
            self.assertIsNone(call.kwargs.get("goal_arrive_time"))
        item = payload["results"][0]
        self.assertEqual(item["commute_morning_1"], 70)
        self.assertEqual(item["commute_evening_1"], 191)

    def test_car_results_include_three_morning_slots_when_realtime(self):
        with mock.patch.object(main, "get_kakao_commute", side_effect=self._fake_commute), \
                mock.patch.object(main, "is_realtime_routing_available", return_value=True):
            payload = self._optimize(depart_morning="07:30")

        for item in payload["results"]:
            self.assertEqual(item["commute_slots_1"], [
                {"depart": "07:00", "minutes": 70},
                {"depart": "07:30", "minutes": 73},
                {"depart": "08:00", "minutes": 80},
            ])
            self.assertEqual(item["commute_slots_2"], [])

    def test_no_slots_without_realtime_routing(self):
        # 키가 없으면 추정치뿐이라 시간대 비교가 의미 없다
        with mock.patch.object(main, "get_kakao_commute", side_effect=self._fake_commute), \
                mock.patch.object(main, "is_realtime_routing_available", return_value=False):
            payload = self._optimize()
        for item in payload["results"]:
            self.assertEqual(item["commute_slots_1"], [])

    def test_public_transport_has_no_slots_and_no_extra_calls(self):
        with mock.patch.object(main, "get_kakao_commute", side_effect=self._fake_commute) as commute, \
                mock.patch.object(main, "is_realtime_routing_available", return_value=True):
            payload = self._optimize(transport="public")
        self.assertEqual(commute.call_count, 2 * len(payload["results"]))
        for item in payload["results"]:
            self.assertEqual(item["commute_slots_1"], [])

    def test_default_request_without_new_fields_still_works(self):
        with mock.patch.object(main, "get_kakao_commute", return_value=(30, 10.0, False)), \
                mock.patch.object(main, "is_realtime_routing_available", return_value=False):
            payload = self._optimize()
        self.assertEqual(len(payload["results"]), 2)

    def test_invalid_time_is_rejected_with_422(self):
        user = {"workplace": {"lat": 37.5, "lng": 127.0, "name": "Office"}, "salary": 5000,
                "transport": "car", "depart_morning": "25:00"}
        response = self.client.post("/api/optimize", json={"user1": user, "resident_type": "jeonse"})
        self.assertEqual(response.status_code, 422)


class CacheKeyIsolationTests(TestCase):
    def test_different_departure_times_are_cached_separately(self):
        calls = []

        def fake_api(origin_lng, origin_lat, dest_lng, dest_lat, d_time):
            calls.append(d_time)
            return int(d_time[8:12]) // 10, 1.0

        with TemporaryDirectory() as tmp, \
                mock.patch.object(kakao_api, "call_kakao_api", side_effect=fake_api):
            db_path = str(Path(tmp) / "cache.db")
            first = kakao_api.get_kakao_commute(db_path, 37.5, 127.0, 37.6, 127.1, "car", departure_time="202612140700")
            second = kakao_api.get_kakao_commute(db_path, 37.5, 127.0, 37.6, 127.1, "car", departure_time="202612140730")
            again = kakao_api.get_kakao_commute(db_path, 37.5, 127.0, 37.6, 127.1, "car", departure_time="202612140700")

        self.assertEqual(first[0], 70)
        self.assertEqual(second[0], 73)
        self.assertEqual(again[0], 70)
        self.assertEqual(calls, ["202612140700", "202612140730"])
