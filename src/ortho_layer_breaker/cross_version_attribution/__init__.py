"""Cross-version attribution adjudication for the monitor-and-circuit entry.

Public facade for the system ruling on cross-window sample distribution shift
caused by mid-window ratio adjustments / rollbacks, plus evidence-backed
monitoring results and atomic idempotent circuit-rollback receipts.
"""

from ortho_layer_breaker.circuit_rollback_switch.atomic_rollback import (
    AtomicCircuitRollbackCoordinator,
    make_idempotency_key,
)
from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    AtomicRollbackCommand,
    CircuitRollbackReceipt,
)
from ortho_layer_breaker.cross_version_attribution.attribution_adjudicator import (
    adjudicate_cross_version,
)
from ortho_layer_breaker.cross_version_attribution.contracts import (
    CALIBER_SEGMENT_ADJUSTED_POOLED,
    CALIBER_SLIDING_NAIVE_CURRENT,
    CALIBER_VERSION_SEGMENTED,
    DECISION_HOLD,
    DECISION_INSUFFICIENT,
    DECISION_NO_ANOMALY,
    DECISION_TRIP,
    AdjudicationBasis,
    CrossVersionAdjudication,
    CrossVersionAdjudicationPolicy,
    CrossVersionWindowRequest,
    CrossWindowMonitorResult,
    FutureVersionExclusion,
    VersionSegmentEvidence,
    WindowExposure,
)
from ortho_layer_breaker.cross_version_attribution.service import (
    CrossVersionAttributionService,
)

# Descriptive aliases for callers that prefer the "monitor" vocabulary.
CrossVersionMonitorService = CrossVersionAttributionService
CrossVersionCaliberAdjudicator = type(
    "CrossVersionCaliberAdjudicator",
    (),
    {"adjudicate": staticmethod(adjudicate_cross_version)},
)

__all__ = [
    "AtomicCircuitRollbackCoordinator",
    "AtomicRollbackCommand",
    "CALIBER_SEGMENT_ADJUSTED_POOLED",
    "CALIBER_SLIDING_NAIVE_CURRENT",
    "CALIBER_VERSION_SEGMENTED",
    "CircuitRollbackReceipt",
    "CrossVersionAdjudication",
    "CrossVersionAdjudicationPolicy",
    "CrossVersionAttributionService",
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
