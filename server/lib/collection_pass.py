"""지역·월 단위 수집의 1차 패스 + 실패분 2차 재시도 패스 공통 로직.

매매(collector.py)와 전월세(collector_rent.py)가 같은 실패 정책을 쓴다.
- 1차 패스에서 실패한 지역·월만 모아 전체 수집 뒤 한 번 더 시도한다.
  2차 패스에서만 요청 타임아웃을 늘린다(국토부 API의 일시적 지연 방어).
- 전체 실행 시간 상한을 넘기면 남은 단위는 시도하지 않고 실패로 기록한다.
  다음 실행이 최근 몇 개월을 다시 훑으므로 영구 누락은 아니다.
- 종료 시 성공·실패 건수와 실패한 지역·월·오류 목록을 요약으로 남긴다.
"""
import time

from lib.molit_response import MolitApiError, mask_service_key

FIRST_PASS_TIMEOUT_SECONDS = 10
RETRY_PASS_TIMEOUT_SECONDS = 30
# 정상 실행은 수십 분 수준이라 2시간이면 충분하고, API가 느려져도
# 잡이 4시간 넘게 늘어지는 일을 막는다. --max-runtime-minutes 로 조정 가능.
DEFAULT_MAX_RUNTIME_SECONDS = 2 * 60 * 60

TIME_BUDGET_CODE = "TIME_BUDGET_EXCEEDED"


class CollectionUnit:
    """수집 단위 하나: 특정 달의 특정 지역."""

    def __init__(self, deal_ymd, province, city_name, code):
        self.deal_ymd = deal_ymd
        self.province = province
        self.city_name = city_name
        self.code = code

    def label(self):
        return f"{self.deal_ymd} {self.province} {self.city_name} ({self.code})"


class CollectionFailure:
    def __init__(self, unit, code, message):
        self.unit = unit
        self.code = code
        self.message = message

    def label(self):
        return f"{self.unit.label()}: [{self.code}] {self.message}"


class CollectionStats:
    def __init__(self):
        self.succeeded = 0
        self.skipped_rows = 0
        self.total_records = 0
        self.failures = []  # 최종 실패 목록 (2차 패스 후에도 남은 것)
        self.retried = 0
        self.retry_succeeded = 0
        self.budget_exceeded = False

    @property
    def failed(self):
        return len(self.failures)

    def summary_lines(self):
        lines = [
            f"Summary: {self.succeeded} region-months succeeded, "
            f"{self.failed} failed, {self.skipped_rows} rows skipped."
        ]
        if self.retried:
            lines.append(
                f"Retry pass: {self.retry_succeeded}/{self.retried} "
                "previously failed region-months recovered."
            )
        if self.failures:
            lines.append("Failed region-months:")
            lines.extend(f"  - {failure.label()}" for failure in self.failures)
        return lines


def _failure_from_exception(unit, exc):
    if isinstance(exc, MolitApiError):
        return CollectionFailure(unit, exc.code, exc.message)
    return CollectionFailure(unit, type(exc).__name__, mask_service_key(exc))


def collect_units(units, fetch, *, max_runtime_seconds=DEFAULT_MAX_RUNTIME_SECONDS,
                  clock=time.monotonic, log=print):
    """units 를 순서대로 수집하고 CollectionStats 를 돌려준다.

    fetch(unit, timeout_seconds) -> (저장 건수, 건너뛴 행 수). 실패 시 예외.
    """
    stats = CollectionStats()
    deadline = clock() + max_runtime_seconds if max_runtime_seconds else None

    def time_left():
        return None if deadline is None else deadline - clock()

    def attempt(unit, timeout):
        records, skipped = fetch(unit, timeout)
        stats.succeeded += 1
        stats.skipped_rows += skipped
        stats.total_records += records
        return records

    # 1차 패스
    pending_retry = []
    for index, unit in enumerate(units):
        left = time_left()
        if left is not None and left <= 0:
            stats.budget_exceeded = True
            remaining = units[index:]
            log(f"Time budget ({max_runtime_seconds}s) exceeded; "
                f"{len(remaining)} region-months not attempted.")
            for skipped_unit in remaining:
                stats.failures.append(CollectionFailure(
                    skipped_unit, TIME_BUDGET_CODE,
                    "not attempted within the runtime budget; next run re-collects recent months",
                ))
            break
        try:
            records = attempt(unit, FIRST_PASS_TIMEOUT_SECONDS)
            log(f"  - {unit.city_name}: {records} records saved/updated.")
        except Exception as exc:  # 지역 하나 실패로 전체를 멈추지 않는다
            failure = _failure_from_exception(unit, exc)
            pending_retry.append(failure)
            log(f"  - {unit.city_name} ({unit.code}): FAILED [{failure.code}] {failure.message}")

    # 2차 패스: 실패한 지역·월만, 타임아웃을 늘려 한 번 더
    if pending_retry:
        log(f"Retry pass: {len(pending_retry)} failed region-months, "
            f"timeout {RETRY_PASS_TIMEOUT_SECONDS}s...")
    for failure in pending_retry:
        unit = failure.unit
        left = time_left()
        if left is not None and left <= 0:
            stats.budget_exceeded = True
            log(f"  - {unit.city_name} ({unit.code}): retry skipped, time budget exceeded.")
            stats.failures.append(failure)
            continue
        stats.retried += 1
        try:
            records = attempt(unit, RETRY_PASS_TIMEOUT_SECONDS)
            stats.retry_succeeded += 1
            log(f"  - {unit.city_name}: {records} records saved/updated on retry.")
        except Exception as exc:
            retry_failure = _failure_from_exception(unit, exc)
            stats.failures.append(retry_failure)
            log(f"  - {unit.city_name} ({unit.code}): FAILED on retry "
                f"[{retry_failure.code}] {retry_failure.message}")

    return stats
