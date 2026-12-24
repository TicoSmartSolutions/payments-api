"""Common flow of the consumers of item messages.

Every consumer of this family does the same: validate the payload, apply it once inside a
transaction recorded in the inbox (a redelivered message repeats nothing), and publish the status
changes after the commit. Only the payload model and the handler change, so each consumer is a
subclass that names its queue and contract and receives its handler (Template Method with the
variable step injected).
"""

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.base import ContractModel
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.events_bus import DomainEventPublisher
from vehicle_debts_common.inbox import Inbox
from vehicle_debts_common.messaging.ports import Envelope

from app.observers import publish_status_changes
from app.services.item_context import ItemUpdate


class ItemMessageHandler[D: ContractModel](Protocol):
    """Applies the payload of one message to the item inside the consumer's transaction."""

    async def apply(self, session: AsyncSession, data: D) -> ItemUpdate:
        """Applies the payload; the caller commits.

        Returns:
            The status changes to publish after the commit.
        """


class ItemMessageConsumer[D: ContractModel]:
    """Base of the consumers of ``bills.completed``, ``settlement.completed`` and item retries."""

    consumer_name: str
    """Queue name, also the name of the consumer in the inbox (set by the subclass)."""

    data_model: type[D]
    """Contract that ``Envelope.data`` must satisfy (set by the subclass)."""

    def __init__(
        self,
        session_factory: SessionFactory,
        inbox: Inbox,
        publisher: DomainEventPublisher,
        handler: ItemMessageHandler[D],
    ) -> None:
        """Creates the consumer.

        Args:
            session_factory: Factory of database sessions.
            inbox: Records processed events (idempotent consumer).
            publisher: Publisher of the in-memory status change events (after the commit).
            handler: Applies the payload to the item.
        """

        self._session_factory = session_factory
        self._inbox = inbox
        self._publisher = publisher
        self._handler = handler

    async def handle(self, envelope: Envelope) -> None:
        """Processes one message once; an exception makes the broker redeliver it."""

        data = self.data_model.model_validate(envelope.data)
        updates: list[ItemUpdate] = []

        async def effect(session: AsyncSession) -> None:
            updates.append(await self._handler.apply(session, data))

        processed = await self._inbox.process(
            self._session_factory, self.consumer_name, envelope, effect
        )
        if processed:
            update = updates[0]
            publish_status_changes(self._publisher, update.events, update.protocol_id)
