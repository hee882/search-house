"""수도권 전철 역→역 그래프 (설계 1단계)."""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import build_transit_times as btt
from lib import transit

# 가-나-다 (2호선, 동서), 다-라 (신분당선, 남북). 위도/경도 0.01도 ≈ 1km 안팎.
KNOWN = {"가", "나", "다", "라"}


def node(nid, name, lat, lng):
    return {"type": "node", "id": nid, "lat": lat, "lon": lng, "tags": {"name": name}}


def rel(rid, name, refs, role="stop"):
    return {"type": "relation", "id": rid, "tags": {"name": name, "route": "subway"},
            "members": [{"type": "node", "ref": r, "role": role} for r in refs]}


def sample_overpass():
    return {"elements": [
        node(1, "가역", 37.50, 127.00), node(2, "나", 37.50, 127.02), node(3, "다 (Da)", 37.50, 127.04),
        node(4, "다", 37.50, 127.04), node(5, "라역", 37.46, 127.04),
        node(6, "모르는역", 37.40, 127.00),
        rel(10, "수도권 전철 2호선", [1, 2, 3]),
        rel(11, "수도권 전철 2호선 (반대)", [3, 2, 1]),
        rel(12, "신분당선", [4, 5]),
        rel(13, "KTX 경부선", [1, 5]),
        rel(14, "외딴선", [6, 1]),  # 아는 역이 하나뿐이라 빠진다
    ]}


class NormalizeTests(TestCase):
    def test_strips_suffix_brackets_and_spaces(self):
        self.assertEqual(transit.normalize_station_name("강남역"), "강남")
        self.assertEqual(transit.normalize_station_name("서울역(1호선)"), "서울")
        self.assertEqual(transit.normalize_station_name("디지털 미디어시티 (DMC)"), "디지털미디어시티")
        self.assertEqual(transit.normalize_station_name("역"), "역")
        self.assertEqual(transit.normalize_station_name(None), "")


class SpeedTests(TestCase):
    def test_line_specific_speed(self):
        self.assertEqual(transit.line_speed_kmh("신분당선"), 50.0)
        self.assertEqual(transit.line_speed_kmh("수도권 전철 2호선"), transit.DEFAULT_SPEED_KMH)
        self.assertEqual(transit.line_speed_kmh(None), transit.DEFAULT_SPEED_KMH)


class ParseRoutesTests(TestCase):
    def test_keeps_known_stations_and_drops_long_distance_trains(self):
        routes = dict(transit.parse_routes(sample_overpass(), KNOWN))
        self.assertNotIn("KTX 경부선", routes)
        self.assertNotIn("외딴선", routes)
        self.assertEqual([s for s, _, _ in routes["수도권 전철 2호선"]], ["가", "나", "다"])
        self.assertEqual([s for s, _, _ in routes["신분당선"]], ["다", "라"])

    def test_platform_roles_are_ignored_when_stops_exist(self):
        data = {"elements": [node(1, "가", 37.5, 127.0), node(2, "나", 37.5, 127.02), node(3, "다", 37.5, 127.04),
                             rel(10, "선", [1, 2])]}
        data["elements"][-1]["members"].append({"type": "node", "ref": 3, "role": "platform"})
        self.assertEqual([s for s, _, _ in transit.parse_routes(data, KNOWN)[0][1]], ["가", "나"])

    def test_falls_back_to_other_node_roles_when_no_stop_roles(self):
        # 예전 방식(PTv1) relation 은 역할이 비어 있거나 platform 뿐이다
        data = {"elements": [node(1, "가", 37.5, 127.0), node(2, "나", 37.5, 127.02),
                             rel(10, "선", [1, 2], role="")]}
        self.assertEqual([s for s, _, _ in transit.parse_routes(data, KNOWN)[0][1]], ["가", "나"])

    def test_unnamed_stop_matches_nearest_known_station(self):
        known = {"가": {"lat": 37.5, "lng": 127.0}, "나": {"lat": 37.5, "lng": 127.02}}
        unnamed = {"type": "node", "id": 2, "lat": 37.5005, "lon": 127.0201, "tags": {}}
        far = {"type": "node", "id": 3, "lat": 37.6, "lon": 127.3, "tags": {}}
        data = {"elements": [node(1, "가", 37.5, 127.0), unnamed, far, rel(10, "선", [1, 2, 3])]}
        self.assertEqual([s for s, _, _ in transit.parse_routes(data, known)[0][1]], ["가", "나"])


class GraphTests(TestCase):
    def setUp(self):
        self.adj, self.by_station = transit.build_graph(transit.parse_routes(sample_overpass(), KNOWN))

    def test_same_station_has_one_node_per_line(self):
        self.assertEqual(self.by_station["다"], {("다", "수도권 전철 2호선"), ("다", "수도권 전철 2호선 (반대)"), ("다", "신분당선")})

    def test_times_include_board_wait_and_transfer(self):
        times = transit.times_from(self.adj, self.by_station, "가")
        self.assertEqual(times["가"], (0.0, 0))
        ride = transit.segment_minutes(37.50, 127.00, 37.50, 127.02, transit.DEFAULT_SPEED_KMH)
        self.assertAlmostEqual(times["나"][0], transit.BOARD_WAIT_MIN + ride, places=3)
        minutes, transfers = times["라"]
        self.assertEqual(transfers, 1)
        self.assertGreater(minutes, times["다"][0] + transit.TRANSFER_MIN)

    def test_unreachable_station_is_absent(self):
        self.assertNotIn("모르는", transit.times_from(self.adj, self.by_station, "가"))


class ScriptTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn = sqlite3.connect(str(Path(self._tmp.name) / "pre.db"))
        btt.ensure_schema(self.conn)
        self.now = datetime(2026, 12, 8, 1, 0)

    def _build(self):
        routes = transit.parse_routes(sample_overpass(), KNOWN)
        btt.write_routes(self.conn, routes, self.now)
        adj, by_station = transit.build_graph(routes)
        return btt.write_station_times(self.conn, adj, by_station, self.now)

    def test_routes_round_trip_through_db(self):
        routes = transit.parse_routes(sample_overpass(), KNOWN)
        btt.write_routes(self.conn, routes, self.now)
        self.assertEqual(sorted(btt.load_routes(self.conn)), sorted(routes))

    def test_not_fresh_without_saved_routes(self):
        self._build()
        self.conn.execute("DELETE FROM transit_routes")
        self.assertFalse(btt.is_fresh(self.conn, self.now))

    def test_rebuild_from_saved_routes_without_network(self):
        self._build()
        before = self.conn.execute("SELECT * FROM station_times ORDER BY 1, 2").fetchall()
        rows = btt.rebuild_from_db(self.conn, self.now)
        self.assertEqual(rows, len(before))
        self.assertEqual(self.conn.execute("SELECT * FROM station_times ORDER BY 1, 2").fetchall(), before)

    def test_sample_pairs_stay_in_commute_range(self):
        self.conn.executemany("INSERT INTO station_times VALUES (?,?,?,?,?)", [
            ("a", "b", 10, 0, "t"), ("a", "c", 30, 0, "t"), ("a", "d", 59, 0, "t"), ("a", "e", 75, 0, "t"),
        ])
        picked = {p[1] for p in btt.sample_pairs(self.conn, count=10, seed=1)}
        self.assertEqual(picked, {"c", "d"})

    def test_sample_pairs_prefer_unchecked_pairs(self):
        self.conn.executemany("INSERT INTO station_times VALUES (?,?,?,?,?)", [
            ("a", "c", 30, 0, "t"), ("a", "d", 40, 0, "t"), ("a", "f", 50, 0, "t"),
        ])
        self.conn.execute("INSERT INTO transit_validation (checked_at, from_station, to_station, graph_minutes, kakao_minutes) VALUES ('t', 'a', 'c', 30, 31)")
        picked = [p[1] for p in btt.sample_pairs(self.conn, count=2, seed=1)]
        self.assertEqual(sorted(picked), ["d", "f"])
        topped_up = {p[1] for p in btt.sample_pairs(self.conn, count=5, seed=1)}
        self.assertEqual(topped_up, {"c", "d", "f"})

    def test_fresh_table_still_validates_nightly(self):
        self._build()
        btt.set_graph_version(self.conn, transit.GRAPH_VERSION)
        calls = []
        with mock.patch.object(btt, "validate", lambda *a, **k: calls.append(1)), \
             mock.patch.object(btt, "fetch_routes") as fetch, \
             mock.patch.object(btt, "PRECOMPUTED_DB_PATH", str(Path(self._tmp.name) / "pre.db")), \
             mock.patch.object(btt, "load_stations", lambda: {}), \
             mock.patch.object(btt, "datetime", mock.Mock(now=lambda: self.now)):
            self.conn.commit()
            self.assertEqual(btt.main([]), 0)
        fetch.assert_not_called()
        self.assertEqual(calls, [1])

    def test_write_station_times_replaces_all_rows(self):
        first = self._build()
        second = self._build()
        self.assertEqual(first, second)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM station_times").fetchone()[0], 16)

    def test_freshness_window(self):
        self.assertFalse(btt.is_fresh(self.conn, self.now))
        self._build()
        self.assertTrue(btt.is_fresh(self.conn, self.now))
        self.assertFalse(btt.is_fresh(self.conn, datetime(2027, 1, 20)))

    def test_summarize(self):
        count, within, mean_err = btt.summarize([(30, 32), (40, 50), (20, 20)])
        self.assertEqual(count, 3)
        self.assertAlmostEqual(within, 2 / 3)
        self.assertAlmostEqual(mean_err, 4.0)
        self.assertEqual(btt.summarize([]), (0, 0.0, 0.0))

    def test_kakao_response_parsing(self):
        session = mock.Mock()
        session.get.return_value = mock.Mock(status_code=200, json=lambda: {"routes": [{"properties": {"totalTime": 1800}}]})
        st = {"lat": 37.5, "lng": 127.0}
        self.assertEqual(btt.kakao_transit_minutes(session, "k", st, st), 30)
        params = session.get.call_args.kwargs["params"]
        self.assertEqual((params["start_x"], params["start_y"]), (127.0, 37.5))
        session.get.return_value = mock.Mock(status_code=500)
        self.assertIsNone(btt.kakao_transit_minutes(session, "k", st, st))
        session.get.side_effect = btt.requests.Timeout()
        self.assertIsNone(btt.kakao_transit_minutes(session, "k", st, st))

    def test_saved_routes_are_rebuilt_when_graph_rules_change(self):
        self._build()
        btt.set_graph_version(self.conn, "old")
        self.assertTrue(btt.needs_rebuild(self.conn))
        btt.set_graph_version(self.conn, transit.GRAPH_VERSION)
        self.assertFalse(btt.needs_rebuild(self.conn))

    def test_validate_records_pairs_and_skips_without_key(self):
        self.assertIsNone(btt.validate(self.conn, {}, None, self.now))
        self.conn.executemany("INSERT INTO station_times VALUES (?,?,?,?,?)", [
            ("가", "라", 30.0, 1, "t"), ("나", "라", 20.0, 1, "t"), ("가", "나", 5.0, 0, "t"),
        ])
        stations = {n: {"lat": 37.5, "lng": 127.0} for n in KNOWN}
        with mock.patch.object(btt, "kakao_transit_route", side_effect=[(32.0, "rail"), (40.0, "bus")]):
            count, within, _ = btt.validate(self.conn, stations, "k", self.now, session=mock.Mock(), seed=1, pause=0)
        self.assertEqual(count, 2)  # 5분 구간은 표본에서 빠진다
        self.assertEqual(within, 0.5)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM transit_validation").fetchone()[0], 2)
        modes = sorted(r[0] for r in self.conn.execute("SELECT mode FROM transit_validation"))
        self.assertEqual(modes, ["bus", "rail"])

    def test_prefers_rail_only_kakao_route(self):
        bus = {"properties": {"totalTime": 1500}, "sections": [{"type": "WALK"}, {"type": "BUS"}]}
        rail = {"properties": {"totalTime": 1800}, "sections": [{"type": "WALK"}, {"type": "SUBWAY"}]}
        session = mock.Mock()
        session.get.return_value = mock.Mock(status_code=200, json=lambda: {"routes": [bus, rail]})
        st = {"lat": 37.5, "lng": 127.0}
        self.assertEqual(btt.kakao_transit_route(session, "k", st, st), (30, "rail"))
        session.get.return_value = mock.Mock(status_code=200, json=lambda: {"routes": [bus]})
        self.assertEqual(btt.kakao_transit_route(session, "k", st, st), (25, "bus"))
        self.assertEqual(btt.route_mode({"properties": {"totalTime": 60}}), "unknown")

    def test_old_validation_table_gets_mode_column(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE transit_validation (checked_at TEXT, from_station TEXT, to_station TEXT, "
                     "graph_minutes REAL, kakao_minutes REAL)")
        btt.ensure_schema(conn)
        btt.ensure_schema(conn)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(transit_validation)")]
        self.assertIn("mode", cols)


class FetchRoutesTests(TestCase):
    class FakeResponse:
        def __init__(self, payload, status=200):
            self.payload, self.status_code = payload, status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise btt.requests.HTTPError(str(self.status_code))

        def json(self):
            return self.payload

    def _session(self, responses):
        calls = []

        class Session:
            def post(_self, url, data=None, timeout=None, headers=None):
                calls.append(url)
                item = responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
        return Session(), calls

    def test_retries_timeout_remark_on_next_endpoint(self):
        ok = {"elements": [{"type": "relation", "id": 1}]}
        session, calls = self._session([self.FakeResponse({"elements": [], "remark": "runtime error: Query timed out"}),
                                        self.FakeResponse(ok)])
        self.assertEqual(btt.fetch_routes(session, pause=0), ok)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])

    def test_raises_when_every_attempt_fails(self):
        session, _ = self._session([self.FakeResponse({}, 429)] * 6)
        with self.assertRaises(RuntimeError):
            btt.fetch_routes(session, pause=0)


class RouteFamilyTests(TestCase):
    def test_variants_of_one_line_share_a_family(self):
        self.assertEqual(transit.route_family("서울 지하철 5호선: 방화 → 마천"), "서울 지하철 5호선")
        self.assertEqual(transit.route_family("수도권 전철 1호선 경인·경원 계통: 인천 → 양주"), "수도권 전철 1호선")
        self.assertEqual(transit.route_family("수도권 전철 1호선: 구로 → 동인천 급행"), "수도권 전철 1호선 급행")
        self.assertEqual(transit.route_family("서울 지하철 9호선 급행: 김포공항 → 중앙보훈병원"), "서울 지하철 9호선 급행")
        self.assertEqual(transit.route_family("신분당선"), "신분당선")

    def test_no_transfer_penalty_between_branches_of_same_line(self):
        routes = [("5호선: 방화 → 마천", [("가", 37.5, 127.0), ("나", 37.5, 127.01), ("다", 37.5, 127.02)]),
                  ("5호선: 방화 → 상일동", [("나", 37.5, 127.01), ("라", 37.51, 127.01)])]
        adj, by_station = transit.build_graph(routes)
        times = transit.times_from(adj, by_station, "가")
        self.assertEqual(times["라"][1], 0)  # 환승 0회
