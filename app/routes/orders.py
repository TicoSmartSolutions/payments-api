"""Order routes: card gateway, order creation, new payment attempt and order status (RF-12..14)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Path, Query, Request, status

from app.routes.order_schemas import (
    MAX_GATEWAY_LENGTH,
    MAX_IDEMPOTENCY_KEY_LENGTH,
    CriarPedidoIn,
    GatewayCartaoOut,
    PagamentoIn,
    PedidoOut,
    to_pedido_out,
)
from app.services.create_order import CreateOrderCommand, CreateOrderFacade
from app.services.get_order import CardGatewayFacade, GetOrderFacade
from app.services.pay_order import PayOrderCommand, PayOrderFacade

MAX_EXCLUDED_GATEWAYS = 10

router = APIRouter(prefix="/api/v1", tags=["orders"])

IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=MAX_IDEMPOTENCY_KEY_LENGTH),
]


def get_create_order_facade(request: Request) -> CreateOrderFacade:
    """Dependency: the facade created on startup."""

    return request.app.state.create_order_facade


def get_pay_order_facade(request: Request) -> PayOrderFacade:
    """Dependency: the facade created on startup."""

    return request.app.state.pay_order_facade


def get_order_facade(request: Request) -> GetOrderFacade:
    """Dependency: the facade created on startup."""

    return request.app.state.get_order_facade


def get_card_gateway_facade(request: Request) -> CardGatewayFacade:
    """Dependency: the facade created on startup."""

    return request.app.state.card_gateway_facade


@router.get("/pagamentos/gateway-cartao", response_model=GatewayCartaoOut)
async def get_card_gateway(
    facade: Annotated[CardGatewayFacade, Depends(get_card_gateway_facade)],
    exclude: Annotated[
        list[Annotated[str, Query(max_length=MAX_GATEWAY_LENGTH)]],
        Query(max_length=MAX_EXCLUDED_GATEWAYS),
    ] = (),
) -> GatewayCartaoOut:
    """Returns the gateway to tokenize the card on; 502 when the checkout is unavailable."""

    return GatewayCartaoOut(gateway=await facade.get(exclude))


@router.post(
    "/pedidos",
    response_model=PedidoOut,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
)
async def create_order(
    body: CriarPedidoIn,
    idempotency_key: IdempotencyKey,
    facade: Annotated[CreateOrderFacade, Depends(get_create_order_facade)],
) -> PedidoOut:
    """Creates the order and charges it. The same ``Idempotency-Key`` returns the same order."""

    order = await facade.create(
        CreateOrderCommand(
            idempotency_key=idempotency_key,
            protocol_id=body.protocolo,
            option=body.opcao,
            payment=body.pagamento.to_request(),
        )
    )

    return to_pedido_out(order)


@router.post(
    "/pedidos/{pedido_id}/pagamentos", response_model=PedidoOut, response_model_exclude_none=True
)
async def pay_order(
    pedido_id: Annotated[uuid.UUID, Path()],
    body: PagamentoIn,
    idempotency_key: IdempotencyKey,
    facade: Annotated[PayOrderFacade, Depends(get_pay_order_facade)],
) -> PedidoOut:
    """New payment attempt of an order (another gateway, or another method)."""

    order = await facade.pay(
        PayOrderCommand(
            idempotency_key=idempotency_key, order_id=pedido_id, payment=body.to_request()
        )
    )

    return to_pedido_out(order)


@router.get("/pedidos/{pedido_id}", response_model=PedidoOut, response_model_exclude_none=True)
async def get_order(
    pedido_id: Annotated[uuid.UUID, Path()],
    facade: Annotated[GetOrderFacade, Depends(get_order_facade)],
) -> PedidoOut:
    """Returns the order (the screen polls this route until it is final)."""

    return to_pedido_out(await facade.get(pedido_id))
