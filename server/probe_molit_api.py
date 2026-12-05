"""국토부 실거래가 API 진단 — 수집이 왜 실패하는지 1분 안에 가른다.

    python server/probe_molit_api.py

크게 세 가지를 구분한다.
  - 키 문제(20·30·31)      : 활용신청 상태/키 값 문제
  - 제공기관 장애(01·02·04·05) : 국토부 응답 문제 — 코드로는 고칠 수 없다
  - 정상(000·03)           : 수집 가능

기상청 단기예보를 대조군으로 함께 호출한다. 같은 키로 기상청이 정상인데
국토부만 실패하면 게이트웨이·키가 아니라 국토부(제공기관) 쪽 문제로 확정된다.

serviceKey 는 마스킹해서만 출력한다.
"""
import os
import sys

import requests
from dotenv import load_dotenv

from lib.molit_response import MolitApiError, mask_service_key, parse_molit_response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

load_dotenv(os.path.join(os.path.dirname(BASE_DIR), ".env"))
load_dotenv()

KEY = os.getenv("DATA_API_KEY")

TRADE_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
RENT_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptRent/getRTMSDataSvcAptRent"
TRADE_LEGACY_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade"

# 대조군: 같은 서비스키로 인증되는 다른 제공기관 API (없으면 30 이 정상)
CONTROL_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"

# 제공기관 쪽 일시 장애로 보는 코드
PROVIDER_CODES = {"01", "02", "04", "05", "99"}
AUTH_CODES = {"20", "30", "31"}


def probe(name, url, params, *, expect_items=False):
    """한 번 호출해 (상태 문자열, 상세) 를 돌려준다."""
    try:
        response = requests.get(url, params=params, timeout=20)
    except requests.exceptions.RequestException as e:
        return "연결 실패", mask_service_key(e)

    try:
        items, total = parse_molit_response(response.text)
    except MolitApiError as e:
        kind = "제공기관 장애" if e.code in PROVIDER_CODES else (
            "키/권한 문제" if e.code in AUTH_CODES else "기타 오류")
        return kind, f"HTTP {response.status_code} [{e.code}] {e.message}"

    return "정상", f"HTTP {response.status_code} totalCount={total}" + (f" / {len(items)}건" if expect_items else "")


def main():
    if not KEY:
        print("DATA_API_KEY 가 없습니다. .env 또는 환경변수로 넣으세요.")
        return 2

    month = sys.argv[1] if len(sys.argv) > 1 else None
    if month is None:
        from datetime import datetime
        month = datetime.now().strftime("%Y%m")

    print(f"대상 월: {month}")
    print()

    checks = [
        ("아파트 매매 상세 (수집기가 쓰는 주소)", TRADE_URL,
         {"serviceKey": KEY, "LAWD_CD": "11110", "DEAL_YMD": month, "numOfRows": 10, "pageNo": 1}, True),
        ("아파트 전월세 (수집기가 쓰는 주소)", RENT_URL,
         {"serviceKey": KEY, "LAWD_CD": "11110", "DEAL_YMD": month, "numOfRows": 10, "pageNo": 1}, True),
        ("아파트 매매 (다른 주소, 미신청이면 키오류)", TRADE_LEGACY_URL,
         {"serviceKey": KEY, "LAWD_CD": "11110", "DEAL_YMD": month, "numOfRows": 10, "pageNo": 1}, False),
        ("대조군: 기상청 단기예보 (같은 키)", CONTROL_URL,
         {"serviceKey": KEY, "pageNo": 1, "numOfRows": 1, "dataType": "XML", "nx": 60, "ny": 127}, False),
        ("대조군: 서비스키 없이 호출", TRADE_URL,
         {"LAWD_CD": "11110", "DEAL_YMD": month, "numOfRows": 1, "pageNo": 1}, False),
    ]

    results = {}
    for name, url, params, expect_items in checks:
        kind, detail = probe(name, url, params, expect_items=expect_items)
        results[name] = kind
        print(f"- {name}\n    → {kind}: {detail}")

    main_kind = results["아파트 매매 상세 (수집기가 쓰는 주소)"]
    print()
    if main_kind == "정상":
        print("결론: 수집 API 가 정상입니다. 그래도 워크플로가 실패하면 키·지역코드·워크플로 로그를 확인하세요.")
        return 0
    if main_kind == "제공기관 장애":
        print("결론: 서비스키는 유효한데 국토교통부 쪽 응답이 실패하고 있습니다(제공기관 장애).")
        print("      코드로 고칠 수 없습니다. data.go.kr 활용지원센터 1566-0025,")
        print("      국토교통부 부동산소비자보호기획단 053-663-8657 로 문의하세요.")
        print("      같은 명령을 국내 다른 네트워크(집 PC 등)에서 실행해 결과가 같으면 제공기관 장애로 확정됩니다.")
        return 1
    print("결론: 키/권한 문제로 보입니다. data.go.kr 마이페이지의 활용신청 상태와 인증키를 확인하세요.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
