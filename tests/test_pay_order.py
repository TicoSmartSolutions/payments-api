"""New payment attempt of an order: another gateway, another method, and the rules to allow it."""

import uuid
from decimal import Decimal

import pytest
from app.domain.attempt_state import AttemptStatus
from app.errors import (
    IdempotencyKeyReusedError,
    InvalidPaymentError,
    OrderNotFoundError,
    OrderNotPayableError,
    PaymentInProgressError,
)
from app.repository import DuplicateIdempotencyKeyError
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import (
    NEXT_GATEWAY,
    approved,
    declined,
    gateway_unavailable,
    pending_pix,
)
from tests.support.clock import ControllableNow
from tests.support.database import load_order, outbox_rows
from tests.support.fakes import FakeCheckout
from tests.support.payloads import (
    FIRST_KEY,
    SECOND_KEY,
    card_request,
    create_command,
    pay_command,
    pix_request,
)
from tests.support.races import make_reads_stale
from tests.support.seed import AttemptSeed, seed_order

RECONCILE_EXCHANGE = "payments.attempt.reconcile"


async def _unavailable_order(flow: OrderFlow, fake_checkout: FakeCheckout) -> uuid.UUID:
    """An order whose card gateway was unavailable, so it waits for another payment."""

    fake_checkout.on_charge(gateway_unavailable())
    order = await flow.create_order.create(create_command(card_request(), key=FIRST_KEY))

    return order.id


@pytest.mark.usefixtures("default_search")
async def test_card_on_the_next_gateway_creates_a_second_attempt_and_settles_the_order(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Depois que o primeiro gateway falhou, pagar pelo novo gateway cria nova tentativa e o pedido segue."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(approved(NEXT_GATEWAY))

    # Act
    order = await flow.pay_order.pay(
        pay_command(order_id, card_request(gateway=NEXT_GATEWAY), key=SECOND_KEY)
    )

    # Assert
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert [(a.sequence, a.status, a.gateway) for a in order.attempts] == [
        (1, AttemptStatus.INDISPONIVEL, "gateway-a"),
        (2, AttemptStatus.APROVADA, NEXT_GATEWAY),
    ]
    assert fake_checkout.charges[1].body is not None
    assert fake_checkout.charges[1].body["gateway"] == NEXT_GATEWAY


@pytest.mark.usefixtures("default_search")
async def test_switching_to_pix_reprices_the_order_with_the_discount(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Quem trocou o cartão pelo PIX passa a pagar o valor com desconto de R$ 2.238,13."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(pending_pix())

    # Act
    order = await flow.pay_order.pay(pay_command(order_id, pix_request()))

    # Assert
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert order.total_amount == Decimal("2238.13")
    assert order.attempts[-1].method is PaymentForm.PIX
    assert order.attempts[-1].status is AttemptStatus.PIX_PENDENTE


@pytest.mark.usefixtures("default_search")
async def test_new_attempt_schedules_its_own_reconciliation(
    flow: OrderFlow, fake_checkout: FakeCheckout, session_factory: SessionFactory
) -> None:
    """Cada nova tentativa de pagamento também deixa agendada a conferência da sua cobrança."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(pending_pix())

    # Act
    order = await flow.pay_order.pay(pay_command(order_id))

    # Assert
    rows = await outbox_rows(session_factory, RECONCILE_EXCHANGE)
    assert [row["envelope"]["data"]["attempt_id"] for row in rows] == [
        str(attempt.id) for attempt in order.attempts
    ]


@pytest.mark.usefixtures("default_search")
async def test_declined_second_attempt_declines_the_order(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Se o cartão da segunda tentativa for recusado, o pedido fica recusado."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(declined())

    # Act
    order = await flow.pay_order.pay(pay_command(order_id, card_request(gateway=NEXT_GATEWAY)))

    # Assert
    assert order.status is OrderStatus.RECUSADO


async def test_payment_of_an_unknown_order_is_refused(flow: OrderFlow) -> None:
    """Pagar um pedido que não existe é recusado, sem cobrar ninguém."""
    # Arrange / Act / Assert
    with pytest.raises(OrderNotFoundError):
        await flow.pay_order.pay(pay_command(uuid.uuid4()))


@pytest.mark.parametrize(
    "status",
    [
        OrderStatus.EM_LIQUIDACAO,
        OrderStatus.RECUSADO,
        OrderStatus.EXPIRADO,
        OrderStatus.PENDENCIA_MANUAL,
    ],
)
async def test_order_that_does_not_wait_for_payment_cannot_be_paid_again(
    flow: OrderFlow,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    status: OrderStatus,
) -> None:
    """Um pedido que não está aguardando pagamento não aceita uma nova tentativa."""
    # Arrange
    order_id = await seed_order(
        session_factory, status=status, attempts=[AttemptSeed(status=AttemptStatus.RECUSADA)]
    )

    # Act / Assert
    with pytest.raises(OrderNotPayableError):
        await flow.pay_order.pay(pay_command(order_id))

    assert fake_checkout.calls == []


async def test_order_past_its_time_cannot_be_paid_even_if_not_yet_marked_expired(
    flow: OrderFlow,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    now: ControllableNow,
) -> None:
    """Passados os 30 minutos, o pedido não aceita pagamento mesmo antes de ser marcado como expirado."""
    # Arrange
    order_id = await seed_order(
        session_factory, attempts=[AttemptSeed(status=AttemptStatus.INDISPONIVEL)]
    )
    now.advance(minutes=30)

    # Act / Assert
    with pytest.raises(OrderNotPayableError):
        await flow.pay_order.pay(pay_command(order_id))

    assert fake_checkout.calls == []


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.PENDENTE, AttemptStatus.PIX_PENDENTE, AttemptStatus.APROVADA],
)
async def test_order_with_a_live_attempt_cannot_receive_another_payment(
    flow: OrderFlow,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    status: AttemptStatus,
) -> None:
    """Com um pagamento em andamento, aguardando ou aprovado, o cliente não pode pagar de novo."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed(status=status)])

    # Act / Assert
    with pytest.raises(PaymentInProgressError):
        await flow.pay_order.pay(pay_command(order_id))

    assert fake_checkout.calls == []


@pytest.mark.usefixtures("default_search")
@pytest.mark.parametrize("installments", [0, 13])
async def test_second_attempt_with_invalid_installments_is_refused(
    flow: OrderFlow, fake_checkout: FakeCheckout, installments: int
) -> None:
    """Parcelamento fora do permitido na nova tentativa é recusado e nada é cobrado."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)

    # Act / Assert
    with pytest.raises(InvalidPaymentError):
        await flow.pay_order.pay(pay_command(order_id, card_request(installments)))

    assert len(fake_checkout.charges) == 1


@pytest.mark.usefixtures("default_search")
async def test_same_key_returns_the_same_order_without_charging_again(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Repetir o envio da nova tentativa com a mesma chave não cobra de novo."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(approved(NEXT_GATEWAY))
    command = pay_command(order_id, card_request(gateway=NEXT_GATEWAY))
    first = await flow.pay_order.pay(command)

    # Act
    second = await flow.pay_order.pay(command)

    # Assert
    assert [a.id for a in second.attempts] == [a.id for a in first.attempts]
    assert len(fake_checkout.charges) == 2


@pytest.mark.usefixtures("default_search")
async def test_same_key_with_another_body_is_refused(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """A mesma chave com outro pagamento é recusada e nada é cobrado."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(gateway_unavailable())
    await flow.pay_order.pay(pay_command(order_id, card_request(gateway=NEXT_GATEWAY)))

    # Act / Assert
    with pytest.raises(IdempotencyKeyReusedError):
        await flow.pay_order.pay(pay_command(order_id, card_request(installments=2)))

    assert len(fake_checkout.charges) == 2


@pytest.mark.usefixtures("default_search")
async def test_concurrent_request_with_the_same_key_resumes_the_stored_attempt(
    flow: OrderFlow, fake_checkout: FakeCheckout, session_factory: SessionFactory
) -> None:
    """Dois envios simultâneos da mesma tentativa resultam em uma única tentativa guardada."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(gateway_unavailable(next_gateway="gateway-c"))
    command = pay_command(order_id, card_request(gateway=NEXT_GATEWAY))
    await flow.pay_order.pay(command)
    make_reads_stale(flow.pay_order)

    # Act
    order = await flow.pay_order.pay(command)

    # Assert
    assert len(order.attempts) == 2
    assert len((await load_order(session_factory, order_id)).attempts) == 2
    assert len(fake_checkout.charges) == 2


@pytest.mark.usefixtures("default_search")
async def test_failure_to_find_the_stored_attempt_after_a_key_conflict_is_not_hidden(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Se a chave já existe mas a tentativa não é encontrada, o erro aparece em vez de ser escondido."""
    # Arrange
    order_id = await _unavailable_order(flow, fake_checkout)
    fake_checkout.on_charge(gateway_unavailable(next_gateway="gateway-c"))
    command = pay_command(order_id, card_request(gateway=NEXT_GATEWAY))
    await flow.pay_order.pay(command)
    make_reads_stale(flow.pay_order, misses=None)

    # Act / Assert
    with pytest.raises(DuplicateIdempotencyKeyError):
        await flow.pay_order.pay(command)
