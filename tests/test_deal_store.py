"""실거래 DB 를 git 에는 gzip 으로 두고, 쓸 때 풀어 쓰는 동작."""
import gzip
import os
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "server") not in sys.path:
    sys.path.insert(0, str(ROOT / "server"))

from lib import deal_store


def make_db(path, rows=3):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (v INTEGER)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    conn.commit()
    conn.close()


class DealStoreArchiveTests(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "deals.db")
        self.gz = self.db + ".gz"

    def count(self):
        conn = deal_store.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        finally:
            conn.close()

    def test_connect_extracts_archive_when_db_missing(self):
        make_db(self.db, rows=5)
        deal_store.compress(self.db)
        os.remove(self.db)
        self.assertEqual(self.count(), 5)
        self.assertTrue(os.path.exists(self.db))

    def test_newer_archive_replaces_stale_db(self):
        make_db(self.db, rows=5)
        deal_store.compress(self.db)
        os.remove(self.db)
        make_db(self.db, rows=1)  # 오래된 로컬 파일
        old = os.path.getmtime(self.gz) - 100
        os.utime(self.db, (old, old))
        self.assertEqual(self.count(), 5)

    def test_newer_db_is_kept(self):
        make_db(self.db, rows=5)
        deal_store.compress(self.db)
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO t VALUES (99)")
        conn.commit()
        conn.close()
        later = os.path.getmtime(self.gz) + 100
        os.utime(self.db, (later, later))
        self.assertEqual(self.count(), 6)

    def test_compress_is_deterministic(self):
        make_db(self.db)
        deal_store.compress(self.db)
        first = Path(self.gz).read_bytes()
        deal_store.compress(self.db)
        self.assertEqual(Path(self.gz).read_bytes(), first)
        with gzip.open(self.gz) as f:
            self.assertEqual(f.read(), Path(self.db).read_bytes())

    def test_no_archive_no_db_creates_empty_db(self):
        conn = deal_store.connect(self.db)
        conn.execute("CREATE TABLE x (a)")
        conn.close()
        self.assertTrue(os.path.exists(self.db))
