"""Standard API errors and their handlers (section 9.2).

Every error answers ``{"erro": {"codigo", "mensagem"}, "trace_id", "protocolo"}`` (``protocolo``
only when there is one). Services raise ``ApiError`` subclasses; the handlers turn them into the
standard body, so routes stay thin.
"""

import logging
from typing import Any, ClassVar

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from vehicle_debts_common.tracing import TRACE_CONTEXT_STATE_KEY, current_trace_context

logger = logging.getLogger(__name__)

INTERNAL_ERROR_CODE = "ERRO_INTERNO"
VALIDATION_ERROR_CODE = "REQUISICAO_INVALIDA"


class ApiError(Exception):
    """An error with HTTP status, stable code and a message for the customer."""

    status_code: ClassVar[int] = status.HTTP_500_INTERNAL_SERVER_ERROR
    code: ClassVar[str] = INTERNAL_ERROR_CODE
    message: ClassVar[str] = "Erro interno."

    def __init__(self, protocol_id: str | None = None) -> None:
        """Creates the error.

        Args:
            protocol_id: Protocol of the search the error is about, when there is one.
        """

        super().__init__(self.code)
        self.protocol_id = protocol_id


class SearchNotFoundError(ApiError):
    """The protocol is unknown."""

    status_code = status.HTTP_404_NOT_FOUND
    code = "CONSULTA_NAO_ENCONTRADA"
    message = "Consulta não encontrada."


class SearchPendingError(ApiError):
    """The search is still running."""

    status_code = status.HTTP_409_CONFLICT
    code = "CONSULTA_PENDENTE"
    message = "A consulta ainda está em andamento."


class SearchFailedError(ApiError):
    """The search finished with an error."""

    status_code = status.HTTP_409_CONFLICT
    code = "CONSULTA_COM_ERRO"
    message = "A consulta terminou com erro. Consulte a placa novamente."


class SearchExpiredError(ApiError):
    """The search is older than its validity (RN-11)."""

    status_code = status.HTTP_409_CONFLICT
    code = "CONSULTA_VENCIDA"
    message = "A consulta venceu. Consulte a placa novamente."


class OrderNotFoundError(ApiError):
    """The order id is unknown."""

    status_code = status.HTTP_404_NOT_FOUND
    code = "PEDIDO_NAO_ENCONTRADO"
    message = "Pedido não encontrado."


class DebtInUseError(ApiError):
    """A debt of the option is already in an active or paid order (RN-12)."""

    status_code = status.HTTP_409_CONFLICT
    code = "DEBITO_JA_EM_PEDIDO"
    message = "Um dos débitos já está em outro pedido ativo ou pago."


class OrderNotPayableError(ApiError):
    """The order status does not accept a new payment attempt."""

    status_code = status.HTTP_409_CONFLICT
    code = "PEDIDO_NAO_PAGAVEL"
    message = "Este pedido não aceita uma nova tentativa de pagamento."


class PaymentInProgressError(ApiError):
    """Another attempt of the order is pending or approved: a new one could charge twice."""

    status_code = status.HTTP_409_CONFLICT
    code = "PAGAMENTO_EM_ANDAMENTO"
    message = "Já existe um pagamento em andamento para este pedido."


class OptionNotAvailableError(ApiError):
    """The chosen option has no debt in the search (RN-7)."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "OPCAO_INDISPONIVEL"
    message = "A opção escolhida não está disponível para esta consulta."


class InvalidPaymentError(ApiError):
    """The payment data does not fit the method rules (e.g. installments out of range)."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "PAGAMENTO_INVALIDO"
    message = "Os dados do pagamento são inválidos."


class IdempotencyKeyReusedError(ApiError):
    """The ``Idempotency-Key`` was already used with a different request."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "CHAVE_IDEMPOTENCIA_REUTILIZADA"
    message = "Esta chave de idempotência já foi usada em outra requisição."


class UpstreamUnavailableError(ApiError):
    """A service this API depends on did not answer properly."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "SERVICO_INDISPONIVEL"
    message = "Serviço temporariamente indisponível. Tente novamente."


def register_error_handlers(app: FastAPI) -> None:
    """Registers the handlers that produce the standard error body."""

    app.add_exception_handler(ApiError, _handle_api_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    protocol_id: str | None = None,
) -> JSONResponse:
    """Builds the standard error response with the current ``trace_id``."""

    body: dict[str, Any] = {
        "erro": {"codigo": code, "mensagem": message},
        "trace_id": _trace_id(request),
    }
    if protocol_id is not None:
        body["protocolo"] = protocol_id

    return JSONResponse(status_code=status_code, content=body)


async def _handle_api_error(request: Request, error: Exception) -> JSONResponse:
    """Answers a known ``ApiError``."""

    if not isinstance(error, ApiError):
        raise error

    return error_response(request, error.status_code, error.code, error.message, error.protocol_id)


async def _handle_validation_error(request: Request, error: Exception) -> JSONResponse:
    """Answers an invalid request with 422, without echoing the rejected input."""

    return error_response(
        request,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        VALIDATION_ERROR_CODE,
        "Requisição inválida.",
    )


async def _handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
    """Logs an unexpected error and answers 500 without leaking details."""

    logger.error("unhandled_error", extra={"error_type": type(error).__name__}, exc_info=error)

    return error_response(
        request, status.HTTP_500_INTERNAL_SERVER_ERROR, INTERNAL_ERROR_CODE, ApiError.message
    )


def _trace_id(request: Request) -> str | None:
    """Returns the trace id of the request (the 500 handler runs outside the trace context)."""

    context = getattr(request.state, TRACE_CONTEXT_STATE_KEY, None) or current_trace_context()

    return context.trace_id if context is not None else None
