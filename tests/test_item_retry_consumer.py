"""Consumidor das novas tentativas agendadas: ouve a fila certa e refaz a etapa do débito."""

import uuid

from app.consumers.item_retry import CONSUMER_NAME, ItemRetryConsumer
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.contracts.events import PAYMENTS_ITEM_RETRY, ItemRetryData
from vehicle_debts_common.db import SessionFactory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.builders import NOW
from tests.support.database import outbox_rows
from tests.support.settlement import get_item, item_retry, seed_settling_order, update_item

EXPECTED_QUEUE = "payments-api.payments.item.retry"


def test_consumer_listens_to_the_retries_queue() -> None:
    """O consumidor ouve a fila das novas tentativas e espera o conteúdo combinado para elas."""
    # Arrange / Act
    queue, model = ItemRetryConsumer.consumer_name, ItemRetryConsumer.data_model

    # Assert
    assert queue == CONSUMER_NAME == EXPECTED_QUEUE
    assert model is ItemRetryData


async def test_retry_published_on_the_broker_asks_for_the_bill_again(
    bus: InMemoryMessageBus, session_factory: SessionFactory
) -> None:
    """Quando chega a hora da nova tentativa, um novo boleto é pedido para o débito."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory, (ItemStatus.AGENDADO, ItemStatus.PENDENTE)
    )
    await update_item(
        session_factory, order_id, 1, bill_attempts=1, retry_step=RetryStep.BILL, retry_at=NOW
    )
    item = await get_item(session_factory, order_id)

    # Act
    await bus.publish("payments.item.retry", item_retry(item.id, RetryStep.BILL, 1))

    # Assert
    assert (await get_item(session_factory, order_id)).status is ItemStatus.GERANDO_BOLETO
    assert len(await outbox_rows(session_factory, "bills.requested")) == 1


async def test_retry_that_keeps_failing_goes_to_the_dead_letter_queue(
    bus: InMemoryMessageBus,
) -> None:
    """Uma nova tentativa que nunca consegue ser tratada é separada para análise de uma pessoa."""
    # Arrange
    envelope = Envelope.create(PAYMENTS_ITEM_RETRY, {"item_id": str(uuid.uuid4())})

    # Act
    await bus.publish("payments.item.retry", envelope)

    # Assert
    assert bus.dead_letters[CONSUMER_NAME] == [envelope]
