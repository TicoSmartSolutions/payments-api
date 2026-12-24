"""Order state matrix and state machine (section 9.4 of the plan).

    AGUARDANDO_PAGAMENTO -> RECUSADO | EXPIRADO | EM_LIQUIDACAO
    EXPIRADO             -> EM_LIQUIDACAO (PIX paid later, debt free) | PENDENCIA_MANUAL
    EM_LIQUIDACAO        -> LIQUIDADO | PENDENCIA_MANUAL

``RECUSADO``, ``LIQUIDADO`` and ``PENDENCIA_MANUAL`` are final. A chargeback never changes the
status (it only sets ``chargeback_at``).
"""

from collections.abc import Iterable
from typing import Final, Protocol

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus
from vehicle_debts_common.events_bus import StatusChanged

from app.domain.item_state import is_final_item_status
from app.domain.state_machine import StateMachine, StatusHolder, TransitionMatrix

ORDER_ENTITY: Final = "ORDER"

ORDER_TRANSITIONS: Final = TransitionMatrix[OrderStatus](
    entity=ORDER_ENTITY,
    allowed={
        OrderStatus.AGUARDANDO_PAGAMENTO: frozenset(
            {OrderStatus.RECUSADO, OrderStatus.EXPIRADO, OrderStatus.EM_LIQUIDACAO}
        ),
        OrderStatus.EXPIRADO: frozenset({OrderStatus.EM_LIQUIDACAO, OrderStatus.PENDENCIA_MANUAL}),
        OrderStatus.EM_LIQUIDACAO: frozenset({OrderStatus.LIQUIDADO, OrderStatus.PENDENCIA_MANUAL}),
    },
)

# Orders in these statuses free their debts for a new order (RN-12).
DEBT_RELEASING_STATUSES: Final = frozenset({OrderStatus.RECUSADO, OrderStatus.EXPIRADO})

# Orders in these statuses accept a (new) payment attempt (RN-13, decision 17).
PAYABLE_STATUSES: Final = frozenset({OrderStatus.AGUARDANDO_PAGAMENTO})


class DebtReleasingOrder(StatusHolder[OrderStatus], Protocol):
    """An order that can free the debts of its items (implemented by the ``Order`` model)."""

    def release_debts(self) -> None:
        """Marks every item as not holding its debt."""


class OrderStateMachine(StateMachine[OrderStatus]):
    """State machine of the order. Refusing or expiring an order frees its debts (RN-12).

    Going back to ``EM_LIQUIDACAO`` from ``EXPIRADO`` is *not* automatic: the debts must be
    taken again first with ``OrderRepository.reclaim_debts`` because another order may hold
    them now (then the order goes to ``PENDENCIA_MANUAL`` instead).
    """

    def __init__(self, clock: Clock) -> None:
        """Creates the order state machine."""

        super().__init__(ORDER_TRANSITIONS, clock)

    def transition(
        self, holder: DebtReleasingOrder, to_status: OrderStatus, reason: str | None = None
    ) -> StatusChanged:
        """Moves the order and frees its debts when the new status releases them.

        Raises:
            InvalidTransitionError: If the matrix does not allow the change.
        """

        event = super().transition(holder, to_status, reason)

        if to_status in DEBT_RELEASING_STATUSES:
            holder.release_debts()

        return event


def resolve_order_outcome(item_statuses: Iterable[ItemStatus]) -> OrderStatus | None:
    """Returns the final order status once every item is final, or ``None`` while any is not.

    All items ``LIQUIDADO`` closes the order as ``LIQUIDADO``; final items with at least one
    ``MANUAL`` close it as ``PENDENCIA_MANUAL`` (section 9.4).
    """

    statuses = list(item_statuses)
    if not statuses or not all(is_final_item_status(status) for status in statuses):
        return None

    if all(status is ItemStatus.LIQUIDADO for status in statuses):
        return OrderStatus.LIQUIDADO

    return OrderStatus.PENDENCIA_MANUAL
