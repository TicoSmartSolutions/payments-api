"""A clock the tests can move: the "now" of the services without sleeping."""

from datetime import datetime, timedelta

from vehicle_debts_common.clock import SystemClock

from tests.support.builders import NOW, REFERENCE_DATE


class ControllableNow:
    """Source of the real instant (UTC) that a test advances by hand."""

    def __init__(self, start: datetime = NOW) -> None:
        """Creates the source at ``start``."""

        self.value = start

    def __call__(self) -> datetime:
        """Returns the current instant (the ``now_provider`` of ``SystemClock``)."""

        return self.value

    def advance(self, **delta: float) -> None:
        """Moves the instant forward (``minutes=31``, ``seconds=60``...)."""

        self.value += timedelta(**delta)


def build_clock(now: ControllableNow) -> SystemClock:
    """Builds the clock of the tests: business date 2024-05-10 and the controllable instant."""

    return SystemClock(reference_date=REFERENCE_DATE, now_provider=now)
