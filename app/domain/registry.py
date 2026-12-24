"""Small registry used by the Strategy implementations (open/closed: register, never edit)."""

from collections.abc import Iterator
from enum import StrEnum


class UnknownStrategyError(KeyError):
    """Raised when no strategy is registered for a key."""


class StrategyRegistry[K: StrEnum, V]:
    """Maps a key (an enum member) to its strategy, keeping the registration order."""

    def __init__(self, name: str) -> None:
        """Creates an empty registry.

        Args:
            name: Registry name, used in error messages (e.g. ``"payment option"``).
        """

        self._name = name
        self._strategies: dict[K, V] = {}

    def register(self, key: K, strategy: V) -> V:
        """Registers a strategy and returns it.

        Raises:
            ValueError: If the key is already registered.
        """

        if key in self._strategies:
            raise ValueError(f"The {self._name} {key!s} is already registered.")

        self._strategies[key] = strategy

        return strategy

    def get(self, key: K) -> V:
        """Returns the strategy of ``key``.

        Raises:
            UnknownStrategyError: If nothing is registered for the key.
        """

        try:
            return self._strategies[key]
        except KeyError:
            raise UnknownStrategyError(f"Unknown {self._name}: {key!s}.") from None

    def __iter__(self) -> Iterator[V]:
        """Iterates the strategies in registration order."""

        return iter(self._strategies.values())

    def __len__(self) -> int:
        """Returns how many strategies are registered."""

        return len(self._strategies)
