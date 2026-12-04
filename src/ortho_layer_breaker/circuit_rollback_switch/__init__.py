"""Public facade for SQLite WAL automated SRM circuit-breaker rollback switch."""

from ortho_layer_breaker.circuit_rollback_switch.atomic_rollback import (
    AtomicCircuitRollbackCoordinator,
    make_idempotency_key,
)
from ortho_layer_breaker.circuit_rollback_switch.contracts import (
    RECEIPT_STATUS_ALREADY_TRIPPED,
    RECEIPT_STATUS_COMMITTED,
    RECEIPT_STATUS_IDEMPOTENT_REPLAY,
    AtomicRollbackCommand,
    CircuitBreakerPolicy,
    CircuitRollbackReceipt,
    CircuitResetCommand,
    CircuitStateSnapshot,
    CircuitTripOutcome,
)
from ortho_layer_breaker.circuit_rollback_switch.service import CircuitRollbackSwitchService

__all__ = [
    "AtomicCircuitRollbackCoordinator",
    "AtomicRollbackCommand",
    "CircuitBreakerPolicy",
    "CircuitResetCommand",
    "CircuitRollbackReceipt",
    "CircuitStateSnapshot",
    "CircuitTripOutcome",
    "CircuitRollbackSwitchService",
    "RECEIPT_STATUS_ALREADY_TRIPPED",
    "RECEIPT_STATUS_COMMITTED",
    "RECEIPT_STATUS_IDEMPOTENT_REPLAY",
    "make_idempotency_key",
]
