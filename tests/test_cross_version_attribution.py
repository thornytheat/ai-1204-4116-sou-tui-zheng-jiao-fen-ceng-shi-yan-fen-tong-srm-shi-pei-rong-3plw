"""Tests for cross-version attribution adjudication and atomic idempotent rollback.

Covers the task requirements:
- mid-window weight update with sample-distribution shift: adjusted caliber
  rules out the version-change false trip while the naive current-ratio caliber
  is proven to alarm;
- real routing defect in the new version is detected with pooled sensitivity
  and produces an evidence-backed circuit receipt;
- future scheduled versions never preempt the layer under inspection;
- cutover boundary guard yields HOLD without a segment corroboration and TRIP
  when the current version segment independently confirms;
- rollback failure rolls back every table and retains the old config;
- circuit rollback is atomically persisted across layer_versions /
  circuit_states / circuit_audit_log / circuit_rollback_receipts and same-window
  retries are idempotent.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ortho_layer_breaker.api import ExpBreakerRuntime, dispatch_exp_api
from ortho_layer_breaker.cli import run_cross_version_scenario
from ortho_layer_breaker.circuit_rollback_switch.atomic_rollback import (
    AtomicCircuitRollbackCoordinator,
    make_idempotency_key,
)
from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    RECEIPT_STATUS_ALREADY_TRIPPED,
    RECEIPT_STATUS_COMMITTED,
    RECEIPT_STATUS_IDEMPOTENT_REPLAY,
    AtomicRollbackCommand,
)
from ortho_layer_breaker.core.exp_state_db import ExpStateDatabase
from ortho_layer_breaker.cross_version_attribution.contracts import (
    CALIBER_SEGMENT_ADJUSTED_POOLED,
    CALIBER_SLIDING_NAIVE_CURRENT,
    CALIBER_VERSION_SEGMENTED,
    DECISION_HOLD,
    DECISION_NO_ANOMALY,
    DECISION_TRIP,
    CrossVersionAdjudicationPolicy,
    CrossVersionWindowRequest,
    WindowExposure,
)
from ortho_layer_breaker.cross_version_attribution.service import (
    CrossVersionAttributionService,
)
from ortho_layer_breaker.exp_verdict_ledger.service import ExpVerdictLedgerService
from ortho_layer_breaker.layer_config_registry.contracts import (
    BucketArmSpec,
    PublishLayerCommand,
)
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "configs" / "ortho_layers.json"
FIXTURE_PATH = PROJECT_ROOT / "sample_data" / "cross_version_shift_window.json"


def _publish_two_ratio_versions(
    registry: LayerConfigRegistryService,
    layer_id: str = "cross_shift_layer",
    *,
    first_window=(1740000000, 1740001800),
    second_window=(1740001800, 1740007200),
    first_ratios=(0.5, 0.5),
    second_ratios=(0.7, 0.3),
    arms=("ctrl_a", "treat_b"),
    salt: str = "cross-shift-salt-2026-a1",
) -> None:
    registry.publish_layer(
        PublishLayerCommand(
            layer_id=layer_id,
            layer_name="Cross Shift Layer",
            layer_salt=salt,
            expected_version=0,
            effective_from=first_window[0],
            effective_to=first_window[1],
            fallback_arm_id=arms[0],
            arms=(
                BucketArmSpec(arms[0], "control", 0.0, first_ratios[0]),
                BucketArmSpec(arms[1], "treatment", 0.0, first_ratios[1]),
            ),
            publish_ts=first_window[0] - 1000,
        )
    )
    registry.publish_layer(
        PublishLayerCommand(
            layer_id=layer_id,
            layer_name="Cross Shift Layer",
            layer_salt=salt,
            expected_version=1,
            effective_from=second_window[0],
            effective_to=second_window[1],
            fallback_arm_id=arms[0],
            arms=(
                BucketArmSpec(arms[0], "control", -0.35667494, second_ratios[0]),
                BucketArmSpec(arms[1], "treatment", -1.2039728, second_ratios[1]),
            ),
            publish_ts=second_window[0] - 100,
        )
    )


def _shift_request(
    window_id: str = "win-shift",
    *,
    v1_counts=(5000, 5000),
    v2_counts=(7000, 3000),
    window=(1740000000, 1740003600),
    policy: CrossVersionAdjudicationPolicy | None = None,
    auto_trip: bool = True,
) -> CrossVersionWindowRequest:
    return CrossVersionWindowRequest(
        layer_id="cross_shift_layer",
        window_id=window_id,
        window_start=window[0],
        window_end=window[1],
        auto_trip=auto_trip,
        policy=policy or CrossVersionAdjudicationPolicy(),
        exposures=(
            WindowExposure("ctrl_a", 1740000900, v1_counts[0], 1),
            WindowExposure("treat_b", 1740000900, v1_counts[1], 1),
            WindowExposure("ctrl_a", 1740002700, v2_counts[0], 2),
            WindowExposure("treat_b", 1740002700, v2_counts[1], 2),
        ),
    )


class CrossVersionAdjudicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = ExpStateDatabase(Path(self._tmp.name) / "cross.sqlite3")
        self.registry = LayerConfigRegistryService(self.db)
        self.ledger = ExpVerdictLedgerService(self.db)
        self.monitor = CrossVersionAttributionService(self.db, self.registry)
        _publish_two_ratio_versions(self.registry)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------ requirement 1
    def test_pure_ratio_shift_is_ruled_healthy_by_adjusted_caliber(self) -> None:
        result = self.monitor.evaluate_window(_shift_request("win-shift-only"))
        adj = result.adjudication

        self.assertEqual(adj.decision, DECISION_NO_ANOMALY)
        self.assertFalse(adj.trip_recommended)
        self.assertIsNone(result.receipt)
        self.assertEqual(adj.chosen_caliber, CALIBER_SEGMENT_ADJUSTED_POOLED)
        self.assertEqual(adj.inspected_version, 2)
        self.assertFalse(adj.boundary_risk)

        # The adjusted caliber absorbs the配比 change exactly.
        self.assertEqual(adj.adjusted_pooled_report.status, "HEALTHY")
        self.assertAlmostEqual(adj.adjusted_pooled_report.chi2_stat, 0.0, places=6)
        self.assertAlmostEqual(adj.adjusted_pooled_report.p_value, 1.0, places=6)

        # The naive mixed caliber against the current 70/30 ratio would have
        # screamed SRM — the concrete false-trip artifact the ruling rejects.
        naive = adj.naive_current_pooled_report
        self.assertIsNotNone(naive)
        self.assertTrue(naive.srm_detected)
        self.assertEqual(naive.status, "SRM_DETECTED")
        self.assertLess(naive.p_value, 1e-100)

        codes = adj.basis_codes
        self.assertIn("NAIVE_CURRENT_RATIO_WOULD_FALSE_TRIP", codes)
        self.assertIn("RATIO_SHIFT_EXPLAINED_BY_VERSION_MIX", codes)
        self.assertTrue(adj.adjudication_digest)

        # No rollback side effects whatsoever.
        self.assertEqual(self.registry.get_version_history("cross_shift_layer")[-1].version, 2)
        self.assertEqual(self.monitor.rollback_coordinator.count_receipts("cross_shift_layer"), 0)

    def test_version_segmented_caliber_sees_each_version_healthy(self) -> None:
        adj = self.monitor.adjudicate(_shift_request("win-segmented"))
        by_version = {seg.version: seg for seg in adj.segments}
        self.assertEqual(set(by_version), {1, 2})
        self.assertEqual(by_version[1].report.status, "HEALTHY")
        self.assertEqual(by_version[2].report.status, "HEALTHY")
        self.assertEqual(by_version[1].counts, {"ctrl_a": 5000, "treat_b": 5000})
        self.assertEqual(by_version[2].counts, {"ctrl_a": 7000, "treat_b": 3000})
        # Blended expected shares are the actual-traffic折算 0.6/0.4.
        self.assertAlmostEqual(by_version[2].expected_ratios["ctrl_a"], 0.7, places=6)
        blended = adj.adjusted_pooled_report.arm_deviations
        ratio_by_arm = {d.arm_id: d.expected_ratio for d in blended}
        self.assertAlmostEqual(ratio_by_arm["ctrl_a"], 0.6, places=5)
        self.assertAlmostEqual(ratio_by_arm["treat_b"], 0.4, places=5)

    # ------------------------------------------------------------ requirement 2
    def test_real_new_version_defect_trips_with_atomic_receipt_and_replay_idempotent(
        self,
    ) -> None:
        request = _shift_request("win-defect", v2_counts=(7800, 2200))
        first = self.monitor.evaluate_window(request)
        self.assertEqual(first.adjudication.decision, DECISION_TRIP)
        self.assertTrue(first.enforced)
        receipt = first.receipt
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.status, RECEIPT_STATUS_COMMITTED)
        self.assertFalse(receipt.replayed)
        self.assertEqual(receipt.previous_version, 2)
        self.assertEqual(receipt.new_version, 3)
        self.assertEqual(receipt.fallback_arm_id, "ctrl_a")
        self.assertEqual(
            receipt.idempotency_key,
            "window-rollback:cross_shift_layer:win-defect",
        )
        self.assertEqual(receipt.adjudication_digest, first.adjudication.adjudication_digest)
        self.assertTrue(receipt.audit_entry_digest)

        # Cross-table atomic state is all visible and consistent.
        active = self.registry.require_active_layer("cross_shift_layer")
        self.assertEqual(active.version, 3)
        self.assertTrue(active.circuit_tripped)
        self.assertEqual(active.rollback_source_version, 2)
        self.assertEqual(tuple(a.arm_id for a in active.arms), ("ctrl_a",))
        old_v2 = next(
            v for v in self.registry.get_version_history("cross_shift_layer") if v.version == 2
        )
        self.assertEqual(old_v2.status, "ROLLED_BACK")

        from ortho_layer_breaker.circuit_rollback_switch.breaker_state_machine import (
            BreakerStateMachine,
        )

        snap = BreakerStateMachine(self.db).get_state("cross_shift_layer")
        self.assertEqual(snap.state, "TRIPPED_FALLBACK")
        self.assertEqual(snap.active_fallback_arm, "ctrl_a")
        self.assertEqual(snap.trip_count, 1)

        audits = self.ledger.query_circuit_audits(layer_id="cross_shift_layer")
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0].trip_id, receipt.trip_id)
        chain_ok, count = self.ledger.verify_chain()
        self.assertTrue(chain_ok)
        self.assertEqual(count, 1)
        self.assertEqual(self.monitor.rollback_coordinator.count_receipts("cross_shift_layer"), 1)

        # Same-window retry: same key -> original receipt replay, zero new rows.
        retry = self.monitor.evaluate_window(request)
        self.assertEqual(retry.adjudication.decision, DECISION_TRIP)
        self.assertIsNotNone(retry.receipt)
        self.assertEqual(retry.receipt.status, RECEIPT_STATUS_IDEMPOTENT_REPLAY)
        self.assertTrue(retry.receipt.replayed)
        self.assertEqual(retry.receipt.receipt_id, receipt.receipt_id)
        self.assertEqual(retry.receipt.new_version, 3)
        self.assertEqual(
            len(self.registry.get_version_history("cross_shift_layer")), 3
        )
        self.assertEqual(len(self.ledger.query_circuit_audits(layer_id="cross_shift_layer")), 1)
        self.assertEqual(
            self.monitor.rollback_coordinator.count_receipts("cross_shift_layer"), 1
        )
        chain_ok, _ = self.ledger.verify_chain()
        self.assertTrue(chain_ok)

        # Direct coordinator retry with the explicit key behaves identically.
        direct = self.monitor.rollback_coordinator.commit_rollback(
            AtomicRollbackCommand(
                idempotency_key=make_idempotency_key("cross_shift_layer", "win-defect"),
                layer_id="cross_shift_layer",
                window_id="win-defect",
                target_version=2,
            )
        )
        self.assertEqual(direct.status, RECEIPT_STATUS_IDEMPOTENT_REPLAY)
        self.assertEqual(direct.receipt_id, receipt.receipt_id)

    # ------------------------------------------------------------ requirement 3
    def test_rollback_failure_rolls_back_all_tables_and_retains_old_config(self) -> None:
        def _boom(_conn) -> None:
            raise RuntimeError("injected disk failure")

        coordinator = AtomicCircuitRollbackCoordinator(self.db)
        command = AtomicRollbackCommand(
            idempotency_key="key-fail-001",
            layer_id="cross_shift_layer",
            window_id="win-fail",
            reason="injected failure",
            target_version=2,
            evaluated_ts=1740003600,
            failure_hook=_boom,
        )
        with self.assertRaisesRegex(RuntimeError, "injected disk failure"):
            coordinator.commit_rollback(command)

        # Old version config is untouched and still ACTIVE.
        history = self.registry.get_version_history("cross_shift_layer")
        self.assertEqual([v.version for v in history], [1, 2])
        v2 = history[-1]
        self.assertEqual(v2.version, 2)
        self.assertEqual(v2.status, "ACTIVE")
        self.assertFalse(v2.circuit_tripped)

        # No partial cross-table rows survive the rolled-back transaction.
        self.assertEqual(
            self.ledger.query_circuit_audits(layer_id="cross_shift_layer"), []
        )
        self.assertEqual(coordinator.count_receipts("cross_shift_layer"), 0)
        from ortho_layer_breaker.circuit_rollback_switch.breaker_state_machine import (
            BreakerStateMachine,
        )

        self.assertEqual(
            BreakerStateMachine(self.db).get_state("cross_shift_layer").state,
            "CLOSED",
        )

        # The database remains usable: a subsequent committed rollback on a new
        # key succeeds and produces exactly one coherent receipt.
        ok = coordinator.commit_rollback(
            AtomicRollbackCommand(
                idempotency_key="key-ok-002",
                layer_id="cross_shift_layer",
                window_id="win-ok",
                target_version=2,
                evaluated_ts=1740003700,
            )
        )
        self.assertEqual(ok.status, RECEIPT_STATUS_COMMITTED)
        self.assertEqual(ok.new_version, 3)
        self.assertEqual(coordinator.count_receipts("cross_shift_layer"), 1)
        self.assertTrue(self.ledger.verify_chain()[0])

    def test_invalid_fallback_arm_fails_before_any_commit(self) -> None:
        coordinator = AtomicCircuitRollbackCoordinator(self.db)
        with self.assertRaises(Exception):
            coordinator.commit_rollback(
                AtomicRollbackCommand(
                    idempotency_key="key-bad-arm",
                    layer_id="cross_shift_layer",
                    fallback_arm_id="missing_arm",
                    target_version=2,
                )
            )
        self.assertEqual(coordinator.count_receipts("cross_shift_layer"), 0)
        self.assertEqual(
            [v.version for v in self.registry.get_version_history("cross_shift_layer")],
            [1, 2],
        )

    def test_already_tripped_layer_returns_non_committing_receipt(self) -> None:
        request = _shift_request("win-trip-first", v2_counts=(7800, 2200))
        first = self.monitor.evaluate_window(request)
        self.assertEqual(first.receipt.status, RECEIPT_STATUS_COMMITTED)

        # A different window later finds the layer already TRIPPED; the
        # coordinator must not mint a parallel fallback version.
        coordinator = self.monitor.rollback_coordinator
        outcome = coordinator.commit_rollback(
            AtomicRollbackCommand(
                idempotency_key="window-rollback:cross_shift_layer:win-later",
                layer_id="cross_shift_layer",
                window_id="win-later",
                target_version=3,
            )
        )
        self.assertEqual(outcome.status, RECEIPT_STATUS_ALREADY_TRIPPED)
        self.assertFalse(outcome.committed)
        self.assertEqual(
            [v.version for v in self.registry.get_version_history("cross_shift_layer")],
            [1, 2, 3],
        )

    # ------------------------------------------------------------ requirement 4
    def test_future_scheduled_version_does_not_preempt_current_inspection(self) -> None:
        layer_id = "future_sched_layer"
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id=layer_id,
                layer_name="Future Layer",
                layer_salt="future-salt",
                expected_version=0,
                effective_from=1740000000,
                effective_to=1740003600,
                fallback_arm_id="ctrl_f",
                arms=(
                    BucketArmSpec("ctrl_f", "control", 0.0, 0.5),
                    BucketArmSpec("treat_f", "treatment", 0.0, 0.5),
                ),
            )
        )
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id=layer_id,
                layer_name="Future Layer",
                layer_salt="future-salt",
                expected_version=1,
                effective_from=1740003600,
                effective_to=1740010800,
                fallback_arm_id="ctrl_f",
                arms=(
                    BucketArmSpec("ctrl_f", "control", 2.1972246, 0.9),
                    BucketArmSpec("treat_f", "treatment", -2.1972246, 0.1),
                ),
                publish_ts=1740003000,
            )
        )

        # Without a timestamp the registry's latest ACTIVE row is the future
        # version — exactly the trap the monitor entry must avoid.
        self.assertEqual(self.registry.get_active_layer(layer_id).version, 2)
        self.assertEqual(
            self.registry.get_active_layer(layer_id, now_ts=1740002000).version, 1
        )

        request = CrossVersionWindowRequest(
            layer_id=layer_id,
            window_id="win-future",
            window_start=1740000000,
            window_end=1740003600,
            exposures=(
                WindowExposure("ctrl_f", 1740002000, 1000, 1),
                WindowExposure("treat_f", 1740002000, 1000, 1),
            ),
        )
        adj = self.monitor.adjudicate(request)
        self.assertEqual(adj.inspected_version, 1)
        self.assertEqual([item.version for item in adj.future_versions_excluded], [2])
        self.assertEqual([seg.version for seg in adj.segments], [1])
        self.assertEqual(adj.decision, DECISION_NO_ANOMALY)
        # Naive current caliber here is the inspected v1 ratio (50/50), healthy.
        self.assertEqual(adj.naive_current_pooled_report.status, "HEALTHY")
        self.assertIn("FUTURE_SCHEDULED_VERSION_EXCLUDED", adj.basis_codes)

    # ------------------------------------------------------------ requirement 5
    def _boundary_layer(self) -> None:
        layer_id = "boundary_hold_layer"
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id=layer_id,
                layer_name="Boundary Layer",
                layer_salt="boundary-salt",
                expected_version=0,
                effective_from=1740000000,
                effective_to=1740003880,
                fallback_arm_id="ctrl_h",
                arms=(
                    BucketArmSpec("ctrl_h", "control", 0.0, 0.5),
                    BucketArmSpec("treat_h", "treatment", 0.0, 0.5),
                ),
            )
        )
        self.registry.publish_layer(
            PublishLayerCommand(
                layer_id=layer_id,
                layer_name="Boundary Layer",
                layer_salt="boundary-salt",
                expected_version=1,
                effective_from=1740003880,
                effective_to=1740009000,
                fallback_arm_id="ctrl_h",
                arms=(
                    BucketArmSpec("ctrl_h", "control", 0.0, 0.5),
                    BucketArmSpec("treat_h", "treatment", 0.0, 0.5),
                ),
            )
        )

    def _boundary_request(self, window_id: str, delta: int) -> CrossVersionWindowRequest:
        return CrossVersionWindowRequest(
            layer_id="boundary_hold_layer",
            window_id=window_id,
            window_start=1740000000,
            window_end=1740004000,
            exposures=(
                WindowExposure("ctrl_h", 1740001900, 2000 + delta, 1),
                WindowExposure("treat_h", 1740001900, 2000 - delta, 1),
                WindowExposure("ctrl_h", 1740003940, 2000 + delta, 2),
                WindowExposure("treat_h", 1740003940, 2000 - delta, 2),
            ),
        )

    def test_boundary_hold_when_pooled_signal_lacks_segment_confirmation(self) -> None:
        self._boundary_layer()
        result = self.monitor.evaluate_window(self._boundary_request("win-boundary-hold", 90))
        adj = result.adjudication
        self.assertTrue(adj.boundary_risk)
        self.assertIn("CUTOVER_NEAR_WINDOW_EDGE", adj.boundary_reasons)
        # Pooled adjusted detects the consistent mild shift (sensitivity)...
        self.assertTrue(adj.adjusted_pooled_report.srm_detected)
        # ...but each version segment alone stays under alpha (p ~= 0.0044).
        current = next(seg for seg in adj.segments if seg.is_inspected_current)
        self.assertFalse(current.report.srm_detected)
        self.assertEqual(adj.decision, DECISION_HOLD)
        self.assertFalse(adj.trip_recommended)
        self.assertIsNone(result.receipt)
        self.assertEqual(adj.chosen_caliber, CALIBER_VERSION_SEGMENTED)
        self.assertIn("BOUNDARY_RISK_REQUIRES_SEGMENT_CONFIRMATION", adj.basis_codes)
        self.assertEqual(
            self.monitor.rollback_coordinator.count_receipts("boundary_hold_layer"), 0
        )

    def test_boundary_trip_when_current_segment_independently_confirms(self) -> None:
        self._boundary_layer()
        result = self.monitor.evaluate_window(self._boundary_request("win-boundary-confirm", 150))
        adj = result.adjudication
        self.assertTrue(adj.boundary_risk)
        current = next(seg for seg in adj.segments if seg.is_inspected_current)
        self.assertTrue(current.report.srm_detected)
        self.assertEqual(adj.decision, DECISION_TRIP)
        self.assertEqual(adj.chosen_caliber, CALIBER_VERSION_SEGMENTED)
        self.assertIn("BOUNDARY_GATE_SEGMENT_CORROBORATED", adj.basis_codes)
        self.assertIsNotNone(result.receipt)
        self.assertEqual(result.receipt.status, RECEIPT_STATUS_COMMITTED)
        self.assertEqual(result.receipt.previous_version, 2)
        self.assertEqual(result.receipt.new_version, 3)

    def test_critical_zero_exposure_in_stable_segment_trips_even_if_pooled_diluted(self) -> None:
        # v1 is a large exact 50/50 segment; v2 (70/30) has 200 exposures all
        # on ctrl_a -> CRITICAL_ZERO_EXPOSURE in the current segment, while the
        # segment-adjusted pooled statistic stays below alpha after dilution.
        request = CrossVersionWindowRequest(
            layer_id="cross_shift_layer",
            window_id="win-critical-seg",
            window_start=1740000000,
            window_end=1740003600,
            exposures=(
                WindowExposure("ctrl_a", 1740000900, 900, 1),
                WindowExposure("treat_b", 1740000900, 900, 1),
                # v2 has traffic only on ctrl_a; treat_b is absent -> observed 0.
                WindowExposure("ctrl_a", 1740002700, 200, 2),
            ),
        )
        adj = self.monitor.adjudicate(request)
        current = next(seg for seg in adj.segments if seg.is_inspected_current)
        self.assertEqual(current.report.status, "CRITICAL_ZERO_EXPOSURE")
        self.assertFalse(adj.adjusted_pooled_report.srm_detected)
        self.assertFalse(adj.boundary_risk)  # cutover mid-window; v2 share 0.1
        result = self.monitor.evaluate_window(request)
        self.assertEqual(result.adjudication.decision, DECISION_TRIP)
        self.assertEqual(result.adjudication.chosen_caliber, CALIBER_VERSION_SEGMENTED)
        self.assertIn("CRITICAL_SEGMENT_CONFIRMS", result.adjudication.basis_codes)
        self.assertIsNotNone(result.receipt)
        self.assertEqual(result.receipt.new_version, 3)
        # Receipt statistics come from the governing critical segment report.
        self.assertEqual(result.receipt.p_value, current.report.p_value)

    def test_disabling_boundary_gate_uses_pooled_caliber_for_clean_geometry(self) -> None:
        # Same mild data but with the gate disabled: adjusted pooled governs.
        self._boundary_layer()
        policy = CrossVersionAdjudicationPolicy(enable_boundary_gate=False)
        request = CrossVersionWindowRequest(
            layer_id="boundary_hold_layer",
            window_id="win-gate-off",
            window_start=1740000000,
            window_end=1740004000,
            policy=policy,
            exposures=(
                WindowExposure("ctrl_h", 1740001900, 2090, 1),
                WindowExposure("treat_h", 1740001900, 1910, 1),
                WindowExposure("ctrl_h", 1740003940, 2090, 2),
                WindowExposure("treat_h", 1740003940, 1910, 2),
            ),
        )
        result = self.monitor.evaluate_window(request)
        self.assertEqual(result.adjudication.decision, DECISION_TRIP)
        self.assertEqual(
            result.adjudication.chosen_caliber, CALIBER_SEGMENT_ADJUSTED_POOLED
        )

    # ------------------------------------------------------------ window rules
    def test_half_open_window_excludes_exact_endpoint_and_counts_outside(self) -> None:
        request = CrossVersionWindowRequest(
            layer_id="cross_shift_layer",
            window_id="win-edge",
            window_start=1740000000,
            window_end=1740001800,  # exactly the v1 effective_to / v2 from
            exposures=(
                WindowExposure("ctrl_a", 1740001799, 1000, 1),
                WindowExposure("treat_b", 1740001799, 1000, 1),
                WindowExposure("ctrl_a", 1740001800, 5000, 2),  # exact end excluded
                WindowExposure("treat_b", 1740001800, 5000, 2),
            ),
            auto_trip=False,
        )
        adj = self.monitor.adjudicate(request)
        self.assertEqual(adj.outside_window_count, 10000)
        self.assertEqual(adj.total_exposures, 2000)
        # Only v1 intersects [start,end); v2 starts exactly at end -> future exclusion.
        self.assertEqual([seg.version for seg in adj.segments], [1])
        self.assertEqual([item.version for item in adj.future_versions_excluded], [2])

    def test_unknown_explicit_tag_falls_back_to_timeline_and_is_counted(self) -> None:
        request = CrossVersionWindowRequest(
            layer_id="cross_shift_layer",
            window_id="win-bad-tag",
            window_start=1740000000,
            window_end=1740003600,
            exposures=(
                WindowExposure("ctrl_a", 1740000900, 1000, 99),  # unknown version
                WindowExposure("treat_b", 1740000900, 1000, 99),
            ),
            auto_trip=False,
        )
        adj = self.monitor.adjudicate(request)
        self.assertEqual(adj.version_tag_mismatch_count, 2000)
        self.assertEqual(adj.unattributed_count, 0)  # timeline resolves to v1
        self.assertEqual(adj.segments[0].counts["ctrl_a"], 1000)


class CrossVersionApiAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "api_cross.sqlite3"
        self.runtime = ExpBreakerRuntime(db_path=self.db_path, config_path=CONFIG_PATH)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_layer(self, payload: dict) -> None:
        status, body = dispatch_exp_api(
            self.runtime, "POST", "/api/layers/publish",
            json.dumps(payload).encode("utf-8"),
        )
        self.assertEqual(status, 201, body)

    def test_api_cross_version_endpoint_trip_replay_and_receipt_query(self) -> None:
        self._publish_layer({
            "layer_id": "api_xv_layer", "layer_name": "API XV", "layer_salt": "api-xv",
            "expected_version": 0, "effective_from": 1740000000, "effective_to": 1740001800,
            "fallback_arm_id": "ctrl",
            "arms": [
                {"arm_id": "ctrl", "arm_role": "control", "target_ratio": 0.5},
                {"arm_id": "treat", "arm_role": "treatment", "target_ratio": 0.5},
            ],
        })
        self._publish_layer({
            "layer_id": "api_xv_layer", "layer_name": "API XV", "layer_salt": "api-xv",
            "expected_version": 1, "effective_from": 1740001800, "effective_to": 1740007200,
            "fallback_arm_id": "ctrl",
            "arms": [
                {"arm_id": "ctrl", "arm_role": "control", "target_ratio": 0.7},
                {"arm_id": "treat", "arm_role": "treatment", "target_ratio": 0.3},
            ],
        })

        shift_payload = {
            "layer_id": "api_xv_layer", "window_id": "api-win-shift",
            "window_start": 1740000000, "window_end": 1740003600,
            "exposures": [
                {"arm_id": "ctrl", "expose_ts": 1740000900, "count": 5000, "config_version": 1},
                {"arm_id": "treat", "expose_ts": 1740000900, "count": 5000, "config_version": 1},
                {"arm_id": "ctrl", "expose_ts": 1740002700, "count": 7000, "config_version": 2},
                {"arm_id": "treat", "expose_ts": 1740002700, "count": 3000, "config_version": 2},
            ],
        }
        status, body = dispatch_exp_api(
            self.runtime, "POST", "/api/monitor/cross-version",
            json.dumps(shift_payload).encode("utf-8"),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["decision"], "NO_ANOMALY")
        self.assertIsNone(body["result"]["rollback_receipt"])

        defect_payload = dict(shift_payload, window_id="api-win-defect")
        defect_payload["exposures"] = [
            shift_payload["exposures"][0], shift_payload["exposures"][1],
            {"arm_id": "ctrl", "expose_ts": 1740002700, "count": 7800, "config_version": 2},
            {"arm_id": "treat", "expose_ts": 1740002700, "count": 2200, "config_version": 2},
        ]
        status, body = dispatch_exp_api(
            self.runtime, "POST", "/api/cross-version/evaluate",  # alias path
            json.dumps(defect_payload).encode("utf-8"),
        )
        self.assertEqual(status, 200, body)
        result = body["result"]
        self.assertEqual(result["decision"], "TRIP")
        receipt = result["rollback_receipt"]
        self.assertEqual(receipt["status"], "COMMITTED")
        self.assertEqual(receipt["new_version"], 3)
        receipt_id = receipt["receipt_id"]

        # Retry through the canonical endpoint -> idempotent replay.
        status, replay_body = dispatch_exp_api(
            self.runtime, "POST", "/api/monitor/cross-version",
            json.dumps(defect_payload).encode("utf-8"),
        )
        self.assertEqual(status, 200, replay_body)
        replay_receipt = replay_body["result"]["rollback_receipt"]
        self.assertEqual(replay_receipt["status"], "IDEMPOTENT_REPLAY")
        self.assertTrue(replay_receipt["replayed"])
        self.assertEqual(replay_receipt["receipt_id"], receipt_id)

        status, receipts_body = dispatch_exp_api(
            self.runtime, "GET", "/api/rollback-receipts?layer_id=api_xv_layer"
        )
        self.assertEqual(status, 200)
        self.assertEqual(receipts_body["count"], 1)
        self.assertTrue(receipts_body["audit_chain_verified"])

        status, one_body = dispatch_exp_api(
            self.runtime,
            "GET",
            "/api/rollback-receipts?layer_id=api_xv_layer&window_id=api-win-defect",
        )
        self.assertEqual(status, 200)
        self.assertEqual(one_body["count"], 1)
        self.assertEqual(one_body["receipts"][0]["receipt_id"], receipt_id)

    def test_api_cross_version_validation_error_is_400(self) -> None:
        status, body = dispatch_exp_api(
            self.runtime, "POST", "/api/monitor/cross-version",
            json.dumps({"layer_id": "nope", "window_id": "w", "window_start": 2, "window_end": 1}).encode(),
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error_code"], "INVALID_TRAFFIC_PAYLOAD")

    def test_cli_cross_version_scenario_delivers_rulings_and_receipts(self) -> None:
        report = run_cross_version_scenario()
        self.assertEqual(report["scenario"], "cross-version")
        by_name = {item["name"]: item for item in report["scenarios"]}
        self.assertEqual(
            by_name["ratio_shift_only_no_trip"]["decision"], DECISION_NO_ANOMALY
        )
        self.assertIsNone(by_name["ratio_shift_only_no_trip"]["receipt"])
        defect = by_name["real_defect_in_new_version_trip_and_replay"]
        self.assertEqual(defect["decision"], DECISION_TRIP)
        self.assertEqual(defect["receipt"]["status"], RECEIPT_STATUS_COMMITTED)
        self.assertEqual(defect["table_counts"], {"layer_versions": 3, "circuit_audits": 1, "receipts": 1})
        future = by_name["future_scheduled_version_excluded"]
        self.assertEqual(future["inspected_version"], 1)
        self.assertEqual(future["future_versions_excluded"], [2])
        hold = by_name["boundary_hold_pending_confirmation"]
        self.assertEqual(hold["decision"], DECISION_HOLD)
        self.assertIsNone(hold["receipt"])
        confirmed = by_name["boundary_segment_confirmed_trip"]
        self.assertEqual(confirmed["decision"], DECISION_TRIP)
        self.assertEqual(confirmed["receipt"]["status"], RECEIPT_STATUS_COMMITTED)

        retry = report["same_window_retry"]
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["receipt_status"], RECEIPT_STATUS_IDEMPOTENT_REPLAY)
        self.assertTrue(retry["same_receipt_id"])
        self.assertEqual(retry["table_counts"], {"layer_versions": 3, "circuit_audits": 1, "receipts": 1})
        self.assertTrue(report["audit_chain_verified"])
        self.assertEqual(report["audit_entry_count"], 2)

    def test_fixture_file_matches_scenario_contract(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(fixture["setup"]), 6)
        names = [item["name"] for item in fixture["scenarios"]]
        self.assertIn("ratio_shift_only_no_trip", names)
        self.assertIn("real_defect_in_new_version_trip_and_replay", names)
        self.assertIn("future_scheduled_version_excluded", names)
        self.assertIn("boundary_hold_pending_confirmation", names)


if __name__ == "__main__":
    unittest.main()
