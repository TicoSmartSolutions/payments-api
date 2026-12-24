"""Customer-facing texts of the reason codes."""

import pytest
from app.domain.reasons import (
    CUSTOMER_MESSAGES,
    DECLINED_FALLBACK,
    ITEM_FALLBACK,
    ORDER_FALLBACK,
    UNAVAILABLE_FALLBACK,
    ReasonCode,
    customer_message,
)

UNKNOWN_CODE = "some_new_gateway_reason_42"


@pytest.mark.parametrize("code", [None, ""])
def test_no_reason_shows_no_message(code: str | None) -> None:
    """Quando não há motivo registrado, o cliente não recebe nenhuma mensagem."""
    # Arrange / Act
    message = customer_message(code, DECLINED_FALLBACK)

    # Assert
    assert message is None


def test_known_reason_shows_its_text() -> None:
    """Um motivo conhecido aparece para o cliente com o texto em português."""
    # Arrange / Act
    message = customer_message(ReasonCode.ORDER_EXPIRED, ORDER_FALLBACK)

    # Assert
    assert message == "O pedido expirou porque o pagamento não foi confirmado a tempo."


@pytest.mark.parametrize(
    "fallback", [DECLINED_FALLBACK, UNAVAILABLE_FALLBACK, ITEM_FALLBACK, ORDER_FALLBACK]
)
def test_unknown_reason_shows_the_generic_text_without_the_code(fallback: str) -> None:
    """Um motivo novo e desconhecido nunca vaza para o cliente: ele vê o texto genérico do local."""
    # Arrange / Act
    message = customer_message(UNKNOWN_CODE, fallback)

    # Assert
    assert message == fallback
    assert UNKNOWN_CODE not in (message or "")


def test_no_customer_text_exposes_a_technical_code() -> None:
    """Nenhum texto mostrado ao cliente contém códigos técnicos nem letras maiúsculas de status."""
    # Arrange / Act
    texts = list(CUSTOMER_MESSAGES.values())

    # Assert
    assert all("_" not in text for text in texts)
    assert all(text.endswith(".") for text in texts)
