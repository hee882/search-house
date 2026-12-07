"""계약구분 컬럼이 생기기 전에 수집된 달을 매일 수집 때 조금씩 다시 받아 채운다."""
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import collector_rent


def make_db(path, rows):
    """rows: (YYYYMM, contract_type) 목록."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE rent_transactions (id INTEGER PRIMARY KEY, deal_year INTEGER, deal_month INTEGER, contract_type TEXT)"
    )
    conn.executemany(
        "INSERT INTO rent_transactions (deal_year, deal_month, contract_type) VALUES (?, ?, ?)",
        [(int(ym[:4]), int(ym[4:]), ct) for ym, ct in rows],
    )
    conn.commit()
    conn.close()


class MissingContractMonthsTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "rent.db")

    def test_finds_months_mostly_without_contract_type_newest_first(self):
        make_db(self.db, [("202602", None)] * 5 + [("202603", None)] * 5
                + [("202607", "신규")] * 9 + [("202607", None)])
        with mock.patch.object(collector_rent, "DB_PATH", self.db):
            self.assertEqual(collector_rent.months_missing_contract_type(limit=5), ["202603", "202602"])

    def test_limit_caps_extra_months(self):
        make_db(self.db, [(f"2026{m:02d}", None) for m in range(2, 7)])
        with mock.patch.object(collector_rent, "DB_PATH", self.db):
            self.assertEqual(collector_rent.months_missing_contract_type(limit=2), ["202606", "202605"])

    def test_zero_limit_or_missing_table_returns_empty(self):
        with mock.patch.object(collector_rent, "DB_PATH", self.db):
            self.assertEqual(collector_rent.months_missing_contract_type(limit=2), [])
        make_db(self.db, [("202602", None)])
        with mock.patch.object(collector_rent, "DB_PATH", self.db):
            self.assertEqual(collector_rent.months_missing_contract_type(limit=0), [])


class TargetMonthPlanTests(TestCase):
    def test_recent_months_come_first_then_backfill_without_duplicates(self):
        with mock.patch.object(collector_rent, "recent_months", return_value=["202612", "202611", "202610"]), \
                mock.patch.object(collector_rent, "months_missing_contract_type", return_value=["202610", "202606"]):
            self.assertEqual(collector_rent.plan_target_months(None, 3, backfill=2),
                             ["202612", "202611", "202610", "202606"])

    def test_explicit_month_skips_backfill(self):
        with mock.patch.object(collector_rent, "months_missing_contract_type") as missing:
            self.assertEqual(collector_rent.plan_target_months("202605", 3, backfill=2), ["202605"])
        missing.assert_not_called()

    def test_cli_backfill_option_defaults_to_two(self):
        with mock.patch.object(collector_rent, "run_collector", return_value=0) as run:
            collector_rent.main([])
        self.assertEqual(run.call_args.kwargs["backfill"], 2)
