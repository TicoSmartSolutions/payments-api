"""Passo que pede ao banco o pagamento do boleto de um débito (liquidação)."""

import pytest
from app.domain.state_machine import InvalidTransitionError
from app.models import OrderItem
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import NOW, PROTOCOL
from tests.support.database import outbox_rows
from tests.support.item_parts import ItemParts
from tests.support.settlement import (
    BARCODE,
    BILL_AMOUNT,
    execute_command,
    get_item,
    seed_settling_order,
    update_item,
)

SETTLEMENT_REQUESTED = "settlement.requested"
WITH_BILL = {"barcode": BARCODE, "bill_amount": BILL_AMOUNT}


@pytest.mark.parametrize(
    ("status", "retry_step", "has_bill", "expected"),
    [
        (ItemStatus.PRONTO, None, True, True),
        (ItemStatus.AGENDADO, RetryStep.SETTLEMENT, True, True),
        (ItemStatus.AGENDADO, RetryStep.BILL, True, False),
        (ItemStatus.PENDENTE, None, True, False),
        (ItemStatus.GERANDO_BOLETO, None, True, False),
        (ItemStatus.LIQUIDANDO, None, True, False),
        (ItemStatus.PRONTO, None, False, False),
        (ItemStatus.AGENDADO, RetryStep.SETTLEMENT, False, False),
    ],
)
def test_settlement_step_only_runs_for_an_item_with_a_bill_waiting_to_be_paid(
    item_parts: ItemParts,
    status: ItemStatus,
    retry_step: RetryStep | None,
    has_bill: bool,
    expected: bool,
) -> None:
    """O pagamento só pode ser pedido ao banco para o débito que tem boleto e está pronto ou esperando para tentar o pagamento de novo."""
    # Arrange
    bill = WITH_BILL if has_bill else {}
    item = OrderItem(status=status, retry_step=retry_step, **bill)

    # Act
    runnable = item_parts.settle_item.is_runnable(item)

    # Assert
    assert runnable is expected


async def test_settling_a_ready_item_asks_the_bank_to_pay_the_bill_with_the_item_as_key(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando o boleto está pronto, o pagamento é pedido ao banco pelo valor do boleto e o número do débito é a chave que impede pagar duas vezes."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    await update_item(session_factory, order_id, 1, status=ItemStatus.PRONTO, **WITH_BILL)

    # Act
    events = await execute_command(session_factory, item_parts.settle_item, order_id)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.LIQUIDANDO
    assert item.settlement_attempts == 1
    assert [(event.from_status, event.to_status) for event in events] == [
        (ItemStatus.PRONTO, ItemStatus.LIQUIDANDO)
    ]
    [row] = await outbox_rows(session_factory, SETTLEMENT_REQUESTED)
    assert row["routing_key"] == PROTOCOL
    assert row["deliver_at"] is None
    assert row["envelope"]["data"] == {
        "settlement_id": str(item.id),
        "order_id": str(item.order_id),
        "item_id": str(item.id),
        "protocol_id": PROTOCOL,
        "debt_type": "IPVA",
        "amount": str(BILL_AMOUNT),
        "barcode": BARCODE,
        "attempt": 1,
    }


async def test_retrying_a_scheduled_settlement_passes_through_ready_and_keeps_the_same_key(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando chega a hora de tentar o pagamento de novo, o débito volta a ficar pronto, é cobrado com a mesma chave e a espera é esquecida."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    await update_item(
        session_factory,
        order_id,
        1,
        status=ItemStatus.AGENDADO,
        retry_step=RetryStep.SETTLEMENT,
        retry_at=NOW,
        settlement_attempts=2,
        **WITH_BILL,
    )

    # Act
    events = await execute_command(session_factory, item_parts.settle_item, order_id)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.LIQUIDANDO
    assert item.settlement_attempts == 3
    assert item.retry_step is None
    assert item.retry_at is None
    assert [(event.from_status, event.to_status) for event in events] == [
        (ItemStatus.AGENDADO, ItemStatus.PRONTO),
        (ItemStatus.PRONTO, ItemStatus.LIQUIDANDO),
    ]
    [row] = await outbox_rows(session_factory, SETTLEMENT_REQUESTED)
    assert row["envelope"]["data"]["settlement_id"] == str(item.id)
    assert row["envelope"]["data"]["attempt"] == 3


async def test_settling_an_item_without_a_bill_is_refused(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Um débito sem boleto nunca é enviado ao banco e nada é gravado."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    await update_item(session_factory, order_id, 1, status=ItemStatus.PRONTO)

    # Act
    with pytest.raises(ValueError, match="has no bill"):
        await execute_command(session_factory, item_parts.settle_item, order_id)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.PRONTO
    assert item.settlement_attempts == 0
    assert await outbox_rows(session_factory, SETTLEMENT_REQUESTED) == []


async def test_item_that_cannot_start_a_settlement_changes_nothing(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Um débito que ainda está gerando o boleto não pode ser enviado ao banco e nada é gravado."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory, (ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE)
    )
    await update_item(session_factory, order_id, 1, **WITH_BILL)

    # Act
    with pytest.raises(InvalidTransitionError):
        await execute_command(session_factory, item_parts.settle_item, order_id)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.GERANDO_BOLETO
    assert item.settlement_attempts == 0
    assert await outbox_rows(session_factory, SETTLEMENT_REQUESTED) == []
