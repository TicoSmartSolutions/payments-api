"""Payment data of the customer request and the fingerprint used by the idempotency."""

from app.services.payment_request import PaymentRequest, request_fingerprint
from vehicle_debts_common.contracts.enums import PaymentForm

from tests.support.payloads import card_request

OTHER_TOKEN = "tok_other_card"


def test_pix_request_drops_the_card_data() -> None:
    """Quem escolhe PIX não carrega dados de cartão, mesmo que eles tenham sido enviados."""
    # Arrange / Act
    payment = PaymentRequest.create(
        PaymentForm.PIX, installments=3, gateway="gateway-a", card_token="tok"
    )

    # Assert
    assert payment == PaymentRequest(form=PaymentForm.PIX)


def test_card_request_keeps_its_data_and_hides_the_token_in_logs() -> None:
    """O pagamento no cartão guarda parcelas e gateway, e o token nunca aparece ao imprimir o pedido."""
    # Arrange / Act
    payment = card_request()

    # Assert
    assert payment.installments == 6
    assert payment.gateway == "gateway-a"
    assert "tok_secret_card_token" not in repr(payment)


def test_fingerprint_hides_the_card_token() -> None:
    """A identificação do pedido guarda apenas um resumo do token do cartão, nunca o token."""
    # Arrange
    parts = card_request().fingerprint_parts()

    # Act
    fingerprint = request_fingerprint("create_order", payment=parts)

    # Assert
    assert "tok_secret_card_token" not in str(parts)
    assert "tok_secret_card_token" not in fingerprint
    assert parts["card_token_sha256"] is not None


def test_pix_fingerprint_has_no_token_hash() -> None:
    """No PIX não existe token, então a identificação do pagamento não leva resumo de token."""
    # Arrange
    payment = PaymentRequest.create(PaymentForm.PIX)

    # Act
    parts = payment.fingerprint_parts()

    # Assert
    assert parts["card_token_sha256"] is None


def test_same_request_has_the_same_fingerprint_and_other_scope_differs() -> None:
    """A mesma chave com o mesmo pedido gera a mesma identificação, e outra operação gera outra."""
    # Arrange
    parts = card_request().fingerprint_parts()

    # Act
    first = request_fingerprint("create_order", payment=parts)
    second = request_fingerprint("create_order", payment=parts)
    other_scope = request_fingerprint("pay_order:1", payment=parts)

    # Assert
    assert first == second
    assert first != other_scope


def test_different_token_changes_the_fingerprint() -> None:
    """Trocar o cartão com a mesma chave de idempotência muda a identificação do pedido."""
    # Arrange
    original = request_fingerprint("create_order", payment=card_request().fingerprint_parts())

    # Act
    changed = request_fingerprint(
        "create_order", payment=card_request(token=OTHER_TOKEN).fingerprint_parts()
    )

    # Assert
    assert original != changed
