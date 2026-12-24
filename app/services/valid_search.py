"""Loads a search that is allowed to become a payment (RN-11).

The search must exist, be finished and be inside its validity, counted from the moment the
provider answered (not from when it was stored). Used by the simulation and, later, by the
order creation, so both apply exactly the same rule.
"""

import logging
from datetime import timedelta

from vehicle_debts_common.clock import Clock
from vehicle_debts_common.config_proxy import ConfigProxy
from vehicle_debts_common.contracts.debts import InternalSearchResponse
from vehicle_debts_common.contracts.enums import SearchStatus
from vehicle_debts_common.logging import log_context

from app.clients.debts_search import (
    DebtsSearchClient,
    DebtsSearchUnavailableError,
    SearchNotFoundInUpstreamError,
)
from app.config import CONSULTATION_VALIDITY_SECONDS
from app.errors import (
    SearchExpiredError,
    SearchFailedError,
    SearchNotFoundError,
    SearchPendingError,
    UpstreamUnavailableError,
)

logger = logging.getLogger(__name__)


class ValidSearchLoader:
    """Fetches a search by protocol and checks it can be paid."""

    def __init__(self, client: DebtsSearchClient, config: ConfigProxy, clock: Clock) -> None:
        """Creates the loader.

        Args:
            client: Client of ``debts-search-api``.
            config: Configuration (validity of the search).
            clock: Real clock (validity uses ``now()``, never the business date).
        """

        self._client = client
        self._config = config
        self._clock = clock

    async def load(self, protocol_id: str) -> InternalSearchResponse:
        """Returns the search when it is finished and still valid.

        Raises:
            SearchNotFoundError: Unknown protocol (404).
            SearchPendingError: The search is still running (409).
            SearchFailedError: The search ended with an error (409).
            SearchExpiredError: The validity window passed (409).
            UpstreamUnavailableError: ``debts-search-api`` is unavailable (502).
        """

        with log_context(protocol_id=protocol_id):
            search = await self._fetch(protocol_id)

        if search.status is SearchStatus.PENDENTE:
            raise SearchPendingError(protocol_id)

        if search.status is SearchStatus.ERRO:
            raise SearchFailedError(protocol_id)

        if self._is_expired(search):
            raise SearchExpiredError(protocol_id)

        return search

    async def _fetch(self, protocol_id: str) -> InternalSearchResponse:
        """Calls the client and translates its errors to API errors."""

        try:
            return await self._client.get_search(protocol_id)
        except SearchNotFoundInUpstreamError as error:
            raise SearchNotFoundError(protocol_id) from error
        except DebtsSearchUnavailableError as error:
            logger.warning("debts_search_unavailable", extra={"reason": str(error)})
            raise UpstreamUnavailableError(protocol_id) from error

    def _is_expired(self, search: InternalSearchResponse) -> bool:
        """A finished search without the provider instant cannot prove its validity: expired."""

        if search.provider_responded_at is None:
            return True

        validity = timedelta(seconds=self._config.get(CONSULTATION_VALIDITY_SECONDS))

        return self._clock.now() >= search.provider_responded_at + validity
