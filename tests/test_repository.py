"""Storage of orders: the database itself refuses a debt in two orders and a repeated key."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from app.domain.attempt_state import AttemptStatus
from app.models import BillRawResponse, Order, OrderItem, PaymentAttempt
from app.repository import (
    DebtAlreadyInOrderError,
    DuplicateIdempotencyKeyError,
    OrderRepository,
)
from sqlalchemy.exc import IntegrityError
from vehicle_debts_common.contracts.enums import ItemStatus, OrderStatus, PaymentForm
from vehicle_debts_common.contracts.events import RawResponse
from vehicle_debts_common.db import SessionFactory, session_scope

from tests.support.builders import NOW, build_ipva
from tests.support.database import load_order
from tests.support.seed import AttemptSeed, seed_order

OTHER_PROTOCOL_ID = "PROTO-OTHER"
KEY = "key-repository"


def _copy_of(order: Order, protocol: str, key: str) -> Order:
    """A new order with the same debts as ``order`` and one pending attempt."""

    copy = Order(
        id=uuid.uuid4(),
        protocol_id=protocol,
        plate=order.plate,
        option=order.option,
        status=OrderStatus.AGUARDANDO_PAGAMENTO,
        base_amount=order.base_amount,
        total_amount=order.total_amount,
        provider_responded_at=NOW,
        expires_at=order.expires_at,
        created_at=NOW,
        updated_at=NOW,
    )
    copy.items = [
        OrderItem(
            id=uuid.uuid4(),
            position=item.position,
            plate=item.plate,
            debt_type=item.debt_type,
            due_date=item.due_date,
            original_amount=item.original_amount,
            updated_amount=item.updated_amount,
            fetcher=item.fetcher,
            family=item.family,
            holds_debt=True,
            status=ItemStatus.PENDENTE,
            created_at=NOW,
            updated_at=NOW,
        )
        for item in order.items
    ]
    copy.attempts = [_attempt(copy.id, key)]

    return copy


def _attempt(order_id: uuid.UUID, key: str, sequence: int = 1) -> PaymentAttempt:
    return PaymentAttempt(
        id=uuid.uuid4(),
        order_id=order_id,
        sequence=sequence,
        idempotency_key=key,
        request_fingerprint="fingerprint",
        method=PaymentForm.PIX,
        amount=Decimal("1.00"),
        status=AttemptStatus.PENDENTE,
        created_at=NOW,
        updated_at=NOW,
    )


async def test_same_debt_in_a_second_active_order_is_refused_by_the_database(
    session_factory: SessionFactory,
) -> None:
    """O banco não deixa o mesmo débito entrar em dois pedidos ativos ao mesmo tempo."""
    # Arrange
    first = await load_order(session_factory, await seed_order(session_factory))
    duplicate = _copy_of(first, OTHER_PROTOCOL_ID, KEY)

    # Act / Assert
    with pytest.raises(DebtAlreadyInOrderError):
        async with session_scope(session_factory) as session:
            await OrderRepository(session).add_order(duplicate)


async def test_repeated_idempotency_key_is_refused_by_the_database(
    session_factory: SessionFactory,
) -> None:
    """O banco não deixa a mesma chave de repetição segura criar duas tentativas."""
    # Arrange
    order_id = await seed_order(
        session_factory,
        attempts=[AttemptSeed(status=AttemptStatus.INDISPONIVEL, idempotency_key=KEY)],
    )

    # Act / Assert
    with pytest.raises(DuplicateIdempotencyKeyError):
        async with session_scope(session_factory) as session:
            await OrderRepository(session).add_attempt(_attempt(order_id, KEY, sequence=2))


async def test_other_integrity_failures_are_not_hidden(session_factory: SessionFactory) -> None:
    """Um erro de integridade que não é de débito repetido nem de chave repetida continua aparecendo."""
    # Arrange
    orphan = _attempt(uuid.uuid4(), KEY)

    # Act / Assert
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            await OrderRepository(session).add_attempt(orphan)


async def test_debt_of_a_declined_order_can_be_used_again(
    session_factory: SessionFactory,
) -> None:
    """Quando o pedido é recusado, os débitos dele podem entrar em outro pedido."""
    # Arrange
    refused = await load_order(
        session_factory, await seed_order(session_factory, status=OrderStatus.RECUSADO)
    )
    reuse = _copy_of(refused, OTHER_PROTOCOL_ID, KEY)

    # Act
    async with session_scope(session_factory) as session:
        await OrderRepository(session).add_order(reuse)

    # Assert
    assert (await load_order(session_factory, reuse.id)).status is OrderStatus.AGUARDANDO_PAGAMENTO


async def test_lookups_find_attempts_by_id_and_by_key(session_factory: SessionFactory) -> None:
    """A tentativa é encontrada pelo seu identificador e pela chave de repetição segura."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed(idempotency_key=KEY)])
    attempt_id = (await load_order(session_factory, order_id)).attempts[0].id

    # Act
    async with session_scope(session_factory) as session:
        repository = OrderRepository(session)
        by_id = await repository.get_attempt(attempt_id)
        by_key = await repository.get_attempt_by_idempotency_key(KEY)
        unknown = await repository.get_attempt(uuid.uuid4())
        unknown_key = await repository.get_attempt_by_idempotency_key("missing")

    # Assert
    assert by_id is not None and by_key is not None
    assert by_id.id == by_key.id == attempt_id
    assert unknown is None and unknown_key is None


async def test_item_is_found_by_id_with_or_without_lock(session_factory: SessionFactory) -> None:
    """O débito do pedido é encontrado pelo seu identificador, com ou sem bloqueio."""
    # Arrange
    order = await load_order(session_factory, await seed_order(session_factory))
    item_id = order.items[0].id

    # Act
    async with session_scope(session_factory) as session:
        repository = OrderRepository(session)
        plain = await repository.get_item(item_id)
        locked = await repository.get_item(item_id, for_update=True)
        unknown = await repository.get_item(uuid.uuid4())

    # Assert
    assert plain is not None and locked is not None
    assert plain.id == locked.id == item_id
    assert unknown is None


async def test_order_is_found_by_the_payment_id_of_the_gateway(
    session_factory: SessionFactory,
) -> None:
    """O pedido é encontrado pelo identificador de pagamento que o gateway informou."""
    # Arrange
    order_id = await seed_order(
        session_factory, attempts=[AttemptSeed.pix_waiting(gateway_payment_id="pay-xyz")]
    )

    # Act
    async with session_scope(session_factory) as session:
        repository = OrderRepository(session)
        found = await repository.find_order_by_gateway_payment("pay-xyz")
        unknown = await repository.find_order_by_gateway_payment("pay-unknown")

    # Assert
    assert found is not None and found.id == order_id
    assert unknown is None


async def test_unknown_order_is_not_found(session_factory: SessionFactory) -> None:
    """Procurar um pedido que não existe devolve nada, com ou sem bloqueio."""
    # Arrange / Act
    async with session_scope(session_factory) as session:
        repository = OrderRepository(session)
        plain = await repository.get_order(uuid.uuid4())
        locked = await repository.get_order(uuid.uuid4(), for_update=True)

    # Assert
    assert plain is None and locked is None


async def test_reclaiming_debts_does_not_hide_other_integrity_failures(
    session_factory: SessionFactory,
) -> None:
    """Se retomar um débito falha por outro motivo que não seja outro pedido, o erro aparece."""
    # Arrange
    order_id = await seed_order(session_factory, status=OrderStatus.EXPIRADO)

    # Act / Assert
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as session:
            repository = OrderRepository(session)
            order = await repository.get_order(order_id, for_update=True)
            assert order is not None
            order.items[0].plate = None  # type: ignore[assignment]
            await repository.reclaim_debts(order)


async def test_raw_responses_are_stored_once_per_request(session_factory: SessionFactory) -> None:
    """As respostas brutas do órgão são guardadas uma vez, mesmo que cheguem repetidas."""
    # Arrange
    order = await load_order(
        session_factory, await seed_order(session_factory, debts=[build_ipva()])
    )
    response = RawResponse(
        fetcher="fetcher-a",
        attempt=1,
        status_code=200,
        content_type="text/plain",
        body="ok",
        received_at=datetime(2024, 5, 10, 12, 0, tzinfo=UTC),
    )

    # Act
    async with session_scope(session_factory) as session:
        repository = OrderRepository(session)
        item = await repository.get_item(order.items[0].id)
        assert item is not None
        first = await repository.add_raw_responses(item, "req-1", [response])
        again = await repository.add_raw_responses(item, "req-1", [response])

    # Assert
    async with session_scope(session_factory) as session:
        stored = (await session.execute(BillRawResponse.__table__.select())).all()
    assert (first, again) == (1, 0)
    assert len(stored) == 1
