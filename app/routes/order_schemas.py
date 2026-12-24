"""Public formats of the order routes (section 9.2): input DTOs, ``Pedido`` and its mapping.

The order never exposes technical details: reasons are stored as codes and become customer text
here (``customer_message``), and the card token only exists in the request DTO (``repr`` hidden).
"""

from typing import Annotated, Self

from pydantic import BaseModel, Field, StrictInt, StringConstraints, model_validator
from vehicle_debts_common.contracts.enums import (
    DebtType,
    ItemStatus,
    OrderStatus,
    PaymentForm,
    PaymentOption,
)
from vehicle_debts_common.money import PublicMoney, quantize_money

from app.domain.attempt_state import AttemptStatus
from app.domain.reasons import (
    DECLINED_FALLBACK,
    ITEM_FALLBACK,
    ORDER_FALLBACK,
    UNAVAILABLE_FALLBACK,
    ReasonCode,
    customer_message,
)
from app.models import Order, OrderItem, PaymentAttempt
from app.services.payment_request import PaymentRequest

MAX_PROTOCOL_LENGTH = 64
MAX_GATEWAY_LENGTH = 64
MAX_CARD_TOKEN_LENGTH = 512
MAX_IDEMPOTENCY_KEY_LENGTH = 128

Gateway = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_GATEWAY_LENGTH)
]
CardToken = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_CARD_TOKEN_LENGTH)
]


class PagamentoIn(BaseModel):
    """How the customer pays. Card payments need ``parcelas``, ``gateway`` and ``token_cartao``."""

    forma: PaymentForm
    parcelas: StrictInt | None = None
    gateway: Gateway | None = None
    token_cartao: CardToken | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def _check_card_fields(self) -> Self:
        """Requires the card fields for a card payment."""

        if self.forma is not PaymentForm.CARTAO_CREDITO:
            return self

        missing = [
            name for name in ("parcelas", "gateway", "token_cartao") if getattr(self, name) is None
        ]
        if missing:
            raise ValueError(f"Card payments require: {', '.join(missing)}.")

        return self

    def to_request(self) -> PaymentRequest:
        """Maps the DTO to the domain request (PIX ignores the card fields)."""

        return PaymentRequest.create(
            form=self.forma,
            installments=self.parcelas,
            gateway=self.gateway,
            card_token=self.token_cartao,
        )


class CriarPedidoIn(BaseModel):
    """Body of ``POST /pedidos``."""

    protocolo: Annotated[str, StringConstraints(min_length=1, max_length=MAX_PROTOCOL_LENGTH)]
    opcao: PaymentOption
    pagamento: PagamentoIn


class PedidoPagamentoOut(BaseModel):
    """Payment of the order, from its latest attempt."""

    forma: PaymentForm
    parcelas: int | None = None
    valor_parcela: PublicMoney | None = None
    pix_copia_e_cola: str | None = None
    expira_em: str | None = None


class PedidoItemOut(BaseModel):
    """One debt of the order."""

    tipo: DebtType
    valor: PublicMoney
    vencimento: str
    status: ItemStatus
    motivo: str | None = None


class PedidoOut(BaseModel):
    """The order as the customer sees it (``Pedido`` of the frontend)."""

    pedido_id: str
    protocolo: str
    placa: str
    opcao: PaymentOption
    status: OrderStatus
    valor_total: PublicMoney
    pagamento: PedidoPagamentoOut
    proximo_gateway: str | None = None
    confirmando_pagamento: bool = False
    motivo: str | None = None
    itens: list[PedidoItemOut]


class GatewayCartaoOut(BaseModel):
    """Body of ``GET /pagamentos/gateway-cartao``."""

    gateway: str


def to_pedido_out(order: Order) -> PedidoOut:
    """Maps an order (with items and attempts loaded) to the public format."""

    attempt = order.attempts[-1]

    return PedidoOut(
        pedido_id=str(order.id),
        protocolo=order.protocol_id,
        placa=order.plate,
        opcao=order.option,
        status=order.status,
        valor_total=order.total_amount,
        pagamento=_payment_out(attempt),
        proximo_gateway=_next_gateway(order, attempt),
        confirmando_pagamento=_is_confirming(order, attempt),
        motivo=_order_reason(order, attempt),
        itens=[_item_out(item) for item in order.items],
    )


def _payment_out(attempt: PaymentAttempt) -> PedidoPagamentoOut:
    """Maps the latest attempt; the PIX code is shown only while it can still be paid."""

    payment = PedidoPagamentoOut(forma=attempt.method)
    if attempt.method is PaymentForm.CARTAO_CREDITO and attempt.installments:
        payment.parcelas = attempt.installments
        payment.valor_parcela = quantize_money(attempt.amount / attempt.installments)

    if attempt.status is AttemptStatus.PIX_PENDENTE:
        payment.pix_copia_e_cola = attempt.pix_code
        if attempt.pix_expires_at is not None:
            payment.expira_em = attempt.pix_expires_at.isoformat()

    return payment


def _next_gateway(order: Order, attempt: PaymentAttempt) -> str | None:
    """The gateway to tokenize on next, only while the order still waits for payment (RN-19)."""

    waiting = order.status is OrderStatus.AGUARDANDO_PAGAMENTO
    if waiting and attempt.status is AttemptStatus.INDISPONIVEL:
        return attempt.next_gateway

    return None


def _is_confirming(order: Order, attempt: PaymentAttempt) -> bool:
    """Whether the outcome of the latest charge is still unknown, so no new payment fits."""

    waiting = order.status is OrderStatus.AGUARDANDO_PAGAMENTO

    return waiting and attempt.status is AttemptStatus.PENDENTE


def _order_reason(order: Order, attempt: PaymentAttempt) -> str | None:
    """The text that explains the situation to the customer, when there is one."""

    if order.status is OrderStatus.AGUARDANDO_PAGAMENTO:
        return _waiting_reason(attempt)

    fallback = DECLINED_FALLBACK if order.status is OrderStatus.RECUSADO else ORDER_FALLBACK

    return customer_message(order.status_reason, fallback)


def _waiting_reason(attempt: PaymentAttempt) -> str | None:
    """Why an order that still waits has no confirmed payment yet."""

    if attempt.status is AttemptStatus.INDISPONIVEL:
        return customer_message(attempt.status_reason, UNAVAILABLE_FALLBACK)

    if attempt.status is AttemptStatus.PENDENTE:
        return customer_message(ReasonCode.PAYMENT_PROCESSING, UNAVAILABLE_FALLBACK)

    return None


def _item_out(item: OrderItem) -> PedidoItemOut:
    """Maps an item; its reason (if any) becomes customer text."""

    return PedidoItemOut(
        tipo=item.debt_type,
        valor=item.updated_amount,
        vencimento=item.due_date.isoformat(),
        status=item.status,
        motivo=customer_message(item.status_reason, ITEM_FALLBACK),
    )
