"""Atomic cross-table circuit rollback coordinator with window-scoped idempotency.

Unlike the legacy best-effort propagation in :mod:`circuit_rollback_switch.service`
(registry commit -> circuit_states commit -> audit commit as three transactions),
this coordinator performs the entire rollback inside a single ``BEGIN IMMEDIATE``
SQLite WAL transaction:

1. ``circuit_rollback_receipts`` idempotency lookup (same window retry replays);
2. ``layer_versions`` swap (old version -> ``ROLLED_BACK``, new 100% fallback
   version with a fresh ``config_hash``);
3. ``circuit_states`` upsert to ``TRIPPED_FALLBACK`` with cooldown deadline;
4. ``circuit_audit_log`` hash-chained ``TRIP_FALLBACK`` entry;
5. ``circuit_rollback_receipts`` receipt record.

Any failure (validation, CAS mismatch, injected hook, constraint) rolls the whole
transaction back, so the previous layer config remains active and no partial
circuit/audit/receipt rows are visible. Retrying the same window with the same
``idempotency_key`` returns the original receipt without creating another
version or audit entry.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import replace
from typing import Any

from ortho_layer_breaker.circuit_rollback_switch.breaker_state_machine import (
    STATE_TRIPPED_FALLBACK,
)
from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    RECEIPT_STATUS_ALREADY_TRIPPED,
    RECEIPT_STATUS_COMMITTED,
    RECEIPT_STATUS_IDEMPOTENT_REPLAY,
    AtomicRollbackCommand,
    CircuitRollbackReceipt,
)
from ortho_layer_breaker.core.exp_state_db import (
    ExpStateDatabase,
    InvalidTrafficPayloadError,
    LayerNotFoundError,
    StaleVersionConflictError,
)
from ortho_layer_breaker.exp_verdict_ledger.verdict_audit_store import (
    GENESIS_DIGEST,
    compute_audit_entry_digest,
)
from ortho_layer_breaker.layer_config_registry.contracts import BucketArmSpec
from ortho_layer_breaker.layer_config_registry.version_schedule_guard import (
    compute_layer_config_hash,
    row_to_layer_version,
)


def _row_to_receipt(row: sqlite3.Row, *, replayed: bool = False) -> CircuitRollbackReceipt:
    try:
        payload = json.loads(row["receipt_payload_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        payload = {}
    status = str(row["status"])
    return CircuitRollbackReceipt(
        receipt_id=str(row["receipt_id"]),
        idempotency_key=str(row["idempotency_key"]),
        window_id=str(row["window_id"]),
        layer_id=str(row["layer_id"]),
        status=status,
        committed=(status == RECEIPT_STATUS_COMMITTED),
        replayed=replayed or status == RECEIPT_STATUS_IDEMPOTENT_REPLAY,
        trip_id=str(row["trip_id"]),
        previous_version=int(row["previous_version"]),
        new_version=int(row["new_version"]),
        new_config_hash=str(row["new_config_hash"]),
        fallback_arm_id=str(row["fallback_arm_id"]),
        audit_entry_digest=str(row["audit_entry_digest"]),
        chi2_stat=float(row["chi2_stat"]),
        p_value=float(row["p_value"]),
        adjudication_digest=str(row["adjudication_digest"]),
        tripped_ts=int(row["tripped_ts"]),
        cooldown_until=int(row["cooldown_until"]),
        committed_ts=int(row["committed_ts"]),
        payload=payload if isinstance(payload, dict) else {},
    )


def make_idempotency_key(layer_id: str, window_id: str) -> str:
    """Stable window-scoped idempotency key for a monitoring-window rollback."""
    return f"window-rollback:{layer_id}:{window_id}"


class AtomicCircuitRollbackCoordinator:
    """Commit circuit rollbacks atomically across registry, state, audit, receipt."""

    def __init__(self, db: ExpStateDatabase) -> None:
        self._db = db

    # ------------------------------------------------------------------ reads
    def get_receipt(self, idempotency_key: str) -> CircuitRollbackReceipt | None:
        """Return a persisted rollback receipt for an idempotency key, if any."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM circuit_rollback_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return _row_to_receipt(row) if row is not None else None

    def list_receipts(self, layer_id: str | None = None, limit: int = 100) -> list[CircuitRollbackReceipt]:
        """List rollback receipts oldest-first, optionally filtered by layer."""
        bounded = max(1, min(int(limit), 5000))
        with self._db.read_connection() as conn:
            if layer_id:
                rows = conn.execute(
                    "SELECT * FROM circuit_rollback_receipts WHERE layer_id = ? "
                    "ORDER BY id ASC LIMIT ?",
                    (layer_id, bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM circuit_rollback_receipts ORDER BY id ASC LIMIT ?",
                    (bounded,),
                ).fetchall()
            return [_row_to_receipt(row) for row in rows]

    def count_receipts(self, layer_id: str | None = None) -> int:
        with self._db.read_connection() as conn:
            if layer_id:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM circuit_rollback_receipts WHERE layer_id = ?",
                    (layer_id,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM circuit_rollback_receipts").fetchone()
            return int(row["cnt"])

    # --------------------------------------------------------------- commits
    def commit_rollback(self, command: AtomicRollbackCommand) -> CircuitRollbackReceipt:
        """Atomically perform the full rollback; retry same key replays receipt."""
        command.validate()
        ts = command.evaluated_ts if command.evaluated_ts > 0 else int(time.time())

        # Fast path: identical window retry returns the original receipt.
        existing = self.get_receipt(command.idempotency_key)
        if existing is not None:
            return replace(existing, status=RECEIPT_STATUS_IDEMPOTENT_REPLAY, replayed=True)

        # A layer already in TRIPPED_FALLBACK must not accumulate parallel versions.
        with self._db.read_connection() as conn:
            state_row = conn.execute(
                "SELECT state, trip_count, cooldown_until, tripped_ts, active_fallback_arm "
                "FROM circuit_states WHERE layer_id = ?",
                (command.layer_id,),
            ).fetchone()
        if state_row is not None and str(state_row["state"]) == STATE_TRIPPED_FALLBACK:
            return self._already_tripped_receipt(command, ts, state_row)

        with self._db.transaction() as conn:
            # Re-check under the write lock to close the cross-thread race.
            dup = conn.execute(
                "SELECT * FROM circuit_rollback_receipts WHERE idempotency_key = ?",
                (command.idempotency_key,),
            ).fetchone()
            if dup is not None:
                return _row_to_receipt(dup, replayed=True)

            prev_cfg = self._load_target_version(conn, command)
            target_arm_id = command.fallback_arm_id or prev_cfg.fallback_arm_id
            matched_arm = next((a for a in prev_cfg.arms if a.arm_id == target_arm_id), None)
            if matched_arm is None:
                raise InvalidTrafficPayloadError(
                    f"fallback arm '{target_arm_id}' missing from layer '{command.layer_id}'",
                    {
                        "layer_id": command.layer_id,
                        "available_arms": [a.arm_id for a in prev_cfg.arms],
                    },
                )

            next_version = self._fetch_latest_version_number(conn, command.layer_id) + 1
            new_hash = compute_layer_config_hash(
                layer_id=prev_cfg.layer_id,
                version=next_version,
                layer_salt=prev_cfg.layer_salt,
                effective_from=prev_cfg.effective_from,
                effective_to=prev_cfg.effective_to,
                fallback_arm_id=target_arm_id,
                arms=(
                    BucketArmSpec(
                        arm_id=matched_arm.arm_id,
                        arm_role="fallback",
                        log_weight=0.0,
                        target_ratio=1.0,
                        params=dict(matched_arm.params),
                    ),
                ),
                targeting=prev_cfg.targeting,
                circuit_tripped=True,
            )

            trip_id = (
                f"crosswin:{command.window_id or command.idempotency_key}:"
                f"{command.layer_id}:v{prev_cfg.version}->v{next_version}:{ts}"
            )
            trigger_reason = command.trigger_reason or command.reason or "cross-version SRM adjudication trip"

            # 1) Layer version swap (old config retained as a ROLLED_BACK row).
            conn.execute(
                "UPDATE layer_versions SET status = 'ROLLED_BACK' "
                "WHERE layer_id = ? AND version = ?",
                (command.layer_id, prev_cfg.version),
            )
            conn.execute(
                """
                INSERT INTO layer_versions (
                    layer_id, layer_name, layer_salt, version, effective_from, effective_to,
                    fallback_arm_id, arms_json, targeting_json, config_hash, status,
                    circuit_tripped, rollback_source_version, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 1, ?, ?)
                """,
                (
                    prev_cfg.layer_id,
                    prev_cfg.layer_name,
                    prev_cfg.layer_salt,
                    next_version,
                    prev_cfg.effective_from,
                    prev_cfg.effective_to,
                    target_arm_id,
                    json.dumps(
                        [
                            BucketArmSpec(
                                arm_id=matched_arm.arm_id,
                                arm_role="fallback",
                                log_weight=0.0,
                                target_ratio=1.0,
                                params=dict(matched_arm.params),
                            ).to_dict()
                        ],
                        ensure_ascii=False,
                    ),
                    json.dumps(prev_cfg.targeting, ensure_ascii=False),
                    new_hash,
                    prev_cfg.version,
                    ts,
                ),
            )

            # 2) Circuit state machine upsert in the same transaction.
            cooldown_until = ts + max(0, int(command.cooldown_seconds))
            state_existing = conn.execute(
                "SELECT trip_count, consecutive_breaches FROM circuit_states WHERE layer_id = ?",
                (command.layer_id,),
            ).fetchone()
            prev_trips = int(state_existing["trip_count"]) if state_existing is not None else 0
            breaches = int(state_existing["consecutive_breaches"]) if state_existing is not None else 0
            conn.execute(
                """
                INSERT INTO circuit_states (
                    layer_id, state, consecutive_breaches, last_chi2, last_p_value,
                    tripped_ts, cooldown_until, active_fallback_arm, trip_reason,
                    trip_count, updated_ts
                ) VALUES (?, 'TRIPPED_FALLBACK', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(layer_id) DO UPDATE SET
                    state = 'TRIPPED_FALLBACK',
                    consecutive_breaches = excluded.consecutive_breaches,
                    last_chi2 = excluded.last_chi2,
                    last_p_value = excluded.last_p_value,
                    tripped_ts = excluded.tripped_ts,
                    cooldown_until = excluded.cooldown_until,
                    active_fallback_arm = excluded.active_fallback_arm,
                    trip_reason = excluded.trip_reason,
                    trip_count = excluded.trip_count,
                    updated_ts = excluded.updated_ts
                """,
                (
                    command.layer_id,
                    max(1, breaches + 1),
                    float(command.chi2_stat),
                    float(command.p_value),
                    ts,
                    cooldown_until,
                    target_arm_id,
                    trigger_reason,
                    prev_trips + 1,
                    ts,
                ),
            )

            # 3) Hash-chained audit entry, chained to the last committed digest.
            last_audit = conn.execute(
                "SELECT entry_digest FROM circuit_audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_digest = str(last_audit["entry_digest"]) if last_audit is not None else GENESIS_DIGEST
            entry_digest = compute_audit_entry_digest(
                prev_digest=prev_digest,
                trip_id=trip_id,
                layer_id=command.layer_id,
                action="TRIP_FALLBACK",
                prev_version=prev_cfg.version,
                new_version=next_version,
                fallback_arm_id=target_arm_id,
                chi2_stat=command.chi2_stat,
                p_value=command.p_value,
                trigger_reason=trigger_reason,
                created_ts=ts,
            )
            conn.execute(
                """
                INSERT INTO circuit_audit_log (
                    trip_id, layer_id, action, prev_version, new_version,
                    fallback_arm_id, chi2_stat, p_value, trigger_reason,
                    prev_digest, entry_digest, created_ts
                ) VALUES (?, ?, 'TRIP_FALLBACK', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trip_id,
                    command.layer_id,
                    prev_cfg.version,
                    next_version,
                    target_arm_id,
                    float(command.chi2_stat),
                    float(command.p_value),
                    trigger_reason,
                    prev_digest,
                    entry_digest,
                    ts,
                ),
            )

            # 4) Receipt tying the window adjudication to every committed table row.
            receipt_id = "rcpt_" + hashlib.sha256(
                f"{command.idempotency_key}|{trip_id}".encode("utf-8")
            ).hexdigest()[:24]
            receipt_payload = {
                "window_id": command.window_id,
                "reason": command.reason,
                "trigger_reason": trigger_reason,
                "context": command.context,
            }
            conn.execute(
                """
                INSERT INTO circuit_rollback_receipts (
                    receipt_id, idempotency_key, window_id, layer_id, status, trip_id,
                    previous_version, new_version, new_config_hash, fallback_arm_id,
                    audit_entry_digest, chi2_stat, p_value, adjudication_digest,
                    receipt_payload_json, tripped_ts, cooldown_until, committed_ts, created_ts
                ) VALUES (?, ?, ?, ?, 'COMMITTED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    command.idempotency_key,
                    command.window_id,
                    command.layer_id,
                    trip_id,
                    prev_cfg.version,
                    next_version,
                    new_hash,
                    target_arm_id,
                    entry_digest,
                    float(command.chi2_stat),
                    float(command.p_value),
                    command.adjudication_digest,
                    json.dumps(receipt_payload, ensure_ascii=False, sort_keys=True),
                    ts,
                    cooldown_until,
                    ts,
                    ts,
                ),
            )

            # Test/operations seam: a hook raising here forces the whole tx to roll
            # back, proving the old config is retained on rollback failure.
            if command.failure_hook is not None:
                command.failure_hook(conn)

            receipt_row = conn.execute(
                "SELECT * FROM circuit_rollback_receipts WHERE idempotency_key = ?",
                (command.idempotency_key,),
            ).fetchone()
            return _row_to_receipt(receipt_row)

    # --------------------------------------------------------------- helpers
    def _load_target_version(self, conn: sqlite3.Connection, command: AtomicRollbackCommand):
        if command.target_version is not None:
            row = conn.execute(
                "SELECT * FROM layer_versions WHERE layer_id = ? AND version = ?",
                (command.layer_id, int(command.target_version)),
            ).fetchone()
            if row is None:
                raise LayerNotFoundError(
                    f"pinned version {command.target_version} not found for layer '{command.layer_id}'",
                    {
                        "layer_id": command.layer_id,
                        "target_version": command.target_version,
                    },
                )
            return row_to_layer_version(row)
        row = conn.execute(
            """
            SELECT * FROM layer_versions
            WHERE layer_id = ? AND status = 'ACTIVE'
            ORDER BY version DESC LIMIT 1
            """,
            (command.layer_id,),
        ).fetchone()
        if row is None:
            raise LayerNotFoundError(
                f"no active layer found for rollback: '{command.layer_id}'",
                {"layer_id": command.layer_id},
            )
        return row_to_layer_version(row)

    @staticmethod
    def _fetch_latest_version_number(conn: sqlite3.Connection, layer_id: str) -> int:
        row = conn.execute(
            "SELECT MAX(version) AS max_ver FROM layer_versions WHERE layer_id = ?",
            (layer_id,),
        ).fetchone()
        if row is None or row["max_ver"] is None:
            return 0
        return int(row["max_ver"])

    def _already_tripped_receipt(
        self,
        command: AtomicRollbackCommand,
        ts: int,
        state_row: sqlite3.Row,
    ) -> CircuitRollbackReceipt:
        """Build a non-committing receipt when the layer is already tripped."""
        with self._db.read_connection() as conn:
            active_row = conn.execute(
                """
                SELECT * FROM layer_versions
                WHERE layer_id = ? AND circuit_tripped = 1
                ORDER BY version DESC LIMIT 1
                """,
                (command.layer_id,),
            ).fetchone()
        prev_version = int(active_row["rollback_source_version"]) if active_row is not None and active_row["rollback_source_version"] is not None else 0
        new_version = int(active_row["version"]) if active_row is not None else 0
        new_hash = str(active_row["config_hash"]) if active_row is not None else ""
        fallback_arm = str(state_row["active_fallback_arm"] or (active_row["fallback_arm_id"] if active_row is not None else ""))
        audit_row = None
        with self._db.read_connection() as conn:
            audit_row = conn.execute(
                "SELECT entry_digest, trip_id FROM circuit_audit_log "
                "WHERE layer_id = ? AND action = 'TRIP_FALLBACK' ORDER BY id DESC LIMIT 1",
                (command.layer_id,),
            ).fetchone()
        return CircuitRollbackReceipt(
            receipt_id="",
            idempotency_key=command.idempotency_key,
            window_id=command.window_id,
            layer_id=command.layer_id,
            status=RECEIPT_STATUS_ALREADY_TRIPPED,
            committed=False,
            replayed=False,
            trip_id=str(audit_row["trip_id"]) if audit_row is not None else "",
            previous_version=prev_version,
            new_version=new_version,
            new_config_hash=new_hash,
            fallback_arm_id=fallback_arm,
            audit_entry_digest=str(audit_row["entry_digest"]) if audit_row is not None else "",
            chi2_stat=float(command.chi2_stat),
            p_value=float(command.p_value),
            adjudication_digest=command.adjudication_digest,
            tripped_ts=int(state_row["tripped_ts"] or ts),
            cooldown_until=int(state_row["cooldown_until"] or 0),
            committed_ts=ts,
            payload={"context": command.context, "reason": command.reason},
        )
