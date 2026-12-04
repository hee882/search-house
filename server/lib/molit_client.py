"""국토부 실거래가 API 한 페이지 요청.

이 API는 오류에도 HTTP 200 을 돌려주므로 상태 코드만으로는 실패를 알 수 없다.
본문 코드를 보고, 제공기관이 잠깐 실패한 경우(01·02·04·05·99)에는 잠시 쉬었다
다시 물어본다. 한 번의 실패로 그 지역·달 전체를 버리지 않기 위해서다.
"""
import time

import requests

from lib.molit_response import MolitApiError, mask_service_key, parse_molit_response

# 제공기관 일시 오류로 보는 게이트웨이 코드.
# 03(거래 없음)·22(일일 트래픽 초과)·30(키 오류)은 다시 불러도 결과가 같다.
TRANSIENT_CODES = {"01", "02", "04", "05", "99"}

# 첫 실패 후 2초, 두 번째 실패 후 5초 쉬고 다시 시도한다.
PROVIDER_RETRY_DELAYS = (2, 5)


def fetch_page(session, url, params, page_no, timeout=10, sleep=time.sleep, log=print):
    """한 페이지를 요청해 (item 목록, totalCount) 를 돌려준다. 실패는 MolitApiError.

    HTTP 오류 메시지에는 요청 URL 이 들어 있어 serviceKey 를 마스킹해 남긴다.
    """
    attempts = 1 + len(PROVIDER_RETRY_DELAYS)
    for attempt in range(attempts):
        if attempt:
            sleep(PROVIDER_RETRY_DELAYS[attempt - 1])

        try:
            response = session.get(url, params=params, timeout=timeout)
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            code = f"HTTP {status}" if status else "HTTP"
            raise MolitApiError(code, f"page {page_no}: {mask_service_key(e)}") from None

        try:
            return parse_molit_response(response.text)
        except MolitApiError as e:
            if e.code not in TRANSIENT_CODES or attempt == attempts - 1:
                raise
            delay = PROVIDER_RETRY_DELAYS[attempt]
            log(f"  - page {page_no}: [{e.code}] {e.message} — {delay}초 후 재시도")

    raise AssertionError("unreachable: 재시도 루프가 결과를 돌려주지 않았습니다")
