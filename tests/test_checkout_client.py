"""Client of the checkout: card gateway choice, charge and charge lookup."""

import asyncio
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from app.clients.checkout import CheckoutCallError, CheckoutClient
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.contracts.checkout import CheckoutRequest
from vehicle_debts_common.contracts.enums import CheckoutStatus, PaymentForm

from tests.support.builders import (
    CARD_TOKEN,
    DEFAULT_GATEWAY,
    NEXT_GATEWAY,
    PIX_CODE,
    PROTOCOL,
    approved,
    declined,
    gateway_unavailable,
    json_response,
    pending_pix,
)
from tests.support.fakes import CHECKOUT_URL, NO_WAIT_RETRY, FakeCheckout

SHORT_TIMEOUT_SECONDS = 0.05
SLOW_SECONDS = 5
SERVER_ERROR = httpx.codes.SERVICE_UNAVAILABLE
BREAKER_THRESHOLD = 3
ATTEMPT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
ORDER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")


async def _slow(_request: httpx.Request) -> httpx.Response:
    """Answers only after the client gave up."""

    await asyncio.sleep(SLOW_SECONDS)

    return httpx.Response(httpx.codes.OK)


def _pix_request() -> CheckoutRequest:
    return CheckoutRequest(
        order_id=str(ORDER_ID),
        protocol_id=PROTOCOL,
        attempt_id=str(ATTEMPT_ID),
        amount="2238.13",
        method=PaymentForm.PIX,
    )


def _card_request() -> CheckoutRequest:
    return CheckoutRequest(
        order_id=str(ORDER_ID),
        protocol_id=PROTOCOL,
        attempt_id=str(ATTEMPT_ID),
        amount="2732.16",
        method=PaymentForm.CARTAO_CREDITO,
        installments=6,
        gateway=DEFAULT_GATEWAY,
        card_token=CARD_TOKEN,
    )


@pytest.fixture
async def impatient_client(
    clock: SystemClock, fake_checkout: FakeCheckout
) -> AsyncIterator[CheckoutClient]:
    """Client whose time limits are tiny, to exercise the timeouts."""

    client = CheckoutClient(
        CHECKOUT_URL,
        clock,
        charge_timeout_seconds=SHORT_TIMEOUT_SECONDS,
        gateway_timeout_seconds=SHORT_TIMEOUT_SECONDS,
        lookup_timeout_seconds=SHORT_TIMEOUT_SECONDS,
        retry_policy=NO_WAIT_RETRY,
        transport=fake_checkout.transport,
    )

    yield client

    await client.close()


async def test_card_gateway_is_chosen_without_excluded_ones(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """O app recebe o gateway de cartão indicado pelo checkout, sem os gateways que já falharam."""
    # Arrange
    fake_checkout.on_gateway(fake_checkout.gateway_answer(NEXT_GATEWAY))

    # Act
    gateway = await checkout_client.get_card_gateway(exclude=[DEFAULT_GATEWAY, "gateway-c"])

    # Assert
    assert gateway == NEXT_GATEWAY
    assert fake_checkout.gateway_calls[0].params == (
        ("exclude", DEFAULT_GATEWAY),
        ("exclude", "gateway-c"),
    )


async def test_card_gateway_is_asked_again_after_a_transient_failure(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Se o checkout oscila uma vez ao escolher o gateway, a consulta é repetida e funciona."""
    # Arrange
    fake_checkout.on_gateway(
        httpx.Response(SERVER_ERROR), fake_checkout.gateway_answer(DEFAULT_GATEWAY)
    )

    # Act
    gateway = await checkout_client.get_card_gateway()

    # Assert
    assert gateway == DEFAULT_GATEWAY
    assert len(fake_checkout.gateway_calls) == 2


async def test_card_gateway_gives_up_after_the_retries(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Quando o checkout continua fora do ar, a escolha do gateway falha avisando que o resultado é incerto."""
    # Arrange
    fake_checkout.on_gateway(httpx.Response(SERVER_ERROR), httpx.Response(SERVER_ERROR))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.get_card_gateway()

    # Assert
    assert error.value.reason == "status_503"
    assert error.value.retryable


async def test_card_gateway_client_error_is_not_repeated(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Uma recusa clara do checkout na escolha do gateway não é repetida."""
    # Arrange
    fake_checkout.on_gateway(httpx.Response(httpx.codes.UNPROCESSABLE_ENTITY))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.get_card_gateway()

    # Assert
    assert error.value.reason == "status_422"
    assert error.value.outcome_known
    assert len(fake_checkout.gateway_calls) == 1


async def test_card_gateway_with_malformed_answer_is_rejected(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Uma resposta incompreensível do checkout na escolha do gateway é tratada como falha."""
    # Arrange
    fake_checkout.on_gateway(json_response({"outra_coisa": 1}), json_response({"outra_coisa": 1}))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.get_card_gateway()

    # Assert
    assert error.value.reason == "invalid_response"


async def test_card_gateway_network_failure_is_reported_by_its_type(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Queda de rede ao escolher o gateway é repetida e depois informada como falha de conexão."""
    # Arrange
    fake_checkout.on_gateway(httpx.ConnectError("down"), httpx.ConnectError("down"))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.get_card_gateway()

    # Assert
    assert error.value.reason == "ConnectError"
    assert not error.value.outcome_known


async def test_card_gateway_timeout_is_an_unknown_outcome(
    impatient_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Se o checkout demora demais para indicar o gateway, a consulta falha por tempo esgotado."""
    # Arrange
    fake_checkout.on_gateway(_slow, _slow)

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await impatient_client.get_card_gateway()

    # Assert
    assert error.value.reason == "timeout"
    assert not error.value.outcome_known


async def test_pix_charge_is_sent_and_the_answer_is_returned(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """A cobrança PIX é enviada ao checkout e volta com o código de copia e cola."""
    # Arrange
    fake_checkout.on_charge(pending_pix())

    # Act
    response = await checkout_client.charge(_pix_request())

    # Assert
    assert response.status is CheckoutStatus.PENDING_PIX
    assert response.pix_code == PIX_CODE
    assert fake_checkout.charges[0].body is not None
    assert fake_checkout.charges[0].body["attempt_id"] == str(ATTEMPT_ID)
    assert fake_checkout.charges[0].body["method"] == "PIX"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (approved(), CheckoutStatus.APPROVED),
        (declined(), CheckoutStatus.DECLINED),
        (gateway_unavailable(), CheckoutStatus.GATEWAY_UNAVAILABLE),
    ],
)
async def test_card_charge_returns_each_kind_of_answer(
    checkout_client: CheckoutClient,
    fake_checkout: FakeCheckout,
    answer: httpx.Response,
    expected: CheckoutStatus,
) -> None:
    """A cobrança no cartão devolve se foi aprovada, recusada ou se o gateway estava fora do ar."""
    # Arrange
    fake_checkout.on_charge(answer)

    # Act
    response = await checkout_client.charge(_card_request())

    # Assert
    assert response.status is expected


async def test_charge_is_never_repeated_by_the_client(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Uma cobrança que falha por instabilidade não é repetida sozinha, para nunca cobrar duas vezes."""
    # Arrange
    fake_checkout.on_charge(httpx.Response(SERVER_ERROR))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.charge(_card_request())

    # Assert
    assert error.value.reason == "status_503"
    assert not error.value.outcome_known
    assert len(fake_checkout.charges) == 1


async def test_charge_rejected_by_the_checkout_is_a_known_outcome(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Quando o checkout rejeita o pedido de cobrança, sabe-se com certeza que nada foi cobrado."""
    # Arrange
    fake_checkout.on_charge(httpx.Response(httpx.codes.BAD_REQUEST))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.charge(_pix_request())

    # Assert
    assert error.value.outcome_known
    assert not error.value.retryable


async def test_charge_network_failure_is_an_unknown_outcome(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Se a conexão cai durante a cobrança, não dá para saber se o cliente foi cobrado."""
    # Arrange
    fake_checkout.on_charge(httpx.ReadError("cut"))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.charge(_card_request())

    # Assert
    assert error.value.reason == "ReadError"
    assert not error.value.outcome_known


async def test_charge_timeout_is_an_unknown_outcome(
    impatient_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Se o checkout não responde a tempo, a cobrança fica com resultado desconhecido."""
    # Arrange
    fake_checkout.on_charge(_slow)

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await impatient_client.charge(_pix_request())

    # Assert
    assert error.value.reason == "timeout"
    assert not error.value.outcome_known


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(httpx.codes.OK, content=b"not json"),
        json_response({"status": "PENDING_PIX", "gateway": "pix-gateway"}),
    ],
)
async def test_charge_with_invalid_answer_is_an_unknown_outcome(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout, answer: httpx.Response
) -> None:
    """Resposta ilegível ou PIX sem código de pagamento é tratada como resultado desconhecido."""
    # Arrange
    fake_checkout.on_charge(answer)

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.charge(_pix_request())

    # Assert
    assert error.value.reason == "invalid_response"
    assert not error.value.outcome_known


async def test_circuit_opens_after_repeated_failures_and_stops_calling(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Depois de várias falhas seguidas o checkout deixa de ser chamado e a cobrança é recusada na hora."""
    # Arrange
    fake_checkout.on_charge(*[httpx.Response(SERVER_ERROR)] * BREAKER_THRESHOLD)
    for _ in range(BREAKER_THRESHOLD):
        with pytest.raises(CheckoutCallError):
            await checkout_client.charge(_pix_request())

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.charge(_pix_request())

    # Assert
    assert error.value.reason == "circuit_open"
    assert error.value.outcome_known
    assert len(fake_checkout.charges) == BREAKER_THRESHOLD


async def test_circuit_open_is_reported_by_the_gateway_choice_and_the_lookup(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Com o checkout fora do ar, tanto a escolha do gateway quanto a consulta da cobrança são recusadas na hora."""
    # Arrange
    fake_checkout.on_charge(*[httpx.Response(SERVER_ERROR)] * BREAKER_THRESHOLD)
    for _ in range(BREAKER_THRESHOLD):
        with pytest.raises(CheckoutCallError):
            await checkout_client.charge(_pix_request())

    # Act
    with pytest.raises(CheckoutCallError) as gateway_error:
        await checkout_client.get_card_gateway()
    with pytest.raises(CheckoutCallError) as lookup_error:
        await checkout_client.lookup(ATTEMPT_ID, PaymentForm.PIX, None)

    # Assert
    assert gateway_error.value.reason == "circuit_open"
    assert lookup_error.value.reason == "circuit_open"


async def test_business_rejections_do_not_open_the_circuit(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Pedidos rejeitados pelo checkout (erro do pedido, não do serviço) não o tiram do ar."""
    # Arrange
    attempts = BREAKER_THRESHOLD + 2
    fake_checkout.on_charge(*[httpx.Response(httpx.codes.BAD_REQUEST)] * attempts)

    # Act
    for _ in range(attempts):
        with pytest.raises(CheckoutCallError):
            await checkout_client.charge(_pix_request())

    # Assert
    assert len(fake_checkout.charges) == attempts


async def test_pix_lookup_asks_only_for_the_method(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """A consulta de uma cobrança PIX informa só a forma de pagamento, sem gateway."""
    # Arrange
    fake_checkout.on_lookup(approved())

    # Act
    response = await checkout_client.lookup(ATTEMPT_ID, PaymentForm.PIX, "ignored-gateway")

    # Assert
    assert response.status is CheckoutStatus.APPROVED
    assert fake_checkout.lookups[0].path.endswith(str(ATTEMPT_ID))
    assert fake_checkout.lookups[0].params == (("method", "PIX"),)


@pytest.mark.parametrize(
    ("gateway", "expected_params"),
    [
        (DEFAULT_GATEWAY, (("method", "CARTAO_CREDITO"), ("gateway", DEFAULT_GATEWAY))),
        (None, (("method", "CARTAO_CREDITO"),)),
    ],
)
async def test_card_lookup_sends_the_gateway_when_known(
    checkout_client: CheckoutClient,
    fake_checkout: FakeCheckout,
    gateway: str | None,
    expected_params: tuple[tuple[str, str], ...],
) -> None:
    """A consulta de uma cobrança no cartão informa o gateway quando ele é conhecido."""
    # Arrange
    fake_checkout.on_lookup(declined())

    # Act
    response = await checkout_client.lookup(ATTEMPT_ID, PaymentForm.CARTAO_CREDITO, gateway)

    # Assert
    assert response.status is CheckoutStatus.DECLINED
    assert fake_checkout.lookups[0].params == expected_params


async def test_lookup_is_repeated_after_a_transient_failure(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """A consulta da cobrança é segura e por isso é repetida quando o checkout oscila."""
    # Arrange
    fake_checkout.on_lookup(httpx.Response(SERVER_ERROR), approved())

    # Act
    response = await checkout_client.lookup(ATTEMPT_ID, PaymentForm.PIX, None)

    # Assert
    assert response.status is CheckoutStatus.APPROVED
    assert len(fake_checkout.lookups) == 2


async def test_lookup_timeout_is_reported(
    impatient_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Se o checkout demora demais para consultar a cobrança, a consulta falha por tempo esgotado."""
    # Arrange
    fake_checkout.on_lookup(_slow, _slow)

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await impatient_client.lookup(ATTEMPT_ID, PaymentForm.PIX, None)

    # Assert
    assert error.value.reason == "timeout"


async def test_lookup_network_failure_is_reported(
    checkout_client: CheckoutClient, fake_checkout: FakeCheckout
) -> None:
    """Queda de rede na consulta da cobrança é informada como falha de conexão."""
    # Arrange
    fake_checkout.on_lookup(httpx.ConnectError("down"), httpx.ConnectError("down"))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.lookup(ATTEMPT_ID, PaymentForm.PIX, None)

    # Assert
    assert error.value.reason == "ConnectError"


async def test_card_token_never_appears_in_logs_nor_errors(
    checkout_client: CheckoutClient,
    fake_checkout: FakeCheckout,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mesmo quando a cobrança no cartão falha, o token do cartão não aparece nos registros nem no erro."""
    # Arrange
    caplog.set_level("DEBUG")
    fake_checkout.on_charge(httpx.Response(SERVER_ERROR))

    # Act
    with pytest.raises(CheckoutCallError) as error:
        await checkout_client.charge(_card_request())

    # Assert
    assert CARD_TOKEN not in str(error.value)
    assert CARD_TOKEN not in caplog.text
