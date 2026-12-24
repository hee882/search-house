"""지역·월 단위 수집의 1차 패스 + 실패분 2차 재시도 패스 공통 로직.

매매(collector.py)와 전월세(collector_rent.py)가 같은 실패 정책을 쓴다.
- 1차 패스에서 실패한 지역·월만 모아 전체 수집 뒤 한 번 더 시도한다.
  2차 패스에서만 요청 타임아웃을 늘린다(국토부 API의 일시적 지연 방어).
- 전체 실행 시간 상한을 넘기면 남은 단위는 시도하지 않고 실패로 기록한다.
  다음 실행이 최근 몇 개월을 다시 훑으므로 영구 누락은 아니다.
- 연속 실패가 임계값을 넘으면 API 전면 장애·쿼터 소진으로 보고 일찍 끊는다.
  2026-12-23 실행처럼 전 단위가 실패하는 날에도 상한 2시간을 수집기마다
  소진하고 2차 패스가 돌 시간조차 남지 않는 일을 막기 위해서다.
- 1차 패스는 상한의 일부를 2차 패스 몫으로 남겨 두고 멈춘다. 실패분이
  있는데 1차 패스가 시간을 다 써 버리면 재시도가 무의미해진다.
- 종료 시 성공·실패 건수와 실패한 지역·월·오류 목록을 요약으로 남긴다.
"""
import os
import time

from lib.molit_response import MolitApiError, mask_service_key

FIRST_PASS_TIMEOUT_SECONDS = 10
RETRY_PASS_TIMEOUT_SECONDS = 30
# 정상 실행은 수십 분 수준이라 2시간이면 충분하고, API가 느려져도
# 잡이 4시간 넘게 늘어지는 일을 막는다. --max-runtime-minutes 로 조정 가능.
DEFAULT_MAX_RUNTIME_SECONDS = 2 * 60 * 60

TIME_BUDGET_CODE = "TIME_BUDGET_EXCEEDED"
CIRCUIT_OPEN_CODE = "CIRCUIT_OPEN"
# 지역 몇 곳의 일시 오류와 API 전면 장애를 가르는 선. 성공이 한 번이라도
# 끼면 연속 카운터가 초기화되므로, 정상 실행에서는 닿을 일이 없다.
MAX_CONSECUTIVE_FAILURES = 12
# 2차 패스 몫으로 남겨 둘 시간. 상한의 20%, 최대 15분.
RETRY_RESERVE_FRACTION = 0.2
RETRY_RESERVE_MAX_SECONDS = 15 * 60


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
        self.circuit_open = False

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
        if self.circuit_open:
            lines.append(
                "Circuit open: aborted early after consecutive failures "
                "(likely API outage, quota, or key problem)."
            )
        if self.budget_exceeded:
            lines.append("Time budget exceeded before all region-months were attempted.")
        if self.failures:
            lines.append("Failed region-months:")
            lines.extend(f"  - {failure.label()}" for failure in self.failures)
        return lines


def _failure_from_exception(unit, exc):
    if isinstance(exc, MolitApiError):
        return CollectionFailure(unit, exc.code, exc.message)
    return CollectionFailure(unit, type(exc).__name__, mask_service_key(exc))


def collect_units(units, fetch, *, max_runtime_seconds=DEFAULT_MAX_RUNTIME_SECONDS,
                  max_consecutive_failures=MAX_CONSECUTIVE_FAILURES,
                  clock=time.monotonic, log=print):
    """units 를 순서대로 수집하고 CollectionStats 를 돌려준다.

    fetch(unit, timeout_seconds) -> (저장 건수, 건너뛴 행 수). 실패 시 예외.
    """
    stats = CollectionStats()
    deadline = clock() + max_runtime_seconds if max_runtime_seconds else None
    # 실패분이 생기면 2차 패스가 돌 시간이 필요하므로 1차 패스는 일찍 멈춘다.
    # 실패가 없으면 예약분까지 1차 패스가 써도 되지만, 그 판단은 실패가
    # 생긴 뒤에야 가능하므로 처음부터 예약분을 빼 두고 시작한다.
    if deadline is None:
        first_pass_deadline = None
    else:
        reserve = min(RETRY_RESERVE_MAX_SECONDS,
                      max_runtime_seconds * RETRY_RESERVE_FRACTION)
        first_pass_deadline = deadline - reserve

    def time_left(until=None):
        limit = deadline if until is None else until
        return None if limit is None else limit - clock()

    def attempt(unit, timeout):
        records, skipped = fetch(unit, timeout)
        stats.succeeded += 1
        stats.skipped_rows += skipped
        stats.total_records += records
        return records

    def mark_not_attempted(remaining, code, message):
        for skipped_unit in remaining:
            stats.failures.append(CollectionFailure(skipped_unit, code, message))

    # 1차 패스
    pending_retry = []
    consecutive_failures = 0
    for index, unit in enumerate(units):
        # 실패분이 없으면 예약분을 풀어 1차 패스가 상한까지 쓸 수 있게 한다.
        limit = first_pass_deadline if pending_retry else deadline
        left = time_left(limit)
        if left is not None and left <= 0:
            stats.budget_exceeded = True
            remaining = units[index:]
            log(f"Time budget ({max_runtime_seconds}s) exceeded; "
                f"{len(remaining)} region-months not attempted.")
            mark_not_attempted(
                remaining, TIME_BUDGET_CODE,
                "not attempted within the runtime budget; next run re-collects recent months")
            break
        try:
            records = attempt(unit, FIRST_PASS_TIMEOUT_SECONDS)
            consecutive_failures = 0
            log(f"  - {unit.city_name}: {records} records saved/updated.")
        except Exception as exc:  # 지역 하나 실패로 전체를 멈추지 않는다
            failure = _failure_from_exception(unit, exc)
            pending_retry.append(failure)
            consecutive_failures += 1
            log(f"  - {unit.city_name} ({unit.code}): FAILED [{failure.code}] {failure.message}")
            if (max_consecutive_failures
                    and consecutive_failures >= max_consecutive_failures):
                # 성공 없이 이만큼 연속 실패하면 지역 문제가 아니라 API·키·
                # 쿼터 문제다. 남은 단위와 2차 패스까지 두드려 봐야 같은
                # 오류만 쌓이고 시간만 소진하므로 여기서 끊는다.
                stats.circuit_open = True
                remaining = units[index + 1:]
                log(f"Circuit open: {consecutive_failures} consecutive failures; "
                    f"aborting {len(remaining)} remaining region-months and the retry pass.")
                mark_not_attempted(
                    remaining, CIRCUIT_OPEN_CODE,
                    "not attempted; collection aborted after consecutive failures, "
                    "next run re-collects recent months")
                stats.failures.extend(pending_retry)
                return stats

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


def write_step_summary(stats, title):
    """GitHub Actions 실행 화면 요약에도 남긴다. 로그를 내려받지 않아도
    어느 지역·월이 어떤 오류로 실패했는지 바로 볼 수 있게 하기 위해서다."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or stats is None:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"## {title}\n\n")
            for line in stats.summary_lines():
                f.write(f"{line}\n")
            f.write("\n")
    except OSError:
        pass  # 요약 기록 실패로 수집 결과를 뒤집지 않는다
