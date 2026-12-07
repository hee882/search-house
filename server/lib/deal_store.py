"""실거래 DB 접근의 단일 진입점.

DB를 어느 클라우드에 둘지는 아직 정하지 않았다(2026-12-07). 앱과 수집기가 sqlite3 를 직접
부르지 않고 여기만 거치게 해 두면, 나중에 저장소를 바꿀 때 이 파일과 업로드 단계만 고치면 된다.
쿼리는 SQLite 와 PostgreSQL 에서 모두 도는 표준 SQL 로 쓴다.
"""
import sqlite3


def connect(path):
    """실거래 DB 연결을 연다. 지금은 SQLite 파일이다."""
    return sqlite3.connect(path)
