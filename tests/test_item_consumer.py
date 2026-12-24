"""Fluxo comum dos consumidores de mensagens de débito: valida, aplica uma vez e avisa depois de salvar."""

import logging
import uuid
from typing import Any

import pytest
from app.consumers.item_consumer import ItemMessageConsumer
from app.models import processed_events_table
from app.observers import build_domain_event_publisher
from app.services.item_context import ItemUpdate
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.contracts.events import PAYMENTS_ITEM_RETRY, ItemRetryData
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import DomainEventPublisher, StatusChanged
from vehicle_debts_common.inbox import Inbox
from vehicle_debts_common.logging import get_log_context
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.builders import NOW
from tests.support.settlement import item_retry

QUEUE = "payments-api.test.item"
EXCHANGE = "test.item"
PROTOCOL = "PROTO-0001"
ITEM_ID = uuid.UUID("00000000-0000-0000-0000-000000000009")
ATTEMPT = 1
BROKEN = "handler-broke"


class BrokenHandlerError(RuntimeError):
    """Failure raised by the handler of the tests."""


class RecordingHandler:
    """Handler of the tests: records what it received and answers with a prepared update."""

    def __init__(self, update: ItemUpdate, *, fails: bool = False) -> None:
        self.received: list[ItemRetryData] = []
        self._update = update
        self._fails = fails

    async def apply(self, session: AsyncSession, data: ItemRetryData) -> ItemUpdate:
        """Records the payload; fails when told to."""

        self.received.append(data)
        if self._fails:
            raise BrokenHandlerError(BROKEN)

        return self._update


class ProbeConsumer(ItemMessageConsumer[ItemRetryData]):
    """Concrete consumer that only names its queue and contract."""

    consumer_name = QUEUE
    data_model = ItemRetryData


def _update() -> ItemUpdate:
    event = StatusChanged(
        entity="ITEM",
        entity_id=str(ITEM_ID),
        from_status=ItemStatus.PENDENTE,
        to_status=ItemStatus.GERANDO_BOLETO,
        occurred_at=NOW,
    )

    return ItemUpdate(protocol_id=PROTOCOL, events=[event])


def _consumer(
    session_factory: SessionFactory, handler: RecordingHandler, publisher: DomainEventPublisher
) -> ProbeConsumer:
    inbox = Inbox(processed_events_table, SystemClock())

    return ProbeConsumer(session_factory, inbox, publisher, handler)


async def _inbox_count(session_factory: SessionFactory) -> int:
    async with session_scope(session_factory) as session:
        result = await session.execute(select(func.count()).select_from(processed_events_table))

        return result.scalar_one()


def _changes(caplog: pytest.LogCaptureFixture) -> list[Any]:
    return [record for record in caplog.records if record.message == "status_changed"]


async def test_message_is_applied_and_its_changes_are_published_with_the_protocol(
    session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Uma mensagem de débito é aplicada uma vez e a mudança de situação fica registrada com o protocolo do pedido."""
    # Arrange
    caplog.set_level(logging.INFO)
    handler = RecordingHandler(_update())
    publisher = build_domain_event_publisher()
    contexts: list[dict[str, Any]] = []
    publisher.subscribe(StatusChanged, lambda _event: contexts.append(get_log_context()))
    consumer = _consumer(session_factory, handler, publisher)

    # Act
    await consumer.handle(item_retry(ITEM_ID, RetryStep.BILL, ATTEMPT))

    # Assert
    assert handler.received == [ItemRetryData(item_id=str(ITEM_ID), step=RetryStep.BILL, attempt=1)]
    changes = _changes(caplog)
    assert [change.to_status for change in changes] == [ItemStatus.GERANDO_BOLETO.value]
    assert [context["protocol_id"] for context in contexts] == [PROTOCOL]
    assert await _inbox_count(session_factory) == 1


async def test_redelivered_message_is_not_applied_nor_announced_again(
    session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Se o mesmo aviso chega duas vezes, o débito é alterado uma só vez e a mudança é registrada uma só vez."""
    # Arrange
    caplog.set_level(logging.INFO)
    handler = RecordingHandler(_update())
    consumer = _consumer(session_factory, handler, build_domain_event_publisher())
    envelope = item_retry(ITEM_ID, RetryStep.BILL, ATTEMPT)
    await consumer.handle(envelope)

    # Act
    await consumer.handle(envelope)

    # Assert
    assert len(handler.received) == 1
    assert len(_changes(caplog)) == 1
    assert await _inbox_count(session_factory) == 1


async def test_message_that_changed_nothing_publishes_nothing(
    session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Uma mensagem que não muda nada no débito não gera nenhum registro de mudança de situação."""
    # Arrange
    caplog.set_level(logging.INFO)
    handler = RecordingHandler(ItemUpdate())
    consumer = _consumer(session_factory, handler, build_domain_event_publisher())

    # Act
    await consumer.handle(item_retry(ITEM_ID, RetryStep.BILL, ATTEMPT))

    # Assert
    assert _changes(caplog) == []
    assert await _inbox_count(session_factory) == 1


async def test_failure_while_applying_leaves_no_trace_and_lets_the_message_return(
    session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Se algo falha ao aplicar a mensagem, nada é salvo nem registrado e ela pode ser entregue de novo."""
    # Arrange
    caplog.set_level(logging.INFO)
    handler = RecordingHandler(_update(), fails=True)
    consumer = _consumer(session_factory, handler, build_domain_event_publisher())

    # Act / Assert
    with pytest.raises(BrokenHandlerError):
        await consumer.handle(item_retry(ITEM_ID, RetryStep.BILL, ATTEMPT))
    assert _changes(caplog) == []
    assert await _inbox_count(session_factory) == 0


async def test_message_with_an_invalid_content_is_refused_before_anything_is_applied(
    session_factory: SessionFactory,
) -> None:
    """Uma mensagem com conteúdo fora do combinado é recusada e nada é aplicado."""
    # Arrange
    handler = RecordingHandler(_update())
    consumer = _consumer(session_factory, handler, build_domain_event_publisher())
    envelope = Envelope.create(PAYMENTS_ITEM_RETRY, {"item_id": str(ITEM_ID), "step": "UNKNOWN"})

    # Act / Assert
    with pytest.raises(ValidationError):
        await consumer.handle(envelope)
    assert handler.received == []
    assert await _inbox_count(session_factory) == 0


async def test_message_published_on_the_broker_reaches_the_consumer(
    session_factory: SessionFactory,
) -> None:
    """Uma mensagem publicada na fila do consumidor é entregue e aplicada."""
    # Arrange
    handler = RecordingHandler(ItemUpdate())
    consumer = _consumer(session_factory, handler, build_domain_event_publisher())
    bus = InMemoryMessageBus()
    await bus.subscribe(QUEUE, consumer.handle)

    # Act
    await bus.publish(EXCHANGE, item_retry(ITEM_ID, RetryStep.SETTLEMENT, ATTEMPT))

    # Assert
    assert [data.step for data in handler.received] == [RetryStep.SETTLEMENT]
