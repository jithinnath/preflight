import logging
import re
from os import getenv

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

_DRIVERS = {"postgres", "postgresql", "postgresql+asyncpg"}
_SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
_INVALID_URL = "DATABASE_URL must be a PostgreSQL URL with a database name and valid options."
_LOG_NAME = "preflight_workflows"


def parse_database_url(value: str | None) -> URL:
    """Normalize PostgreSQL URLs for asyncpg without echoing the input on errors."""
    if not value or re.search(r"[\s\x00-\x1f\x7f#]|%(?![0-9a-fA-F]{2})", value):
        raise ValueError(_INVALID_URL)
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise ValueError(_INVALID_URL) from None

    if (
        url.drivername not in _DRIVERS
        or not url.database
        or re.search(r"[\s\x00-\x1f\x7f/?#]", url.database)
        or (url.host is not None and re.search(r"[\s\x00-\x1f\x7f@/?#]", url.host))
        or (url.port is not None and not 1 <= url.port <= 65535)
        or set(url.query) - {"ssl"}
        or url.query.get("ssl", "prefer") not in _SSL_MODES
    ):
        raise ValueError(_INVALID_URL)
    return url.set(drivername="postgresql+asyncpg")


def load_database_url() -> URL:
    return parse_database_url(getenv("DATABASE_URL"))


def create_database_engine(url: URL) -> AsyncEngine:
    # SQLAlchemy debug logging can print result rows even with hidden parameters.
    logging.getLogger(f"sqlalchemy.engine.Engine.{_LOG_NAME}").disabled = True
    logging.getLogger(f"sqlalchemy.pool.impl.AsyncAdaptedQueuePool.{_LOG_NAME}").disabled = True
    return create_async_engine(
        url,
        isolation_level="READ COMMITTED",
        hide_parameters=True,
        logging_name=_LOG_NAME,
        pool_logging_name=_LOG_NAME,
        echo=False,
        echo_pool=False,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
