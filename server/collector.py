import os
import sys
import json
import sqlite3
import argparse
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from datetime import datetime
from dotenv import load_dotenv

from lib import deal_store
from lib.collection_pass import (DEFAULT_MAX_RUNTIME_SECONDS, CollectionUnit,
                                 collect_units, write_step_summary)
from lib.molit_response import MolitApiError, mask_service_key, parse_molit_response

load_dotenv()

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "search_house.db")
REGIONS_PATH = os.path.join(os.path.dirname(__file__), "data", "region_codes.json")
API_KEY = os.getenv("DATA_API_KEY")
API_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"

NEW_SCHEMA_COLUMNS = [
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "city_code TEXT NOT NULL",
    "dong_name TEXT NOT NULL",
    "dong_code TEXT",
    "apt_name TEXT NOT NULL",
    "apt_seq TEXT",
    "apt_dong TEXT",
    "exclusive_area REAL NOT NULL",
    "deal_amount INTEGER NOT NULL",
    "deal_year INTEGER NOT NULL",
    "deal_month INTEGER NOT NULL",
    "deal_day INTEGER NOT NULL",
    "floor INTEGER NOT NULL",
    "build_year INTEGER",
    "jibun TEXT",
    "road_name TEXT",
    "buyer_type TEXT",
    "seller_type TEXT",
    "is_direct_deal TEXT",
    "cancel_deal_day TEXT",
    "cancel_deal_type TEXT",
    "rgst_date TEXT",
    "is_new_high_price INTEGER DEFAULT 0",
    "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
]

UNIQUE_CONSTRAINT = "UNIQUE(city_code, apt_seq, exclusive_area, deal_year, deal_month, deal_day, floor)"
UNIQUE_FALLBACK = "UNIQUE(city_code, dong_name, apt_name, exclusive_area, deal_year, deal_month, deal_day, floor)"


def get_latest_month():
    return datetime.now().strftime("%Y%m")


def _has_column(cursor, table, column):
    cursor.execute(f"PRAGMA table_info({table})")
    return any(row[1] == column for row in cursor.fetchall())


def init_db():
    conn = deal_store.connect(DB_PATH)
    cursor = conn.cursor()

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='transactions'")
    table_exists = cursor.fetchone() is not None

    if table_exists and not _has_column(cursor, 'transactions', 'apt_seq'):
        print("Migrating DB schema to v2...")
        _migrate_v1_to_v2(conn)
    elif not table_exists:
        _create_new_table(cursor)
        conn.commit()

    _ensure_indexes(cursor)
    conn.commit()
    conn.close()


def _create_new_table(cursor):
    cols = ",\n            ".join(NEW_SCHEMA_COLUMNS)
    cursor.execute(f'''
        CREATE TABLE IF NOT EXISTS transactions (
            {cols},
            {UNIQUE_FALLBACK}
        )
    ''')


def _migrate_v1_to_v2(conn):
    cursor = conn.cursor()

    cols = ",\n            ".join(NEW_SCHEMA_COLUMNS)
    cursor.execute(f'''
        CREATE TABLE transactions_v2 (
            {cols},
            {UNIQUE_FALLBACK}
        )
    ''')

    cursor.execute('''
        INSERT INTO transactions_v2 (
            city_code, dong_name, apt_name, exclusive_area,
            deal_amount, deal_year, deal_month, deal_day,
            floor, build_year, is_direct_deal, cancel_deal_day, created_at
        )
        SELECT
            city_code, dong_name, apt_name, exclusive_area,
            deal_amount, deal_year, deal_month, deal_day,
            floor, build_year, is_direct_deal, cancel_deal_day, created_at
        FROM transactions
    ''')

    cursor.execute("ALTER TABLE transactions RENAME TO transactions_backup")
    cursor.execute("ALTER TABLE transactions_v2 RENAME TO transactions")

    _backfill_new_high_prices(cursor)
    conn.commit()
    print("Migration complete. Old data preserved in 'transactions_backup'.")


def _ensure_indexes(cursor):
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_stats ON transactions(city_code, deal_year, deal_month)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_new_high ON transactions(apt_seq, exclusive_area, deal_amount)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_dong ON transactions(city_code, dong_code, deal_year, deal_month)")


def _backfill_new_high_prices(cursor):
    count = recompute_new_high_flags(cursor.connection)
    print(f"  Backfilled {count} new-high-price records.")


def recompute_new_high_flags(conn):
    """신고가 플래그를 표 전체에 대해 거래일 순으로 다시 계산하고, 값이 바뀐 행 수를 돌려준다.

    신고가: 해제되지 않은 거래이고, 같은 단지·같은 전용면적에서 거래일이 더 이른
    (해제되지 않은) 거래가 하나 이상 있으며, 그 모든 거래보다 금액이 큰 거래.
    """
    # 저장 시점에 DB 최고가와 비교하면 같은 달을 다시 수집할 때 자기 자신과 비교하게 되어
    # 플래그가 지워진다. 지연 신고된 과거 거래도 뒤 거래의 판정을 바꾸므로 매번 전체를 다시 본다.
    # 같은 날 거래는 선후를 알 수 없어 RANGE ... 1 PRECEDING 으로 전날까지만 비교 대상에 넣는다.
    # DB 파일이 매일 git 에 커밋되므로 값이 달라지는 행만 고쳐 쓴다.
    cursor = conn.cursor()
    cursor.execute('''
        UPDATE transactions
        SET is_new_high_price = calc.flag
        FROM (
            SELECT id,
                   CASE WHEN cancelled = 0
                             AND deal_amount > MAX(CASE WHEN cancelled = 0 THEN deal_amount END)
                                               OVER prior_deals
                        THEN 1 ELSE 0 END AS flag
            FROM (
                SELECT id, deal_amount, exclusive_area,
                       deal_year * 10000 + deal_month * 100 + deal_day AS deal_date,
                       CASE WHEN apt_seq IS NOT NULL AND apt_seq != '' THEN 'seq:' || apt_seq
                            ELSE 'name:' || city_code || '|' || dong_name || '|' || apt_name
                       END AS complex_key,
                       CASE WHEN cancel_deal_day IS NULL OR cancel_deal_day = '' THEN 0 ELSE 1
                       END AS cancelled
                FROM transactions
            )
            WINDOW prior_deals AS (
                PARTITION BY complex_key, exclusive_area
                ORDER BY deal_date
                RANGE BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            )
        ) AS calc
        WHERE transactions.id = calc.id
        AND transactions.is_new_high_price IS NOT calc.flag
    ''')
    return cursor.rowcount


def fetch_and_save(city_code, deal_ymd, timeout=10):
    """한 지역·한 달을 수집해 (저장 건수, 건너뛴 건수) 를 돌려준다. API 오류는 MolitApiError."""
    session = requests.Session()
    # read 타임아웃까지 재시도하면 실패 단위 하나가 타임아웃의 4배를 쓴다.
    # 느린 API 방어용 재시도는 collection_pass 의 2차 패스가 맡는다.
    retry = Retry(
        total=3, read=0, connect=3,
        backoff_factor=0.3,
        status_forcelist=(500, 502, 503, 504),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)

    page_no = 1
    total_saved = 0
    total_skipped = 0

    while True:
        params = {
            'serviceKey': API_KEY,
            'LAWD_CD': city_code,
            'DEAL_YMD': deal_ymd,
            'numOfRows': 1000,
            'pageNo': page_no
        }

        try:
            response = session.get(API_URL, params=params, timeout=timeout)
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise MolitApiError("HTTP", f"page {page_no}: {mask_service_key(e)}") from None

        item_list, total_count = parse_molit_response(response.text)
        if not item_list:
            break

        conn = deal_store.connect(DB_PATH)
        cursor = conn.cursor()

        for item in item_list:
            try:
                amount_str = item.get('dealAmount') or item.get('거래금액', '0')
                amount = int(str(amount_str).replace(',', '').strip())

                dong = (item.get('umdNm') or item.get('법정동', '')).strip()
                apt = (item.get('aptNm') or item.get('아파트', '')).strip()
                area = float(item.get('excluUseAr') or item.get('전용면적', 0))
                year = int(item.get('dealYear') or item.get('년', 0))
                month = int(item.get('dealMonth') or item.get('월', 0))
                day = int(item.get('dealDay') or item.get('일', 0))
                floor_val = int(item.get('floor') or item.get('층', 0) or 0)
                build_yr = int(item.get('buildYear') or item.get('건축년도', 0) or 0)
                deal_type = (item.get('dealingGbn') or item.get('거래유형', '')).strip()
                cancel_day = str(item.get('cdealDay') or item.get('해제사유발생일') or '').strip()

                apt_seq = str(item.get('aptSeq') or '').strip() or None
                apt_dong_val = str(item.get('aptDong') or '').strip() or None
                dong_code = str(item.get('umdCd') or '').strip() or None
                jibun = str(item.get('jibun') or '').strip() or None
                road_name = str(item.get('roadNm') or '').strip() or None
                buyer_type = str(item.get('buyerGbn') or '').strip() or None
                seller_type = str(item.get('slerGbn') or '').strip() or None
                cancel_type = str(item.get('cdealType') or '').strip() or None
                rgst_date = str(item.get('rgstDate') or '').strip() or None

                # is_new_high_price 는 여기서 쓰지 않는다. 수집이 끝난 뒤
                # recompute_new_high_flags 가 전체를 시간순으로 다시 계산한다.
                cursor.execute('''
                    INSERT INTO transactions (
                        city_code, dong_name, dong_code, apt_name, apt_seq, apt_dong,
                        exclusive_area, deal_amount, deal_year, deal_month, deal_day,
                        floor, build_year, jibun, road_name,
                        buyer_type, seller_type, is_direct_deal,
                        cancel_deal_day, cancel_deal_type, rgst_date
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO UPDATE SET
                        deal_amount = excluded.deal_amount,
                        apt_seq = COALESCE(excluded.apt_seq, apt_seq),
                        apt_dong = COALESCE(excluded.apt_dong, apt_dong),
                        dong_code = COALESCE(excluded.dong_code, dong_code),
                        jibun = COALESCE(excluded.jibun, jibun),
                        road_name = COALESCE(excluded.road_name, road_name),
                        buyer_type = COALESCE(excluded.buyer_type, buyer_type),
                        seller_type = COALESCE(excluded.seller_type, seller_type),
                        is_direct_deal = excluded.is_direct_deal,
                        cancel_deal_day = excluded.cancel_deal_day,
                        cancel_deal_type = excluded.cancel_deal_type,
                        rgst_date = COALESCE(excluded.rgst_date, rgst_date)
                ''', (
                    city_code, dong, dong_code, apt, apt_seq, apt_dong_val,
                    area, amount, year, month, day,
                    floor_val, build_yr, jibun, road_name,
                    buyer_type, seller_type, deal_type,
                    cancel_day if cancel_day else None, cancel_type, rgst_date
                ))
                if cursor.rowcount > 0:
                    total_saved += 1
            except Exception as e:
                total_skipped += 1
                print(f"  - Skip: {e}")

        conn.commit()
        conn.close()

        if page_no * 1000 >= total_count:
            break
        page_no += 1

    return total_saved, total_skipped


def recent_months(count):
    """현재월부터 과거로 count개월치 YYYYMM 목록"""
    now = datetime.now()
    months = []
    year, month = now.year, now.month
    for _ in range(max(1, count)):
        months.append(f"{year}{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return months


def run_collector(target_month=None, months=3,
                  max_runtime_seconds=DEFAULT_MAX_RUNTIME_SECONDS, clock=None):
    """수집을 실행하고 종료 코드를 돌려준다 (0: 전부 성공, 1: 실패 있음).

    실패한 지역·월은 전체 수집 뒤 타임아웃 30초로 한 번 더 시도하고,
    전체 실행 시간 상한(기본 2시간)을 넘기면 남은 단위를 실패로 기록한다.
    """
    if not API_KEY:
        print("Error: DATA_API_KEY not found in environment.")
        return 1

    init_db()

    with open(REGIONS_PATH, "r", encoding="utf-8") as f:
        regions = json.load(f)

    # 실거래 신고 기한이 계약 후 30일이라 당월만 수집하면 후반 신고분이 영구 누락된다.
    # 기본으로 최근 몇 개월을 다시 훑어 지연 신고와 정정 내역을 반영한다.
    target_months = [target_month] if target_month else recent_months(months)

    print(f"Starting data collection for {', '.join(target_months)}...")

    units = [
        CollectionUnit(deal_ymd, province, city_name, code)
        for deal_ymd in target_months
        for province, cities in regions.items()
        for city_name, code in cities.items()
    ]

    recompute_failed = False
    stats = None
    try:
        kwargs = {"max_runtime_seconds": max_runtime_seconds}
        if clock is not None:
            kwargs["clock"] = clock
        stats = collect_units(
            units,
            lambda unit, timeout: fetch_and_save(unit.code, unit.deal_ymd, timeout=timeout),
            **kwargs,
        )
        print(f"Finished. Total {stats.total_records} records saved/updated in DB.")

        # 일부 지역이 실패했어도 받은 만큼은 커밋되므로 플래그는 항상 다시 맞춘다.
        try:
            conn = deal_store.connect(DB_PATH)
            changed = recompute_new_high_flags(conn)
            conn.commit()
            conn.close()
            print(f"New-high flags recomputed: {changed} rows changed.")
        except Exception as e:
            recompute_failed = True
            print(f"New-high recompute failed: {e}")
    finally:
        # WAL 모드에서는 변경분이 -wal 파일에 남을 수 있다.
        # CI가 커밋하는 것은 DB 본체뿐이므로 종료 전에 합쳐준다.
        try:
            conn = deal_store.connect(DB_PATH)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
        except Exception as e:
            print(f"WAL checkpoint failed: {e}")

    if stats is not None:
        for line in stats.summary_lines():
            print(line)
        write_step_summary(stats, "매매 수집")

    # API가 오류에도 HTTP 200 을 주기 때문에 여기서 실패로 끝내지 않으면
    # 워크플로가 성공으로 보여 수집 중단을 알아채지 못한다.
    return 1 if (stats is None or stats.failed or recompute_failed) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect real estate transaction data.")
    parser.add_argument("--month", type=str, help="The target month in YYYYMM format. Defaults to recent months.")
    parser.add_argument("--months", type=int, default=3,
                        help="How many recent months to re-collect when --month is omitted (default 3).")
    parser.add_argument("--max-runtime-minutes", type=int,
                        default=DEFAULT_MAX_RUNTIME_SECONDS // 60,
                        help="전체 실행 시간 상한(분). 넘기면 남은 지역·월을 실패로 기록한다 (기본 120).")
    args = parser.parse_args(argv)

    return run_collector(target_month=args.month, months=args.months,
                         max_runtime_seconds=args.max_runtime_minutes * 60)


if __name__ == "__main__":
    sys.exit(main())
