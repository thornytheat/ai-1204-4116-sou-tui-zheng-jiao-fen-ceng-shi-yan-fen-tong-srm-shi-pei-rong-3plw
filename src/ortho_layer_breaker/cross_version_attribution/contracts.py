"""Contracts for cross-version attribution adjudication across monitor windows.

When a layer weight update (or a circuit rollback) lands inside one sliding
monitoring window, exposures in the window were produced under more than one
config version with different arm target ratios. This module defines the
inputs/outputs of the system's ruling between the two classical calibers:

* ``VERSION_SEGMENTED`` — split exposures by config version and run a separate
  SRM test per version (no version-change false trip, but slow on real defects
  in a freshly switched thin segment);
* ``SLIDING_NAIVE_CURRENT_RATIO`` — pool every sample in the window and test
  against the *current* version's ratios (sensitive, but false-rolls-back at
  the cutover boundary after a legitimate ratio adjustment);
* ``SEGMENT_ADJUSTED_POOLED`` — the system's primary ruling caliber: attribute
  each exposure to its effective version, evaluate each segment against its own
  ratios, then pool observed counts against expectations折算 by actual segment
  traffic share (``E_a = sum_v n_v * p_{v,a}``). It keeps pooled sensitivity
  while making a pure配比 shift statistically invisible. A boundary gate falls
  back to the conservative segmented caliber when cutover attribution is
  uncertain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ortho_layer_breaker.core.exp_state_db import InvalidTrafficPayloadError
from ortho_layer_breaker.srm_chisq_monitor.contracts import SrmEvaluationReport

CALIBER_VERSION_SEGMENTED = "VERSION_SEGMENTED"
CALIBER_SEGMENT_ADJUSTED_POOLED = "SEGMENT_ADJUSTED_POOLED"
CALIBER_SLIDING_NAIVE_CURRENT = "SLIDING_NAIVE_CURRENT_RATIO"

DECISION_NO_ANOMALY = "NO_ANOMALY"
DECISION_HOLD = "HOLD_CONFIRMATION_REQUIRED"
DECISION_TRIP = "TRIP"
DECISION_INSUFFICIENT = "INSUFFICIENT_SAMPLE"

# Basis code constants (machine-readable rationale for the system ruling).
BASIS_CALIBER_RULING = "CALIBER_RULING"
BASIS_ADJUSTED_POOLED_HEALTHY = "ADJUSTED_POOLED_HEALTHY"
BASIS_NAIVE_RATIO_WOULD_FALSE_TRIP = "NAIVE_CURRENT_RATIO_WOULD_FALSE_TRIP"
BASIS_RATIO_SHIFT_EXPLAINED = "RATIO_SHIFT_EXPLAINED_BY_VERSION_MIX"
BASIS_ADJUSTED_POOLED_SIGNIFICANT = "ADJUSTED_POOLED_SIGNIFICANT"
BASIS_NO_BOUNDARY_RISK = "NO_BOUNDARY_ATTRIBUTION_RISK"
BASIS_BOUNDARY_GATE_SEGMENT_CONFIRMED = "BOUNDARY_GATE_SEGMENT_CORROBORATED"
BASIS_BOUNDARY_HOLD = "BOUNDARY_RISK_REQUIRES_SEGMENT_CONFIRMATION"
BASIS_CRITICAL_SEGMENT_CONFIRMS = "CRITICAL_SEGMENT_CONFIRMS"
BASIS_CUTOVER_NEAR_EDGE = "CUTOVER_NEAR_WINDOW_EDGE"
BASIS_THIN_VERSION_SEGMENT = "THIN_VERSION_SEGMENT"
BASIS_UNATTRIBUTED_EXPOSURES = "UNATTRIBUTED_EXPOSURES"
BASIS_VERSION_TAG_MISMATCH = "VERSION_TAG_WINDOW_MISMATCH"
BASIS_FUTURE_SCHEDULE_EXCLUDED = "FUTURE_SCHEDULED_VERSION_EXCLUDED"
BASIS_NO_EXPOSURE = "NO_EXPOSURE_IN_WINDOW"
BASIS_BELOW_MIN_SAMPLE = "POOLED_SAMPLE_BELOW_MIN"
BASIS_SEGMENT_LOCAL_ANOMALY = "SEGMENT_LOCAL_ANOMALY"


@dataclass(frozen=True)
class WindowExposure:
    """One exposure row inside a monitor window; ``count`` aggregates duplicates."""

    arm_id: str
    expose_ts: int
    count: int = 1
    config_version: int | None = None

    def validate(self) -> None:
        if not self.arm_id or not str(self.arm_id).strip():
            raise InvalidTrafficPayloadError("window exposure arm_id must be non-empty")
        if self.count <= 0:
            raise InvalidTrafficPayloadError("window exposure count must be positive")
        if self.config_version is not None and self.config_version < 1:
            raise InvalidTrafficPayloadError("config_version must be a positive integer when provided")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WindowExposure":
        version = raw.get("config_version")
        return cls(
            arm_id=str(raw["arm_id"]),
            expose_ts=int(raw["expose_ts"]),
            count=int(raw.get("count", 1)),
            config_version=int(version) if version is not None else None,
        )


@dataclass(frozen=True)
class CrossVersionAdjudicationPolicy:
    """Thresholds and boundary guards governing cross-version adjudication."""

    alpha: float = 0.001
    pooled_min_sample_size: int = 200
    segment_min_sample_size: int = 50
    boundary_guard_sec: int = 300
    min_segment_share: float = 0.05
    enable_boundary_gate: bool = True
    trip_on_critical_without_corroboration: bool = True

    def validate(self) -> None:
        if not (0.0 < self.alpha < 1.0):
            raise InvalidTrafficPayloadError("adjudication alpha must be strictly in (0, 1)")
        if self.pooled_min_sample_size < 1:
            raise InvalidTrafficPayloadError("pooled_min_sample_size must be >= 1")
        if self.segment_min_sample_size < 1:
            raise InvalidTrafficPayloadError("segment_min_sample_size must be >= 1")
        if self.boundary_guard_sec < 0:
            raise InvalidTrafficPayloadError("boundary_guard_sec cannot be negative")
        if not (0.0 <= self.min_segment_share <= 1.0):
            raise InvalidTrafficPayloadError("min_segment_share must be within [0, 1]")


@dataclass(frozen=True)
class CrossVersionWindowRequest:
    """Monitoring-window request for one orthogonal experiment layer.

    The window is half-open ``[window_start, window_end)`` to match the causal
    attribution convention. ``window_id`` is the idempotency scope of the
    eventual circuit rollback receipt; retries with the same ``window_id``
    replay the same receipt.
    """

    layer_id: str
    window_id: str
    window_start: int
    window_end: int
    exposures: tuple[WindowExposure, ...] = field(default_factory=tuple)
    as_of_ts: int = 0
    idempotency_key: str = ""
    auto_trip: bool = True
    policy: CrossVersionAdjudicationPolicy = field(default_factory=CrossVersionAdjudicationPolicy)

    def validate(self) -> None:
        if not self.layer_id or not self.layer_id.strip():
            raise InvalidTrafficPayloadError("layer_id must be non-empty")
        if not self.window_id or not self.window_id.strip():
            raise InvalidTrafficPayloadError("window_id must be non-empty")
        if self.window_start >= self.window_end:
            raise InvalidTrafficPayloadError(
                "window_start must be strictly less than window_end",
                {"window_start": self.window_start, "window_end": self.window_end},
            )
        self.policy.validate()
        for exposure in self.exposures:
            exposure.validate()

    def resolved_idempotency_key(self) -> str:
        if self.idempotency_key and self.idempotency_key.strip():
            return self.idempotency_key
        return f"window-rollback:{self.layer_id}:{self.window_id}"

    def as_of(self) -> int:
        return self.as_of_ts if self.as_of_ts > 0 else self.window_end

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CrossVersionWindowRequest":
        policy_raw = raw.get("policy") or {}
        policy = CrossVersionAdjudicationPolicy(
            alpha=float(policy_raw.get("alpha", raw.get("alpha", 0.001))),
            pooled_min_sample_size=int(
                policy_raw.get("pooled_min_sample_size", raw.get("min_sample_size", 200))
            ),
            segment_min_sample_size=int(policy_raw.get("segment_min_sample_size", 50)),
            boundary_guard_sec=int(policy_raw.get("boundary_guard_sec", 300)),
            min_segment_share=float(policy_raw.get("min_segment_share", 0.05)),
            enable_boundary_gate=bool(policy_raw.get("enable_boundary_gate", True)),
            trip_on_critical_without_corroboration=bool(
                policy_raw.get("trip_on_critical_without_corroboration", True)
            ),
        )
        policy.validate()
        exposures = tuple(WindowExposure.from_dict(item) for item in raw.get("exposures", []))
        return cls(
            layer_id=str(raw["layer_id"]),
            window_id=str(raw["window_id"]),
            window_start=int(raw["window_start"]),
            window_end=int(raw["window_end"]),
            exposures=exposures,
            as_of_ts=int(raw.get("as_of_ts", 0)),
            idempotency_key=str(raw.get("idempotency_key", "") or ""),
            auto_trip=bool(raw.get("auto_trip", True)),
            policy=policy,
        )


@dataclass(frozen=True)
class VersionSegmentEvidence:
    """Attribution slice of one config version inside the monitor window."""

    version: int
    config_hash: str
    status: str
    effective_from: int
    effective_to: int
    segment_start: int
    segment_end: int
    duration_sec: int
    exposure_count: int
    exposure_share: float
    counts: dict[str, int]
    expected_ratios: dict[str, float]
    is_inspected_current: bool
    report: SrmEvaluationReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "status": self.status,
            "effective_window": [self.effective_from, self.effective_to],
            "segment_window": [self.segment_start, self.segment_end],
            "duration_sec": self.duration_sec,
            "exposure_count": self.exposure_count,
            "exposure_share": round(self.exposure_share, 6),
            "counts": dict(self.counts),
            "expected_ratios": {k: round(v, 6) for k, v in self.expected_ratios.items()},
            "is_inspected_current": self.is_inspected_current,
            "srm_report": self.report.to_dict() if self.report is not None else None,
        }


@dataclass(frozen=True)
class AdjudicationBasis:
    """One evidence-backed rationale entry for the system's caliber ruling."""

    code: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "evidence": self.evidence}


@dataclass(frozen=True)
class FutureVersionExclusion:
    """A scheduled version that must not preempt the layer under inspection."""

    version: int
    status: str
    effective_from: int
    effective_to: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "status": self.status,
            "effective_window": [self.effective_from, self.effective_to],
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class CrossVersionAdjudication:
    """System ruling on the cross-version attribution caliber and trip decision."""

    layer_id: str
    window_id: str
    window_start: int
    window_end: int
    as_of_ts: int
    inspected_version: int | None
    inspected_config_hash: str | None
    chosen_caliber: str
    decision: str
    trip_recommended: bool
    boundary_risk: bool
    boundary_reasons: tuple[str, ...]
    cutover_points: tuple[int, ...]
    segments: tuple[VersionSegmentEvidence, ...]
    future_versions_excluded: tuple[FutureVersionExclusion, ...]
    adjusted_pooled_report: SrmEvaluationReport
    naive_current_pooled_report: SrmEvaluationReport | None
    basis: tuple[AdjudicationBasis, ...]
    total_exposures: int
    outside_window_count: int
    unattributed_count: int
    version_tag_mismatch_count: int
    adjudication_digest: str

    @property
    def basis_codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.basis)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "window_id": self.window_id,
            "window": [self.window_start, self.window_end],
            "as_of_ts": self.as_of_ts,
            "inspected_version": self.inspected_version,
            "inspected_config_hash": self.inspected_config_hash,
            "chosen_caliber": self.chosen_caliber,
            "decision": self.decision,
            "trip_recommended": self.trip_recommended,
            "boundary_risk": self.boundary_risk,
            "boundary_reasons": list(self.boundary_reasons),
            "cutover_points": list(self.cutover_points),
            "total_exposures": self.total_exposures,
            "outside_window_count": self.outside_window_count,
            "unattributed_count": self.unattributed_count,
            "version_tag_mismatch_count": self.version_tag_mismatch_count,
            "segments": [item.to_dict() for item in self.segments],
            "future_versions_excluded": [item.to_dict() for item in self.future_versions_excluded],
            "caliber_results": {
                CALIBER_SEGMENT_ADJUSTED_POOLED: self.adjusted_pooled_report.to_dict(),
                CALIBER_SLIDING_NAIVE_CURRENT: (
                    self.naive_current_pooled_report.to_dict()
                    if self.naive_current_pooled_report is not None
                    else None
                ),
                CALIBER_VERSION_SEGMENTED: [
                    {
                        "version": seg.version,
                        "srm_report": seg.report.to_dict() if seg.report is not None else None,
                    }
                    for seg in self.segments
                ],
            },
            "basis": [item.to_dict() for item in self.basis],
            "adjudication_digest": self.adjudication_digest,
        }


@dataclass(frozen=True)
class CrossWindowMonitorResult:
    """Final monitoring entry output: evidence-backed ruling plus rollback receipt."""

    adjudication: CrossVersionAdjudication
    receipt: Any | None = None
    enforced: bool = False

    @property
    def layer_id(self) -> str:
        return self.adjudication.layer_id

    @property
    def window_id(self) -> str:
        return self.adjudication.window_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.adjudication.layer_id,
            "window_id": self.adjudication.window_id,
            "decision": self.adjudication.decision,
            "chosen_caliber": self.adjudication.chosen_caliber,
            "trip_recommended": self.adjudication.trip_recommended,
            "enforced": self.enforced,
            "adjudication": self.adjudication.to_dict(),
            "rollback_receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }
