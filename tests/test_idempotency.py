"""Safe repetition of a payment request: the same key never charges twice (RN-19)."""

import httpx
import pytest
from app.domain.attempt_state import AttemptStatus
from app.errors import IdempotencyKeyReusedError
from app.services.idempotency import StoredAttempt
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import approved
from tests.support.clock import ControllableNow
from tests.support.components import Components
from tests.support.database import load_order
from tests.support.deletions import delete_after, order_deletion
from tests.support.fakes import FakeCheckout
from tests.support.payloads import card_request
from tests.support.seed import AttemptSeed, seed_order

KEY = "key-idempotency"
SEED_FINGERPRINT = "seed-fingerprint"
CARD_PENDING = AttemptSeed(
    method=PaymentForm.CARTAO_CREDITO,
    installments=6,
    gateway="gateway-a",
    idempotency_key=KEY,
)


async def _stored(components: Components) -> StoredAttempt:
    stored = await components.charges.find(KEY, SEED_FINGERPRINT)
    assert stored is not None

    return stored


async def test_new_key_has_no_stored_attempt(components: Components) -> None:
    """Uma chave de repetição que nunca foi usada não corresponde a nenhum pagamento anterior."""
    # Arrange / Act
    stored = await components.charges.find("brand-new-key", SEED_FINGERPRINT)

    # Assert
    assert stored is None


async def test_known_key_returns_the_order_and_the_attempt_it_created(
    components: Components, session_factory: SessionFactory
) -> None:
    """Repetir o pedido com a mesma chave devolve o pedido e o pagamento que ela já tinha criado."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    attempt = (await load_order(session_factory, order_id)).attempts[0]

    # Act
    stored = await _stored(components)

    # Assert
    assert (stored.order_id, stored.attempt_id) == (order_id, attempt.id)
    assert stored.status is AttemptStatus.PENDENTE
    assert stored.amount == attempt.amount
    assert stored.resend and stored.payable


async def test_key_reused_with_another_request_is_refused(
    components: Components, session_factory: SessionFactory
) -> None:
    """Usar a mesma chave para um pagamento diferente é recusado, pois seria outro pedido."""
    # Arrange
    await seed_order(session_factory, attempts=[CARD_PENDING])

    # Act / Assert
    with pytest.raises(IdempotencyKeyReusedError):
        await components.charges.find(KEY, "another-fingerprint")


@pytest.mark.parametrize(
    "status", [OrderStatus.EXPIRADO, OrderStatus.RECUSADO, OrderStatus.EM_LIQUIDACAO]
)
async def test_order_that_cannot_be_paid_anymore_is_not_payable(
    components: Components, session_factory: SessionFactory, status: OrderStatus
) -> None:
    """Um pedido que já expirou, foi recusado ou foi pago não aceita mais cobrança."""
    # Arrange
    await seed_order(session_factory, status=status, attempts=[CARD_PENDING])

    # Act
    stored = await _stored(components)

    # Assert
    assert not stored.payable


async def test_order_past_its_time_is_not_payable_even_before_the_expiry_runs(
    components: Components, session_factory: SessionFactory, now: ControllableNow
) -> None:
    """Passado o prazo de 30 minutos, o pedido não aceita cobrança mesmo que a expiração ainda não tenha rodado."""
    # Arrange
    await seed_order(session_factory, attempts=[CARD_PENDING])
    now.advance(minutes=31)

    # Act
    stored = await _stored(components)

    # Assert
    assert not stored.payable


async def test_pending_attempt_of_a_live_order_is_charged_again(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Repetir um pagamento sem resposta, dentro do prazo, refaz a cobrança uma única vez."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    fake_checkout.on_charge(approved("gateway-a", "pay-resent"))
    stored = await _stored(components)

    # Act
    await components.charges.charge_if_pending(stored, card_request())

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert len(fake_checkout.charges) == 1


async def test_resent_charge_refused_by_the_checkout_stays_unresolved(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Se o reenvio da cobrança é recusado pelo checkout, o pagamento segue sem resposta, pois o primeiro envio pode ter cobrado."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    fake_checkout.on_charge(httpx.Response(httpx.codes.UNPROCESSABLE_ENTITY))
    stored = await _stored(components)

    # Act
    await components.charges.charge_if_pending(stored, card_request())

    # Assert
    assert (await load_order(session_factory, order_id)).attempts[
        0
    ].status is AttemptStatus.PENDENTE


async def test_pending_attempt_of_an_expired_order_is_only_looked_up_never_charged(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    now: ControllableNow,
) -> None:
    """Repetir, depois do prazo, um pagamento sem resposta não cobra de novo: só se confere se a cobrança existe."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    fake_checkout.on_lookup(approved("gateway-a", "pay-found"))
    now.advance(minutes=31)
    stored = await _stored(components)

    # Act
    await components.charges.charge_if_pending(stored, card_request())

    # Assert
    attempt = (await load_order(session_factory, order_id)).attempts[0]
    assert fake_checkout.charges == []
    assert len(fake_checkout.lookups) == 1
    assert (attempt.status, attempt.gateway_payment_id) == (AttemptStatus.APROVADA, "pay-found")


async def test_expired_order_with_inconclusive_lookup_changes_nothing(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    now: ControllableNow,
) -> None:
    """Se a conferência depois do prazo não for conclusiva, o pagamento continua sem resposta e nada é cobrado."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    fake_checkout.on_lookup(httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"))
    now.advance(minutes=31)
    stored = await _stored(components)

    # Act
    await components.charges.charge_if_pending(stored, card_request())

    # Assert
    assert fake_checkout.charges == []
    assert (await load_order(session_factory, order_id)).attempts[
        0
    ].status is AttemptStatus.PENDENTE


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.APROVADA, AttemptStatus.PIX_PENDENTE, AttemptStatus.INDISPONIVEL],
)
async def test_attempt_that_already_has_an_answer_is_not_charged_again(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    status: AttemptStatus,
) -> None:
    """Repetir um pagamento que já tem resposta não gera nova cobrança nem nova conferência."""
    # Arrange
    await seed_order(
        session_factory,
        attempts=[
            AttemptSeed(
                status=status,
                method=PaymentForm.CARTAO_CREDITO,
                installments=6,
                gateway="gateway-a",
                idempotency_key=KEY,
            )
        ],
    )
    stored = await _stored(components)

    # Act
    await components.charges.charge_if_pending(stored, card_request())

    # Assert
    assert fake_checkout.charges == [] and fake_checkout.lookups == []


async def test_order_deleted_while_the_key_is_checked_counts_as_a_new_request(
    components: Components, session_factory: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Se o pedido some do sistema no instante em que a chave é conferida, o pedido é tratado como novo."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[CARD_PENDING])
    delete_after(
        monkeypatch, "get_attempt_by_idempotency_key", order_deletion(session_factory, order_id)
    )

    # Act
    stored = await components.charges.find(KEY, SEED_FINGERPRINT)

    # Assert
    assert stored is None
