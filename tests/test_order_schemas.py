"""Public format of the order: how the stored state becomes what the customer sees."""

from decimal import Decimal

import pytest
from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import DECLINED_FALLBACK, ITEM_FALLBACK, ORDER_FALLBACK
from app.models import Order
from app.routes.order_schemas import PagamentoIn, PedidoOut, to_pedido_out
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus, PaymentForm
from vehicle_debts_common.db import SessionFactory

from tests.support.builders import CARD_TOKEN, NEXT_GATEWAY, NOW
from tests.support.database import load_order
from tests.support.seed import AttemptSeed, seed_order

CARD_AMOUNT = Decimal("2732.16")
ANTIFRAUD_MESSAGE = "O pagamento não foi aprovado pela análise de segurança."
DEBT_IN_ANOTHER_ORDER_MESSAGE = (
    "O pagamento foi confirmado depois da expiração e um dos débitos já está em outro "
    "pedido. Nossa equipe vai analisar o caso."
)
PIX_EXPIRY = NOW.replace(hour=12, minute=30)


async def _show(
    session_factory: SessionFactory,
    attempt: AttemptSeed,
    status: OrderStatus = OrderStatus.AGUARDANDO_PAGAMENTO,
    reason: str | None = None,
) -> PedidoOut:
    order_id = await seed_order(session_factory, status=status, attempts=[attempt])
    order = await load_order(session_factory, order_id)
    order.status_reason = reason

    return to_pedido_out(order)


async def test_waiting_pix_shows_the_code_and_when_it_expires(
    session_factory: SessionFactory,
) -> None:
    """Enquanto o PIX espera pagamento, o cliente vê o código copia e cola e quando ele vence."""
    # Arrange
    attempt = AttemptSeed.pix_waiting()

    # Act
    shown = await _show(session_factory, attempt)

    # Assert
    assert shown.pagamento.forma is PaymentForm.PIX
    assert shown.pagamento.pix_copia_e_cola == attempt.pix_code
    assert shown.pagamento.expira_em is None
    assert shown.confirmando_pagamento is False
    assert shown.proximo_gateway is None


async def test_pix_expiry_is_shown_when_known(session_factory: SessionFactory) -> None:
    """Quando o PIX tem prazo de vencimento, o cliente vê esse prazo."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed.pix_waiting()])
    order = await load_order(session_factory, order_id)
    order.attempts[-1].pix_expires_at = PIX_EXPIRY

    # Act
    shown = to_pedido_out(order)

    # Assert
    assert shown.pagamento.expira_em == PIX_EXPIRY.isoformat()


async def test_expired_pix_hides_the_code(session_factory: SessionFactory) -> None:
    """Depois que o PIX vence, o código copia e cola deixa de ser mostrado."""
    # Arrange
    attempt = AttemptSeed(status=AttemptStatus.EXPIRADA, pix_code="old-code")

    # Act
    shown = await _show(session_factory, attempt, OrderStatus.EXPIRADO, "order_expired")

    # Assert
    assert shown.pagamento.pix_copia_e_cola is None
    assert shown.motivo == "O pedido expirou porque o pagamento não foi confirmado a tempo."


async def test_card_payment_shows_installments_and_each_installment_value(
    session_factory: SessionFactory,
) -> None:
    """No cartão em 6 vezes, o cliente vê a quantidade de parcelas e o valor de cada uma."""
    # Arrange
    attempt = AttemptSeed(
        status=AttemptStatus.APROVADA,
        method=PaymentForm.CARTAO_CREDITO,
        installments=6,
        amount=CARD_AMOUNT,
    )

    # Act
    shown = await _show(session_factory, attempt, OrderStatus.EM_LIQUIDACAO)

    # Assert
    assert shown.pagamento.parcelas == 6
    assert shown.pagamento.valor_parcela == Decimal("455.36")
    assert shown.motivo is None


async def test_card_payment_without_installments_shows_no_installment_data(
    session_factory: SessionFactory,
) -> None:
    """Um cartão sem número de parcelas registrado não mostra dados de parcela."""
    # Arrange
    attempt = AttemptSeed(
        status=AttemptStatus.APROVADA, method=PaymentForm.CARTAO_CREDITO, installments=None
    )

    # Act
    shown = await _show(session_factory, attempt, OrderStatus.EM_LIQUIDACAO)

    # Assert
    assert shown.pagamento.parcelas is None
    assert shown.pagamento.valor_parcela is None


async def test_unavailable_gateway_shows_the_next_gateway_and_a_friendly_message(
    session_factory: SessionFactory,
) -> None:
    """Com o gateway fora do ar, o cliente vê qual gateway usar agora e uma mensagem clara."""
    # Arrange
    attempt = AttemptSeed(
        status=AttemptStatus.INDISPONIVEL,
        method=PaymentForm.CARTAO_CREDITO,
        installments=6,
        next_gateway=NEXT_GATEWAY,
        status_reason="checkout_unavailable",
    )

    # Act
    shown = await _show(session_factory, attempt)

    # Assert
    assert shown.proximo_gateway == NEXT_GATEWAY
    assert shown.motivo == "O serviço de pagamento está indisponível no momento. Tente novamente."


async def test_unknown_unavailability_reason_shows_the_generic_message(
    session_factory: SessionFactory,
) -> None:
    """Um motivo técnico desconhecido nunca aparece: o cliente vê uma mensagem genérica."""
    # Arrange
    attempt = AttemptSeed(status=AttemptStatus.INDISPONIVEL, status_reason="new_gateway_code_42")

    # Act
    shown = await _show(session_factory, attempt)

    # Assert
    assert shown.motivo
    assert "new_gateway_code_42" not in (shown.motivo or "")


async def test_charge_waiting_for_an_answer_shows_the_confirming_notice(
    session_factory: SessionFactory,
) -> None:
    """Enquanto a cobrança não tem resposta, o cliente é avisado de que o pagamento está sendo confirmado."""
    # Arrange
    attempt = AttemptSeed(status=AttemptStatus.PENDENTE, method=PaymentForm.CARTAO_CREDITO)

    # Act
    shown = await _show(session_factory, attempt)

    # Assert
    assert shown.confirmando_pagamento is True
    assert shown.motivo == "Estamos confirmando o pagamento. Acompanhe a situação por esta tela."


async def test_waiting_order_with_a_pix_waiting_has_no_problem_message(
    session_factory: SessionFactory,
) -> None:
    """Um pedido aguardando com PIX pendente não mostra mensagem de problema."""
    # Arrange
    attempt = AttemptSeed.pix_waiting()

    # Act
    shown = await _show(session_factory, attempt)

    # Assert
    assert shown.motivo is None


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (OrderStatus.RECUSADO, None, None),
        (OrderStatus.RECUSADO, "antifraud_denied", ANTIFRAUD_MESSAGE),
        (OrderStatus.RECUSADO, "unknown_gateway_code", DECLINED_FALLBACK),
        (OrderStatus.PENDENCIA_MANUAL, "debt_in_another_order", DEBT_IN_ANOTHER_ORDER_MESSAGE),
        (OrderStatus.PENDENCIA_MANUAL, "unknown_gateway_code", ORDER_FALLBACK),
        (OrderStatus.PENDENCIA_MANUAL, None, None),
    ],
)
async def test_final_order_reason_becomes_customer_text(
    session_factory: SessionFactory, status: OrderStatus, reason: str | None, expected: str | None
) -> None:
    """O motivo de um pedido encerrado vira texto para o cliente, sem códigos técnicos."""
    # Arrange
    attempt = AttemptSeed(status=AttemptStatus.RECUSADA)

    # Act
    shown = await _show(session_factory, attempt, status, reason)

    # Assert
    assert shown.motivo == expected


async def test_item_reason_becomes_customer_text_or_the_generic_message(
    session_factory: SessionFactory,
) -> None:
    """O motivo de cada débito aparece em texto claro, e um código desconhecido vira texto genérico."""
    # Arrange
    order_id = await seed_order(
        session_factory,
        status=OrderStatus.PENDENCIA_MANUAL,
        item_status=ItemStatus.MANUAL,
        attempts=[AttemptSeed(status=AttemptStatus.APROVADA)],
    )
    order: Order = await load_order(session_factory, order_id)
    order.items[0].status_reason = "bill_already_paid"
    order.items[1].status_reason = "mystery_code"

    # Act
    items = to_pedido_out(order).itens

    # Assert
    assert items[0].motivo is not None
    assert items[0].motivo.startswith("Este débito já consta como pago")
    assert items[1].motivo == ITEM_FALLBACK
    assert [item.vencimento for item in items] == ["2024-01-31", "2024-03-15"]


def test_card_payment_dto_hides_the_token_from_its_text_form() -> None:
    """O código do cartão não aparece quando o pagamento é escrito em logs."""
    # Arrange
    payment = PagamentoIn(
        forma=PaymentForm.CARTAO_CREDITO, parcelas=6, gateway="gateway-a", token_cartao=CARD_TOKEN
    )

    # Act
    text = repr(payment)

    # Assert
    assert CARD_TOKEN not in text
