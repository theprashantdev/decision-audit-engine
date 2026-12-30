from concurrent.futures import ThreadPoolExecutor
import sqlite3

import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from app.core.errors import ChainStateInconsistentError, PersistenceError
from app.db.repository import append_decision, export_checkpoint, verify_chain
from app.db.session import create_sqlite_engine
from app.engine.schemas import ProviderDecisionOutput
from tests.conftest import AUTH_HEADERS, StubProvider


def test_concurrent_appends_produce_linear_chain(db_url: str, migrated_engine):
    # Use separate engines across threads to exercise real SQLite cross-connection serialization.
    num_workers = 8
    num_writes = 24

    def _write_one(idx: int) -> int:
        eng = create_sqlite_engine(db_url)
        try:
            rec = append_decision(
                eng,
                prompt=f"Concurrent synthetic decision {idx}",
                context={"idx": idx},
                decision="APPROVE",
                confidence=0.9,
                reasoning="Concurrent serialization test.",
                escalated=False,
                escalation_reason=None,
                threshold_used=0.75,
                model_used="test/concurrency",
                store_raw_prompt=False,
                store_raw_context=False,
            )
            return rec.seq
        finally:
            eng.dispose()

    with ThreadPoolExecutor(max_workers=num_workers) as pool:
        seqs = list(pool.map(_write_one, range(num_writes)))

    assert sorted(seqs) == list(range(1, num_writes + 1))

    result = verify_chain(migrated_engine)
    assert result.valid is True
    assert result.record_count == num_writes
    assert result.head_seq == num_writes
    assert result.errors == []

    cp = export_checkpoint(migrated_engine)
    assert cp.head_seq == num_writes
    assert cp.record_count == num_writes
    assert cp.head_hash == result.head_hash


def test_transaction_rollback_on_failure_after_insert(migrated_engine):
    first = append_decision(
        migrated_engine,
        prompt="Initial entry",
        context=None,
        decision="APPROVE",
        confidence=0.9,
        reasoning="Before injected failure.",
        escalated=False,
        escalation_reason=None,
        threshold_used=0.75,
        model_used="test/rollback",
        store_raw_prompt=False,
        store_raw_context=False,
    )
    assert first.seq == 1

    def _boom() -> None:
        raise RuntimeError("injected persistence failure before chain_state update")

    with pytest.raises(RuntimeError, match="injected persistence failure"):
        append_decision(
            migrated_engine,
            prompt="Should roll back",
            context=None,
            decision="REJECT",
            confidence=0.8,
            reasoning="Should not persist.",
            escalated=False,
            escalation_reason=None,
            threshold_used=0.75,
            model_used="test/rollback",
            store_raw_prompt=False,
            store_raw_context=False,
            after_insert_hook=_boom,
        )

    res = verify_chain(migrated_engine)
    assert res.valid is True
    assert res.record_count == 1
    assert res.head_seq == 1
    assert res.head_hash == first.entry_hash

    after = append_decision(
        migrated_engine,
        prompt="After rollback",
        context=None,
        decision="APPROVE",
        confidence=0.95,
        reasoning="Chain remains contiguous after rollback.",
        escalated=False,
        escalation_reason=None,
        threshold_used=0.75,
        model_used="test/rollback",
        store_raw_prompt=False,
        store_raw_context=False,
    )
    assert after.seq == 2
    assert after.prev_hash == first.entry_hash


def test_database_constraints_enforce_invariants(db_path, migrated_engine):
    r1 = append_decision(
        migrated_engine,
        prompt="Genesis",
        context=None,
        decision="APPROVE",
        confidence=0.9,
        reasoning="Genesis entry.",
        escalated=False,
        escalation_reason=None,
        threshold_used=0.75,
        model_used="test/constraints",
        store_raw_prompt=False,
        store_raw_context=False,
    )
    r2 = append_decision(
        migrated_engine,
        prompt="Second",
        context=None,
        decision="APPROVE",
        confidence=0.9,
        reasoning="Second entry.",
        escalated=False,
        escalation_reason=None,
        threshold_used=0.75,
        model_used="test/constraints",
        store_raw_prompt=False,
        store_raw_context=False,
    )

    with sqlite3.connect(db_path) as raw:
        raw.execute("PRAGMA foreign_keys = ON")
        base_row = (
            "aud_dup",
            2,  # duplicate seq
            2,
            None,
            "a" * 64,
            1,
            None,
            None,
            "APPROVE",
            0.5,
            "dup",
            0,
            None,
            0.75,
            "m",
            "b" * 64,
            "c" * 64,
            r1.created_at,
        )
        sql = (
            "INSERT INTO audit_decisions VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(sql, base_row)

        dup_prev = list(base_row)
        dup_prev[1] = 3
        dup_prev[15] = r1.entry_hash  # duplicate prev_hash
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(sql, tuple(dup_prev))

        dup_entry = list(base_row)
        dup_entry[1] = 3
        dup_entry[15] = r2.entry_hash
        dup_entry[16] = r1.entry_hash  # duplicate entry_hash
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(sql, tuple(dup_entry))

        null_prev_seq3 = list(base_row)
        null_prev_seq3[1] = 3
        null_prev_seq3[15] = None  # violates seq > 1 => prev_hash IS NOT NULL
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(sql, tuple(null_prev_seq3))

        bad_conf = list(base_row)
        bad_conf[1] = 3
        bad_conf[9] = 1.5  # confidence out of range
        bad_conf[15] = r2.entry_hash
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(sql, tuple(bad_conf))

        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(
                "INSERT INTO chain_state (id, head_seq, head_hash, updated_at) "
                "VALUES (2, 0, NULL, ?)",
                (r1.created_at,),
            )

    # Confirm uninitialized DB fails cleanly in append_decision.
    _ = IntegrityError


def test_tamper_deletion_and_checkpoint_detection(db_path, migrated_engine):
    r1 = append_decision(
        migrated_engine,
        prompt="Entry 1",
        context={"k": 1},
        decision="APPROVE",
        confidence=0.9,
        reasoning="First rationale.",
        escalated=False,
        escalation_reason=None,
        threshold_used=0.75,
        model_used="test/integrity",
        store_raw_prompt=True,
        store_raw_context=True,
    )
    r2 = append_decision(
        migrated_engine,
        prompt="Entry 2",
        context={"k": 2},
        decision="REVIEW",
        confidence=0.4,
        reasoning="Second rationale.",
        escalated=True,
        escalation_reason="Below threshold.",
        threshold_used=0.75,
        model_used="test/integrity",
        store_raw_prompt=True,
        store_raw_context=True,
    )
    cp_at_2 = export_checkpoint(migrated_engine)

    r3 = append_decision(
        migrated_engine,
        prompt="Entry 3",
        context=None,
        decision="APPROVE",
        confidence=0.85,
        reasoning="Third rationale.",
        escalated=False,
        escalation_reason=None,
        threshold_used=0.75,
        model_used="test/integrity",
        store_raw_prompt=True,
        store_raw_context=False,
    )
    cp_at_3 = export_checkpoint(migrated_engine)

    # Prefix checkpoint from seq=2 remains valid after appending seq=3.
    prefix_ok = verify_chain(
        migrated_engine,
        expected_head_seq=cp_at_2.head_seq,
        expected_head_hash=cp_at_2.head_hash,
        mode="prefix",
    )
    assert prefix_ok.valid is True
    assert prefix_ok.checkpoint_verified is True

    # Exact checkpoint from seq=2 fails because head is now seq=3.
    exact_old = verify_chain(
        migrated_engine,
        expected_head_seq=cp_at_2.head_seq,
        expected_head_hash=cp_at_2.head_hash,
        mode="exact",
    )
    assert exact_old.valid is False
    assert exact_old.checkpoint_verified is False

    # Tamper with record seq=2 reasoning.
    with sqlite3.connect(db_path) as raw:
        raw.execute("UPDATE audit_decisions SET reasoning = 'TAMPERED' WHERE seq = 2")
        raw.commit()
    tampered = verify_chain(migrated_engine)
    assert tampered.valid is False
    assert any(i.code == "entry_hash_mismatch" and i.seq == 2 for i in tampered.errors)

    # Restore seq=2 and delete intermediate entry seq=2.
    with sqlite3.connect(db_path) as raw:
        raw.execute("DELETE FROM audit_decisions WHERE seq = 2")
        raw.commit()
    deleted_mid = verify_chain(migrated_engine)
    assert deleted_mid.valid is False
    assert any(i.code == "sequence_gap_or_order" and i.seq == 3 for i in deleted_mid.errors)
    assert any(i.code == "prev_hash_mismatch" and i.seq == 3 for i in deleted_mid.errors)

    with pytest.raises(ChainStateInconsistentError):
        export_checkpoint(migrated_engine)

    # Truncate history to seq=1 AND rewrite chain_state to look internally consistent.
    with sqlite3.connect(db_path) as raw:
        raw.execute("DELETE FROM audit_decisions WHERE seq = 3")
        raw.execute(
            "UPDATE chain_state SET head_seq = 1, head_hash = ? WHERE id = 1",
            (r1.entry_hash,),
        )
        raw.commit()

    without_cp = verify_chain(migrated_engine)
    assert without_cp.valid is True
    assert without_cp.record_count == 1
    assert len(without_cp.limitations) >= 2

    with_cp = verify_chain(
        migrated_engine,
        expected_head_seq=cp_at_3.head_seq,
        expected_head_hash=cp_at_3.head_hash,
        mode="exact",
    )
    assert with_cp.valid is False
    assert with_cp.checkpoint_verified is False
    assert any(i.code == "checkpoint_mismatch" for i in with_cp.errors)
    assert r2.entry_hash != r3.entry_hash


def test_append_fails_on_unmigrated_db(tmp_path):
    url = f"sqlite:///{tmp_path / 'no_schema.db'}"
    eng = create_sqlite_engine(url)
    try:
        with pytest.raises(PersistenceError):
            append_decision(
                eng,
                prompt="fail",
                context=None,
                decision="APPROVE",
                confidence=0.9,
                reasoning="No schema.",
                escalated=False,
                escalation_reason=None,
                threshold_used=0.75,
                model_used="test",
                store_raw_prompt=False,
                store_raw_context=False,
            )
    finally:
        eng.dispose()


@pytest.mark.asyncio
async def test_pagination_history_and_escalations_bounded(make_app):
    stub = StubProvider(
        output=ProviderDecisionOutput(
            decision="APPROVE", confidence=0.9, reasoning="Normal decision."
        )
    )
    app = make_app(provider=stub)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for i in range(7):
            is_low = i % 2 == 1
            stub.output = ProviderDecisionOutput(
                decision="REVIEW" if is_low else "APPROVE",
                confidence=0.3 if is_low else 0.9,
                reasoning=f"Synthetic decision {i}",
            )
            r = await client.post(
                "/api/decide", headers=AUTH_HEADERS, json={"prompt": f"Prompt {i}"}
            )
            assert r.status_code == 200

        # History pagination
        p1 = (
            await client.get(
                "/api/audit/history/all", headers=AUTH_HEADERS, params={"limit": 3, "offset": 0}
            )
        ).json()
        assert p1["total"] == 7
        assert len(p1["items"]) == 3
        assert [x["seq"] for x in p1["items"]] == [7, 6, 5]
        assert p1["has_more"] is True
        assert p1["next_offset"] == 3

        p3 = (
            await client.get(
                "/api/audit/history/all", headers=AUTH_HEADERS, params={"limit": 3, "offset": 6}
            )
        ).json()
        assert len(p3["items"]) == 1
        assert p3["items"][0]["seq"] == 1
        assert p3["has_more"] is False
        assert p3["next_offset"] is None

        # Escalation pagination (indices 1, 3, 5 => seqs 2, 4, 6)
        e1 = (
            await client.get(
                "/api/audit/escalations/all",
                headers=AUTH_HEADERS,
                params={"limit": 2, "offset": 0},
            )
        ).json()
        assert e1["total"] == 3
        assert [x["seq"] for x in e1["items"]] == [6, 4]
        assert e1["has_more"] is True
        assert e1["next_offset"] == 2

        e2 = (
            await client.get(
                "/api/audit/escalations/all",
                headers=AUTH_HEADERS,
                params={"limit": 2, "offset": 2},
            )
        ).json()
        assert [x["seq"] for x in e2["items"]] == [2]
        assert e2["has_more"] is False

        # Reject invalid pagination bounds
        for params in (
            {"limit": 0},
            {"limit": -5},
            {"limit": 201},
            {"offset": -1},
            {"limit": "abc"},
        ):
            r_bad = await client.get(
                "/api/audit/history/all", headers=AUTH_HEADERS, params=params
            )
            assert r_bad.status_code == 400
            r_bad_esc = await client.get(
                "/api/audit/escalations/all", headers=AUTH_HEADERS, params=params
            )
            assert r_bad_esc.status_code == 400

        # Checkpoint and verify endpoints work end to end
        cp = (await client.get("/api/audit/checkpoint", headers=AUTH_HEADERS)).json()
        assert cp["head_seq"] == 7
        ver = (
            await client.get(
                "/api/audit/verify",
                headers=AUTH_HEADERS,
                params={
                    "expected_head_seq": cp["head_seq"],
                    "expected_head_hash": cp["head_hash"],
                    "mode": "exact",
                },
            )
        ).json()
        assert ver["valid"] is True
        assert ver["checkpoint_verified"] is True

        # Reject mismatched checkpoint params
        r_bad_ver = await client.get(
            "/api/audit/verify",
            headers=AUTH_HEADERS,
            params={"expected_head_seq": 1},
        )
        assert r_bad_ver.status_code == 400
