"""Credential-free offline demonstration using a deterministic synthetic provider.

NOTE: Deterministic provider outputs verify pipeline behavior (validation, escalation,
persistence, hash chaining, checkpointing, tamper detection) and are NOT evidence of
real AI accuracy.
"""

import asyncio
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Optional

import httpx

from app.core.config import Settings
from app.core.errors import InvalidProviderResponseError
from app.db.session import create_sqlite_engine, run_migrations
from app.engine.decider import DeterministicOfflineProvider, ProviderResult
from app.main import create_app


class _SometimesMalformedProvider:
    """Wraps DeterministicOfflineProvider and injects malformed output when prompted."""

    def __init__(self) -> None:
        self._inner = DeterministicOfflineProvider()

    async def decide(self, prompt: str, context: Optional[dict[str, Any]]) -> ProviderResult:
        if "trigger malformed" in prompt.lower():
            raise InvalidProviderResponseError(
                "Decision provider output failed schema validation."
            )
        return await self._inner.decide(prompt, context)


def _print_step(title: str, status: int, payload: Any) -> None:
    print(f"\n=== {title} (HTTP {status}) ===")
    print(json.dumps(payload, indent=2, sort_keys=True))


async def run_demo() -> int:
    demo_api_key = "demo-offline-key-not-for-production"
    with tempfile.TemporaryDirectory(prefix="decision-audit-demo-") as tmpdir:
        db_path = Path(tmpdir) / "demo_audit.db"
        db_url = f"sqlite:///{db_path}"

        run_migrations(db_url, "head")
        cfg = Settings(
            api_key=demo_api_key,
            app_env="development",
            database_url=db_url,
            provider_mode="deterministic",
            escalation_threshold=0.75,
            store_raw_prompt=False,
            store_raw_context=False,
        )
        engine = create_sqlite_engine(db_url)
        app = create_app(cfg, engine=engine, provider=_SometimesMalformedProvider())
        headers = {"X-API-Key": demo_api_key}

        print("Decision Audit Engine — Offline Deterministic Demonstration")
        print("Provider: offline/deterministic-demo-v1 (synthetic rules; NOT real AI accuracy)")

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://demo.local"
            ) as client:
                r = await client.get("/health")
                _print_step("1. Health check (public liveness)", r.status_code, r.json())

                r = await client.get("/api/audit/history/all")
                _print_step(
                    "2. Unauthenticated history request (rejected)",
                    r.status_code,
                    r.json(),
                )

                r1 = await client.post(
                    "/api/decide",
                    headers=headers,
                    json={
                        "prompt": "Synthetic policy check: approve standard request #1001",
                        "context": {"synthetic_score": 0.91},
                    },
                )
                _print_step(
                    "3. Record decision (above threshold, not escalated)",
                    r1.status_code,
                    r1.json(),
                )

                r2 = await client.post(
                    "/api/decide",
                    headers=headers,
                    json={
                        "prompt": "Synthetic ambiguous request #1002",
                        "context": {"synthetic_score": 0.42},
                    },
                )
                _print_step(
                    "4. Record decision (below threshold, escalated)",
                    r2.status_code,
                    r2.json(),
                )

                r3 = await client.post(
                    "/api/decide",
                    headers=headers,
                    json={
                        "prompt": "Synthetic low-score request with explicit zero threshold #1003",
                        "context": {"synthetic_score": 0.12},
                        "threshold": 0.0,
                    },
                )
                _print_step(
                    "5. Record decision (explicit threshold=0.0 honored)",
                    r3.status_code,
                    r3.json(),
                )

                r_bad = await client.post(
                    "/api/decide",
                    headers=headers,
                    json={"prompt": "trigger malformed provider output"},
                )
                _print_step(
                    "6. Malformed provider response (rejected, not persisted)",
                    r_bad.status_code,
                    r_bad.json(),
                )

                r_cp = await client.get("/api/audit/checkpoint", headers=headers)
                checkpoint = r_cp.json()
                _print_step("7. Export external checkpoint", r_cp.status_code, checkpoint)

                r_ver = await client.get(
                    "/api/audit/verify",
                    headers=headers,
                    params={
                        "expected_head_seq": checkpoint["head_seq"],
                        "expected_head_hash": checkpoint["head_hash"],
                        "mode": "exact",
                    },
                )
                _print_step(
                    "8. Verify intact chain against retained checkpoint",
                    r_ver.status_code,
                    r_ver.json(),
                )

                # Verify persisted timestamp consistency on GET
                first_id = r1.json()["audit_id"]
                r_get = await client.get(f"/api/audit/{first_id}", headers=headers)
                assert r_get.json()["created_at"] == r1.json()["timestamp"]
                print(
                    "\nTimestamp check: POST timestamp == persisted GET created_at "
                    f"({r1.json()['timestamp']})"
                )

                # Deliberately tamper with synthetic record seq=2 via direct SQLite write.
                with sqlite3.connect(db_path) as raw:
                    raw.execute(
                        "UPDATE audit_decisions SET decision = 'APPROVE' WHERE seq = 2"
                    )
                    raw.commit()

                r_tampered = await client.get(
                    "/api/audit/verify",
                    headers=headers,
                    params={
                        "expected_head_seq": checkpoint["head_seq"],
                        "expected_head_hash": checkpoint["head_hash"],
                        "mode": "exact",
                    },
                )
                _print_step(
                    "9. Verify chain after deliberate tampering of seq=2 (detected)",
                    r_tampered.status_code,
                    r_tampered.json(),
                )
                assert r_tampered.json()["valid"] is False

                # Demonstrate rollback / truncation detection via retained external checkpoint.
                with sqlite3.connect(db_path) as raw:
                    raw.execute("DELETE FROM audit_decisions WHERE seq = 3")
                    row2 = raw.execute(
                        "SELECT entry_hash FROM audit_decisions WHERE seq = 2"
                    ).fetchone()
                    raw.execute(
                        "UPDATE audit_decisions SET decision = 'REVIEW' WHERE seq = 2"
                    )
                    raw.execute(
                        "UPDATE chain_state SET head_seq = 2, head_hash = ? WHERE id = 1",
                        (row2[0],),
                    )
                    raw.commit()

                r_no_cp = await client.get("/api/audit/verify", headers=headers)
                _print_step(
                    "10a. Verify truncated history WITHOUT external checkpoint (appears valid)",
                    r_no_cp.status_code,
                    r_no_cp.json(),
                )
                r_with_cp = await client.get(
                    "/api/audit/verify",
                    headers=headers,
                    params={
                        "expected_head_seq": checkpoint["head_seq"],
                        "expected_head_hash": checkpoint["head_hash"],
                        "mode": "exact",
                    },
                )
                _print_step(
                    "10b. Verify truncated history WITH external checkpoint (detected)",
                    r_with_cp.status_code,
                    r_with_cp.json(),
                )
                assert r_with_cp.json()["valid"] is False
                assert r_with_cp.json()["checkpoint_verified"] is False
        finally:
            engine.dispose()

    print("\nDemo completed successfully.")
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run_demo()))


if __name__ == "__main__":
    main()
