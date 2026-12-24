"""Inicialização do serviço: recursos, consumidores ativos, rotina de envio de mensagens e encerramento."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from app.config import CONFIG_KEYS, SettingsError
from app.main import SERVICE_NAME, create_app, lifespan
from app.models import config_table
from fastapi import FastAPI
from sqlalchemy import select
from vehicle_debts_common.clock import InvalidReferenceDateError
from vehicle_debts_common.contracts.enums import OrderStatus
from vehicle_debts_common.db import SessionFactory, session_scope
from vehicle_debts_common.messaging.memory import InMemoryMessageBus
from vehicle_debts_common.messaging.ports import Envelope

from tests.support.database import load_order, resolve_database_url
from tests.support.seed import AttemptSeed, seed_order
from tests.support.settlement import PIX_PAYMENT_ID, payment_confirmed

DEBTS_SEARCH_URL = "http://debts-search.test"
CHECKOUT_URL = "http://checkout.test"
REFERENCE_DATE = "2024-05-10"
INVALID_REFERENCE_DATE = "not-a-date"
HEALTH_PATH = "/health"
WAIT_SECONDS = 10.0


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, session_factory: SessionFactory) -> None:
    """A valid environment for the service, over the test database and the in-memory broker."""

    monkeypatch.setenv("DATABASE_URL", resolve_database_url())
    monkeypatch.setenv("DEBTS_SEARCH_URL", DEBTS_SEARCH_URL)
    monkeypatch.setenv("CHECKOUT_URL", CHECKOUT_URL)
    monkeypatch.setenv("MESSAGE_BROKER", "memory")
    monkeypatch.setenv("REFERENCE_DATE", REFERENCE_DATE)


@asynccontextmanager
async def _running() -> AsyncIterator[FastAPI]:
    """The application with its startup done; its shutdown runs when the block ends."""

    application = create_app()
    async with lifespan(application):
        yield application


async def _arrival_of(bus: InMemoryMessageBus, exchange: str) -> asyncio.Event:
    """An event set when a message reaches the exchange (a probe queue listens to it)."""

    arrived = asyncio.Event()

    async def handler(_envelope: Envelope) -> None:
        arrived.set()

    queue = f"probe.{exchange}"
    bus.bind(exchange, queue)
    await bus.subscribe(queue, handler)

    return arrived


async def test_health_answers_that_the_service_is_alive() -> None:
    """Com o serviço no ar, a consulta de saúde responde que está tudo certo."""
    # Arrange
    async with _running() as application:
        transport = httpx.ASGITransport(app=application)

        # Act
        async with httpx.AsyncClient(
            transport=transport, base_url="http://payments.test"
        ) as client:
            response = await client.get(HEALTH_PATH)

    # Assert
    assert response.status_code == httpx.codes.OK
    assert response.json() == {"status": "ok"}


async def test_startup_prepares_every_resource_the_routes_use() -> None:
    """Ao iniciar, o serviço deixa prontos todos os recursos que as telas e rotinas precisam."""
    # Arrange / Act
    async with _running() as application:
        state = application.state

        # Assert
        assert state.settings.debts_search_url == DEBTS_SEARCH_URL
        assert state.settings.checkout_url == CHECKOUT_URL
        assert isinstance(state.broker, InMemoryMessageBus)
        for name in (
            "clock",
            "session_factory",
            "config",
            "debts_search",
            "checkout",
            "simulation_facade",
            "create_order_facade",
            "pay_order_facade",
            "get_order_facade",
            "card_gateway_facade",
            "order_paid_notifier",
        ):
            assert getattr(state, name) is not None, name


async def test_startup_saves_the_default_business_settings(
    session_factory: SessionFactory,
) -> None:
    """Ao iniciar pela primeira vez, as regras de negócio padrão ficam guardadas para serem ajustadas depois."""
    # Arrange / Act
    async with _running():
        pass

    # Assert
    async with session_scope(session_factory) as session:
        stored = (await session.execute(select(config_table.c.key))).scalars().all()
    assert set(stored) == {key.name for key in CONFIG_KEYS}


async def test_payment_notice_received_on_the_broker_confirms_the_order(
    session_factory: SessionFactory,
) -> None:
    """Com o serviço no ar, o aviso de PIX pago recebido na fila confirma o pedido e começa a liquidação."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed.pix_waiting(PIX_PAYMENT_ID)])

    async with _running() as application:
        broker: InMemoryMessageBus = application.state.broker

        # Act
        await broker.publish("payment.status_changed", payment_confirmed(order_id))

        # Assert
        assert (await load_order(session_factory, order_id)).status is OrderStatus.EM_LIQUIDACAO


async def test_outbox_publisher_sends_the_pending_messages_to_the_broker(
    session_factory: SessionFactory,
) -> None:
    """Com o serviço no ar, o pedido de boleto gravado ao confirmar o pagamento é enviado para a fila sozinho."""
    # Arrange
    order_id = await seed_order(session_factory, attempts=[AttemptSeed.pix_waiting(PIX_PAYMENT_ID)])

    async with _running() as application:
        broker: InMemoryMessageBus = application.state.broker
        arrived = await _arrival_of(broker, "bills.requested")

        # Act
        await broker.publish("payment.status_changed", payment_confirmed(order_id))
        async with asyncio.timeout(WAIT_SECONDS):
            await arrived.wait()

    # Assert
    assert arrived.is_set()


async def test_start_and_stop_are_recorded_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    """O início e o encerramento do serviço ficam registrados no histórico."""
    # Arrange
    caplog.set_level(logging.INFO)

    # Act
    async with _running():
        pass

    # Assert
    assert "service_started" in caplog.messages
    assert "service_stopped" in caplog.messages


@pytest.mark.parametrize("missing", ["DATABASE_URL", "DEBTS_SEARCH_URL", "CHECKOUT_URL"])
async def test_service_does_not_start_without_a_required_address(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Sem um dos endereços obrigatórios, o serviço não inicia e avisa qual está faltando."""
    # Arrange
    monkeypatch.delenv(missing)

    # Act / Assert
    with pytest.raises(SettingsError, match=missing):
        async with _running():
            pass


async def test_service_does_not_start_with_an_invalid_reference_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Com uma data de referência inválida, o serviço não inicia."""
    # Arrange
    monkeypatch.setenv("REFERENCE_DATE", INVALID_REFERENCE_DATE)

    # Act / Assert
    with pytest.raises(InvalidReferenceDateError):
        async with _running():
            pass


def test_application_has_the_service_name() -> None:
    """A aplicação é identificada pelo nome do serviço de pagamentos."""
    # Arrange / Act
    application = create_app()

    # Assert
    assert application.title == SERVICE_NAME
