"""Localiza o débito de uma mensagem e trava o pedido dele; corta textos que não cabem no banco."""

import uuid

import pytest
from app.models import REASON_MAX_LENGTH
from app.services.item_context import ItemUpdate, fit_column, lock_item
from vehicle_debts_common.db import SessionFactory, session_scope

from tests.support.deletions import delete_after, item_deletion, order_deletion
from tests.support.settlement import get_item, seed_settling_order

LIMIT = 10


def test_text_within_the_limit_is_kept() -> None:
    """Um texto que cabe no limite do banco é guardado como veio."""
    # Arrange
    text = "a" * LIMIT

    # Act
    fitted = fit_column(text, LIMIT)

    # Assert
    assert fitted == text


def test_text_above_the_limit_is_cut() -> None:
    """Um texto maior que o limite do banco é cortado para caber."""
    # Arrange
    text = "a" * (LIMIT + 5)

    # Act
    fitted = fit_column(text, LIMIT)

    # Assert
    assert fitted == "a" * LIMIT


def test_missing_text_stays_missing() -> None:
    """Quando o outro serviço não manda o texto, nada é guardado."""
    # Arrange / Act
    fitted = fit_column(None, REASON_MAX_LENGTH)

    # Assert
    assert fitted is None


def test_update_that_did_nothing_has_no_protocol_and_no_changes() -> None:
    """Uma mensagem ignorada não informa protocolo nem mudanças de situação."""
    # Arrange / Act
    update = ItemUpdate()

    # Assert
    assert update.protocol_id is None
    assert update.events == []


async def test_item_is_found_together_with_its_locked_order(
    session_factory: SessionFactory,
) -> None:
    """Ao localizar um débito, o pedido dele também é encontrado, com o mesmo débito dentro."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    item = await get_item(session_factory, order_id)

    # Act
    async with session_scope(session_factory) as session:
        locked = await lock_item(session, str(item.id))

    # Assert
    assert locked is not None
    assert locked.order.id == order_id
    assert locked.item.id == item.id


@pytest.mark.parametrize("raw_item_id", [str(uuid.uuid4()), "not-an-identifier", ""])
async def test_unknown_or_malformed_item_is_not_found(
    session_factory: SessionFactory, raw_item_id: str
) -> None:
    """Um número de débito que não existe, ou que não é um número válido, não localiza nada."""
    # Arrange
    await seed_settling_order(session_factory)

    # Act
    async with session_scope(session_factory) as session:
        locked = await lock_item(session, raw_item_id)

    # Assert
    assert locked is None


async def test_order_deleted_right_after_the_item_was_found_is_not_found(
    session_factory: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Se o pedido é apagado logo depois de o débito ser encontrado, nada é localizado."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    item = await get_item(session_factory, order_id)
    delete_after(monkeypatch, "get_item", order_deletion(session_factory, order_id))

    # Act
    async with session_scope(session_factory) as session:
        locked = await lock_item(session, str(item.id))

    # Assert
    assert locked is None


async def test_item_deleted_right_after_it_was_found_is_not_found(
    session_factory: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Se o débito é apagado do pedido logo depois de ser encontrado, nada é localizado."""
    # Arrange
    order_id = await seed_settling_order(session_factory)
    item = await get_item(session_factory, order_id)
    delete_after(monkeypatch, "get_item", item_deletion(session_factory, item.id))

    # Act
    async with session_scope(session_factory) as session:
        locked = await lock_item(session, str(item.id))

    # Assert
    assert locked is None
