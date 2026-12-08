"""실거래 DB 접근의 단일 진입점.

DB를 어느 클라우드에 둘지는 아직 정하지 않았다(2026-12-07). 앱과 수집기가 sqlite3 를 직접
부르지 않고 여기만 거치게 해 두면, 나중에 저장소를 바꿀 때 이 파일과 업로드 단계만 고치면 된다.
쿼리는 SQLite 와 PostgreSQL 에서 모두 도는 표준 SQL 로 쓴다.

git 에는 DB 를 gzip(`<db>.gz`)으로만 둔다. 원본이 GitHub 파일 한도(100MB)에 닿아
2026-12-08 매일 수집 결과 푸시가 거절됐다. 압축본은 약 1/4 크기다.
연결할 때 원본이 없거나 압축본보다 오래됐으면 먼저 풀고, 수집이 끝나면 compress() 로 다시 묶는다.
"""
import gzip
import os
import shutil
import sqlite3
import threading

_lock = threading.Lock()
_checked = set()


def archive_path(path):
    return f"{path}.gz"


def ensure_extracted(path):
    """압축본이 원본보다 새것이면(또는 원본이 없으면) 풀어 둔다. 경로마다 프로세스에서 한 번만 확인한다."""
    if path in _checked:
        return
    with _lock:
        if path in _checked:
            return
        gz = archive_path(path)
        if os.path.exists(gz) and (not os.path.exists(path) or os.path.getmtime(gz) > os.path.getmtime(path)):
            tmp = f"{path}.extracting"
            with gzip.open(gz, "rb") as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            os.replace(tmp, path)  # 푸는 도중 다른 프로세스가 반쪽 파일을 열지 않게 한 번에 바꾼다
        _checked.add(path)


def compress(path):
    """원본을 압축본으로 묶는다. 내용이 같으면 바이트도 같게(mtime 0) 만들어 불필요한 커밋을 막는다."""
    gz = archive_path(path)
    tmp = f"{gz}.tmp"
    with open(path, "rb") as src, open(tmp, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0) as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
    os.replace(tmp, gz)
    # 방금 만든 압축본이 원본보다 새것으로 보여 다음 연결 때 되풀어지지 않게 시각을 맞춘다
    stamp = os.path.getmtime(gz)
    os.utime(path, (stamp, stamp))
    _checked.discard(path)


def connect(path):
    """실거래 DB 연결을 연다. 지금은 SQLite 파일이다."""
    ensure_extracted(path)
    return sqlite3.connect(path)


if __name__ == "__main__":
    # 수집 액션에서 커밋 전에 부른다: python server/lib/deal_store.py compress server/data/search_house.db
    import sys

    command, db_path = sys.argv[1], sys.argv[2]
    if command == "compress":
        compress(db_path)
        print(f"compressed {db_path} -> {archive_path(db_path)} ({os.path.getsize(archive_path(db_path)):,} bytes)")
    elif command == "extract":
        ensure_extracted(db_path)
    else:
        raise SystemExit(f"unknown command: {command}")
