"""Observers of order status changes (Observer pattern).

Two kinds of subscribers exist because they have different consistency needs:

* **After commit, in memory** (``DomainEventPublisher`` of the common library): reactions that may
  be lost without harm, such as the structured log of every status change. The state machines
  return ``StatusChanged`` events and the services publish them *after* the transaction commits,
  so a log line never describes a rolled back change.
* **Inside the transaction** (``OrderPaidNotifier``, below): reactions that must be atomic with
  the payment confirmation. The settlement start (T-25) is one: if it ran after the commit, a
  crash in between would leave a paid order that never starts settling. Observers receive the
  session of the transaction that moves the order to ``EM_LIQUIDACAO``, with the order row locked,
  and write their own changes (state, outbox) in it; they never commit.
"""

import logging
from collections.abc import Iterable
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged, log_status_change
from vehicle_debts_common.logging import log_context

from app.models import Order

logger = logging.getLogger(__name__)


def build_domain_event_publisher() -> DomainEventPublisher:
    """Creates the in-memory publisher with the log as its default subscriber."""

    publisher = DomainEventPublisher()
    publisher.subscribe(StatusChanged, log_status_change)

    return publisher


def publish_status_changes(
    publisher: DomainEventPublisher,
    events: Iterable[StatusChanged],
    protocol_id: str | None = None,
) -> None:
    """Publishes the events of a committed transaction with the protocol in the log context.

    Args:
        publisher: Publisher of the in-memory domain events.
        events: Events returned by the state machines during the transaction.
        protocol_id: Protocol of the order, added to every log line (RNF-5) when known.
    """

    context = {"protocol_id": protocol_id} if protocol_id else {}
    with log_context(**context):
        for event in events:
            publisher.publish(event)


class OrderPaidObserver(Protocol):
    """Reacts to a confirmed payment inside the transaction that moved the order."""

    async def on_order_paid(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        """Runs when the order just went to ``EM_LIQUIDACAO``.

        Must be idempotent per order (the notifier runs once per transition, but a transaction
        may be retried) and must not commit. An exception rolls back the whole confirmation, so
        the payment event is redelivered and processed again.

        Args:
            session: Session of the confirmation transaction.
            order: The order, locked, already in ``EM_LIQUIDACAO`` with its items loaded.

        Returns:
            The status changes the observer made (items...), published after the commit.
        """


class OrderPaidNotifier:
    """Subject of the in-transaction ``OrderPaid`` reaction (T-25 subscribes the settlement)."""

    def __init__(self) -> None:
        """Creates a notifier without observers."""

        self._observers: list[OrderPaidObserver] = []

    def subscribe(self, observer: OrderPaidObserver) -> None:
        """Registers an observer (once); observers run in subscription order."""

        if observer not in self._observers:
            self._observers.append(observer)

    async def notify(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        """Runs every observer and returns the status changes they made.

        A failing observer is **not** contained: it must abort the confirmation so the work is
        retried, unlike the log subscribers of ``DomainEventPublisher``.
        """

        events: list[StatusChanged] = []
        for observer in self._observers:
            events.extend(await observer.on_order_paid(session, order))

        return events
