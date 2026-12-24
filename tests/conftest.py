"""Shared fixtures: real PostgreSQL, controllable clock, fake checkout/debts-search, order flow.

Reusable by every test module (order flow and settlement flow):

* ``session_factory``: sessions of the real ``payments_test`` database, emptied before each test;
* ``now`` / ``clock``: the instant the services see (move it with ``now.advance(minutes=31)``);
* ``config``: the database-backed configuration (defaults of the code until a test changes them);
* ``fake_checkout`` / ``fake_search``: scripted HTTP fakes (no network);
* ``flow``: the whole order flow (facades and consumers) built by ``build_order_flow``;
* ``components``: the inner services (processor, reconciliation, expiry...) for direct calls;
* ``item_parts``: the item commands, retry policy and message handlers for direct calls;
* ``bus`` / ``pipeline``: in-memory broker with every consumer subscribed, and the outbox relay;
* ``api``: an HTTP client of the real FastAPI application (routes, errors, trace middleware).
"""

from collections.abc import AsyncIterator

import httpx
import pytest
from app.clients.checkout import CheckoutClient
from app.clients.debts_search import DebtsSearchClient
from app.config import CONFIG_KEYS
from app.main import create_app
from app.models import config_table
from app.services.simulation import SimulationFacade
from app.services.valid_search import ValidSearchLoader
from app.wiring import OrderFlow, build_order_flow
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from vehicle_debts_common.clock import SystemClock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.db import SessionFactory, create_database_engine, create_session_factory
from vehicle_debts_common.messaging.memory import InMemoryMessageBus

from tests.support.builders import build_search
from tests.support.clock import ControllableNow, build_clock
from tests.support.components import Components, build_components
from tests.support.database import (
    DATABASE_URL_ENV,
    recreate_schema,
    resolve_database_url,
    truncate_all,
)
from tests.support.fakes import (
    API_URL,
    CHECKOUT_URL,
    DEBTS_SEARCH_URL,
    NO_WAIT_RETRY,
    FakeCheckout,
    FakeDebtsSearch,
)
from tests.support.item_parts import ItemParts, build_item_parts
from tests.support.pipeline import Pipeline, build_pipeline, wire_consumers


@pytest.fixture(scope="session")
async def engine() -> AsyncIterator[AsyncEngine]:
    """Engine of the test database, with the ``payments`` schema recreated once per run."""

    database_engine = create_database_engine(resolve_database_url())
    try:
        await recreate_schema(database_engine)
    except (DBAPIError, OSError) as error:
        await database_engine.dispose()
        pytest.exit(
            f"The test database is unreachable ({type(error).__name__}). Start PostgreSQL and "
            f"create 'payments_test' as described in the README; set {DATABASE_URL_ENV} when "
            "the host port is not 5432.",
            returncode=2,
        )

    yield database_engine

    await database_engine.dispose()


@pytest.fixture
async def session_factory(engine: AsyncEngine) -> SessionFactory:
    """Sessions of the real database, with every table empty at the start of the test."""

    await truncate_all(engine)

    return create_session_factory(engine)


@pytest.fixture
def now() -> ControllableNow:
    """The instant of the services: 2024-05-10 12:00 UTC until the test moves it."""

    return ControllableNow()


@pytest.fixture
def clock(now: ControllableNow) -> SystemClock:
    """Clock with the business date 2024-05-10 and the controllable instant."""

    return build_clock(now)


@pytest.fixture
def config(session_factory: SessionFactory) -> ConfigProxy:
    """Configuration read from the database table (code defaults until it is refreshed)."""

    return ConfigProxy(session_factory, config_table, CONFIG_KEYS)


@pytest.fixture
def fake_checkout() -> FakeCheckout:
    """The checkout, with nothing scripted."""

    return FakeCheckout()


@pytest.fixture
def fake_search() -> FakeDebtsSearch:
    """The debts-search-api, with no search registered."""

    return FakeDebtsSearch()


@pytest.fixture
def default_search(fake_search: FakeDebtsSearch) -> None:
    """Registers the default finished search (IPVA 1800.00 and fine 555.93, answered 5 min ago)."""

    fake_search.register(build_search())


@pytest.fixture
async def checkout_client(
    clock: SystemClock, fake_checkout: FakeCheckout
) -> AsyncIterator[CheckoutClient]:
    """Checkout client wired to the fake checkout (real timeouts, breaker and retry)."""

    client = CheckoutClient(
        CHECKOUT_URL, clock, retry_policy=NO_WAIT_RETRY, transport=fake_checkout.transport
    )

    yield client

    await client.close()


@pytest.fixture
async def search_client(
    clock: SystemClock, fake_search: FakeDebtsSearch
) -> AsyncIterator[DebtsSearchClient]:
    """Debts-search client wired to the fake service."""

    client = DebtsSearchClient(
        DEBTS_SEARCH_URL, clock, retry_policy=NO_WAIT_RETRY, transport=fake_search.transport
    )

    yield client

    await client.close()


@pytest.fixture
def search_loader(
    search_client: DebtsSearchClient, config: ConfigProxy, clock: SystemClock
) -> ValidSearchLoader:
    """Loader of valid searches (finished and inside the validity)."""

    return ValidSearchLoader(search_client, config, clock)


@pytest.fixture
def flow(
    session_factory: SessionFactory,
    clock: SystemClock,
    config: ConfigProxy,
    search_loader: ValidSearchLoader,
    checkout_client: CheckoutClient,
) -> OrderFlow:
    """The whole order flow (facades and consumers) over the real database and the fakes."""

    return build_order_flow(
        session_factory=session_factory,
        clock=clock,
        config=config,
        search_loader=search_loader,
        checkout=checkout_client,
    )


@pytest.fixture
def components(
    session_factory: SessionFactory,
    clock: SystemClock,
    config: ConfigProxy,
    checkout_client: CheckoutClient,
) -> Components:
    """The inner services over the real database and the fake checkout."""

    return build_components(session_factory, clock, config, checkout_client)


@pytest.fixture
def item_parts(clock: SystemClock, config: ConfigProxy) -> ItemParts:
    """The item services (commands, retry policy, handlers) for direct calls."""

    return build_item_parts(clock, config)


@pytest.fixture
async def bus(flow: OrderFlow) -> InMemoryMessageBus:
    """In-memory broker with every consumer of the flow subscribed to its queue."""

    message_bus = InMemoryMessageBus()
    await wire_consumers(message_bus, flow)

    return message_bus


@pytest.fixture
def pipeline(
    session_factory: SessionFactory, bus: InMemoryMessageBus, clock: SystemClock
) -> Pipeline:
    """Relay of the outbox to the bus; ``await pipeline.drain(now.value)`` delivers what is due."""

    return build_pipeline(session_factory, bus, clock)


@pytest.fixture
async def api(
    flow: OrderFlow, config: ConfigProxy, search_loader: ValidSearchLoader
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client of the real application (routes, errors, trace) over the flow."""

    application = create_app()
    application.state.simulation_facade = SimulationFacade(search_loader, config)
    application.state.create_order_facade = flow.create_order
    application.state.pay_order_facade = flow.pay_order
    application.state.get_order_facade = flow.get_order
    application.state.card_gateway_facade = flow.card_gateway

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application, raise_app_exceptions=False),
        base_url=API_URL,
    ) as client:
        yield client
