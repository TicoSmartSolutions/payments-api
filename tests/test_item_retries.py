"""Nova tentativa agendada: quando chega a hora, o passo do débito é repetido só se ainda for o esperado."""

import logging
import uuid

import pytest
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus, RetryStep
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import NOW
from tests.support.database import outbox_rows
from tests.support.settlement import (
    BARCODE,
    BILL_AMOUNT,
    get_item,
    item_retry,
    seed_settling_order,
    update_item,
)

BILLS_REQUESTED = "bills.requested"
SETTLEMENT_REQUESTED = "settlement.requested"
WITH_BILL = {"barcode": BARCODE, "bill_amount": BILL_AMOUNT}


async def _scheduled(
    session_factory: SessionFactory,
    step: RetryStep,
    attempts: int = 1,
    *,
    order_status: OrderStatus = OrderStatus.EM_LIQUIDACAO,
    with_bill: bool = False,
) -> uuid.UUID:
    """An order whose first item waits (``AGENDADO``) to retry the step after ``attempts``."""

    order_id = await seed_settling_order(
        session_factory, (ItemStatus.AGENDADO, ItemStatus.PENDENTE), order_status=order_status
    )
    counter = "bill_attempts" if step is RetryStep.BILL else "settlement_attempts"
    bill = WITH_BILL if with_bill else {}
    await update_item(
        session_factory,
        order_id,
        1,
        retry_step=step,
        retry_at=NOW,
        **{counter: attempts},
        **bill,
    )

    return order_id


async def test_scheduled_bill_retry_asks_the_provider_for_the_bill_again(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando chega a hora de tentar o boleto de novo, o débito volta a gerar o boleto com um novo pedido ao provedor."""
    # Arrange
    order_id = await _scheduled(session_factory, RetryStep.BILL)
    item = await get_item(session_factory, order_id)

    # Act
    await flow.item_retry_consumer.handle(item_retry(item.id, RetryStep.BILL, 1))

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.GERANDO_BOLETO
    assert after.bill_attempts == 2
    assert after.retry_step is None
    [row] = await outbox_rows(session_factory, BILLS_REQUESTED)
    assert row["envelope"]["data"]["request_id"] == f"{item.id}-bill-2"


async def test_scheduled_settlement_retry_asks_the_bank_to_pay_again_with_the_same_key(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando chega a hora de tentar o pagamento de novo, o banco é chamado outra vez com a mesma chave do débito."""
    # Arrange
    order_id = await _scheduled(session_factory, RetryStep.SETTLEMENT, 2, with_bill=True)
    item = await get_item(session_factory, order_id)

    # Act
    await flow.item_retry_consumer.handle(item_retry(item.id, RetryStep.SETTLEMENT, 2))

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.LIQUIDANDO
    assert after.settlement_attempts == 3
    [row] = await outbox_rows(session_factory, SETTLEMENT_REQUESTED)
    assert row["envelope"]["data"]["settlement_id"] == str(item.id)
    assert row["envelope"]["data"]["attempt"] == 3


@pytest.mark.parametrize(
    ("order_status", "step", "message_step", "message_attempt"),
    [
        pytest.param(
            OrderStatus.EM_LIQUIDACAO, RetryStep.BILL, RetryStep.BILL, 1, id="old-attempt"
        ),
        pytest.param(
            OrderStatus.EM_LIQUIDACAO, RetryStep.BILL, RetryStep.SETTLEMENT, 2, id="other-step"
        ),
        pytest.param(
            OrderStatus.PENDENCIA_MANUAL, RetryStep.BILL, RetryStep.BILL, 2, id="order-closed"
        ),
        pytest.param(
            OrderStatus.EM_LIQUIDACAO,
            RetryStep.SETTLEMENT,
            RetryStep.SETTLEMENT,
            2,
            id="settlement-without-bill",
        ),
    ],
)
async def test_retry_that_is_not_the_one_awaited_is_ignored(
    flow: OrderFlow,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
    order_status: OrderStatus,
    step: RetryStep,
    message_step: RetryStep,
    message_attempt: int,
) -> None:
    """Uma nova tentativa que não é a esperada pelo débito (antiga, de outra etapa, de pedido encerrado ou sem boleto) é ignorada."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id = await _scheduled(session_factory, step, 2, order_status=order_status)
    item = await get_item(session_factory, order_id)

    # Act
    await flow.item_retry_consumer.handle(item_retry(item.id, message_step, message_attempt))

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.AGENDADO
    assert after.retry_step is step
    assert await outbox_rows(session_factory, BILLS_REQUESTED) == []
    assert await outbox_rows(session_factory, SETTLEMENT_REQUESTED) == []
    [record] = [r for r in caplog.records if r.message == "item_retry_ignored"]
    assert record.item_status == ItemStatus.AGENDADO.value


async def test_retry_for_an_item_that_already_moved_on_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o débito já seguiu adiante, uma nova tentativa que chega atrasada não começa outro passo."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory, (ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE)
    )
    await update_item(session_factory, order_id, 1, bill_attempts=2)
    item = await get_item(session_factory, order_id)

    # Act
    await flow.item_retry_consumer.handle(item_retry(item.id, RetryStep.BILL, 2))

    # Assert
    assert (await get_item(session_factory, order_id)).bill_attempts == 2
    assert await outbox_rows(session_factory, BILLS_REQUESTED) == []


async def test_same_retry_delivered_twice_starts_the_step_once(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se a mesma nova tentativa chega duas vezes, o passo do débito começa uma só vez."""
    # Arrange
    order_id = await _scheduled(session_factory, RetryStep.BILL)
    item = await get_item(session_factory, order_id)
    envelope = item_retry(item.id, RetryStep.BILL, 1)
    await flow.item_retry_consumer.handle(envelope)

    # Act
    await flow.item_retry_consumer.handle(envelope)

    # Assert
    assert (await get_item(session_factory, order_id)).bill_attempts == 2
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 1


async def test_new_message_for_a_retry_already_done_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se outra mensagem pede a mesma nova tentativa depois que ela já aconteceu, o débito não começa outro boleto."""
    # Arrange
    order_id = await _scheduled(session_factory, RetryStep.BILL)
    item = await get_item(session_factory, order_id)
    await flow.item_retry_consumer.handle(item_retry(item.id, RetryStep.BILL, 1))

    # Act
    await flow.item_retry_consumer.handle(item_retry(item.id, RetryStep.BILL, 1))

    # Assert
    assert (await get_item(session_factory, order_id)).bill_attempts == 2
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 1


@pytest.mark.parametrize("item_id", [str(uuid.uuid4()), "not-an-identifier"])
async def test_retry_for_an_unknown_item_is_ignored_with_a_warning(
    flow: OrderFlow,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
    item_id: str,
) -> None:
    """Uma nova tentativa para um débito que não existe, ou com número inválido, é ignorada com um aviso."""
    # Arrange
    caplog.set_level(logging.WARNING)

    # Act
    await flow.item_retry_consumer.handle(item_retry(item_id, RetryStep.BILL, 1))

    # Assert
    assert [r.message for r in caplog.records] == ["item_retry_for_unknown_item"]
    assert await outbox_rows(session_factory, BILLS_REQUESTED) == []
