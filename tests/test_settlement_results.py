"""Resposta do banco: o que acontece com o débito quando o banco paga, reagenda ou pede análise manual."""

import logging
import uuid
from collections.abc import Sequence

import pytest
from app.domain.reasons import ReasonCode, SettlementReasonCode
from app.models import IDENTIFIER_MAX_LENGTH, REASON_MAX_LENGTH, OrderItem
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.debts import InternalDebt
from vehicle_debts_common.contracts.enums import (
    ItemStatus,
    OrderStatus,
    RetryStep,
    SettlementResult,
)
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import NOW, build_ipva
from tests.support.database import load_order, outbox_rows
from tests.support.settlement import (
    BANK,
    BILL_AMOUNT,
    RECEIPT,
    SECOND_POSITION,
    bill_issued,
    get_item,
    seed_settling_order,
    settled,
    settlement_completed,
    start_settlement,
    update_item,
)

BILLS_REQUESTED = "bills.requested"
ITEM_RETRY = "payments.item.retry"
DEFAULT_MAX_ATTEMPTS = 5
BANK_OPENS_AT = NOW.replace(hour=23)


async def _settling(
    flow: OrderFlow, session_factory: SessionFactory, debts: Sequence[InternalDebt] | None = None
) -> tuple[uuid.UUID, OrderItem]:
    """An order whose first item has its bill issued and waits for the answer of the bank."""

    order_id = await start_settlement(flow, session_factory, debts)
    item = await get_item(session_factory, order_id)
    assert item.bill_request_id is not None
    await flow.bills_consumer.handle(bill_issued(item.id, item.bill_request_id))

    return order_id, await get_item(session_factory, order_id)


async def test_settled_item_keeps_the_bank_and_the_receipt_and_the_next_item_starts(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o banco confirma o pagamento, o débito fica liquidado com banco e comprovante e o próximo débito do pedido começa."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)

    # Act
    await flow.settlement_consumer.handle(settled(item.id))

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert first.status is ItemStatus.LIQUIDADO
    assert (first.bank, first.receipt) == (BANK, RECEIPT)
    assert first.status_reason is None
    assert second.status is ItemStatus.GERANDO_BOLETO
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 2


async def test_settling_the_only_item_closes_the_order_as_settled(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o único débito do pedido é liquidado, o pedido inteiro fica liquidado."""
    # Arrange
    order_id, item = await _settling(flow, session_factory, [build_ipva()])

    # Act
    await flow.settlement_consumer.handle(settled(item.id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.LIQUIDADO
    assert order.status_reason is None


async def test_reschedule_answer_waits_for_the_time_given_by_the_bank_and_holds_the_queue(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o banco está fora do horário, o pagamento é reagendado para a abertura e o próximo débito espera a vez."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    envelope = settlement_completed(
        item.id,
        1,
        SettlementResult.RESCHEDULE,
        retry_at=BANK_OPENS_AT,
        reason=SettlementReasonCode.BANK_CLOSED,
    )

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert (first.status, first.status_reason) == (
        ItemStatus.AGENDADO,
        SettlementReasonCode.BANK_CLOSED,
    )
    assert (first.retry_step, first.retry_at) == (RetryStep.SETTLEMENT, BANK_OPENS_AT)
    assert second.status is ItemStatus.PENDENTE
    [row] = await outbox_rows(session_factory, ITEM_RETRY)
    assert row["deliver_at"] == BANK_OPENS_AT
    assert row["envelope"]["data"]["step"] == RetryStep.SETTLEMENT.value


async def test_reschedule_answer_without_a_reason_uses_the_generic_reschedule_reason(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o banco reagenda sem explicar, o débito mostra o motivo genérico de pagamento reagendado."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    envelope = settlement_completed(item.id, 1, SettlementResult.RESCHEDULE, retry_at=BANK_OPENS_AT)

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status_reason == ReasonCode.SETTLEMENT_RESCHEDULED


async def test_reschedule_without_attempts_left_goes_to_manual_and_the_queue_moves_on(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o banco pede para reagendar pela última tentativa, o débito vai para análise manual e o próximo débito começa."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    await update_item(session_factory, order_id, 1, settlement_attempts=DEFAULT_MAX_ATTEMPTS)
    envelope = settlement_completed(
        item.id,
        DEFAULT_MAX_ATTEMPTS,
        SettlementResult.RESCHEDULE,
        retry_at=BANK_OPENS_AT,
        reason=SettlementReasonCode.BANK_UNAVAILABLE,
    )

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert (first.status, first.status_reason) == (
        ItemStatus.MANUAL,
        ReasonCode.SETTLEMENT_ATTEMPTS_EXHAUSTED,
    )
    assert second.status is ItemStatus.GERANDO_BOLETO
    assert await outbox_rows(session_factory, ITEM_RETRY) == []


async def test_uncertain_payment_without_attempts_left_keeps_its_reason_for_a_person_to_check(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se na última tentativa não se sabe se o banco pagou, o débito vai para análise manual mantendo esse motivo."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    await update_item(session_factory, order_id, 1, settlement_attempts=DEFAULT_MAX_ATTEMPTS)
    envelope = settlement_completed(
        item.id,
        DEFAULT_MAX_ATTEMPTS,
        SettlementResult.RESCHEDULE,
        retry_at=BANK_OPENS_AT,
        reason=SettlementReasonCode.OUTCOME_UNCERTAIN,
    )

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    after = await get_item(session_factory, order_id)
    assert (after.status, after.status_reason) == (
        ItemStatus.MANUAL,
        SettlementReasonCode.OUTCOME_UNCERTAIN,
    )


async def test_manual_answer_sends_the_item_to_manual_with_the_reason_of_the_bank(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o banco recusa de forma definitiva, o débito vai para análise manual com o motivo do banco e o próximo débito começa."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    envelope = settlement_completed(
        item.id, 1, SettlementResult.MANUAL, bank=BANK, reason="bill_not_payable"
    )

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    order = await load_order(session_factory, order_id)
    first, second = order.items
    assert (first.status, first.status_reason) == (ItemStatus.MANUAL, "bill_not_payable")
    assert first.bank == BANK
    assert first.receipt is None
    assert second.status is ItemStatus.GERANDO_BOLETO


async def test_manual_answer_in_a_single_debt_order_leaves_the_order_pending_review(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Quando o único débito do pedido vai para análise manual, o pedido fica com pendência manual e o pagamento do cliente não é desfeito."""
    # Arrange
    order_id, item = await _settling(flow, session_factory, [build_ipva()])
    envelope = settlement_completed(item.id, 1, SettlementResult.MANUAL, reason="bill_not_payable")

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.PENDENCIA_MANUAL
    assert order.status_reason == ReasonCode.ITEMS_NEED_REVIEW
    assert order.paid_at is not None


async def test_long_texts_of_the_bank_are_cut_to_fit_instead_of_losing_the_answer(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se o banco manda textos muito longos, eles são encurtados e a resposta não se perde."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    long_bank = "b" * (IDENTIFIER_MAX_LENGTH + 20)
    long_reason = "r" * (REASON_MAX_LENGTH + 20)
    envelope = settlement_completed(
        item.id, 1, SettlementResult.MANUAL, bank=long_bank, reason=long_reason
    )

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    after = await get_item(session_factory, order_id)
    assert after.status is ItemStatus.MANUAL
    assert after.bank == long_bank[:IDENTIFIER_MAX_LENGTH]
    assert after.status_reason == long_reason[:REASON_MAX_LENGTH]


async def test_settled_answer_of_an_old_attempt_is_ignored_with_a_warning(
    flow: OrderFlow, session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Se chega a confirmação de uma tentativa antiga, o débito não muda e fica um aviso de que o banco pagou sem o débito saber."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id, item = await _settling(flow, session_factory)

    # Act
    await flow.settlement_consumer.handle(settled(item.id, attempt=2))

    # Assert
    assert (await get_item(session_factory, order_id)).status is ItemStatus.LIQUIDANDO
    [record] = [r for r in caplog.records if r.message == "settlement_result_ignored"]
    assert record.levelno == logging.WARNING
    assert record.result == SettlementResult.SETTLED.value


async def test_other_answer_of_an_old_attempt_is_ignored_with_an_information_log(
    flow: OrderFlow, session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Se chega um reagendamento de uma tentativa antiga, o débito não muda e o registro é apenas informativo."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id, item = await _settling(flow, session_factory)
    envelope = settlement_completed(item.id, 2, SettlementResult.RESCHEDULE, retry_at=BANK_OPENS_AT)

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    assert (await get_item(session_factory, order_id)).status is ItemStatus.LIQUIDANDO
    [record] = [r for r in caplog.records if r.message == "settlement_result_ignored"]
    assert record.levelno == logging.INFO
    assert await outbox_rows(session_factory, ITEM_RETRY) == []


async def test_answer_for_an_item_that_is_not_being_settled_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Uma resposta do banco para um débito que ainda nem começou é ignorada."""
    # Arrange
    order_id, _ = await _settling(flow, session_factory)
    waiting = await get_item(session_factory, order_id, SECOND_POSITION)

    # Act
    await flow.settlement_consumer.handle(settled(waiting.id))

    # Assert
    assert (
        await get_item(session_factory, order_id, SECOND_POSITION)
    ).status is ItemStatus.PENDENTE


async def test_answer_for_an_order_that_is_not_being_settled_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Uma resposta do banco para um pedido que já não está em liquidação é ignorada."""
    # Arrange
    order_id = await seed_settling_order(
        session_factory,
        (ItemStatus.LIQUIDANDO, ItemStatus.PENDENTE),
        order_status=OrderStatus.PENDENCIA_MANUAL,
    )
    await update_item(session_factory, order_id, 1, settlement_attempts=1)
    item = await get_item(session_factory, order_id)

    # Act
    await flow.settlement_consumer.handle(settled(item.id))

    # Assert
    assert (await get_item(session_factory, order_id)).status is ItemStatus.LIQUIDANDO


async def test_same_confirmation_delivered_twice_changes_the_item_once(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se a mesma confirmação do banco chega duas vezes, o débito é liquidado uma só vez e só um próximo débito começa."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    envelope = settled(item.id)
    await flow.settlement_consumer.handle(envelope)

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    order = await load_order(session_factory, order_id)
    assert [i.status for i in order.items] == [ItemStatus.LIQUIDADO, ItemStatus.GERANDO_BOLETO]
    assert len(await outbox_rows(session_factory, BILLS_REQUESTED)) == 2


async def test_confirmation_after_the_item_was_already_settled_is_ignored(
    flow: OrderFlow, session_factory: SessionFactory
) -> None:
    """Se uma nova mensagem repete a confirmação de um débito já liquidado, nada muda."""
    # Arrange
    order_id, item = await _settling(flow, session_factory)
    await flow.settlement_consumer.handle(settled(item.id))

    # Act
    await flow.settlement_consumer.handle(settled(item.id))

    # Assert
    order = await load_order(session_factory, order_id)
    assert [i.status for i in order.items] == [ItemStatus.LIQUIDADO, ItemStatus.GERANDO_BOLETO]
    assert order.items[0].bill_amount == BILL_AMOUNT


@pytest.mark.parametrize("item_id", [str(uuid.uuid4()), "not-an-identifier"])
async def test_answer_for_an_unknown_item_is_ignored_with_a_warning(
    flow: OrderFlow,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
    item_id: str,
) -> None:
    """Uma resposta do banco para um débito que não existe, ou com número inválido, é ignorada com um aviso."""
    # Arrange
    caplog.set_level(logging.WARNING)
    order_id, item = await _settling(flow, session_factory)
    envelope = settled(item.id)
    envelope = envelope.model_copy(update={"data": {**envelope.data, "item_id": item_id}})

    # Act
    await flow.settlement_consumer.handle(envelope)

    # Assert
    assert [r.message for r in caplog.records] == ["settlement_result_for_unknown_item"]
    assert (await get_item(session_factory, order_id)).status is ItemStatus.LIQUIDANDO
