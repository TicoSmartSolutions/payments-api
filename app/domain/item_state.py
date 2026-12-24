"""Item state matrix (section 9.4 of the plan) and helpers for the one-at-a-time queue.

    PENDENTE       -> GERANDO_BOLETO
    GERANDO_BOLETO -> PRONTO | AGENDADO | MANUAL
    PRONTO         -> LIQUIDANDO
    LIQUIDANDO     -> LIQUIDADO | AGENDADO | MANUAL
    AGENDADO       -> GERANDO_BOLETO (no bill yet) | PRONTO (bill issued)

``LIQUIDADO`` and ``MANUAL`` are final. Items of an order are processed one at a time
(decision 15): the next one starts only when the current one is final; ``AGENDADO`` holds
the queue.
"""

from collections.abc import Iterable
from typing import Final

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import ItemStatus

from app.domain.state_machine import StateMachine, TransitionMatrix

ITEM_ENTITY: Final = "ITEM"

ITEM_TRANSITIONS: Final = TransitionMatrix[ItemStatus](
    entity=ITEM_ENTITY,
    allowed={
        ItemStatus.PENDENTE: frozenset({ItemStatus.GERANDO_BOLETO}),
        ItemStatus.GERANDO_BOLETO: frozenset(
            {ItemStatus.PRONTO, ItemStatus.AGENDADO, ItemStatus.MANUAL}
        ),
        ItemStatus.PRONTO: frozenset({ItemStatus.LIQUIDANDO}),
        ItemStatus.LIQUIDANDO: frozenset(
            {ItemStatus.LIQUIDADO, ItemStatus.AGENDADO, ItemStatus.MANUAL}
        ),
        ItemStatus.AGENDADO: frozenset({ItemStatus.GERANDO_BOLETO, ItemStatus.PRONTO}),
    },
)

FINAL_ITEM_STATUSES: Final = frozenset({ItemStatus.LIQUIDADO, ItemStatus.MANUAL})

# An item in one of these statuses is "in progress": no other item of the order may start.
IN_PROGRESS_ITEM_STATUSES: Final = frozenset(
    {ItemStatus.GERANDO_BOLETO, ItemStatus.PRONTO, ItemStatus.LIQUIDANDO, ItemStatus.AGENDADO}
)


def is_final_item_status(status: ItemStatus) -> bool:
    """Returns whether the item reached ``LIQUIDADO`` or ``MANUAL``."""

    return status in FINAL_ITEM_STATUSES


def has_item_in_progress(statuses: Iterable[ItemStatus]) -> bool:
    """Returns whether any status of the order's items is in progress."""

    return any(status in IN_PROGRESS_ITEM_STATUSES for status in statuses)


class ItemStateMachine(StateMachine[ItemStatus]):
    """State machine of the order item."""

    def __init__(self, clock: Clock) -> None:
        """Creates the item state machine."""

        super().__init__(ITEM_TRANSITIONS, clock)
