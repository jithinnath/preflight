import asyncio

from alembic import context
from asyncpg.exceptions import InterfaceError, PostgresError
from dotenv import load_dotenv
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from preflight.persistence.database import create_database_engine, load_database_url
from preflight.persistence.schema import Base


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def migrate_online() -> None:
    load_dotenv()
    engine = create_database_engine(load_database_url())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    except (SQLAlchemyError, PostgresError, InterfaceError, OSError):
        raise RuntimeError("Database migration failed.") from None
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(migrate_online())
