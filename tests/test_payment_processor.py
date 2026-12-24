"""Charge of a stored attempt through the checkout and what each answer does to the order."""

import logging
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import cast

import httpx
import pytest
from app.clients.checkout import CheckoutCallError, CheckoutClient
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import ReasonCode
from app.services.payment_processor import ChargeRequest
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.enums import OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import (
    CARD_TOKEN,
    NEXT_GATEWAY,
    NOW,
    PIX_CODE,
    PROTOCOL,
    approved,
    declined,
    gateway_unavailable,
    json_response,
    pending_pix,
)
from tests.support.components import Components, build_components
from tests.support.database import load_order
from tests.support.fakes import FailingCheckout, FakeCheckout
from tests.support.payloads import card_request, pix_request
from tests.support.seed import AttemptSeed, seed_order

CARD_AMOUNT = Decimal("2732.16")
PIX_AMOUNT = Decimal("2238.13")
CARD_ATTEMPT = AttemptSeed(method=PaymentForm.CARTAO_CREDITO, installments=6, amount=CARD_AMOUNT)


async def _charge(
    components: Components,
    session_factory: SessionFactory,
    *,
    card: bool = True,
    resend: bool = False,
    seed: AttemptSeed | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Stores an order with one attempt and charges it; returns the order and attempt ids."""

    attempt = seed or (CARD_ATTEMPT if card else AttemptSeed())
    order_id = await seed_order(session_factory, attempts=[attempt])
    stored = (await load_order(session_factory, order_id)).attempts[0]
    await components.processor.charge(
        ChargeRequest(
            order_id=order_id,
            protocol_id=PROTOCOL,
            attempt_id=stored.id,
            amount=stored.amount,
            payment=card_request() if card else pix_request(),
            resend=resend,
        )
    )

    return order_id, stored.id


@pytest.mark.parametrize("card", [True, False])
async def test_charge_sends_the_attempt_id_amount_and_method_to_the_checkout(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout, card: bool
) -> None:
    """A cobrança enviada ao checkout leva o identificador da tentativa, o valor e a forma de pagamento."""
    # Arrange
    fake_checkout.on_charge(approved() if card else pending_pix())

    # Act
    order_id, attempt_id = await _charge(components, session_factory, card=card)

    # Assert
    body = fake_checkout.charges[0].body
    assert body is not None
    assert body["attempt_id"] == str(attempt_id)
    assert body["order_id"] == str(order_id)
    assert body["protocol_id"] == PROTOCOL
    assert body["method"] == ("CARTAO_CREDITO" if card else "PIX")
    assert body["resend"] is False
    assert ("installments" in body) is card
    assert ("card_token" in body) is card


async def test_approved_card_charge_confirms_the_payment_and_starts_the_settlement(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Cartão aprovado confirma o pagamento e o pedido segue para a liquidação."""
    # Arrange
    fake_checkout.on_charge(approved(payment_id="pay-123"))

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.EM_LIQUIDACAO
    assert order.paid_at == NOW
    assert order.attempts[0].status is AttemptStatus.APROVADA
    assert (order.attempts[0].gateway, order.attempts[0].gateway_payment_id) == (
        "gateway-a",
        "pay-123",
    )


async def test_pix_charge_keeps_the_order_waiting_with_the_pix_code(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """PIX gerado deixa o pedido aguardando o pagamento, guardando o código copia e cola e o prazo."""
    # Arrange
    expires_at = NOW + timedelta(minutes=30)
    fake_checkout.on_charge(pending_pix(expires_at=expires_at))

    # Act
    order_id, _ = await _charge(components, session_factory, card=False)

    # Assert
    order = await load_order(session_factory, order_id)
    attempt = order.attempts[0]
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert (attempt.status, attempt.pix_code, attempt.pix_expires_at) == (
        AttemptStatus.PIX_PENDENTE,
        PIX_CODE,
        expires_at,
    )
    assert attempt.gateway_payment_id == "pay-pix"


async def test_declined_charge_declines_the_order_and_frees_the_debts(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Cartão recusado deixa o pedido recusado, com o motivo, e libera os débitos."""
    # Arrange
    fake_checkout.on_charge(declined(reason="antifraud_denied"))

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.RECUSADO
    assert order.status_reason == "antifraud_denied"
    assert order.attempts[0].status is AttemptStatus.RECUSADA
    assert not any(item.holds_debt for item in order.items)


@pytest.mark.parametrize(
    ("reason", "expected"), [(None, "checkout_unavailable"), ("gateway_down", "gateway_down")]
)
async def test_unavailable_gateway_lets_the_customer_try_the_next_gateway(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    reason: str | None,
    expected: str,
) -> None:
    """Gateway indisponível mantém o pedido aguardando e indica o novo gateway a ser usado."""
    # Arrange
    fake_checkout.on_charge(gateway_unavailable(reason=reason))

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert order.attempts[0].status is AttemptStatus.INDISPONIVEL
    assert order.attempts[0].next_gateway == NEXT_GATEWAY
    assert order.attempts[0].status_reason == expected


async def test_charge_rejected_by_the_checkout_is_known_not_to_have_charged(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """Quando o checkout recusa o pedido de cobrança, sabe-se que nada foi cobrado e o cliente pode tentar de novo."""
    # Arrange
    fake_checkout.on_charge(httpx.Response(httpx.codes.BAD_REQUEST))

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    attempt = (await load_order(session_factory, order_id)).attempts[0]
    assert attempt.status is AttemptStatus.INDISPONIVEL
    assert attempt.status_reason == ReasonCode.CHECKOUT_REJECTED


async def test_open_circuit_is_known_not_to_have_charged(
    session_factory: SessionFactory, clock: SystemClock, config: ConfigProxy
) -> None:
    """Com o checkout fora do ar e o circuito aberto, nada é cobrado e o cliente é avisado da indisponibilidade."""
    # Arrange
    failing = FailingCheckout(CheckoutCallError("circuit_open", outcome_known=True))
    components = build_components(session_factory, clock, config, cast(CheckoutClient, failing))

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    attempt = (await load_order(session_factory, order_id)).attempts[0]
    assert attempt.status is AttemptStatus.INDISPONIVEL
    assert attempt.status_reason == ReasonCode.CHECKOUT_UNAVAILABLE


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(httpx.codes.SERVICE_UNAVAILABLE),
        httpx.ReadTimeout("no answer"),
        httpx.Response(httpx.codes.OK, content=b"not json"),
        gateway_unavailable(reason=ReasonCode.PAYMENT_OUTCOME_UNKNOWN),
    ],
    ids=["server-error", "timeout", "malformed-answer", "outcome-unknown"],
)
async def test_charge_without_a_trustworthy_answer_stays_waiting_for_confirmation(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    answer: httpx.Response | Exception,
) -> None:
    """Se não dá para saber se a cobrança aconteceu, a tentativa fica em confirmação e o pedido segue aguardando."""
    # Arrange
    fake_checkout.on_charge(answer)

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert order.attempts[0].status is AttemptStatus.PENDENTE
    assert order.attempts[0].gateway_payment_id is None


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(httpx.codes.BAD_REQUEST),
        httpx.Response(httpx.codes.SERVICE_UNAVAILABLE),
        httpx.ReadTimeout("no answer"),
    ],
    ids=["rejected", "server-error", "timeout"],
)
async def test_resend_error_never_marks_the_attempt_as_not_charged(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    answer: httpx.Response | Exception,
) -> None:
    """No reenvio, um erro do checkout não prova que não houve cobrança e a tentativa continua em confirmação."""
    # Arrange
    fake_checkout.on_charge(answer)

    # Act
    order_id, _ = await _charge(components, session_factory, resend=True)

    # Assert
    attempt = (await load_order(session_factory, order_id)).attempts[0]
    assert attempt.status is AttemptStatus.PENDENTE
    assert attempt.status_reason is None
    assert fake_checkout.charges[0].body is not None
    assert fake_checkout.charges[0].body["resend"] is True


async def test_resend_with_an_open_circuit_stays_waiting_for_confirmation(
    session_factory: SessionFactory, clock: SystemClock, config: ConfigProxy
) -> None:
    """No reenvio, mesmo com o circuito aberto, a tentativa continua em confirmação."""
    # Arrange
    failing = FailingCheckout(CheckoutCallError("circuit_open", outcome_known=True))
    components = build_components(session_factory, clock, config, cast(CheckoutClient, failing))

    # Act
    order_id, _ = await _charge(components, session_factory, resend=True)

    # Assert
    attempt = (await load_order(session_factory, order_id)).attempts[0]
    assert attempt.status is AttemptStatus.PENDENTE


async def test_resend_still_applies_a_real_answer(
    components: Components, session_factory: SessionFactory, fake_checkout: FakeCheckout
) -> None:
    """No reenvio, se o checkout responde que aprovou a cobrança, o pagamento é confirmado."""
    # Arrange
    fake_checkout.on_charge(approved())

    # Act
    order_id, _ = await _charge(components, session_factory, resend=True)

    # Assert
    assert (await load_order(session_factory, order_id)).status is OrderStatus.EM_LIQUIDACAO


@pytest.mark.parametrize("status", [AttemptStatus.APROVADA, AttemptStatus.INDISPONIVEL])
async def test_answer_for_an_attempt_that_already_has_a_result_is_dropped(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    status: AttemptStatus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uma resposta tardia para uma tentativa que já tem resultado é descartada sem mudar o pedido."""
    # Arrange
    fake_checkout.on_charge(declined())
    caplog.set_level(logging.INFO)
    seed = AttemptSeed(status=status, method=PaymentForm.CARTAO_CREDITO, installments=6)

    # Act
    order_id, _ = await _charge(components, session_factory, seed=seed)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    assert order.attempts[0].status is status
    assert "charge_result_dropped" in [record.message for record in caplog.records]


async def test_answer_for_a_missing_order_is_logged_and_ignored(
    components: Components, fake_checkout: FakeCheckout, caplog: pytest.LogCaptureFixture
) -> None:
    """Uma resposta de cobrança de um pedido que não existe mais é registrada e ignorada."""
    # Arrange
    fake_checkout.on_charge(approved())
    request = ChargeRequest(uuid.uuid4(), PROTOCOL, uuid.uuid4(), CARD_AMOUNT, card_request())

    # Act
    await components.processor.charge(request)

    # Assert
    assert "charge_result_without_order" in [record.message for record in caplog.records]


async def test_answer_for_a_missing_attempt_is_logged_and_ignored(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Uma resposta de cobrança de uma tentativa que não existe no pedido é registrada e ignorada."""
    # Arrange
    fake_checkout.on_charge(approved())
    order_id = await seed_order(session_factory, attempts=[CARD_ATTEMPT])
    request = ChargeRequest(order_id, PROTOCOL, uuid.uuid4(), CARD_AMOUNT, card_request())

    # Act
    await components.processor.charge(request)

    # Assert
    order = await load_order(session_factory, order_id)
    assert order.attempts[0].status is AttemptStatus.PENDENTE
    assert "charge_result_without_order" in [record.message for record in caplog.records]


async def test_card_token_is_never_logged_or_stored(
    components: Components,
    session_factory: SessionFactory,
    fake_checkout: FakeCheckout,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """O código secreto do cartão é enviado ao checkout, mas não fica gravado nem aparece nos registros."""
    # Arrange
    caplog.set_level(logging.DEBUG)
    fake_checkout.on_charge(json_response({"status": "DECLINED", "gateway": "g", "reason": "x"}))

    # Act
    order_id, _ = await _charge(components, session_factory)

    # Assert
    assert fake_checkout.charges[0].body is not None
    assert fake_checkout.charges[0].body["card_token"] == CARD_TOKEN
    assert CARD_TOKEN not in caplog.text
    assert CARD_TOKEN not in repr(await load_order(session_factory, order_id))
