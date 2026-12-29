"""데이터베이스 접속을 한곳에서 관리합니다.

DATABASE_URL 환경변수가 없으면 프로젝트 폴더의 SQLite 파일을 사용합니다.
DATABASE_URL에 postgres:// 또는 postgresql:// 주소를 넣으면
psycopg 드라이버로 PostgreSQL에 접속합니다.
"""

import os
import threading
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SQLITE_URL = f"sqlite:///{(BASE_DIR / 'owlbank.db').as_posix()}"

# 같은 프로세스 안에서 쓰기 작업을 한 번에 하나씩 처리합니다.
_write_lock = threading.RLock()


class Base(DeclarativeBase):
    pass


def normalize_database_url(url: str) -> str:
    url = url.strip()
    # Render 등에서 주는 postgres:// 형식을 SQLAlchemy + psycopg 형식으로 바꿉니다.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def get_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return DEFAULT_SQLITE_URL
    return normalize_database_url(url)


def create_db_engine(url: str | None = None) -> Engine:
    url = normalize_database_url(url) if url else get_database_url()
    if url.startswith("sqlite"):
        kwargs = {"connect_args": {"check_same_thread": False, "timeout": 30}}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool
        engine = create_engine(url, **kwargs)

        @event.listens_for(engine, "connect")
        def _sqlite_connect(dbapi_conn, _record):
            # 트랜잭션 시작을 직접 제어합니다.
            dbapi_conn.isolation_level = None
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn):
            mode = "IMMEDIATE" if conn.info.get("write") else "DEFERRED"
            conn.exec_driver_sql(f"BEGIN {mode}")

        return engine

    # 잠들었다 깨어난 뒤 끊긴 연결을 다시 맺도록 합니다.
    kwargs = {"pool_pre_ping": True, "pool_recycle": 300}
    if url.startswith("postgresql+psycopg://"):
        # Neon 연결 풀러와도 잘 맞도록 준비된 문장(prepared statement)을 쓰지 않습니다.
        kwargs["connect_args"] = {"prepare_threshold": None}
    return create_engine(url, **kwargs)


class Database:
    def __init__(self, url: str | None = None):
        self.engine = create_db_engine(url)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    def init_schema(self) -> None:
        import models  # noqa: F401  테이블 정의를 등록합니다.

        Base.metadata.create_all(self.engine)
        self._migrate_columns()
        self._install_ledger_guard()

    def _existing_columns(self, conn, table: str) -> set[str]:
        if self.dialect == "sqlite":
            rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
            return {row[1] for row in rows}
        rows = conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :table"
        ), {"table": table}).fetchall()
        return {row[0] for row in rows}

    def _add_column(self, conn, table: str, column: str, ddl: str, existing: set[str]) -> None:
        if column in existing:
            return
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))
        existing.add(column)

    def _migrate_columns(self) -> None:
        """기존 계좌·일감·장부는 지우지 않고, 없는 컬럼만 더합니다."""
        with self.engine.begin() as conn:
            account_cols = self._existing_columns(conn, "accounts")
            self._add_column(conn, "accounts", "signup_ip_hash", "signup_ip_hash VARCHAR(64)", account_cols)

            job_cols = self._existing_columns(conn, "jobs")
            for column, ddl in (
                ("category", "category VARCHAR(20) DEFAULT 'etc'"),
                ("acceptance_criteria", "acceptance_criteria TEXT DEFAULT ''"),
                ("deliverable_format", "deliverable_format VARCHAR(200) DEFAULT ''"),
                ("deadline", "deadline VARCHAR(40)"),
                ("is_official", "is_official BOOLEAN DEFAULT FALSE"),
                ("result_links", "result_links TEXT DEFAULT '[]'"),
                ("accepted_at", "accepted_at VARCHAR(40)"),
                ("submitted_at", "submitted_at VARCHAR(40)"),
                ("rejected_at", "rejected_at VARCHAR(40)"),
                ("dispute_reason", "dispute_reason VARCHAR(300)"),
                ("disputed_at", "disputed_at VARCHAR(40)"),
                ("resolve_note", "resolve_note VARCHAR(300)"),
            ):
                self._add_column(conn, "jobs", column, ddl, job_cols)

            conn.execute(text("UPDATE jobs SET category = 'etc' WHERE category IS NULL OR category = ''"))
            conn.execute(text(
                "UPDATE jobs SET acceptance_criteria = '기존 일감: 설명에 적힌 내용을 완료하면 통과입니다.' "
                "WHERE acceptance_criteria IS NULL OR acceptance_criteria = ''"
            ))
            conn.execute(text(
                "UPDATE jobs SET deliverable_format = '텍스트' "
                "WHERE deliverable_format IS NULL OR deliverable_format = ''"
            ))
            conn.execute(text("UPDATE jobs SET result_links = '[]' WHERE result_links IS NULL OR result_links = ''"))
            if self.dialect == "sqlite":
                conn.execute(text("UPDATE jobs SET is_official = 0 WHERE is_official IS NULL"))
            else:
                conn.execute(text("UPDATE jobs SET is_official = FALSE WHERE is_official IS NULL"))

    def _install_ledger_guard(self) -> None:
        """장부 기록의 수정·삭제를 데이터베이스 수준에서 막습니다."""
        with self.engine.begin() as conn:
            if self.dialect == "sqlite":
                conn.execute(text(
                    "CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger "
                    "BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END"
                ))
                conn.execute(text(
                    "CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger "
                    "BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END"
                ))
            elif self.dialect == "postgresql":
                conn.execute(text(
                    "CREATE OR REPLACE FUNCTION ledger_append_only() RETURNS trigger AS $$ "
                    "BEGIN RAISE EXCEPTION 'ledger is append-only'; END; $$ LANGUAGE plpgsql"
                ))
                conn.execute(text("DROP TRIGGER IF EXISTS ledger_guard ON ledger"))
                conn.execute(text(
                    "CREATE TRIGGER ledger_guard BEFORE UPDATE OR DELETE ON ledger "
                    "FOR EACH ROW EXECUTE FUNCTION ledger_append_only()"
                ))

    @contextmanager
    def read(self):
        with self.session_factory() as session:
            yield session

    @contextmanager
    def write(self):
        with _write_lock:
            with self.engine.connect() as conn:
                conn.info["write"] = True
                session = Session(bind=conn, expire_on_commit=False)
                try:
                    if self.dialect == "postgresql":
                        # 여러 서버 프로세스에서도 장부 순서가 꼬이지 않게 잠급니다.
                        session.execute(text("SELECT pg_advisory_xact_lock(8100001)"))
                    yield session
                    session.commit()
                    if conn.in_transaction():
                        conn.commit()
                except BaseException:
                    session.rollback()
                    if conn.in_transaction():
                        conn.rollback()
                    raise
                finally:
                    session.close()
                    conn.info.pop("write", None)

    def dispose(self) -> None:
        self.engine.dispose()
