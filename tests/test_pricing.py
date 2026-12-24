"""Pricing of the payment chosen by the customer."""

from decimal import Decimal

import pytest
from app.errors import InvalidPaymentError
from app.services.pricing import PaymentPricer
from vehicle_debts_common.config_proxy import ConfigProxy

from tests.support.builders import PROTOCOL, TOTAL_BASE
from tests.support.payloads import card_request, pix_request


def test_pix_is_priced_with_the_discount(config: ConfigProxy) -> None:
    """Quem paga no PIX o valor total de R$ 2.355,93 paga R$ 2.238,13."""
    # Arrange
    pricer = PaymentPricer(config)

    # Act
    price = pricer.price(TOTAL_BASE, pix_request(), PROTOCOL)

    # Assert
    assert price == Decimal("2238.13")


def test_card_is_priced_by_installment_times_quantity(config: ConfigProxy) -> None:
    """Quem paga em 6 parcelas no cartão paga 6 vezes a parcela de R$ 455,36."""
    # Arrange
    pricer = PaymentPricer(config)

    # Act
    price = pricer.price(TOTAL_BASE, card_request(installments=6), PROTOCOL)

    # Assert
    assert price == Decimal("2732.16")


@pytest.mark.parametrize("installments", [None, 0, 13])
def test_card_with_invalid_installments_is_refused_with_the_protocol(
    config: ConfigProxy, installments: int | None
) -> None:
    """Pagamento no cartão sem parcelas válidas é recusado informando o protocolo da consulta."""
    # Arrange
    pricer = PaymentPricer(config)

    # Act / Assert
    with pytest.raises(InvalidPaymentError) as error:
        pricer.price(TOTAL_BASE, card_request(installments=installments), PROTOCOL)
    assert error.value.protocol_id == PROTOCOL
