"""Top-level convenience alias for the cross-version attribution monitor.

Canonical implementation:
:mod:`ortho_layer_breaker.cross_version_attribution`
(also re-exported via the :mod:`ortho_layer_breaker.cross_version_monitor`
alias package).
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
    CrossVersionWindowRequest,
    CrossWindowMonitorResult,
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
    "CrossVersionMonitorService",
    "CrossVersionWindowRequest",
    "CrossWindowMonitorResult",
    "WindowExposure",
    "adjudicate_cross_version",
    "make_idempotency_key",
]
