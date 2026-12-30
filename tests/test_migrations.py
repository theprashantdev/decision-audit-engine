import sqlite3

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest

from app.db.integrity import compute_legacy_entry_hash_v1
from app.db.repository import append_decision, verify_chain
from app.db.session import PROJECT_ROOT, create_sqlite_engine, run_migrations


def _alembic_config(db_url: str) -> AlembicConfig:
    cfg = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_clean_upgrade_downgrade_upgrade_cycle(tmp_path):
    db_file = tmp_path / "cycle.db"
    db_url = f"sqlite:///{db_file}"

    run_migrations(db_url, "head")
    eng = create_sqlite_engine(db_url)
    try:
        res = verify_chain(eng)
        assert res.valid is True
        assert res.record_count == 0
        assert res.head_seq == 0
    finally:
        eng.dispose()

    import os

    os.environ["DATABASE_URL"] = db_url
    try:
        command.downgrade(_alembic_config(db_url), "0001_legacy_baseline")
        command.upgrade(_alembic_config(db_url), "head")
    finally:
        os.environ.pop("DATABASE_URL", None)

    eng2 = create_sqlite_engine(db_url)
    try:
        assert verify_chain(eng2).valid is True
    finally:
        eng2.dispose()


def test_upgrade_populated_legacy_v1_chain_and_continue_v2(tmp_path):
    db_file = tmp_path / "legacy_v1.db"
    db_url = f"sqlite:///{db_file}"

    run_migrations(db_url, "0001_legacy_baseline")

    h1 = compute_legacy_entry_hash_v1(
        audit_id="aud_legacy_1",
        decision="APPROVE",
        confidence=0.92,
        prompt="Legacy prompt 1",
        prev_hash=None,
    )
    h2 = compute_legacy_entry_hash_v1(
        audit_id="aud_legacy_2",
        decision="REVIEW",
        confidence=0.45,
        prompt="Legacy prompt 2",
        prev_hash=h1,
    )

    # Deliberately give row 2 an earlier timestamp than row 1 to prove topological ordering.
    with sqlite3.connect(db_file) as raw:
        raw.execute(
            "INSERT INTO audit_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "aud_legacy_1",
                "Legacy prompt 1",
                '{"k": 1}',
                "APPROVE",
                0.92,
                "Old rationale 1",
                0,
                "openai/gpt-4o-mini",
                None,
                h1,
                "2026-06-14 12:00:00+00:00",
            ),
        )
        raw.execute(
            "INSERT INTO audit_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "aud_legacy_2",
                "Legacy prompt 2",
                None,
                "REVIEW",
                0.45,
                "Old rationale 2",
                1,
                "openai/gpt-4o-mini",
                h1,
                h2,
                "2026-06-14 11:59:59+00:00",
            ),
        )
        raw.commit()

    run_migrations(db_url, "head")

    eng = create_sqlite_engine(db_url)
    try:
        v1_check = verify_chain(eng)
        assert v1_check.valid is True
        assert v1_check.record_count == 2
        assert v1_check.legacy_v1_count == 2
        assert v1_check.head_seq == 2
        assert v1_check.head_hash == h2

        v2_rec = append_decision(
            eng,
            prompt="New v2 prompt",
            context={"new": True},
            decision="APPROVE",
            confidence=0.88,
            reasoning="New v2 rationale.",
            escalated=False,
            escalation_reason=None,
            threshold_used=0.75,
            model_used="test/mixed",
            store_raw_prompt=False,
            store_raw_context=False,
        )
        assert v2_rec.seq == 3
        assert v2_rec.prev_hash == h2

        mixed = verify_chain(eng)
        assert mixed.valid is True
        assert mixed.record_count == 3
        assert mixed.legacy_v1_count == 2
        assert mixed.head_seq == 3
    finally:
        eng.dispose()

    # Downgrade must refuse once a privacy-minimized v2 row exists (prompt IS NULL).
    import os

    os.environ["DATABASE_URL"] = db_url
    try:
        with pytest.raises(RuntimeError, match="privacy-minimized"):
            command.downgrade(_alembic_config(db_url), "0001_legacy_baseline")
    finally:
        os.environ.pop("DATABASE_URL", None)


def test_migration_rejects_forked_legacy_chain(tmp_path):
    db_file = tmp_path / "forked_v1.db"
    db_url = f"sqlite:///{db_file}"
    run_migrations(db_url, "0001_legacy_baseline")

    h1 = compute_legacy_entry_hash_v1(
        audit_id="aud_a", decision="APPROVE", confidence=0.9, prompt="p1", prev_hash=None
    )
    h2 = compute_legacy_entry_hash_v1(
        audit_id="aud_b", decision="REJECT", confidence=0.8, prompt="p2", prev_hash=None
    )

    with sqlite3.connect(db_file) as raw:
        raw.execute(
            "INSERT INTO audit_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("aud_a", "p1", None, "APPROVE", 0.9, "r1", 0, "m", None, h1, "2026-06-14 12:00:00"),
        )
        raw.execute(
            "INSERT INTO audit_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("aud_b", "p2", None, "REJECT", 0.8, "r2", 0, "m", None, h2, "2026-06-14 12:00:00"),
        )
        raw.commit()

    with pytest.raises(RuntimeError, match="forked or duplicate prev_hash"):
        run_migrations(db_url, "head")
