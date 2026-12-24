"""Resposta do boleto: o que acontece com o débito quando o provedor emite, muda, já pagou ou falha."""

import logging
import uuid

import pytest
from app.domain.reasons import ReasonCode
from app.models import IDENTIFIER_MAX_LENGTH, OrderItem
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import BillStatus, ItemStatus, OrderStatus, RetryStep
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import FETCHER, NOW, PROTOCOL, build_ipva
from tests.support.database import load_order, outbox_rows
from tests.support.settlement import (
    BARCODE,
    BILL_AMOUNT,
    CHANGED_AMOUNT,
    SECOND_POSITION,
    bill_issued,
    bills_completed,
    get_item,
    raw_response,
    raw_response_rows,
    seed_settling_order,
    start_settlement,
    update_item,
)

BILLS_REQUESTED = "bills.requested"
SETTLEMENT_REQUESTED = "settlement.requested"
ITEM_RETRY = "payments.item.retry"
DEFAULT_MAX_ATTEMPTS = 5


async def _started(flow: OrderFlow, session_factory: SessionFactory) -> tuple[uuid.UUID, OrderItem]:
    """An order paid a moment ago: its first item waits for the answer of the provider."""

    order_id = await start_settlement(flow, session_factory)

    return order_id, await get_item(session_factory, order_id)


def _request_id(item: OrderItem) -> str:
    assert item.bill_request_id is not None

    return item.bill_request_id


async def test_issued_bill_is_stored_and_sent_to_the_bank(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o boleto é emitido, o código de barras e o valor ficam guardados e o pagamento do débito é pedido ao banco."""
    # Arrange
    order_id, item = await _started(flow, session_factory)

    # Act
    await flow.bills_consumer.handle(bill_issued(item.id, _request_id(item)))

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.LIQUIDANDO
    assert item.barcode == BARCODE
    assert item.bill_amount == BILL_AMOUNT
    assert item.bill_fetcher == FETCHER
    assert item.settlement_attempts == 1
    [row] = await outbox_rows(session_factory, SETTLEMENT_REQUESTED)
    assert row["routing_key"] == PROTOCOL
    assert row["envelope"]["data"]["settlement_id"] == str(item.id)
    assert row["envelope"]["data"]["amount"] == str(BILL_AMOUNT)
    assert row["envelope"]["data"]["attempt"] == 1


async def test_issued_bill_pays_the_amount_of_the_bill_even_if_it_differs_from_the_debt(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """O banco recebe o valor do boleto emitido, que é o que será pago pelo débito."""
    # Arrange
    order_id, item = await _started(flow, session_factory)

    # Act
    await flow.bills_consumer.handle(bill_issued(item.id, _request_id(item), amount=CHANGED_AMOUNT))

    # Assert
    [row] = await outbox_rows(session_factory, SETTLEMENT_REQUESTED)
    assert row["envelope"]["data"]["amount"] == str(CHANGED_AMOUNT)
    assert (await get_item(session_factory, order_id)).bill_amount == CHANGED_AMOUNT


async def test_raw_answers_of_the_provider_are_kept_for_audit(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """As respostas originais do provedor ficam guardadas para auditoria."""
    # Arrange
    _, item = await _started(flow, session_factory)
    answers = [raw_response(attempt=1), raw_response(attempt=2)]

    # Act
    await flow.bills_consumer.handle(bill_issued(item.id, _request_id(item), raw_responses=answers))

    # Assert
    rows = await raw_response_rows(session_factory)
    assert [(row.item_id, row.request_id, row.fetcher, row.attempt) for row in rows] == [
        (item.id, _request_id(item), FETCHER, 1),
        (item.id, _request_id(item), FETCHER, 2),
    ]
    assert rows[0].received_at == NOW
    assert rows[0].response["status_code"] == 200


async def test_long_fetcher_name_is_cut_to_fit_instead_of_losing_the_bill(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o provedor manda um nome muito longo, ele é encurtado e o boleto não se perde."""
    # Arrange
    order_id, item = await _started(flow, session_factory)
    long_name = "f" * (IDENTIFIER_MAX_LENGTH + 30)

    # Act
    await flow.bills_consumer.handle(bill_issued(item.id, _request_id(item), fetcher=long_name))

    # Assert
    item = await get_item(session_factory, order_id)
    assert item.status is ItemStatus.LIQUIDANDO
    assert item.bill_fetcher == long_name[:IDENTIFIER_MAX_LENGTH]


@pytest.mark.parametrize(
    ("bill_status", "reason"),
    [
        (BillStatus.AMOUNT_CHANGED, ReasonCode.BILL_AMOUNT_CHANGED),
        (BillStatus.ALREADY_PAID, ReasonCode.BILL_ALREADY_PAID),
    ],
)
async def test_changed_or_already_paid_debt_goes_to_manual_and_the_queue_moves_on(
    flow: OrderFlow, session_factory: SessionFactory, bill_status: BillStatus, reason: str
) -> None:
    """Se o valor do débito mudou ou ele já foi pago, o débito vai para análise da equipe e o próximo débito do pedido começa."""
    # Arrange
    order_id, item = await _started(flow, session_factory)

    # Act
    await flow.bills_consumer.handle(
        bills_completed(
            item.id, _request_id(item), bill_status, amount=CHANGED_AMOUNT, fetcher=FETCHER
        )
    )

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert (first.status, first.status_reason) == (ItemStatus.MANUAL, reason)
    assert first.bill_amount == CHANGED_AMOUNT
    assert first.bill_fetcher == FETCHER
    assert second.status is ItemStatus.GERANDO_BOLETO
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert await outbox_rows(session_factory, SETTLEMENT_REQUESTED) == []
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 2


async def test_manual_item_in_a_single_debt_order_leaves_the_order_pending_review(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o único débito do pedido vai para análise manual, o pedido fica com pendência manual."""
    # Arrange
    order_id = await start_settlement(flow, session_factory, debts=[build_ipva()])
    item = await get_item(session_factory, order_id)

    # Act
    await flow.bills_consumer.handle(
        bills_completed(item.id, _request_id(item), BillStatus.ALREADY_PAID, amount=BILL_AMOUNT)
    )

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.PENDENCIA_MANUAL
    assert order.status_reason == ReasonCode.ITEMS_NEED_REVIEW


async def test_provider_failure_schedules_a_new_attempt_and_holds_the_queue(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o provedor falha, o boleto é tentado de novo mais tarde e o próximo débito espera a vez."""
    # Arrange
    order_id, item = await _started(flow, session_factory)

    # Act
    await flow.bills_consumer.handle(bills_completed(item.id, _request_id(item), BillStatus.FAILED))

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert (first.status, first.status_reason) == (
        ItemStatus.AGENDADO,
        ReasonCode.BILL_PROVIDER_UNAVAILABLE,
    )
    assert first.retry_step is RetryStep.BILL
    assert second.status is ItemStatus.PENDENTE
    [row] = await outbox_rows(session_factory, ITEM_RETRY)
    assert row["envelope"]["data"] == {
        "item_id": str(first.id),
        "step": RetryStep.BILL.value,
        "attempt": 1,
    }


async def test_provider_failure_without_attempts_left_goes_to_manual_and_the_queue_moves_on(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o provedor falha pela última tentativa, o débito vai para análise manual sem perder o pagamento e o próximo débito começa."""
    # Arrange
    order_id, item = await _started(flow, session_factory)
    await update_item(session_factory, order_id, 1, bill_attempts=DEFAULT_MAX_ATTEMPTS)

    # Act
    await flow.bills_consumer.handle(bills_completed(item.id, _request_id(item), BillStatus.FAILED))

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert (first.status, first.status_reason) == (
        ItemStatus.MANUAL,
        ReasonCode.BILL_ATTEMPTS_EXHAUSTED,
    )
    assert second.status is ItemStatus.GERANDO_BOLETO
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert await outbox_rows(session_factory, ITEM_RETRY) == []


async def test_answer_of_an_old_attempt_is_ignored_but_its_raw_answers_are_kept(
    flow: OrderFlow, session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A resposta de uma tentativa antiga não muda o débito, mas as respostas originais dela ficam guardadas."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id, item = await _started(flow, session_factory)
    old_request = f"{item.id}-bill-0"

    # Act
    await flow.bills_consumer.handle(
        bill_issued(item.id, old_request, raw_responses=[raw_response()])
    )

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.GERANDO_BOLETO
    assert after.barcode is None
    assert await outbox_rows(session_factory, SETTLEMENT_REQUESTED) == []
    assert [row.request_id for row in await raw_response_rows(session_factory)] == [old_request]
    [record] = [r for r in caplog.records if r.message == "bill_result_ignored"]
    assert record.request_id == old_request
    assert record.item_status == ItemStatus.GERANDO_BOLETO.value


async def test_answer_for_an_item_that_did_not_start_yet_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Uma resposta de boleto para um débito que ainda nem começou é ignorada."""
    # Arrange
    order_id, _ = await _started(flow, session_factory)
    waiting = await get_item(session_factory, order_id, SECOND_POSITION)

    # Act
    await flow.bills_consumer.handle(bill_issued(waiting.id, f"{waiting.id}-bill-1"))

    # Assert
    after = await get_item(session_factory, order_id, SECOND_POSITION)
    assert after.status is ItemStatus.PENDENTE
    assert after.barcode is None


async def test_answer_for_an_order_that_is_not_being_settled_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Uma resposta de boleto para um pedido que já não está em liquidação é ignorada."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory,
        (ItemStatus.GERANDO_BOLETO, ItemStatus.PENDENTE),
        order_status=OrderStatus.PENDENCIA_MANUAL,
    )
    await update_item(session_factory, order_id, 1, bill_request_id="request-1", bill_attempts=1)
    item = await get_item(session_factory, order_id)

    # Act
    await flow.bills_consumer.handle(bill_issued(item.id, "request-1"))

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.GERANDO_BOLETO
    assert await outbox_rows(session_factory, SETTLEMENT_REQUESTED) == []


async def test_same_answer_delivered_twice_starts_one_settlement_and_keeps_one_audit_copy(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se a mesma resposta do boleto chega duas vezes, o pagamento é pedido uma só vez e a auditoria não duplica."""
    # Arrange
    order_id, item = await _started(flow, session_factory)
    envelope = bill_issued(item.id, _request_id(item), raw_responses=[raw_response()])
    await flow.bills_consumer.handle(envelope)

    # Act
    await flow.bills_consumer.handle(envelope)

    # Assert
    assert len(await outbox_rows(session_factory, SETTLEMENT_REQUESTED)) == 1
    assert len(await raw_response_rows(session_factory)) == 1
    assert (await get_item(session_factory, order_id)).settlement_attempts == 1


async def test_new_message_with_the_same_answer_is_ignored_and_keeps_one_audit_copy(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o provedor repete a resposta em outra mensagem, o débito não muda de novo e a auditoria não duplica."""
    # Arrange
    order_id, item = await _started(flow, session_factory)
    await flow.bills_consumer.handle(
        bill_issued(item.id, _request_id(item), raw_responses=[raw_response()])
    )

    # Act
    await flow.bills_consumer.handle(
        bill_issued(item.id, _request_id(item), raw_responses=[raw_response()])
    )

    # Assert
    assert len(await outbox_rows(session_factory, SETTLEMENT_REQUESTED)) == 1
    assert len(await raw_response_rows(session_factory)) == 1
    assert (await get_item(session_factory, order_id)).status is ItemStatus.LIQUIDANDO


@pytest.mark.parametrize("item_id", [str(uuid.uuid4()), "not-an-identifier"])
async def test_answer_for_an_unknown_item_is_ignored_with_a_warning(
    flow: OrderFlow,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
    item_id: str,
) -> None:
    """Uma resposta de boleto para um débito que não existe, ou com número inválido, é ignorada com um aviso."""
    # Arrange
    caplog.set_level(logging.WARNING)
    order_id, _ = await _started(flow, session_factory)
    envelope = bills_completed(uuid.uuid4(), "request-x", BillStatus.FAILED)
    envelope = envelope.model_copy(update={"data": {**envelope.data, "item_id": item_id}})

    # Act
    await flow.bills_consumer.handle(envelope)

    # Assert
    assert [r.message for r in caplog.records] == ["bill_result_for_unknown_item"]
    assert (await get_item(session_factory, order_id)).status is ItemStatus.GERANDO_BOLETO
    assert len(await outbox_rows(session_factory, ITEM_RETRY)) == 0
