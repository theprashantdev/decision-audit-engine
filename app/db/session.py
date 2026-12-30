import os
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_ALEMBIC_HEAD = "0002_audit_integrity_v2"


def is_in_memory_sqlite(database_url: str) -> bool:
    return database_url.rstrip("/") in {"sqlite://", "sqlite:///:memory:"}


def create_sqlite_engine(database_url: str) -> Engine:
    if not database_url.startswith("sqlite"):
        raise ValueError("Only SQLite DATABASE_URL values are supported.")

    in_memory = is_in_memory_sqlite(database_url)
    kwargs: dict[str, Any] = {
        "echo": False,
        "connect_args": {"check_same_thread": False, "timeout": 10.0},
    }
    if in_memory:
        kwargs["poolclass"] = StaticPool

    engine = create_engine(database_url, **kwargs)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        # Disable pysqlite implicit transactions so BEGIN / BEGIN IMMEDIATE are explicit.
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.execute("PRAGMA synchronous = FULL")
        if not in_memory:
            cursor.execute("PRAGMA journal_mode = WAL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Any) -> None:
        if conn.get_execution_options().get("sqlite_begin_immediate"):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            conn.exec_driver_sql("BEGIN")

    return engine


def run_migrations(database_url: str, revision: str = "head") -> None:
    alembic_cfg = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url)
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        command.upgrade(alembic_cfg, revision)
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


def check_schema_ready(engine: Engine) -> bool:
    with engine.connect() as conn:
        result = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('audit_decisions', 'chain_state')"
        ).fetchall()
        names = {row[0] for row in result}
        if names != {"audit_decisions", "chain_state"}:
            return False
        state = conn.exec_driver_sql("SELECT COUNT(*) FROM chain_state WHERE id = 1").scalar()
        return state == 1
