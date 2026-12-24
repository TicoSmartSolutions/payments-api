"""Creation of the order: validation, server-side pricing, one order per debt and idempotency."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.domain.attempt_state import AttemptStatus
from app.errors import (
    DebtInUseError,
    IdempotencyKeyReusedError,
    InvalidPaymentError,
    OptionNotAvailableError,
    SearchExpiredError,
    SearchFailedError,
    SearchNotFoundError,
    SearchPendingError,
)
from app.models import Order
from app.wiring import OrderFlow
from vehicle_debts_common.contracts.enums import (
    ItemStatus,
    OrderStatus,
    PaymentOption,
    SearchStatus,
)
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import (
    NOW,
    OTHER_PROTOCOL,
    PROTOCOL,
    approved,
    build_ipva,
    build_search,
    declined,
    pending_pix,
)
from tests.support.database import load_order, outbox_rows
from tests.support.fakes import FakeCheckout, FakeDebtsSearch
from tests.support.payloads import (
    FIRST_KEY,
    SECOND_KEY,
    card_request,
    create_command,
    pix_request,
)
from tests.support.races import make_reads_stale
from tests.support.seed import AttemptSeed, seed_order

EXPIRY_EXCHANGE = "payments.order.expiry"
RECONCILE_EXCHANGE = "payments.attempt.reconcile"
ORDER_VALIDITY = timedelta(minutes=30)
FIRST_RECONCILE_DELAY = timedelta(seconds=60)


@pytest.mark.usefixtures("default_search")
async def test_pix_order_is_priced_by_the_server_with_the_discount(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """O pedido com todos os débitos pago no PIX é calculado pelo sistema em R$ 2.238,13."""
    # Arrange
    fake_checkout.on_charge(pending_pix())

    # Act
    order = await flow.create_order.create(create_command(pix_request()))

    # Assert
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert order.base_amount == Decimal("2355.93")
    assert order.total_amount == Decimal("2238.13")
    assert order.plate == "ABC1D23"
    assert [(item.debt_type.value, item.updated_amount) for item in order.items] == [
        ("IPVA", Decimal("1800.00")),
        ("MULTA", Decimal("555.93")),
    ]
    assert {item.status for item in order.items} == {ItemStatus.PENDENTE}
    assert all(item.holds_debt for item in order.items)


@pytest.mark.usefixtures("default_search")
@pytest.mark.parametrize(
    ("option", "expected"),
    [
        (PaymentOption.TOTAL, Decimal("2732.16")),
        (PaymentOption.SOMENTE_IPVA, Decimal("2087.46")),
        (PaymentOption.SOMENTE_MULTAS, Decimal("644.70")),
    ],
)
async def test_card_order_charges_the_installment_times_the_quantity(
    flow: OrderFlow, fake_checkout: FakeCheckout, option: PaymentOption, expected: Decimal
) -> None:
    """Pagando em 6 vezes no cartão, a cobrança é a parcela multiplicada por 6 em cada opção."""
    # Arrange
    fake_checkout.on_charge(approved())

    # Act
    order = await flow.create_order.create(create_command(card_request(6), option=option))

    # Assert
    charge = fake_checkout.charges[0].body
    assert charge is not None
    assert Decimal(str(charge["amount"])) == expected
    assert order.total_amount == expected


@pytest.mark.usefixtures("default_search")
async def test_order_expires_in_thirty_minutes_and_schedules_expiry_and_reconciliation(
    flow: OrderFlow, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """O pedido novo vence em 30 minutos e já deixa agendados o vencimento e a conferência da cobrança."""
    # Arrange
    fake_checkout.on_charge(pending_pix())

    # Act
    order = await flow.create_order.create(create_command(pix_request()))

    # Assert
    assert order.expires_at == NOW + ORDER_VALIDITY
    expiry = await outbox_rows(session_factory, EXPIRY_EXCHANGE)
    reconcile = await outbox_rows(session_factory, RECONCILE_EXCHANGE)
    assert [(row["routing_key"], row["deliver_at"]) for row in expiry] == [
        (PROTOCOL, order.expires_at)
    ]
    assert [row["deliver_at"] for row in reconcile] == [NOW + FIRST_RECONCILE_DELAY]
    assert reconcile[0]["envelope"]["data"]["attempt_id"] == str(order.attempts[0].id)


@pytest.mark.parametrize(
    ("status", "provider_age_minutes", "error"),
    [
        (SearchStatus.PENDENTE, 0, SearchPendingError),
        (SearchStatus.ERRO, 0, SearchFailedError),
        (SearchStatus.CONCLUIDA, 31, SearchExpiredError),
    ],
)
async def test_order_of_an_unusable_search_is_refused_and_nothing_is_charged(
    flow: OrderFlow,
    fake_search: FakeDebtsSearch,
    fake_checkout: FakeCheckout,
    session_factory: SessionFactory,
    status: SearchStatus,
    provider_age_minutes: int,
    error: type[Exception],
) -> None:
    """Consulta em andamento, com erro ou vencida não vira pedido e ninguém é cobrado."""
    # Arrange
    responded_at = NOW - timedelta(minutes=provider_age_minutes)
    fake_search.register(build_search(status=status, provider_responded_at=responded_at))

    # Act
    with pytest.raises(error):
        await flow.create_order.create(create_command())

    # Assert
    assert fake_checkout.calls == []
    assert await outbox_rows(session_factory) == []


async def test_order_of_an_unknown_search_is_refused(flow: OrderFlow) -> None:
    """Criar pedido de uma consulta que não existe é recusado."""
    # Arrange / Act / Assert
    with pytest.raises(SearchNotFoundError) as error:
        await flow.create_order.create(create_command(protocol=OTHER_PROTOCOL))

    assert error.value.protocol_id == OTHER_PROTOCOL


async def test_option_without_debts_is_refused(
    flow: OrderFlow, fake_search: FakeDebtsSearch, fake_checkout: FakeCheckout
) -> None:
    """Escolher pagar só as multas numa consulta sem multas é recusado."""
    # Arrange
    fake_search.register(build_search(debts=[build_ipva()]))

    # Act / Assert
    with pytest.raises(OptionNotAvailableError):
        await flow.create_order.create(create_command(option=PaymentOption.SOMENTE_MULTAS))

    assert fake_checkout.calls == []


@pytest.mark.usefixtures("default_search")
@pytest.mark.parametrize("installments", [0, 13])
async def test_card_with_installments_out_of_range_is_refused(
    flow: OrderFlow, fake_checkout: FakeCheckout, installments: int
) -> None:
    """Parcelamento fora do permitido (de 1 a 12 vezes) é recusado antes de cobrar."""
    # Arrange
    command = create_command(card_request(installments))

    # Act / Assert
    with pytest.raises(InvalidPaymentError):
        await flow.create_order.create(command)

    assert fake_checkout.calls == []


@pytest.mark.usefixtures("default_search")
async def test_same_debt_cannot_be_in_two_active_orders(
    flow: OrderFlow, fake_checkout: FakeCheckout, session_factory: SessionFactory
) -> None:
    """Quem já tem um pedido ativo com esses débitos não consegue criar outro pedido com eles."""
    # Arrange
    fake_checkout.on_charge(pending_pix())
    first = await flow.create_order.create(create_command(key=FIRST_KEY))

    # Act
    with pytest.raises(DebtInUseError) as error:
        await flow.create_order.create(
            create_command(key=SECOND_KEY, option=PaymentOption.SOMENTE_IPVA)
        )

    # Assert
    assert error.value.protocol_id == PROTOCOL
    assert len(fake_checkout.charges) == 1
    assert (await load_order(session_factory, first.id)).status is OrderStatus.AGUARDANDO_PAGAMENTO


@pytest.mark.usefixtures("default_search")
async def test_different_debts_of_the_same_search_can_be_in_different_orders(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Quem paga só o IPVA num pedido ainda pode criar outro pedido só com as multas."""
    # Arrange
    fake_checkout.on_charge(pending_pix(payment_id="pay-1"), pending_pix(payment_id="pay-2"))
    first = await flow.create_order.create(
        create_command(key=FIRST_KEY, option=PaymentOption.SOMENTE_IPVA)
    )

    # Act
    second = await flow.create_order.create(
        create_command(key=SECOND_KEY, option=PaymentOption.SOMENTE_MULTAS)
    )

    # Assert
    assert first.id != second.id
    assert [item.debt_type.value for item in second.items] == ["MULTA"]


@pytest.mark.usefixtures("default_search")
async def test_declined_order_frees_its_debts_for_a_new_order(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Depois que o pedido é recusado, os mesmos débitos podem entrar em um novo pedido."""
    # Arrange
    fake_checkout.on_charge(declined(), pending_pix())
    refused = await flow.create_order.create(create_command(card_request(), key=FIRST_KEY))

    # Act
    second = await flow.create_order.create(create_command(pix_request(), key=SECOND_KEY))

    # Assert
    assert refused.status is OrderStatus.RECUSADO
    assert not any(item.holds_debt for item in refused.items)
    assert second.status is OrderStatus.AGUARDANDO_PAGAMENTO


@pytest.mark.usefixtures("default_search")
@pytest.mark.parametrize("status", [OrderStatus.EXPIRADO, OrderStatus.RECUSADO])
async def test_expired_or_declined_orders_do_not_block_a_new_order(
    flow: OrderFlow,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    status: OrderStatus,
) -> None:
    """Um pedido que já expirou ou foi recusado não impede um novo pedido dos mesmos débitos."""
    # Arrange
    await seed_order(
        session_factory, status=status, attempts=[AttemptSeed(status=AttemptStatus.EXPIRADA)]
    )
    fake_checkout.on_charge(pending_pix())

    # Act
    order = await flow.create_order.create(create_command())

    # Assert
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO


@pytest.mark.usefixtures("default_search")
@pytest.mark.parametrize("status", [OrderStatus.EM_LIQUIDACAO, OrderStatus.PENDENCIA_MANUAL])
async def test_paid_order_keeps_its_debts_blocked(
    flow: OrderFlow, session_factory: SessionFactory, status: OrderStatus
) -> None:
    """Um pedido pago, ainda em andamento ou com pendência, continua bloqueando os mesmos débitos."""
    # Arrange
    await seed_order(
        session_factory,
        status=status,
        attempts=[AttemptSeed(status=AttemptStatus.APROVADA)],
        paid_at=NOW,
    )

    # Act / Assert
    with pytest.raises(DebtInUseError):
        await flow.create_order.create(create_command())


@pytest.mark.usefixtures("default_search")
async def test_same_key_returns_the_same_order_and_charges_once(
    flow: OrderFlow, fake_checkout: FakeCheckout, session_factory: SessionFactory
) -> None:
    """Repetir o envio com a mesma chave devolve o mesmo pedido e não cobra de novo."""
    # Arrange
    fake_checkout.on_charge(approved())
    command = create_command(card_request())
    first = await flow.create_order.create(command)

    # Act
    second = await flow.create_order.create(command)

    # Assert
    assert second.id == first.id
    assert len(fake_checkout.charges) == 1
    assert len(await outbox_rows(session_factory, EXPIRY_EXCHANGE)) == 1


@pytest.mark.usefixtures("default_search")
async def test_same_key_with_another_payment_is_refused_and_charges_nothing(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """A mesma chave com outra forma de pagamento é recusada e nada é cobrado."""
    # Arrange
    fake_checkout.on_charge(approved())
    await flow.create_order.create(create_command(card_request(6)))

    # Act / Assert
    with pytest.raises(IdempotencyKeyReusedError):
        await flow.create_order.create(create_command(card_request(3)))

    assert len(fake_checkout.charges) == 1


@pytest.mark.usefixtures("default_search")
async def test_same_key_with_another_option_is_refused(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """A mesma chave com outra opção de pagamento é recusada."""
    # Arrange
    fake_checkout.on_charge(pending_pix())
    await flow.create_order.create(create_command())

    # Act / Assert
    with pytest.raises(IdempotencyKeyReusedError):
        await flow.create_order.create(create_command(option=PaymentOption.SOMENTE_IPVA))


async def _create_with_stale_read(flow: OrderFlow, **kwargs: Any) -> Order:
    """Creates with the same key after another request already stored it (a lost race)."""

    make_reads_stale(flow.create_order)

    return await flow.create_order.create(create_command(**kwargs))


@pytest.mark.usefixtures("default_search")
async def test_concurrent_request_with_the_same_key_resumes_the_stored_order(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Dois envios simultâneos com a mesma chave resultam em um único pedido e uma única cobrança."""
    # Arrange
    fake_checkout.on_charge(pending_pix())
    first = await flow.create_order.create(create_command())

    # Act
    second = await _create_with_stale_read(flow)

    # Assert
    assert second.id == first.id
    assert len(fake_checkout.charges) == 1


@pytest.mark.usefixtures("default_search")
async def test_concurrent_request_with_the_same_key_after_a_refusal_resumes_the_stored_order(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Se o pedido já foi recusado, um envio simultâneo com a mesma chave devolve o mesmo pedido recusado."""
    # Arrange
    fake_checkout.on_charge(declined())
    first = await flow.create_order.create(create_command(card_request()))

    # Act
    second = await _create_with_stale_read(flow, payment=card_request())

    # Assert
    assert second.id == first.id
    assert second.status is OrderStatus.RECUSADO


@pytest.mark.usefixtures("default_search")
async def test_concurrent_request_with_another_key_for_the_same_debt_is_refused(
    flow: OrderFlow, fake_checkout: FakeCheckout
) -> None:
    """Dois envios simultâneos de chaves diferentes para o mesmo débito: só um pedido é criado."""
    # Arrange
    fake_checkout.on_charge(pending_pix())
    await flow.create_order.create(create_command(key=FIRST_KEY))

    # Act / Assert
    with pytest.raises(DebtInUseError):
        await _create_with_stale_read(flow, key=SECOND_KEY)
