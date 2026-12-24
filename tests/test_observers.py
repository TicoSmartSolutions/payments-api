"""Reactions to status changes: the log after the commit and the observers of a paid order."""

import logging
from typing import Any

import pytest
from app.models import Order
from app.observers import OrderPaidNotifier, build_domain_event_publisher, publish_status_changes
from sqlalchemy.ext.asyncio import AsyncSession
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.events_bus import DomainEvent, DomainEventPublisher, StatusChanged
from vehicle_debts_common.logging import get_log_context

from tests.support.builders import NOW, PROTOCOL
from tests.support.database import load_order
from tests.support.seed import seed_order


def _event(to_status: str = "EM_LIQUIDACAO") -> StatusChanged:
    return StatusChanged(
        entity="ORDER",
        entity_id="order-1",
        from_status="AGUARDANDO_PAGAMENTO",
        to_status=to_status,
        occurred_at=NOW,
    )


class _Observer:
    """An observer of the paid order; it can report events or fail."""

    def __init__(self, name: str, calls: list[str], events: list[StatusChanged] | None = None):
        self._name = name
        self._calls = calls
        self._events = events or []

    async def on_order_paid(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        self._calls.append(self._name)

        return self._events


class _FailingObserver:
    async def on_order_paid(self, session: AsyncSession, order: Order) -> list[StatusChanged]:
        raise RuntimeError("observer failed")


async def _paid_order(session_factory: SessionFactory) -> Order:
    return await load_order(
        session_factory, await seed_order(session_factory, status=OrderStatus.EM_LIQUIDACAO)
    )


def test_status_change_is_written_to_the_log(caplog: pytest.LogCaptureFixture) -> None:
    """Cada mudança de situação do pedido fica registrada no histórico da operação."""
    # Arrange
    caplog.set_level(logging.INFO)
    publisher = build_domain_event_publisher()

    # Act
    publish_status_changes(publisher, [_event()], PROTOCOL)

    # Assert
    [record] = [r for r in caplog.records if r.message == "status_changed"]
    assert record.to_status == "EM_LIQUIDACAO"  # type: ignore[attr-defined]
    assert record.from_status == "AGUARDANDO_PAGAMENTO"  # type: ignore[attr-defined]


@pytest.mark.parametrize(("protocol", "expected"), [(PROTOCOL, PROTOCOL), (None, None), ("", None)])
def test_protocol_is_added_to_the_log_only_when_known(
    protocol: str | None, expected: str | None
) -> None:
    """O protocolo acompanha o registro da mudança de situação quando ele é conhecido."""
    # Arrange
    seen: list[Any] = []
    publisher = DomainEventPublisher()
    publisher.subscribe(
        DomainEvent, lambda event: seen.append(get_log_context().get("protocol_id"))
    )

    # Act
    publish_status_changes(publisher, [_event()], protocol)

    # Assert
    assert seen == [expected]
    assert get_log_context().get("protocol_id") is None


def test_no_events_publish_nothing() -> None:
    """Sem mudanças de situação, nada é publicado."""
    # Arrange
    seen: list[DomainEvent] = []
    publisher = DomainEventPublisher()
    publisher.subscribe(DomainEvent, seen.append)

    # Act
    publish_status_changes(publisher, [], PROTOCOL)

    # Assert
    assert seen == []


async def test_observers_run_in_the_order_they_subscribed_and_their_changes_are_returned(
    session_factory: SessionFactory,
) -> None:
    """Quando o pedido é pago, cada observador age na ordem em que foi cadastrado e suas mudanças são devolvidas."""
    # Arrange
    calls: list[str] = []
    first_event, second_event = _event("A"), _event("B")
    notifier = OrderPaidNotifier()
    notifier.subscribe(_Observer("first", calls, [first_event]))
    notifier.subscribe(_Observer("second", calls, [second_event]))
    order = await _paid_order(session_factory)

    # Act
    async with session_scope(session_factory) as session:
        events = await notifier.notify(session, order)

    # Assert
    assert calls == ["first", "second"]
    assert events == [first_event, second_event]


async def test_same_observer_subscribed_twice_runs_once(session_factory: SessionFactory) -> None:
    """Um observador cadastrado duas vezes age uma única vez."""
    # Arrange
    calls: list[str] = []
    observer = _Observer("only", calls)
    notifier = OrderPaidNotifier()
    notifier.subscribe(observer)
    notifier.subscribe(observer)
    order = await _paid_order(session_factory)

    # Act
    async with session_scope(session_factory) as session:
        await notifier.notify(session, order)

    # Assert
    assert calls == ["only"]


async def test_failing_observer_aborts_the_confirmation(session_factory: SessionFactory) -> None:
    """Se um observador do pedido pago falha, a confirmação inteira é desfeita para ser refeita depois."""
    # Arrange
    notifier = OrderPaidNotifier()
    notifier.subscribe(_FailingObserver())
    order = await _paid_order(session_factory)

    # Act / Assert
    with pytest.raises(RuntimeError, match="observer failed"):
        async with session_scope(session_factory) as session:
            await notifier.notify(session, order)


async def test_notifier_without_observers_changes_nothing(session_factory: SessionFactory) -> None:
    """Sem observadores cadastrados, o pedido pago não gera nenhuma mudança extra."""
    # Arrange
    order = await _paid_order(session_factory)

    # Act
    async with session_scope(session_factory) as session:
        events = await OrderPaidNotifier().notify(session, order)

    # Assert
    assert events == []
