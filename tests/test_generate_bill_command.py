"""Passo que pede o boleto de um débito: quando pode rodar e o que ele grava para o provedor."""

from datetime import datetime

import pytest
from app.domain.state_machine import InvalidTransitionError
from app.models import OrderItem
from vehicle_debts_common.contracts.enums import ItemStatus, RetryStep
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import FAMILY, FINE_ORIGINAL, IPVA_ORIGINAL, NOW, PLATE, PROTOCOL
from tests.support.database import load_order, outbox_rows
from tests.support.item_parts import ItemParts
from tests.support.settlement import (
    SECOND_POSITION,
    execute_command,
    get_item,
    seed_settling_order,
    update_item,
)

BILLS_REQUESTED = "bills.requested"


@pytest.mark.parametrize(
    ("status", "retry_step", "expected"),
    [
        (ItemStatus.PENDENTE, None, True),
        (ItemStatus.AGENDADO, RetryStep.BILL, True),
        (ItemStatus.AGENDADO, RetryStep.SETTLEMENT, False),
        (ItemStatus.GERANDO_BOLETO, None, False),
        (ItemStatus.PRONTO, None, False),
        (ItemStatus.LIQUIDANDO, None, False),
        (ItemStatus.LIQUIDADO, None, False),
        (ItemStatus.MANUAL, None, False),
    ],
)
def test_bill_step_only_runs_for_an_item_waiting_to_start_or_to_retry_the_bill(
    item_parts: ItemParts, status: ItemStatus, retry_step: RetryStep | None, expected: bool
) -> None:
    """O pedido de boleto só vale para o débito que ainda não começou ou que espera para tentar o boleto de novo."""
    # Arrange
    item = OrderItem(status=status, retry_step=retry_step)

    # Act
    runnable = item_parts.generate_bill.is_runnable(item)

    # Assert
    assert runnable is expected


async def test_starting_the_bill_moves_the_item_and_asks_the_provider_for_it(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Ao começar o primeiro débito, ele passa a gerar o boleto e o pedido de boleto sai com a família do provedor que achou a dívida."""
    # Arrange
    order_id = await seed_settling_order(session_factory)

    # Act
    events = await execute_command(session_factory, item_parts.generate_bill, order_id)

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.GERANDO_BOLETO
    assert item.bill_attempts == 1
    assert item.bill_request_id == f"{item.id}-bill-1"
    assert [(event.from_status, event.to_status) for event in events] == [
        (ItemStatus.PENDENTE, ItemStatus.GERANDO_BOLETO)
    ]
    [row] = await outbox_rows(session_factory, BILLS_REQUESTED)
    assert row["routing_key"] == PROTOCOL
    assert row["deliver_at"] is None
    assert datetime.fromisoformat(row["envelope"]["occurred_at"]) == NOW
    assert row["envelope"]["data"] == {
        "request_id": f"{item.id}-bill-1",
        "order_id": str(item.order_id),
        "item_id": str(item.id),
        "protocol_id": PROTOCOL,
        "plate": PLATE,
        "family": FAMILY,
        "debt": {
            "type": "IPVA",
            "original_amount": str(IPVA_ORIGINAL),
            "due_date": item.due_date.isoformat(),
        },
    }


async def test_retrying_the_bill_uses_a_new_request_and_forgets_the_schedule(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Quando chega a hora de tentar o boleto de novo, o débito é pedido outra vez com um número de pedido novo e a espera é esquecida."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    await update_item(
        session_factory,
        order_id,
        SECOND_POSITION,
        status=ItemStatus.AGENDADO,
        retry_step=RetryStep.BILL,
        retry_at=NOW,
        bill_attempts=1,
        bill_request_id="old-request",
    )

    # Act
    await execute_command(session_factory, item_parts.generate_bill, order_id, SECOND_POSITION)

    # Assert
    item = await get_item(session_factory, order_id, SECOND_POSITION)
    assert item.status is ItemStatus.GERANDO_BOLETO
    assert item.bill_attempts == 2
    assert item.bill_request_id == f"{item.id}-bill-2"
    assert item.retry_step is None
    assert item.retry_at is None
    [row] = await outbox_rows(session_factory, BILLS_REQUESTED)
    assert row["envelope"]["data"]["request_id"] == f"{item.id}-bill-2"
    assert row["envelope"]["data"]["debt"]["original_amount"] == str(FINE_ORIGINAL)


async def test_item_that_cannot_start_a_bill_changes_nothing(
    item_parts: ItemParts, session_factory: SessionFactory
) -> None:
    """Um débito que já foi liquidado não volta a pedir boleto e nada é gravado."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory, (ItemStatus.LIQUIDADO, ItemStatus.PENDENTE)
    )

    # Act
    with pytest.raises(InvalidTransitionError):
        await execute_command(session_factory, item_parts.generate_bill, order_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.items[0].status is ItemStatus.LIQUIDADO
    assert order.items[0].bill_attempts == 0
    assert await outbox_rows(session_factory, BILLS_REQUESTED) == []
