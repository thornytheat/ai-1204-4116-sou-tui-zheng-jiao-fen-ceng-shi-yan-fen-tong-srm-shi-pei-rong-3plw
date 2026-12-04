"""Compatibility alias package for the cross-version monitor entry.

The canonical implementation lives in
:mod:`ortho_layer_breaker.cross_version_attribution`; this package re-exports
the same public facade so callers can use either vocabulary.
"""

from ortho_layer_breaker.cross_version_attribution import (
    CALIBER_SEGMENT_ADJUSTED_POOLED,
    CALIBER_SLIDING_NAIVE_CURRENT,
    CALIBER_VERSION_SEGMENTED,
    AtomicCircuitRollbackCoordinator,
    AtomicRollbackCommand,
    CircuitRollbackReceipt,
    CrossVersionAdjudication,
    CrossVersionAdjudicationPolicy,
    CrossVersionAttributionService as CrossVersionMonitorService,
    CrossVersionCaliberAdjudicator,
    CrossVersionWindowRequest,
    CrossWindowMonitorResult,
    AdjudicationBasis,
    DECISION_HOLD,
    DECISION_INSUFFICIENT,
    DECISION_NO_ANOMALY,
    DECISION_TRIP,
    FutureVersionExclusion,
    VersionSegmentEvidence,
    WindowExposure,
    adjudicate_cross_version,
    make_idempotency_key,
)

__all__ = [
    "CALIBER_SEGMENT_ADJUSTED_POOLED",
    "CALIBER_SLIDING_NAIVE_CURRENT",
    "CALIBER_VERSION_SEGMENTED",
    "AtomicCircuitRollbackCoordinator",
    "AtomicRollbackCommand",
    "CircuitRollbackReceipt",
    "CrossVersionAdjudication",
    "CrossVersionAdjudicationPolicy",
    "CrossVersionCaliberAdjudicator",
    "CrossVersionMonitorService",
    "CrossVersionWindowRequest",
    "CrossWindowMonitorResult",
    "AdjudicationBasis",
    "DECISION_HOLD",
    "DECISION_INSUFFICIENT",
    "DECISION_NO_ANOMALY",
    "DECISION_TRIP",
    "FutureVersionExclusion",
    "VersionSegmentEvidence",
    "WindowExposure",
    "adjudicate_cross_version",
    "make_idempotency_key",
]
