"""Service facade for the cross-version monitoring and circuit-breaker entry.

``CrossVersionAttributionService`` is the single entry point used by the CLI and
HTTP API for the scenario described in the task: a monitoring window straddles
a mid-window weight update (or rollback), the system adjudicates the
cross-version attribution caliber with evidence, and — only when the ruling
recommends a trip — commits the circuit rollback through the atomic,
window-idempotent :class:`AtomicCircuitRollbackCoordinator`, returning a
:class:`CircuitRollbackReceipt` as the 熔断回执.
"""

from __future__ import annotations

from typing import Any

from ortho_layer_breaker.circuit_rollback_switch.atomic_rollback import (
    AtomicCircuitRollbackCoordinator,
    make_idempotency_key,
)
from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    RECEIPT_STATUS_ALREADY_TRIPPED,
    AtomicRollbackCommand,
    CircuitRollbackReceipt,
)
from ortho_layer_breaker.core.exp_state_db import ExpStateDatabase, LayerNotFoundError
from ortho_layer_breaker.cross_version_attribution.attribution_adjudicator import (
    adjudicate_cross_version,
)
from ortho_layer_breaker.cross_version_attribution.contracts import (
    DECISION_TRIP,
    CrossVersionAdjudication,
    CrossVersionWindowRequest,
    CrossWindowMonitorResult,
)
from ortho_layer_breaker.layer_config_registry.service import LayerConfigRegistryService


class CrossVersionAttributionService:
    """Coordinate window attribution ruling and atomic circuit rollback."""

    def __init__(
        self,
        db: ExpStateDatabase,
        registry: LayerConfigRegistryService,
        srm_monitor: Any = None,
        rollback_coordinator: AtomicCircuitRollbackCoordinator | None = None,
        default_cooldown_seconds: int = 300,
    ) -> None:
        self._db = db
        self._registry = registry
        # srm_monitor is accepted for wiring compatibility; the adjudicator uses
        # the shared pure-stdlib chi-square evaluator directly.
        self._srm_monitor = srm_monitor
        self._coordinator = rollback_coordinator or AtomicCircuitRollbackCoordinator(db)
        self._default_cooldown_seconds = int(default_cooldown_seconds)

    @property
    def rollback_coordinator(self) -> AtomicCircuitRollbackCoordinator:
        return self._coordinator

    def monitor_window(
        self,
        request: CrossVersionWindowRequest,
        enforce: bool | None = None,
        *,
        cooldown_seconds: int | None = None,
        failure_hook: Any = None,
    ) -> CrossWindowMonitorResult:
        """Alias for :meth:`evaluate_window` (monitoring entry vocabulary)."""
        return self.evaluate_window(
            request,
            enforce=enforce,
            cooldown_seconds=cooldown_seconds,
            failure_hook=failure_hook,
        )

    def adjudicate(self, request: CrossVersionWindowRequest) -> CrossVersionAdjudication:
        """Run only the read-only cross-version attribution ruling."""
        request.validate()
        versions = self._registry.get_version_history(request.layer_id)
        if not versions:
            raise LayerNotFoundError(
                f"layer '{request.layer_id}' has no persisted config versions",
                {"layer_id": request.layer_id},
            )
        return adjudicate_cross_version(request, versions)

    def evaluate_window(
        self,
        request: CrossVersionWindowRequest,
        enforce: bool | None = None,
        *,
        cooldown_seconds: int | None = None,
        failure_hook: Any = None,
    ) -> CrossWindowMonitorResult:
        """Adjudicate one window and atomically roll back when the ruling trips.

        ``enforce`` overrides ``request.auto_trip``. Same-window retries carry the
        same resolved idempotency key and therefore replay the original receipt.
        """
        request.validate()
        adjudication = self.adjudicate(request)

        should_enforce = request.auto_trip if enforce is None else bool(enforce)
        receipt: CircuitRollbackReceipt | None = None
        enforced = False

        if should_enforce and adjudication.decision == DECISION_TRIP:
            governing_report = adjudication.adjusted_pooled_report
            if adjudication.chosen_caliber == "VERSION_SEGMENTED":
                segment_reports = [
                    seg.report
                    for seg in adjudication.segments
                    if seg.report is not None
                ]
                current_seg = next(
                    (seg for seg in adjudication.segments if seg.is_inspected_current),
                    None,
                )
                current_report = current_seg.report if current_seg is not None else None
                detected = [rep for rep in segment_reports if rep.srm_detected]
                if current_report is not None and current_report.srm_detected:
                    governing_report = current_report
                elif detected:
                    # Trip was corroborated by a non-inspected stable segment
                    # (e.g. an instant critical in another version slice).
                    governing_report = min(detected, key=lambda rep: rep.p_value)
                elif current_report is not None:
                    governing_report = current_report
            elif adjudication.chosen_caliber.endswith("CURRENT_RATIO"):
                governing_report = adjudication.naive_current_pooled_report
            key = request.resolved_idempotency_key()
            command = AtomicRollbackCommand(
                idempotency_key=key,
                layer_id=request.layer_id,
                window_id=request.window_id,
                reason="cross-version window adjudication trip",
                trigger_reason=(
                    f"[{adjudication.chosen_caliber}] "
                    f"{governing_report.status}: {governing_report.summary_reason}"
                    if governing_report is not None
                    else f"[{adjudication.chosen_caliber}] adjudication trip"
                ),
                adjudication_digest=adjudication.adjudication_digest,
                chi2_stat=governing_report.chi2_stat if governing_report is not None else 0.0,
                p_value=governing_report.p_value if governing_report is not None else 1.0,
                evaluated_ts=request.window_end,
                cooldown_seconds=(
                    int(cooldown_seconds)
                    if cooldown_seconds is not None
                    else self._default_cooldown_seconds
                ),
                target_version=adjudication.inspected_version,
                context={
                    "decision": adjudication.decision,
                    "chosen_caliber": adjudication.chosen_caliber,
                    "basis_codes": list(adjudication.basis_codes),
                    "window": [request.window_start, request.window_end],
                    "inspected_version": adjudication.inspected_version,
                    "segments": [
                        {
                            "version": seg.version,
                            "exposure_count": seg.exposure_count,
                            "counts": seg.counts,
                            "srm_status": seg.report.status if seg.report else None,
                            "p_value": seg.report.p_value if seg.report else None,
                        }
                        for seg in adjudication.segments
                    ],
                },
                failure_hook=failure_hook,
            )
            receipt = self._coordinator.commit_rollback(command)
            enforced = receipt.status not in {RECEIPT_STATUS_ALREADY_TRIPPED}
        else:
            # Expose any pre-existing receipt for this window key on retries that
            # come with auto_trip=False? No — read-only evaluation never writes;
            # callers can query receipts via the coordinator/API.
            receipt = None

        return CrossWindowMonitorResult(
            adjudication=adjudication,
            receipt=receipt,
            enforced=enforced,
        )

    def get_receipt(self, window_id: str, layer_id: str) -> CircuitRollbackReceipt | None:
        """Fetch the receipt for a window by its canonical idempotency key."""
        return self._coordinator.get_receipt(make_idempotency_key(layer_id, window_id))

    def list_receipts(self, layer_id: str | None = None, limit: int = 100) -> list[CircuitRollbackReceipt]:
        return self._coordinator.list_receipts(layer_id=layer_id, limit=limit)
