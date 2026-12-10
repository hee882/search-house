"""단지→역 도보 시간 미리 계산 (설계 1단계)."""
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import build_walk_times as bwt
from lib import walk

# 위도 0.001도 ≈ 111m. 역(0,0)에서 동쪽으로 길이 뻗고, 단지는 북동쪽 끝에 있다.
STATION = {"name": "테스트역", "lat": 37.5000, "lng": 127.0000, "line": "2호선"}


def grid_overpass():
    """역 → 동쪽 3칸 → 북쪽 2칸으로 꺾이는 ㄱ자 길."""
    pts = [(37.5000, 127.0000), (37.5000, 127.0011), (37.5000, 127.0022), (37.5000, 127.0033),
           (37.5009, 127.0033), (37.5018, 127.0033)]
    elements = [{"type": "node", "id": i + 1, "lat": lat, "lon": lng} for i, (lat, lng) in enumerate(pts)]
    elements.append({"type": "way", "id": 100, "nodes": [1, 2, 3, 4, 5, 6]})
    # 길과 이어지지 않은 외딴 노드 (그래프에서 빠져야 한다)
    elements.append({"type": "node", "id": 99, "lat": 37.6, "lon": 127.1})
    return {"elements": elements}


class HaversineTests(TestCase):
    def test_one_thousandth_degree_latitude_is_about_111m(self):
        self.assertAlmostEqual(walk.haversine_m(37.5, 127.0, 37.501, 127.0), 111.2, delta=0.5)


class NearestStationsTests(TestCase):
    def test_returns_closest_k_within_radius_and_dedupes_names(self):
        stations = [
            {"name": "가역", "lat": 37.5005, "lng": 127.0, "line": "1"},
            {"name": "가역", "lat": 37.5004, "lng": 127.0, "line": "2"},  # 같은 역, 다른 노선
            {"name": "나역", "lat": 37.5100, "lng": 127.0, "line": "3"},
            {"name": "먼역", "lat": 37.6000, "lng": 127.0, "line": "4"},
        ]
        result = walk.nearest_stations(37.5, 127.0, stations, k=3, max_m=2000)
        self.assertEqual([st["name"] for st, _ in result], ["가역", "나역"])
        self.assertEqual(result[0][0]["line"], "2")

    def test_empty_station_list(self):
        self.assertEqual(walk.nearest_stations(37.5, 127.0, []), [])


class GraphTests(TestCase):
    def test_build_graph_links_way_nodes_and_drops_isolated(self):
        nodes, adj = walk.build_graph(grid_overpass())
        self.assertNotIn(99, nodes)
        self.assertEqual(len(nodes), 6)
        self.assertEqual({n for n, _ in adj[3]}, {2, 4})

    def test_build_graph_handles_empty_response(self):
        self.assertEqual(walk.build_graph({}), ({}, {}))

    def test_shortest_distance_follows_the_road_not_straight_line(self):
        nodes, adj = walk.build_graph(grid_overpass())
        dist = walk.shortest_distances(adj, 1)
        straight = walk.haversine_m(*nodes[1], *nodes[6])
        self.assertGreater(dist[6], straight)
        self.assertAlmostEqual(dist[6], 3 * 97.1 + 2 * 100.1, delta=5)

    def test_shortest_distance_respects_limit(self):
        _, adj = walk.build_graph(grid_overpass())
        self.assertNotIn(6, walk.shortest_distances(adj, 1, limit_m=150))


class WalkFromStationTests(TestCase):
    def test_osm_route_for_reachable_complex(self):
        nodes, adj = walk.build_graph(grid_overpass())
        result = walk.walk_from_station(nodes, adj, STATION, {"apt": (37.5018, 127.0034)})
        minutes, meters, method = result["apt"]
        self.assertEqual(method, "osm")
        self.assertTrue(480 <= meters <= 520, meters)
        self.assertEqual(minutes, round(meters / walk.WALK_METERS_PER_MIN))

    def test_estimate_when_complex_is_far_from_any_road(self):
        nodes, adj = walk.build_graph(grid_overpass())
        result = walk.walk_from_station(nodes, adj, STATION, {"far": (37.52, 127.02)})
        self.assertEqual(result["far"][2], "estimate")

    def test_estimate_when_no_graph(self):
        result = walk.walk_from_station({}, {}, STATION, {"apt": (37.5018, 127.0034)})
        minutes, meters, method = result["apt"]
        self.assertEqual(method, "estimate")
        straight = walk.haversine_m(37.5, 127.0, 37.5018, 127.0034)
        self.assertEqual(meters, round(straight * walk.DETOUR_FACTOR))
        self.assertGreaterEqual(minutes, 1)

    def test_overpass_query_excludes_motorways(self):
        q = walk.overpass_query(37.5, 127.0, 2500)
        self.assertIn("around:2500,37.500000,127.000000", q)
        self.assertNotIn("motorway", q)


class BuildScriptTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.deal = sqlite3.connect(str(Path(self._tmp.name) / "deal.db"))
        self.deal.execute(
            "CREATE TABLE rent_transactions (apt_seq TEXT, city_code TEXT, dong_name TEXT, apt_name TEXT, "
            "jibun TEXT, deal_year INTEGER, deal_month INTEGER)"
        )
        self.pre = sqlite3.connect(str(Path(self._tmp.name) / "pre.db"))
        bwt.ensure_schema(self.pre)

    def test_load_complexes_merges_old_rows_without_seq(self):
        self.deal.executemany("INSERT INTO rent_transactions VALUES (?,?,?,?,?,?,?)", [
            (None, "11680", "역삼동", "가단지", None, 2026, 3),
            ("11680-123", "11680", "역삼동", "가단지", "123-4", 2026, 9),
            (None, "11680", "역삼동", "옛날단지", None, 2024, 1),  # 12개월 밖
        ])
        complexes = bwt.load_complexes(self.deal, 2026 * 12 + 12 - 12)
        self.assertEqual(list(complexes), ["11680-123"])
        self.assertEqual(complexes["11680-123"]["jibun"], "123-4")

    def test_complex_key_falls_back_to_names(self):
        self.assertEqual(bwt.complex_key(None, "11680", "역삼동", "가단지"), "11680_역삼동_가단지")

    def test_address_query_uses_region_name(self):
        regions = bwt.code_to_region({"서울": {"강남구": "11680"}})
        info = {"city_code": "11680", "dong_name": "역삼동", "jibun": "123-4"}
        self.assertEqual(bwt.address_query(info, regions), "서울 강남구 역삼동 123-4")

    def test_parse_address_response(self):
        self.assertEqual(bwt.parse_address_response({"documents": [{"x": "127.03", "y": "37.5"}]}), (37.5, 127.03))
        self.assertIsNone(bwt.parse_address_response({"documents": []}))

    def test_geocode_skips_without_key(self):
        self.assertEqual(bwt.geocode_missing(self.pre, {"k": {"jibun": "1"}}, {}, None), 0)

    def test_geocode_fills_only_missing_and_stops_on_quota(self):
        self.pre.execute("INSERT INTO complex_coords VALUES ('known','a','d','11680',37.5,127.0,'x','t')")
        complexes = {
            "known": {"apt_name": "a", "dong_name": "d", "city_code": "11680", "jibun": "1"},
            "new": {"apt_name": "b", "dong_name": "d", "city_code": "11680", "jibun": "2"},
            "nojibun": {"apt_name": "c", "dong_name": "d", "city_code": "11680", "jibun": None},
            "quota": {"apt_name": "e", "dong_name": "d", "city_code": "11680", "jibun": "3"},
        }
        ok = mock.Mock(status_code=200, json=lambda: {"documents": [{"x": "127.1", "y": "37.6"}]})
        limited = mock.Mock(status_code=429)
        session = mock.Mock()
        session.get.side_effect = [ok, limited]
        filled = bwt.geocode_missing(self.pre, complexes, {}, "rest-key", session=session, pause=0)
        self.assertEqual(filled, 1)
        self.assertEqual(session.get.call_count, 2)
        row = self.pre.execute("SELECT lat, lng FROM complex_coords WHERE complex_key='new'").fetchone()
        self.assertEqual(row, (37.6, 127.1))

    def test_compute_walk_times_writes_rows_and_falls_back_on_fetch_error(self):
        self.pre.executemany("INSERT INTO complex_coords VALUES (?,?,?,?,?,?,?,?)", [
            ("a1", "가", "동", "11680", 37.5018, 127.0034, "k", "t"),
        ])
        stations = [STATION, {"name": "멀리역", "lat": 37.51, "lng": 127.0034, "line": "3"}]

        def fetch(station, radius_m):
            if station["name"] == "멀리역":
                raise TimeoutError
            return walk.build_graph(grid_overpass())

        written = bwt.compute_walk_times(self.pre, stations, fetch=fetch, pause=0)
        self.assertEqual(written, 2)
        rows = dict(self.pre.execute("SELECT station_name, method FROM walk_times").fetchall())
        self.assertEqual(rows, {"테스트역": "osm", "멀리역": "estimate"})

    def test_only_due_stations_are_recomputed_oldest_first(self):
        from datetime import datetime
        self.pre.executemany("INSERT INTO walk_times VALUES (?,?,?,?,?,?,?)", [
            ("a", "최근역", "1", 5, 400, "osm", "2026-12-01T00:00:00"),
            ("a", "오래된역", "1", 5, 400, "osm", "2026-10-01T00:00:00"),
        ])
        due = bwt.stations_due(self.pre, ["최근역", "오래된역", "새역"], datetime(2026, 12, 8))
        self.assertEqual(due, ["새역", "오래된역"])

    def test_estimate_only_stations_stay_due_until_road_data_arrives(self):
        from datetime import datetime
        self.pre.executemany("INSERT INTO walk_times VALUES (?,?,?,?,?,?,?)", [
            ("a", "최근역", "1", 5, 400, "osm", "2026-12-01T00:00:00"),
            ("a", "추정만역", "1", 5, 400, "estimate", "2026-12-07T00:00:00"),
            ("a", "오래된역", "1", 5, 400, "osm", "2026-10-01T00:00:00"),
        ])
        due = bwt.stations_due(self.pre, ["최근역", "추정만역", "오래된역", "새역"], datetime(2026, 12, 8))
        self.assertEqual(due, ["새역", "추정만역", "오래된역"])

    def test_stops_calling_overpass_after_repeated_failures(self):
        rows = []
        stations = []
        for i in range(8):
            lat = 37.50 + i * 0.01
            stations.append({"name": f"역{i}", "lat": lat, "lng": 127.0, "line": "1"})
            rows.append((f"c{i}", "가", "동", "11680", lat + 0.001, 127.0, "k", "t"))
        self.pre.executemany("INSERT INTO complex_coords VALUES (?,?,?,?,?,?,?,?)", rows)
        calls = []

        def fetch(station, radius_m):
            calls.append(station["name"])
            raise ConnectionError

        bwt.compute_walk_times(self.pre, stations, fetch=fetch, pause=0)
        self.assertEqual(len(calls), bwt.MAX_CONSECUTIVE_FETCH_FAILURES)
        # 나머지 역도 추정치로는 채운다
        filled = {r[0] for r in self.pre.execute("SELECT DISTINCT station_name FROM walk_times WHERE method='estimate'")}
        self.assertEqual(filled, {s["name"] for s in stations})

    def test_download_radius_follows_farthest_assigned_complex(self):
        self.pre.execute("INSERT INTO complex_coords VALUES ('a1','가','동','11680',37.5018,127.0034,'k','t')")
        seen = []

        def fetch(station, radius_m):
            seen.append(radius_m)
            return {}, {}

        bwt.compute_walk_times(self.pre, [STATION], fetch=fetch, pause=0)
        straight = walk.haversine_m(STATION["lat"], STATION["lng"], 37.5018, 127.0034)
        self.assertAlmostEqual(seen[0], straight + bwt.ROUTE_MARGIN_M, delta=1)


class OverpassPostTests(TestCase):
    class Resp:
        def __init__(self, payload, status=200):
            self.payload, self.status_code = payload, status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise ConnectionError(self.status_code)

        def json(self):
            return self.payload

    def _session(self, responses, seen):
        class Session:
            def post(_self, url, data=None, timeout=None, headers=None):
                seen.append((url, headers))
                return responses.pop(0)
        return Session()

    def test_sends_user_agent_and_moves_to_next_server_on_timeout_remark(self):
        seen = []
        session = self._session([self.Resp({"elements": [], "remark": "runtime error: Query timed out"}),
                                 self.Resp({"elements": [{"type": "node"}]})], seen)
        data = walk.overpass_post("q", session=session, urls=["https://a", "https://b"], pause=0)
        self.assertEqual(data, {"elements": [{"type": "node"}]})
        self.assertEqual([u for u, _ in seen], ["https://a", "https://b"])
        self.assertIn("SearchHouse", seen[0][1]["User-Agent"])

    def test_empty_result_without_remark_is_valid(self):
        session = self._session([self.Resp({"elements": []})], [])
        self.assertEqual(walk.overpass_post("q", session=session, urls=["https://a"], pause=0), {"elements": []})

    def test_raises_after_all_servers_fail(self):
        session = self._session([self.Resp({}, 429), self.Resp({}, 504)], [])
        with self.assertRaises(RuntimeError):
            walk.overpass_post("q", session=session, urls=["https://a", "https://b"], pause=0)
