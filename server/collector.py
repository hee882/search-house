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

from lib.molit_client import TRANSIENT_CODES, fetch_page
from lib.molit_response import MolitApiError, mask_service_key

load_dotenv()

DB_PATH = os.path.join(os.path.dirname(__file__), "data", "search_house.db")
REGIONS_PATH = os.path.join(os.path.dirname(__file__), "data", "region_codes.json")
API_KEY = os.getenv("DATA_API_KEY")
API_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"

# 제공기관 전체가 멈췄을 때 198개 시군구 x 3개월을 다 돌며 20분을 버리지 않는다.
# 같은 코드로 이만큼 연속 실패하면 그 실행은 어차피 0건이므로 일찍 멈추고 원인을 알린다.
SYSTEMIC_FAILURE_LIMIT = 12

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
    conn = sqlite3.connect(DB_PATH)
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


def fetch_and_save(city_code, deal_ymd):
    """한 지역·한 달을 수집해 (저장 건수, 건너뛴 건수) 를 돌려준다. API 오류는 MolitApiError."""
    session = requests.Session()
    retry = Retry(
        total=3, read=3, connect=3,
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

        item_list, total_count = fetch_page(session, API_URL, params, page_no)

        if not item_list:
            break

        conn = sqlite3.connect(DB_PATH)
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


def run_collector(target_month=None, months=3):
    """수집을 실행하고 종료 코드를 돌려준다 (0: 전부 성공, 1: 실패 있음)."""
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

    succeeded = 0
    failed = 0
    skipped = 0
    recompute_failed = False
    grand_total = 0
    # 제공기관 전면 장애 판정용: 같은 코드로 연속 실패한 횟수
    consecutive_failures = 0
    dominant_error = None
    aborted = False
    try:
        for deal_ymd in target_months:
            total_new = 0
            for province, cities in regions.items():
                print(f"[{deal_ymd}] Processing {province}...")
                for city_name, code in cities.items():
                    try:
                        new_records, skipped_rows = fetch_and_save(code, deal_ymd)
                    except MolitApiError as e:
                        failed += 1
                        if e.code == dominant_error:
                            consecutive_failures += 1
                        else:
                            dominant_error = e.code
                            consecutive_failures = 1
                        print(f"  - {city_name} ({code}): FAILED [{e.code}] {e.message}")
                        if consecutive_failures >= SYSTEMIC_FAILURE_LIMIT:
                            aborted = True
                            print(f"::error::제공기관 API 가 [{e.code}] {e.message} 로 계속 실패해 조기 중단했습니다 "
                                  f"({consecutive_failures}회 연속). 남은 지역·달은 시도하지 않았습니다.")
                            break
                        continue
                    except Exception as e:
                        failed += 1
                        consecutive_failures = 0
                        print(f"  - An error occurred while processing {city_name} ({code}): {mask_service_key(e)}")
                        continue
                    succeeded += 1
                    consecutive_failures = 0
                    skipped += skipped_rows
                    total_new += new_records
                    print(f"  - {city_name}: {new_records} records saved/updated.")
                if aborted:
                    break
            print(f"[{deal_ymd}] {total_new} records saved/updated.")
            grand_total += total_new
            if aborted:
                break

        print(f"Finished. Total {grand_total} records saved/updated in DB.")

        # 일부 지역이 실패했어도 받은 만큼은 커밋되므로 플래그는 항상 다시 맞춘다.
        try:
            conn = sqlite3.connect(DB_PATH)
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
            conn = sqlite3.connect(DB_PATH)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
        except Exception as e:
            print(f"WAL checkpoint failed: {e}")

    print(f"Summary: {succeeded} region-months succeeded, {failed} failed, {skipped} rows skipped.")

    # 전 지역이 같은 코드로 실패하면 코드 문제가 아니라 제공기관 장애다. 다음 사람이
    # 바로 구분할 수 있도록 원인과 확인 방법을 로그에 남긴다.
    if failed and succeeded == 0 and dominant_error in TRANSIENT_CODES:
        print(f"::error::모든 요청이 [{dominant_error}] 로 실패했습니다 — 키·파라미터가 아니라 "
              f"제공기관(국토교통부 실거래가) 응답 문제입니다. 진단: python server/probe_molit_api.py")
        print("  data.go.kr 활용지원센터 1566-0025 / 국토교통부 부동산소비자보호기획단 053-663-8657 로 문의하세요.")

    # API가 오류에도 HTTP 200 을 주기 때문에 여기서 실패로 끝내지 않으면
    # 워크플로가 성공으로 보여 수집 중단을 알아채지 못한다.
    return 1 if failed or recompute_failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect real estate transaction data.")
    parser.add_argument("--month", type=str, help="The target month in YYYYMM format. Defaults to recent months.")
    parser.add_argument("--months", type=int, default=3,
                        help="How many recent months to re-collect when --month is omitted (default 3).")
    args = parser.parse_args(argv)

    return run_collector(target_month=args.month, months=args.months)


if __name__ == "__main__":
    sys.exit(main())
