"""Changing the business configuration (``app_config``) of a test."""

from typing import Any

from app.models import config_table
from sqlalchemy import delete, insert
from vehicle_debts_common.config_proxy import ConfigKey, ConfigProxy
from vehicle_debts_common.db import SessionFactory, session_scope

from tests.support.builders import NOW


async def set_config(
    session_factory: SessionFactory, config: ConfigProxy, key: ConfigKey[Any], value: Any
) -> None:
    """Stores a value for the key and reloads the in-memory configuration."""

    async with session_scope(session_factory) as session:
        await session.execute(delete(config_table).where(config_table.c.key == key.name))
        await session.execute(
            insert(config_table).values(key=key.name, value=key.dump(value), updated_at=NOW)
        )

    await config.refresh()
