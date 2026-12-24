"""Consumidor das respostas de boleto: ouve a fila certa e aplica a resposta ao débito."""

import uuid

import pytest
from app.consumers.bills import CONSUMER_NAME, BillsCompletedConsumer
from app.wiring import OrderFlow
from pydantic import ValidationError
from vehicle_debts_common.contracts.enums import ItemStatus
from vehicle_debts_common.contracts.events import BILLS_COMPLETED, BillsCompletedData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.database import outbox_rows
from tests.support.settlement import bill_issued, get_item, start_settlement

EXPECTED_QUEUE = "payments-api.bills.completed"


def test_consumer_listens_to_the_bill_answers_queue() -> None:
    """O consumidor ouve a fila das respostas de boleto e espera o conteúdo combinado para elas."""
    # Arrange / Act
    queue, model = BillsCompletedConsumer.consumer_name, BillsCompletedConsumer.data_model

    # Assert
    assert queue == CONSUMER_NAME == EXPECTED_QUEUE
    assert model is BillsCompletedData


async def test_bill_answer_published_on_the_broker_sends_the_item_to_the_bank(
    flow: OrderFlow, bus: InMemoryMessageBus, session_factory: SessionFactory
) -> None:
    """Quando chega a resposta do boleto, o débito passa a ser pago pelo banco."""
    # Arrange
    order_id = await start_settlement(flow, session_factory)
    item = await get_item(session_factory, order_id)
    assert item.bill_request_id is not None

    # Act
    await bus.publish("bills.completed", bill_issued(item.id, item.bill_request_id))

    # Assert
    assert (await get_item(session_factory, order_id)).status is ItemStatus.LIQUIDANDO
    assert len(await outbox_rows(session_factory, "settlement.requested")) == 1


async def test_bill_answer_with_invalid_content_is_refused(flow: OrderFlow) -> None:
    """Uma resposta de boleto com conteúdo fora do combinado é recusada."""
    # Arrange
    envelope = Envelope.create(BILLS_COMPLETED, {"item_id": str(uuid.uuid4())})

    # Act / Assert
    with pytest.raises(ValidationError):
        await flow.bills_consumer.handle(envelope)


async def test_bill_answer_that_keeps_failing_goes_to_the_dead_letter_queue(
    bus: InMemoryMessageBus,
) -> None:
    """Uma resposta de boleto que nunca consegue ser tratada é separada para análise de uma pessoa."""
    # Arrange
    envelope = Envelope.create(BILLS_COMPLETED, {"item_id": str(uuid.uuid4())})

    # Act
    await bus.publish("bills.completed", envelope)

    # Assert
    assert bus.dead_letters[CONSUMER_NAME] == [envelope]
