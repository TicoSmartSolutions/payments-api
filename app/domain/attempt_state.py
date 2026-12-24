"""Payment attempt status and state matrix.

An attempt is stored *before* the checkout call (status ``PENDENTE``) and updated with the
checkout answer (``CheckoutStatus``):

    PENDENTE     -> APROVADA | RECUSADA | PIX_PENDENTE | INDISPONIVEL
    PIX_PENDENTE -> APROVADA | EXPIRADA
    EXPIRADA     -> APROVADA (PIX paid after the order expired)

A checkout timeout leaves the attempt ``PENDENTE``; the retry reuses the same attempt id.
"""

from enum import StrEnum
from typing import Final

from vehicle_debts_common.clock import Clock

from app.domain.state_machine import StateMachine, TransitionMatrix

ATTEMPT_ENTITY: Final = "PAYMENT_ATTEMPT"


class AttemptStatus(StrEnum):
    """Status of one payment attempt of an order."""

    PENDENTE = "PENDENTE"
    PIX_PENDENTE = "PIX_PENDENTE"
    APROVADA = "APROVADA"
    RECUSADA = "RECUSADA"
    INDISPONIVEL = "INDISPONIVEL"
    EXPIRADA = "EXPIRADA"


ATTEMPT_TRANSITIONS: Final = TransitionMatrix[AttemptStatus](
    entity=ATTEMPT_ENTITY,
    allowed={
        AttemptStatus.PENDENTE: frozenset(
            {
                AttemptStatus.APROVADA,
                AttemptStatus.RECUSADA,
                AttemptStatus.PIX_PENDENTE,
                AttemptStatus.INDISPONIVEL,
            }
        ),
        AttemptStatus.PIX_PENDENTE: frozenset({AttemptStatus.APROVADA, AttemptStatus.EXPIRADA}),
        # A PIX paid after the order expired is never ignored (RN-13).
        AttemptStatus.EXPIRADA: frozenset({AttemptStatus.APROVADA}),
    },
)


class AttemptStateMachine(StateMachine[AttemptStatus]):
    """State machine of the payment attempt."""

    def __init__(self, clock: Clock) -> None:
        """Creates the attempt state machine."""

        super().__init__(ATTEMPT_TRANSITIONS, clock)
