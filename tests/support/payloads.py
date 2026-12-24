"""Request payloads of the customer, as JSON bodies (routes) and as commands (services)."""

import uuid
from typing import Any, Final

import httpx
from app.services.create_order import CreateOrderCommand
from app.services.pay_order import PayOrderCommand
from app.services.payment_request import PaymentRequest
from vehicle_debts_common.contracts.enums import PaymentForm, PaymentOption

from tests.support.builders import CARD_TOKEN, DEFAULT_GATEWAY, PROTOCOL

IDEMPOTENCY_HEADER: Final = "Idempotency-Key"
DEFAULT_INSTALLMENTS: Final = 6
FIRST_KEY: Final = "key-0001"
SECOND_KEY: Final = "key-0002"


def pix_body() -> dict[str, Any]:
    """The ``pagamento`` of a PIX payment."""

    return {"forma": PaymentForm.PIX.value}


def card_body(
    installments: int = DEFAULT_INSTALLMENTS,
    gateway: str = DEFAULT_GATEWAY,
    token: str = CARD_TOKEN,
) -> dict[str, Any]:
    """The ``pagamento`` of a card payment."""

    return {
        "forma": PaymentForm.CARTAO_CREDITO.value,
        "parcelas": installments,
        "gateway": gateway,
        "token_cartao": token,
    }


def order_body(
    payment: dict[str, Any] | None = None,
    option: PaymentOption = PaymentOption.TOTAL,
    protocol: str = PROTOCOL,
) -> dict[str, Any]:
    """The body of ``POST /pedidos``."""

    return {
        "protocolo": protocol,
        "opcao": option.value,
        "pagamento": pix_body() if payment is None else payment,
    }


def idempotency(key: str = FIRST_KEY) -> dict[str, str]:
    """The ``Idempotency-Key`` header."""

    return {IDEMPOTENCY_HEADER: key}


def pix_request() -> PaymentRequest:
    """A PIX payment as the services receive it."""

    return PaymentRequest.create(PaymentForm.PIX)


def card_request(
    installments: int | None = DEFAULT_INSTALLMENTS,
    gateway: str = DEFAULT_GATEWAY,
    token: str = CARD_TOKEN,
) -> PaymentRequest:
    """A card payment as the services receive it."""

    return PaymentRequest.create(
        PaymentForm.CARTAO_CREDITO, installments=installments, gateway=gateway, card_token=token
    )


def create_command(
    payment: PaymentRequest | None = None,
    *,
    key: str = FIRST_KEY,
    option: PaymentOption = PaymentOption.TOTAL,
    protocol: str = PROTOCOL,
) -> CreateOrderCommand:
    """The command of ``POST /pedidos``."""

    return CreateOrderCommand(
        idempotency_key=key,
        protocol_id=protocol,
        option=option,
        payment=pix_request() if payment is None else payment,
    )


def pay_command(
    order_id: uuid.UUID, payment: PaymentRequest | None = None, *, key: str = SECOND_KEY
) -> PayOrderCommand:
    """The command of ``POST /pedidos/{id}/pagamentos``."""

    return PayOrderCommand(
        idempotency_key=key,
        order_id=order_id,
        payment=pix_request() if payment is None else payment,
    )


async def post_order(
    api: httpx.AsyncClient,
    payment: dict[str, Any] | None = None,
    *,
    key: str = FIRST_KEY,
    option: PaymentOption = PaymentOption.TOTAL,
    protocol: str = PROTOCOL,
) -> httpx.Response:
    """Calls ``POST /api/v1/pedidos``."""

    return await api.post(
        "/api/v1/pedidos", json=order_body(payment, option, protocol), headers=idempotency(key)
    )


async def post_payment(
    api: httpx.AsyncClient,
    order_id: uuid.UUID | str,
    payment: dict[str, Any] | None = None,
    *,
    key: str = SECOND_KEY,
) -> httpx.Response:
    """Calls ``POST /api/v1/pedidos/{id}/pagamentos``."""

    return await api.post(
        f"/api/v1/pedidos/{order_id}/pagamentos",
        json=pix_body() if payment is None else payment,
        headers=idempotency(key),
    )
