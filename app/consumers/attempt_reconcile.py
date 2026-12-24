"""Applies ``payments.attempt.reconcile`` (scheduled with every attempt) to the attempt (RN-19).

The lookup of the charge runs **before** the inbox transaction, so the HTTP call never holds a
database connection or a lock. The effect (applying the answer, or scheduling the next lookup)
and the inbox record share one transaction: a redelivery repeats at most a harmless lookup, never
a second chain of lookups.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged
from vehicle_debts_common.inbox import Inbox
from vehicle_debts_common.messaging.ports import Envelope

from app.events import AttemptReconcileData
from app.observers import publish_status_changes
from app.services.attempt_reconciliation import AttemptReconciliation

CONSUMER_NAME = "payments-api.payments.attempt.reconcile"


class AttemptReconcileConsumer:
    """Consumer of ``payments-api.payments.attempt.reconcile``."""

    def __init__(
        self,
        session_factory: SessionFactory,
        inbox: Inbox,
        reconciliation: AttemptReconciliation,
        publisher: DomainEventPublisher,
    ) -> None:
        """Creates the consumer.

        Args:
            session_factory: Factory of database sessions.
            inbox: Records processed events (idempotent consumer).
            reconciliation: Looks the charge up and applies the answer.
            publisher: Publisher of the in-memory status change events (after the commit).
        """

        self._session_factory = session_factory
        self._inbox = inbox
        self._reconciliation = reconciliation
        self._publisher = publisher

    async def handle(self, envelope: Envelope) -> None:
        """Processes one event once; an exception makes the broker redeliver it."""

        data = AttemptReconcileData.model_validate(envelope.data)
        lookup = await self._reconciliation.lookup(uuid.UUID(data.attempt_id))
        if lookup is None:
            return

        events: list[StatusChanged] = []

        async def effect(session: AsyncSession) -> None:
            events.extend(
                await self._reconciliation.apply(session, lookup, next_round=data.round + 1)
            )

        processed = await self._inbox.process(
            self._session_factory, CONSUMER_NAME, envelope, effect
        )
        if processed:
            publish_status_changes(self._publisher, events, lookup.protocol_id)
