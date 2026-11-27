"""Postgres access: the connection pool and the orders table."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import DateTime, String, func, select
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolExhaustedError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import Settings
from app.metrics import track_db_pool, track_dependency


class DatabaseError(Exception):
    """Base class for every database failure."""


class DatabasePoolTimeout(DatabaseError):
    """Every pooled connection stayed busy for too long."""


class DatabaseUnavailable(DatabaseError):
    """A working connection could not be opened, or it dropped."""


class DatabaseQueryTimeout(DatabaseError):
    """A query ran longer than allowed."""


class DatabaseQueryError(DatabaseError):
    """The database rejected a query."""


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    item: Mapped[str] = mapped_column(String(100))
    quantity: Mapped[int]
    amount_cents: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Database:
    def __init__(self, settings: Settings) -> None:
        self._query_timeout = settings.db_query_timeout_seconds
        self._engine = create_async_engine(
            settings.database_url.get_secret_value(),
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout_seconds,
            # Checks a connection before use, so the app heals after a database restart.
            pool_pre_ping=True,
            # Keeps order data out of error messages and therefore out of logs.
            hide_parameters=True,
            connect_args={
                "timeout": settings.db_pool_timeout_seconds,
                "command_timeout": settings.db_query_timeout_seconds,
            },
        )
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)
        track_db_pool(
            lambda: self._engine.pool.checkedout(),  # type: ignore[attr-defined]
            settings.db_pool_size + settings.db_max_overflow,
        )

    async def create_schema(self) -> None:
        """Create the tables if they do not exist yet."""
        async with self._session() as session:
            connection = await session.connection()
            await connection.run_sync(Base.metadata.create_all)
            await session.commit()

    async def add_order(self, item: str, quantity: int, amount_cents: int) -> Order:
        order = Order(item=item, quantity=quantity, amount_cents=amount_cents)
        async with self._session() as session:
            session.add(order)
            await session.commit()
        return order

    async def recent_orders(self, limit: int = 20) -> list[Order]:
        query = select(Order).order_by(Order.id.desc()).limit(limit)
        async with self._session() as session:
            return list(await session.scalars(query))

    async def close(self) -> None:
        await self._engine.dispose()

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AsyncSession]:
        """Yield a connected session, turning driver errors into clear ones.

        The driver raises the same empty TimeoutError for a hanging connection and
        for a slow query, so connecting and querying are handled separately.
        """
        with track_dependency("postgres"):
            async with self._sessions() as session:
                try:
                    await session.connection()
                except PoolExhaustedError as error:
                    raise DatabasePoolTimeout(str(error)) from error
                except (SQLAlchemyError, OSError) as error:
                    raise _unavailable(error) from error

                try:
                    yield session
                # TimeoutError is a kind of OSError, so it has to be caught first.
                except TimeoutError as error:
                    raise DatabaseQueryTimeout(f"query exceeded {self._query_timeout}s") from error
                except DBAPIError as error:
                    if error.connection_invalidated:
                        raise _unavailable(error) from error
                    raise DatabaseQueryError(str(error.orig)) from error
                except OSError as error:
                    raise _unavailable(error) from error


def _unavailable(error: Exception) -> DatabaseUnavailable:
    detail = f"{type(error).__name__} {error}".strip()
    return DatabaseUnavailable(f"database connection failed: {detail}")
