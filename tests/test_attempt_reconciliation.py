"""Reconciliation of charges without an answer: consulted at growing intervals until resolved."""

import logging
import uuid
from datetime import timedelta

import httpx
import pytest
from app.config import RECONCILE_DELAYS_SECONDS
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from app.services.attempt_reconciliation import ChargeLookup
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.checkout import CheckoutResponse, CheckoutStatus
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import StatusChanged

from tests.support.builders import (
    NOW,
    PROTOCOL,
    approved,
    declined,
    gateway_unavailable,
    pending_pix,
)
from tests.support.components import Components
from tests.support.config import set_config
from tests.support.database import load_order, outbox_rows
from tests.support.fakes import FakeCheckout
from tests.support.seed import AttemptSeed, seed_order

RECONCILE_EXCHANGE = "payments.attempt.reconcile"
CARD_PENDING = AttemptSeed(method=PaymentForm.CARTAO_CREDITO, installments=6, gateway="gateway-a")


async def _pending_attempt(
    session_factory: SessionFactory, seed: AttemptSeed = CARD_PENDING
) -> tuple[uuid.UUID, uuid.UUID]:
    order_id = await seed_order(session_factory, attempts=[seed])

    return order_id, (await load_order(session_factory, order_id)).attempts[0].id


async def _apply(
    components: Components,
    session_factory: SessionFactory,
    lookup: ChargeLookup,
    next_round: int | None,
) -> list[StatusChanged]:
    async with session_scope(session_factory) as session:
        return await components.reconciliation.apply(session, lookup, next_round=next_round)


def _chargeless(reason: str | None) -> httpx.Response:
    return gateway_unavailable(next_gateway=None, reason=reason)


@pytest.mark.parametrize(
    ("round_number", "delay"), [(1, 60), (2, 120), (3, 300), (4, 600), (5, 600), (9, 600)]
)
async def test_reconciliation_waits_longer_each_round_and_repeats_the_last_wait(
    components: Components, session_factory: SessionFactory, round_number: int, delay: int
) -> None:
    """Cada nova conferência da cobrança espera mais (1, 2, 5 e 10 minutos) e a última espera se repete."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)

    # Act
    async with session_scope(session_factory) as session:
        await components.reconciliation.schedule(
            session, attempt_id, order_id, PROTOCOL, round_number
        )

    # Assert
    [row] = await outbox_rows(session_factory, RECONCILE_EXCHANGE)
    assert row["deliver_at"] == NOW + timedelta(seconds=delay)
    assert row["routing_key"] == PROTOCOL
    assert row["envelope"]["data"] == {
        "attempt_id": str(attempt_id),
        "order_id": str(order_id),
        "round": round_number,
    }


async def test_waits_follow_the_configuration(
    components: Components, session_factory: SessionFactory, config: ConfigProxy
) -> None:
    """Se a equipe muda as esperas na configuração, a conferência passa a usar os novos tempos."""
    # Arrange
    await set_config(session_factory, config, RECONCILE_DELAYS_SECONDS, (5, 7))
    order_id, attempt_id = await _pending_attempt(session_factory)

    # Act
    async with session_scope(session_factory) as session:
        await components.reconciliation.schedule(session, attempt_id, order_id, PROTOCOL, 3)

    # Assert
    [row] = await outbox_rows(session_factory, RECONCILE_EXCHANGE)
    assert row["deliver_at"] == NOW + timedelta(seconds=7)


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (approved(), CheckoutStatus.APPROVED),
        (declined(), CheckoutStatus.DECLINED),
        (pending_pix(), CheckoutStatus.PENDING_PIX),
        (_chargeless("charge_not_found"), CheckoutStatus.GATEWAY_UNAVAILABLE),
    ],
)
async def test_lookup_returns_the_conclusive_answers_of_the_checkout(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    answer: httpx.Response,
    status: CheckoutStatus,
) -> None:
    """Quando o checkout informa o que aconteceu com a cobrança, a conferência guarda essa resposta."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)
    fake_checkout.on_lookup(answer)

    # Act
    lookup = await components.reconciliation.lookup(attempt_id)

    # Assert
    assert lookup is not None
    assert (lookup.order_id, lookup.protocol_id, lookup.attempt_id) == (
        order_id,
        PROTOCOL,
        attempt_id,
    )
    assert isinstance(lookup.answer, CheckoutResponse)
    assert lookup.answer.status is status
    assert fake_checkout.lookups[0].path.endswith(str(attempt_id))
    assert dict(fake_checkout.lookups[0].params) == {
        "method": "CARTAO_CREDITO",
        "gateway": "gateway-a",
    }


@pytest.mark.parametrize(
    "answer",
    [
        _chargeless(ReasonCode.PAYMENT_OUTCOME_UNKNOWN),
        _chargeless(None),
        httpx.Response(httpx.codes.SERVICE_UNAVAILABLE),
        httpx.ReadTimeout("no answer"),
    ],
    ids=["outcome-unknown", "no-reason", "server-error", "timeout"],
)
async def test_lookup_that_cannot_tell_what_happened_has_no_answer(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    answer: httpx.Response | Exception,
) -> None:
    """Se o checkout não consegue dizer o que houve com a cobrança, a conferência fica sem resposta."""
    # Arrange
    _, attempt_id = await _pending_attempt(session_factory)
    fake_checkout.on_lookup(answer, answer)

    # Act
    lookup = await components.reconciliation.lookup(attempt_id)

    # Assert
    assert lookup is not None
    assert lookup.answer is None


async def test_lookup_of_a_pix_attempt_does_not_send_a_gateway(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """A conferência de um PIX pergunta só a forma de pagamento, sem gateway."""
    # Arrange
    _, attempt_id = await _pending_attempt(session_factory, AttemptSeed())
    fake_checkout.on_lookup(pending_pix())

    # Act
    await components.reconciliation.lookup(attempt_id)

    # Assert
    assert dict(fake_checkout.lookups[0].params) == {"method": "PIX"}


async def test_lookup_of_an_attempt_that_already_has_a_result_does_nothing(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se a tentativa já foi resolvida, a conferência não pergunta nada ao checkout."""
    # Arrange
    _, attempt_id = await _pending_attempt(
        session_factory, AttemptSeed(status=AttemptStatus.APROVADA)
    )

    # Act
    lookup = await components.reconciliation.lookup(attempt_id)

    # Assert
    assert lookup is None
    assert fake_checkout.calls == []


async def test_lookup_of_an_unknown_attempt_is_logged_and_does_nothing(
    components: Components, fake_checkout: FakeCheckout, caplog: pytest.LogCaptureFixture
) -> None:
    """A conferência de uma tentativa que não existe é registrada e não pergunta nada ao checkout."""
    # Arrange / Act
    lookup = await components.reconciliation.lookup(uuid.uuid4())

    # Assert
    assert lookup is None
    assert fake_checkout.calls == []
    assert [r.message for r in caplog.records if r.levelno >= logging.ERROR] == [
        "reconcile_attempt_not_found"
    ]


async def test_approved_answer_confirms_the_payment(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se a conferência descobre que o cartão foi aprovado, o pagamento é confirmado e o pedido segue."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)
    fake_checkout.on_lookup(approved())
    lookup = await components.reconciliation.lookup(attempt_id)
    assert lookup is not None

    # Act
    events = await _apply(components, session_factory, lookup, next_round=2)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert len(events) == 2
    assert await outbox_rows(session_factory, RECONCILE_EXCHANGE) == []


async def test_charge_not_found_lets_the_customer_pay_again(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se não existe cobrança, a tentativa é liberada e o cliente pode pagar de novo."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)
    fake_checkout.on_lookup(_chargeless(ReasonCode.CHARGE_NOT_FOUND))
    lookup = await components.reconciliation.lookup(attempt_id)
    assert lookup is not None

    # Act
    await _apply(components, session_factory, lookup, next_round=2)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert order.attempts[0].status is AttemptStatus.INDISPONIVEL
    assert order.attempts[0].status_reason == ReasonCode.CHARGE_NOT_FOUND


@pytest.mark.parametrize(
    ("next_round", "level"), [(2, logging.WARNING), (4, logging.WARNING), (5, logging.ERROR)]
)
async def test_inconclusive_lookup_schedules_the_next_round_and_alerts_when_it_drags_on(
    components: Components,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
    next_round: int,
    level: int,
) -> None:
    """Sem resposta, a conferência é agendada de novo; depois de esgotar as esperas previstas, a equipe é alertada."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)
    lookup = ChargeLookup(order_id, PROTOCOL, attempt_id, None)

    # Act
    events = await _apply(components, session_factory, lookup, next_round=next_round)

    # Assert
    [row] = await outbox_rows(session_factory, RECONCILE_EXCHANGE)
    records = [r for r in caplog.records if r.message == "attempt_reconcile_rescheduled"]
    assert events == []
    assert row["envelope"]["data"]["round"] == next_round
    assert [r.levelno for r in records] == [level]
    assert (await load_order(session_factory, order_id)).attempts[
        0
    ].status is AttemptStatus.PENDENTE


async def test_inconclusive_lookup_without_a_next_round_schedules_nothing(
    components: Components, session_factory: SessionFactory
) -> None:
    """Quando quem chama já tem o próprio agendamento, uma conferência sem resposta não agenda outra."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)
    lookup = ChargeLookup(order_id, PROTOCOL, attempt_id, None)

    # Act
    await _apply(components, session_factory, lookup, next_round=None)

    # Assert
    assert await outbox_rows(session_factory, RECONCILE_EXCHANGE) == []


async def test_answer_for_an_attempt_that_was_resolved_meanwhile_is_dropped(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se a tentativa foi resolvida enquanto o checkout respondia, a resposta é descartada."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(
        session_factory, AttemptSeed(status=AttemptStatus.INDISPONIVEL)
    )
    answer = CheckoutResponse(status=CheckoutStatus.APPROVED, gateway="gateway-a")
    lookup = ChargeLookup(order_id, PROTOCOL, attempt_id, answer)

    # Act
    events = await _apply(components, session_factory, lookup, next_round=2)

    # Assert
    assert events == []
    assert (await load_order(session_factory, order_id)).status is OrderStatus.AGUARDANDO_PAGAMENTO


@pytest.mark.parametrize("missing", ["order", "attempt"])
async def test_answer_for_a_missing_order_or_attempt_is_logged_and_ignored(
    components: Components,
    session_factory: SessionFactory,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    """Uma conferência de pedido ou tentativa que não existem mais é registrada e ignorada."""
    # Arrange
    order_id, _ = await _pending_attempt(session_factory)
    answer = CheckoutResponse(status=CheckoutStatus.APPROVED, gateway="gateway-a")
    lookup = ChargeLookup(
        uuid.uuid4() if missing == "order" else order_id, PROTOCOL, uuid.uuid4(), answer
    )

    # Act
    events = await _apply(components, session_factory, lookup, next_round=2)

    # Assert
    assert events == []
    assert "reconcile_attempt_not_found" in [r.message for r in caplog.records]
    assert (await load_order(session_factory, order_id)).status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_resolve_now_applies_a_conclusive_answer_without_charging(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Para um pedido que não pode mais ser pago, só se consulta a cobrança anterior e o resultado é aplicado."""
    # Arrange
    caplog.set_level(logging.INFO)
    order_id, attempt_id = await _pending_attempt(session_factory)
    fake_checkout.on_lookup(declined())

    # Act
    await components.reconciliation.resolve_now(attempt_id)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.RECUSADO
    assert fake_checkout.charges == []
    assert "status_changed" in [r.message for r in caplog.records]


@pytest.mark.parametrize("known", [True, False])
async def test_resolve_now_without_a_conclusive_answer_changes_nothing(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    known: bool,
) -> None:
    """Se a consulta não tem resposta conclusiva, ou a tentativa não existe, nada muda."""
    # Arrange
    order_id, attempt_id = await _pending_attempt(session_factory)
    fake_checkout.on_lookup(_chargeless(ReasonCode.PAYMENT_OUTCOME_UNKNOWN))
    target = attempt_id if known else uuid.uuid4()

    # Act
    await components.reconciliation.resolve_now(target)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.attempts[0].status is AttemptStatus.PENDENTE
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert await outbox_rows(session_factory, RECONCILE_EXCHANGE) == []
