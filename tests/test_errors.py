"""Standard error answers of the API (code, customer message, trace and protocol)."""

import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from app import errors
from app.errors import (
    ApiError,
    DebtInUseError,
    IdempotencyKeyReusedError,
    InvalidPaymentError,
    OptionNotAvailableError,
    OrderNotFoundError,
    OrderNotPayableError,
    PaymentInProgressError,
    SearchExpiredError,
    SearchFailedError,
    SearchNotFoundError,
    SearchPendingError,
    UpstreamUnavailableError,
    register_error_handlers,
)
from fastapi import FastAPI
from pydantic import BaseModel
from starlette.requests import Request
from vehicle_debts_common.tracing import TraceMiddleware

from tests.support.builders import PROTOCOL
from tests.support.fakes import API_URL

SECRET = "super-secret-value"
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
TRACE_ID = "0af7651916cd43dd8448eb211c80319c"


class _Body(BaseModel):
    name: str


def _build_app(*, with_trace: bool) -> FastAPI:
    application = FastAPI()
    register_error_handlers(application)

    @application.get("/api-error")
    async def raise_api_error() -> None:
        raise DebtInUseError(PROTOCOL)

    @application.get("/api-error-without-protocol")
    async def raise_api_error_without_protocol() -> None:
        raise OrderNotFoundError

    @application.get("/crash")
    async def crash() -> None:
        raise RuntimeError(SECRET)

    @application.post("/validate")
    async def validate(body: _Body) -> None:
        return None

    if with_trace:
        application.add_middleware(TraceMiddleware)

    return application


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """Client of a small application with traces and the standard error handlers."""

    transport = httpx.ASGITransport(app=_build_app(with_trace=True), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=API_URL) as http:
        yield http


@pytest.fixture
async def client_without_trace() -> AsyncIterator[httpx.AsyncClient]:
    """Client of a small application that has no trace middleware."""

    transport = httpx.ASGITransport(app=_build_app(with_trace=False), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=API_URL) as http:
        yield http


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (SearchNotFoundError, 404, "CONSULTA_NAO_ENCONTRADA"),
        (SearchPendingError, 409, "CONSULTA_PENDENTE"),
        (SearchFailedError, 409, "CONSULTA_COM_ERRO"),
        (SearchExpiredError, 409, "CONSULTA_VENCIDA"),
        (OrderNotFoundError, 404, "PEDIDO_NAO_ENCONTRADO"),
        (DebtInUseError, 409, "DEBITO_JA_EM_PEDIDO"),
        (OrderNotPayableError, 409, "PEDIDO_NAO_PAGAVEL"),
        (PaymentInProgressError, 409, "PAGAMENTO_EM_ANDAMENTO"),
        (OptionNotAvailableError, 422, "OPCAO_INDISPONIVEL"),
        (InvalidPaymentError, 422, "PAGAMENTO_INVALIDO"),
        (IdempotencyKeyReusedError, 422, "CHAVE_IDEMPOTENCIA_REUTILIZADA"),
        (UpstreamUnavailableError, 502, "SERVICO_INDISPONIVEL"),
    ],
)
def test_each_business_error_has_its_own_status_code_and_customer_message(
    error: type[ApiError], status: int, code: str
) -> None:
    """Cada situação de negócio tem seu próprio aviso e sua própria resposta ao cliente."""
    # Arrange / Act
    instance = error(PROTOCOL)

    # Assert
    assert instance.status_code == status
    assert instance.code == code
    assert instance.message.endswith(".")
    assert instance.protocol_id == PROTOCOL
    assert str(instance) == code


async def test_business_error_shows_message_protocol_and_trace(client: httpx.AsyncClient) -> None:
    """Um erro de negócio mostra a mensagem ao cliente, o protocolo e o código de rastreio recebido."""
    # Arrange
    headers = {"traceparent": TRACEPARENT}

    # Act
    response = await client.get("/api-error", headers=headers)

    # Assert
    assert response.status_code == httpx.codes.CONFLICT
    assert response.json() == {
        "erro": {"codigo": "DEBITO_JA_EM_PEDIDO", "mensagem": DebtInUseError.message},
        "trace_id": TRACE_ID,
        "protocolo": PROTOCOL,
    }


async def test_error_without_protocol_omits_the_protocol(client: httpx.AsyncClient) -> None:
    """Quando o erro não é de uma consulta, a resposta não traz protocolo."""
    # Arrange / Act
    response = await client.get("/api-error-without-protocol")

    # Assert
    assert response.status_code == httpx.codes.NOT_FOUND
    assert "protocolo" not in response.json()


async def test_invalid_request_does_not_repeat_what_the_customer_sent(
    client: httpx.AsyncClient,
) -> None:
    """Uma requisição inválida é recusada sem repetir o que o cliente enviou."""
    # Arrange
    payload: dict[str, Any] = {"name": 123, "extra": SECRET}

    # Act
    response = await client.post("/validate", json=payload)

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
    assert response.json()["erro"] == {
        "codigo": "REQUISICAO_INVALIDA",
        "mensagem": "Requisição inválida.",
    }
    assert SECRET not in response.text


async def test_unexpected_failure_answers_a_generic_error_and_logs_it(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Uma falha inesperada mostra só uma mensagem genérica ao cliente e fica registrada para a equipe."""
    # Arrange
    caplog.set_level(logging.ERROR, logger=errors.__name__)

    # Act
    response = await client.get("/crash")

    # Assert
    assert response.status_code == httpx.codes.INTERNAL_SERVER_ERROR
    assert response.json()["erro"]["codigo"] == "ERRO_INTERNO"
    assert response.json()["trace_id"]
    assert SECRET not in response.text
    assert [record.message for record in caplog.records] == ["unhandled_error"]
    assert caplog.records[0].error_type == "RuntimeError"


async def test_error_without_any_trace_has_no_trace_id(
    client_without_trace: httpx.AsyncClient,
) -> None:
    """Sem rastreio ativo, o erro é entregue normalmente, com o código de rastreio vazio."""
    # Arrange / Act
    response = await client_without_trace.get("/api-error")

    # Assert
    assert response.status_code == httpx.codes.CONFLICT
    assert response.json()["trace_id"] is None


async def test_api_error_handler_does_not_swallow_other_exceptions() -> None:
    """O tratador de erros de negócio devolve adiante uma falha que não é de negócio."""
    # Arrange
    request = Request({"type": "http", "headers": [], "state": {}})
    failure = RuntimeError("boom")

    # Act / Assert
    with pytest.raises(RuntimeError, match="boom"):
        await errors._handle_api_error(request, failure)
