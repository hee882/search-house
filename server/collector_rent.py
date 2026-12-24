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
API_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"

def get_latest_month():
    return datetime.now().strftime("%Y%m")

# 국토부 API가 내려주지만 초기 스키마에 없던 컬럼들.
# 갱신계약은 2년 전 시세 기반이라 신규계약과 섞으면 대표 시세가 실제보다 낮아진다.
EXTRA_COLUMNS = {
    "apt_seq": "TEXT",           # 단지 고유 일련번호 (동명 단지 구분)
    "jibun": "TEXT",
    "road_name": "TEXT",
    "contract_type": "TEXT",     # 신규 / 갱신
    "use_rr_right": "TEXT",      # 갱신요구권 사용 여부
    "contract_term": "TEXT",
    "pre_deposit": "INTEGER",    # 종전 계약 보증금
    "pre_monthly_rent": "INTEGER",
}

def ensure_table():
    conn = deal_store.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS rent_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            city_code TEXT,
            dong_name TEXT,
            apt_name TEXT,
            exclusive_area REAL,
            deal_year INTEGER,
            deal_month INTEGER,
            deal_day INTEGER,
            deposit INTEGER,
            monthly_rent INTEGER,
            floor INTEGER,
            build_year INTEGER,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(city_code, apt_name, dong_name, deal_year, deal_month, deal_day, deposit, monthly_rent, floor)
        )
    ''')
    existing = {row[1] for row in cursor.execute("PRAGMA table_info(rent_transactions)")}
    for column, column_type in EXTRA_COLUMNS.items():
        if column not in existing:
            cursor.execute(f"ALTER TABLE rent_transactions ADD COLUMN {column} {column_type}")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_rent_city ON rent_transactions(city_code, deal_year, deal_month)")
    conn.commit()
    conn.close()

def parse_int(val):
    if not val:
        return 0
    try:
        return int(str(val).replace(',', '').strip())
    except:
        return 0

def fetch_and_save_rent(city_code, deal_ymd, timeout=10):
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
                deposit = parse_int(item.get('deposit') or item.get('보증금액'))
                monthly_rent = parse_int(item.get('monthlyRent') or item.get('월세금액'))

                dong = (item.get('umdNm') or item.get('법정동', '')).strip()
                apt = (item.get('aptNm') or item.get('아파트', '')).strip()
                area = float(item.get('excluUseAr') or item.get('전용면적', 0))
                year = parse_int(item.get('dealYear') or item.get('년'))
                month = parse_int(item.get('dealMonth') or item.get('월'))
                day = parse_int(item.get('dealDay') or item.get('일'))
                floor_val = parse_int(item.get('floor') or item.get('층'))
                build_yr = parse_int(item.get('buildYear') or item.get('건축년도'))

                def text_of(*keys):
                    for key in keys:
                        value = item.get(key)
                        if value:
                            return str(value).strip()
                    return None

                # 이미 저장된 거래도 계약구분 등 신규 컬럼을 채워야 하므로 UPSERT를 사용한다.
                cursor.execute('''
                    INSERT INTO rent_transactions (
                        city_code, dong_name, apt_name, exclusive_area,
                        deal_year, deal_month, deal_day, deposit, monthly_rent, floor, build_year,
                        apt_seq, jibun, road_name, contract_type, use_rr_right, contract_term,
                        pre_deposit, pre_monthly_rent
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(city_code, apt_name, dong_name, deal_year, deal_month, deal_day,
                                deposit, monthly_rent, floor)
                    DO UPDATE SET
                        apt_seq = COALESCE(excluded.apt_seq, apt_seq),
                        jibun = COALESCE(excluded.jibun, jibun),
                        road_name = COALESCE(excluded.road_name, road_name),
                        contract_type = COALESCE(excluded.contract_type, contract_type),
                        use_rr_right = COALESCE(excluded.use_rr_right, use_rr_right),
                        contract_term = COALESCE(excluded.contract_term, contract_term),
                        pre_deposit = COALESCE(excluded.pre_deposit, pre_deposit),
                        pre_monthly_rent = COALESCE(excluded.pre_monthly_rent, pre_monthly_rent)
                ''', (
                    city_code, dong, apt, area, year, month, day, deposit, monthly_rent, floor_val, build_yr,
                    text_of('aptSeq'), text_of('jibun', '지번'), text_of('roadnm', '도로명'),
                    text_of('contractType', '계약구분'), text_of('useRRRight', '갱신요구권사용'),
                    text_of('contractTerm', '계약기간'),
                    parse_int(item.get('preDeposit') or item.get('종전계약보증금')),
                    parse_int(item.get('preMonthlyRent') or item.get('종전계약월세')),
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


def months_missing_contract_type(limit=2):
    """계약구분(신규/갱신) 없이 저장된 거래가 절반을 넘는 달을 최근 달부터 limit개 돌려준다.

    계약구분 컬럼은 수집 도중에 추가돼서, 그 전에 받은 달은 값이 비어 있다. 최근 몇 달만 다시
    받는 기본 수집으로는 영영 채워지지 않으므로 매일 수집에 몇 달씩 끼워 넣어 천천히 채운다.
    """
    if limit <= 0:
        return []
    try:
        conn = deal_store.connect(DB_PATH)
        try:
            rows = conn.execute(
                """
                SELECT deal_year * 100 + deal_month AS ym
                FROM rent_transactions
                GROUP BY ym
                HAVING SUM(contract_type IS NULL) * 2 > COUNT(*)
                ORDER BY ym DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [str(ym) for (ym,) in rows]


def plan_target_months(target_month, months, backfill=2):
    """이번 실행에서 받을 달 목록. 지정한 달이 있으면 그 달만, 없으면 최근 달 + 계약구분 보충 달."""
    if target_month:
        return [target_month]
    planned = recent_months(months)
    for ym in months_missing_contract_type(limit=backfill):
        if ym not in planned:
            planned.append(ym)
    return planned


def run_collector(target_month=None, months=3, backfill=2,
                  max_runtime_seconds=DEFAULT_MAX_RUNTIME_SECONDS, clock=None):
    """수집을 실행하고 종료 코드를 돌려준다 (0: 전부 성공, 1: 실패 있음).

    실패한 지역·월은 전체 수집 뒤 타임아웃 30초로 한 번 더 시도하고,
    전체 실행 시간 상한(기본 2시간)을 넘기면 남은 단위를 실패로 기록한다.
    """
    if not API_KEY:
        print("Error: DATA_API_KEY not found in environment.")
        return 1

    ensure_table()

    with open(REGIONS_PATH, "r", encoding="utf-8") as f:
        regions = json.load(f)

    # 전월세 신고도 계약 후 30일까지 들어오므로 당월만 받으면 후반 신고분을 놓친다.
    # 계약구분이 비어 있는 예전 달도 매일 backfill 개씩 다시 받아 채운다.
    target_months = plan_target_months(target_month, months, backfill)

    print(f"Starting Rent data collection for {', '.join(target_months)}...")

    units = [
        CollectionUnit(deal_ymd, province, city_name, code)
        for deal_ymd in target_months
        for province, cities in regions.items()
        for city_name, code in cities.items()
    ]

    stats = None
    try:
        kwargs = {"max_runtime_seconds": max_runtime_seconds}
        if clock is not None:
            kwargs["clock"] = clock
        stats = collect_units(
            units,
            lambda unit, timeout: fetch_and_save_rent(unit.code, unit.deal_ymd, timeout=timeout),
            **kwargs,
        )
        print(f"Finished. Total {stats.total_records} rent records saved/updated in DB.")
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
        write_step_summary(stats, "전월세 수집")

    # API가 오류에도 HTTP 200 을 주기 때문에 여기서 실패로 끝내지 않으면
    # 워크플로가 성공으로 보여 수집 중단을 알아채지 못한다.
    return 1 if (stats is None or stats.failed) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect rent transaction data.")
    parser.add_argument("--month", type=str, help="The target month in YYYYMM format. Defaults to recent months.")
    parser.add_argument("--months", type=int, default=3,
                        help="How many recent months to re-collect when --month is omitted (default 3).")
    parser.add_argument("--backfill", type=int, default=2,
                        help="계약구분이 비어 있는 예전 달을 이번 실행에 몇 달 더 받을지 (기본 2, 0이면 끔).")
    parser.add_argument("--max-runtime-minutes", type=int,
                        default=DEFAULT_MAX_RUNTIME_SECONDS // 60,
                        help="전체 실행 시간 상한(분). 넘기면 남은 지역·월을 실패로 기록한다 (기본 120).")
    args = parser.parse_args(argv)

    return run_collector(target_month=args.month, months=args.months, backfill=args.backfill,
                         max_runtime_seconds=args.max_runtime_minutes * 60)


if __name__ == "__main__":
    sys.exit(main())
