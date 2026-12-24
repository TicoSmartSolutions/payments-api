"""Routes of the order: card gateway, creation, new payment attempt and status."""

import uuid

import httpx
import pytest
from app.domain.attempt_state import AttemptStatus

from tests.support.builders import (
    CARD_TOKEN,
    NEXT_GATEWAY,
    PIX_CODE,
    approved,
    declined,
    gateway_unavailable,
    pending_pix,
)
from tests.support.fakes import FakeCheckout
from tests.support.payloads import (
    FIRST_KEY,
    IDEMPOTENCY_HEADER,
    SECOND_KEY,
    card_body,
    order_body,
    pix_body,
    post_order,
    post_payment,
)

ORDERS_PATH = "/api/v1/pedidos"
GATEWAY_PATH = "/api/v1/pagamentos/gateway-cartao"
MAX_KEY_LENGTH = 128
MAX_EXCLUDED = 10


@pytest.mark.usefixtures("default_search")
async def test_pix_order_is_created_and_shows_the_pix_code(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Ao escolher PIX, o cliente recebe o pedido aguardando pagamento com o código copia e cola."""
    # Arrange
    fake_checkout.on_charge(pending_pix())

    # Act
    response = await post_order(api)

    # Assert
    body = response.json()
    assert response.status_code == httpx.codes.CREATED
    assert body["status"] == "AGUARDANDO_PAGAMENTO"
    assert body["valor_total"] == 2238.13
    assert body["pagamento"]["pix_copia_e_cola"] == PIX_CODE
    assert [item["tipo"] for item in body["itens"]] == ["IPVA", "MULTA"]


@pytest.mark.usefixtures("default_search")
async def test_card_order_is_created_with_the_total_of_the_installments(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Pagando em 6 vezes no cartão, o pedido mostra o valor total das parcelas e fica em liquidação."""
    # Arrange
    fake_checkout.on_charge(approved())

    # Act
    response = await post_order(api, card_body(installments=6), key=FIRST_KEY)

    # Assert
    body = response.json()
    assert response.status_code == httpx.codes.CREATED
    assert body["status"] == "EM_LIQUIDACAO"
    assert body["valor_total"] == 2732.16
    assert body["pagamento"]["parcelas"] == 6
    assert body["pagamento"]["valor_parcela"] == 455.36


@pytest.mark.usefixtures("default_search")
async def test_order_response_never_shows_the_card_token(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Nenhuma resposta do pedido devolve ao cliente o código secreto do cartão."""
    # Arrange
    fake_checkout.on_charge(approved())

    # Act
    response = await post_order(api, card_body())

    # Assert
    assert CARD_TOKEN not in response.text
    assert "token" not in response.text.lower()


@pytest.mark.usefixtures("default_search")
async def test_order_with_an_unavailable_gateway_tells_which_gateway_to_use_next(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Quando o gateway do cartão está fora, o pedido informa o próximo gateway para tentar."""
    # Arrange
    fake_checkout.on_charge(gateway_unavailable())

    # Act
    response = await post_order(api, card_body())

    # Assert
    body = response.json()
    assert body["status"] == "AGUARDANDO_PAGAMENTO"
    assert body["proximo_gateway"] == NEXT_GATEWAY


@pytest.mark.usefixtures("default_search")
async def test_same_key_and_body_returns_the_same_order_without_charging_again(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Repetir o envio do mesmo pedido devolve o mesmo pedido e não cobra o cartão outra vez."""
    # Arrange
    fake_checkout.on_charge(approved())
    first = await post_order(api, card_body())

    # Act
    second = await post_order(api, card_body())

    # Assert
    assert second.json()["pedido_id"] == first.json()["pedido_id"]
    assert len(fake_checkout.charges) == 1


@pytest.mark.usefixtures("default_search")
async def test_same_key_with_another_body_is_refused(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Usar a mesma chave com outro pagamento é recusado, pois a chave já foi usada."""
    # Arrange
    fake_checkout.on_charge(approved())
    await post_order(api, card_body(installments=6))

    # Act
    response = await post_order(api, card_body(installments=3))

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
    assert response.json()["erro"]["codigo"] == "CHAVE_IDEMPOTENCIA_REUTILIZADA"


@pytest.mark.usefixtures("default_search")
async def test_order_without_idempotency_key_is_refused(api: httpx.AsyncClient) -> None:
    """Enviar o pedido sem a chave de repetição segura é recusado como requisição inválida."""
    # Arrange / Act
    response = await api.post(ORDERS_PATH, json=order_body())

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
    assert response.json()["erro"]["codigo"] == "REQUISICAO_INVALIDA"


@pytest.mark.parametrize("key", ["", "k" * (MAX_KEY_LENGTH + 1)])
async def test_order_with_an_empty_or_too_long_key_is_refused(
    api: httpx.AsyncClient, key: str
) -> None:
    """Uma chave de repetição vazia ou grande demais é recusada."""
    # Arrange / Act
    response = await api.post(ORDERS_PATH, json=order_body(), headers={IDEMPOTENCY_HEADER: key})

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY


@pytest.mark.parametrize(
    "payment",
    [
        {"forma": "CARTAO_CREDITO", "gateway": "gateway-a", "token_cartao": "tok"},
        {"forma": "CARTAO_CREDITO", "parcelas": 6, "token_cartao": "tok"},
        {"forma": "CARTAO_CREDITO", "parcelas": 6, "gateway": "gateway-a"},
        {"forma": "CARTAO_CREDITO", "parcelas": "6", "gateway": "gateway-a", "token_cartao": "t"},
        {"forma": "BOLETO"},
    ],
)
async def test_card_payment_without_required_data_is_refused(
    api: httpx.AsyncClient, payment: dict[str, object]
) -> None:
    """Pagamento no cartão sem parcelas, gateway ou código do cartão (ou forma desconhecida) é recusado."""
    # Arrange / Act
    response = await post_order(api, payment)

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
    assert response.json()["erro"]["codigo"] == "REQUISICAO_INVALIDA"
    assert "tok" not in response.text


@pytest.mark.usefixtures("default_search")
async def test_pix_payment_ignores_card_fields(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Quem escolhe PIX e envia dados de cartão sem querer tem o pedido criado só com o PIX."""
    # Arrange
    fake_checkout.on_charge(pending_pix())
    payment = {**pix_body(), "parcelas": 6, "gateway": "gateway-a", "token_cartao": CARD_TOKEN}

    # Act
    response = await post_order(api, payment)

    # Assert
    assert response.status_code == httpx.codes.CREATED
    charge = fake_checkout.charges[0].body
    assert charge is not None
    assert charge["method"] == "PIX"
    assert "card_token" not in charge
    assert "installments" not in charge


async def test_order_of_a_missing_search_is_not_found(api: httpx.AsyncClient) -> None:
    """Criar pedido de uma consulta que não existe informa que ela não foi encontrada."""
    # Arrange / Act
    response = await post_order(api)

    # Assert
    assert response.status_code == httpx.codes.NOT_FOUND
    assert response.json()["erro"]["codigo"] == "CONSULTA_NAO_ENCONTRADA"


@pytest.mark.usefixtures("default_search")
async def test_second_attempt_on_another_gateway_after_the_first_was_unavailable(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Depois que o primeiro gateway falhou, o cliente paga pelo novo gateway e o pedido segue."""
    # Arrange
    fake_checkout.on_charge(gateway_unavailable(), approved(NEXT_GATEWAY))
    created = (await post_order(api, card_body())).json()

    # Act
    response = await post_payment(api, created["pedido_id"], card_body(gateway=NEXT_GATEWAY))

    # Assert
    assert response.status_code == httpx.codes.OK
    assert response.json()["status"] == "EM_LIQUIDACAO"


@pytest.mark.usefixtures("default_search")
async def test_new_payment_for_a_missing_order_is_not_found(api: httpx.AsyncClient) -> None:
    """Pagar um pedido que não existe informa que o pedido não foi encontrado."""
    # Arrange / Act
    response = await post_payment(api, uuid.uuid4())

    # Assert
    assert response.status_code == httpx.codes.NOT_FOUND
    assert response.json()["erro"]["codigo"] == "PEDIDO_NAO_ENCONTRADO"


async def test_new_payment_with_an_invalid_order_id_is_refused(api: httpx.AsyncClient) -> None:
    """Pagar um pedido com identificador que não é válido é recusado."""
    # Arrange / Act
    response = await post_payment(api, "not-an-id")

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY


@pytest.mark.usefixtures("default_search")
async def test_new_payment_while_the_pix_is_waiting_is_refused(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Com um PIX ainda aguardando pagamento, o cliente não pode abrir outro pagamento."""
    # Arrange
    fake_checkout.on_charge(pending_pix())
    created = (await post_order(api)).json()

    # Act
    response = await post_payment(api, created["pedido_id"], card_body(), key=SECOND_KEY)

    # Assert
    assert response.status_code == httpx.codes.CONFLICT
    assert response.json()["erro"]["codigo"] == "PAGAMENTO_EM_ANDAMENTO"


@pytest.mark.usefixtures("default_search")
async def test_order_status_is_shown_to_the_customer(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """O cliente consulta o pedido e vê o status do pedido e dos itens, sem dados técnicos."""
    # Arrange
    fake_checkout.on_charge(approved())
    created = (await post_order(api, card_body())).json()

    # Act
    response = await api.get(f"{ORDERS_PATH}/{created['pedido_id']}")

    # Assert
    body = response.json()
    assert response.status_code == httpx.codes.OK
    assert body["status"] == "EM_LIQUIDACAO"
    assert {item["status"] for item in body["itens"]} == {"GERANDO_BOLETO", "PENDENTE"}
    for technical in ("gateway", "idempotency", "trace", "attempt"):
        assert technical not in response.text.lower().replace("proximo_gateway", "")


async def test_missing_order_is_not_found_with_trace_id(api: httpx.AsyncClient) -> None:
    """Consultar um pedido que não existe informa que não foi encontrado, com o código de rastreio."""
    # Arrange / Act
    response = await api.get(f"{ORDERS_PATH}/{uuid.uuid4()}")

    # Assert
    assert response.status_code == httpx.codes.NOT_FOUND
    assert response.json()["erro"]["codigo"] == "PEDIDO_NAO_ENCONTRADO"
    assert response.json()["trace_id"]


@pytest.mark.usefixtures("default_search")
async def test_declined_card_shows_the_customer_message_and_the_order_is_refused(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Cartão recusado deixa o pedido recusado com uma mensagem clara, sem o motivo técnico."""
    # Arrange
    fake_checkout.on_charge(declined(reason="antifraud_denied"))

    # Act
    response = await post_order(api, card_body())

    # Assert
    body = response.json()
    assert body["status"] == "RECUSADO"
    assert body["motivo"]
    assert "antifraud_denied" not in response.text
    assert AttemptStatus.RECUSADA.value not in response.text


async def test_card_gateway_is_chosen_by_the_checkout(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """O aplicativo pergunta em qual gateway tokenizar o cartão e recebe o gateway escolhido."""
    # Arrange
    fake_checkout.on_gateway(fake_checkout.gateway_answer("gateway-a"))

    # Act
    response = await api.get(GATEWAY_PATH, params=[("exclude", "gateway-b")])

    # Assert
    assert response.status_code == httpx.codes.OK
    assert response.json() == {"gateway": "gateway-a"}
    assert fake_checkout.gateway_calls[0].params == (("exclude", "gateway-b"),)


async def test_card_gateway_outage_answers_service_unavailable(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout
) -> None:
    """Se o checkout está fora do ar, o cliente é avisado de que o serviço está indisponível."""
    # Arrange
    fake_checkout.on_gateway(*[httpx.Response(httpx.codes.SERVICE_UNAVAILABLE)] * 2)

    # Act
    response = await api.get(GATEWAY_PATH)

    # Assert
    assert response.status_code == httpx.codes.BAD_GATEWAY
    assert response.json()["erro"]["codigo"] == "SERVICO_INDISPONIVEL"


@pytest.mark.parametrize(
    "params",
    [
        [("exclude", f"g{index}") for index in range(MAX_EXCLUDED + 1)],
        [("exclude", "g" * 65)],
    ],
)
async def test_card_gateway_with_too_many_or_too_long_exclusions_is_refused(
    api: httpx.AsyncClient, fake_checkout: FakeCheckout, params: list[tuple[str, str]]
) -> None:
    """Pedir o gateway excluindo gateways demais, ou com nomes grandes demais, é recusado."""
    # Arrange / Act
    response = await api.get(GATEWAY_PATH, params=params)

    # Assert
    assert response.status_code == httpx.codes.UNPROCESSABLE_ENTITY
    assert fake_checkout.calls == []
