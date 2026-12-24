"""Consumidor das respostas do banco: ouve a fila certa e aplica a resposta ao débito."""

import uuid

from app.consumers.settlement import CONSUMER_NAME, SettlementCompletedConsumer
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus
from vehicle_debts_common.contracts.events import SETTLEMENT_COMPLETED, SettlementCompletedData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.database import load_order
from tests.support.settlement import get_item, seed_settling_order, settled, update_item

EXPECTED_QUEUE = "payments-api.settlement.completed"


def test_consumer_listens_to_the_bank_answers_queue() -> None:
    """O consumidor ouve a fila das respostas do banco e espera o conteúdo combinado para elas."""
    # Arrange / Act
    queue = SettlementCompletedConsumer.consumer_name
    model = SettlementCompletedConsumer.data_model

    # Assert
    assert queue == CONSUMER_NAME == EXPECTED_QUEUE
    assert model is SettlementCompletedData


async def test_bank_answer_published_on_the_broker_settles_the_item(
    bus: InMemoryMessageBus, session_factory: SessionFactory
) -> None:
    """Quando o banco avisa que pagou, o débito fica liquidado e o próximo débito começa."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory, (ItemStatus.LIQUIDANDO, ItemStatus.PENDENTE)
    )
    await update_item(session_factory, order_id, 1, settlement_attempts=1)
    item = await get_item(session_factory, order_id)

    # Act
    await bus.publish("settlement.completed", settled(item.id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert [i.status for i in order.items] == [ItemStatus.LIQUIDADO, ItemStatus.GERANDO_BOLETO]


async def test_bank_answer_that_keeps_failing_goes_to_the_dead_letter_queue(
    bus: InMemoryMessageBus,
) -> None:
    """Uma resposta do banco que nunca consegue ser tratada é separada para análise de uma pessoa."""
    # Arrange
    envelope = Envelope.create(SETTLEMENT_COMPLETED, {"item_id": str(uuid.uuid4())})

    # Act
    await bus.publish("settlement.completed", envelope)

    # Assert
    assert bus.dead_letters[CONSUMER_NAME] == [envelope]
