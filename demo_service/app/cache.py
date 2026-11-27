"""Redis access: a cache that sits in front of a slower source of data."""

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import Settings
from app.metrics import track_dependency

_MAX_CONNECTIONS = 20


class CacheError(Exception):
    """Base class for every cache failure."""


class CacheUnavailable(CacheError):
    """No working connection to Redis."""


class CacheTimeout(CacheError):
    """Redis took longer than allowed."""


class CacheCommandError(CacheError):
    """Redis rejected a command."""


class Cache:
    def __init__(self, settings: Settings) -> None:
        self._ttl = settings.inventory_cache_ttl_seconds
        # A blocking pool makes extra requests wait for a free connection. The default
        # pool rejects them at once, so a busy moment would look like a broken Redis.
        pool = BlockingConnectionPool.from_url(
            str(settings.redis_url),
            max_connections=_MAX_CONNECTIONS,
            timeout=settings.redis_timeout_seconds,
            socket_timeout=settings.redis_timeout_seconds,
            socket_connect_timeout=settings.redis_timeout_seconds,
            decode_responses=True,
            # Fail on the first error. Retries would hide problems and add delay.
            retry=Retry(NoBackoff(), 0),
        )
        self._client = Redis.from_pool(pool)

    async def get_or_load(
        self, key: str, load: Callable[[], Awaitable[dict[str, object]]]
    ) -> dict[str, object]:
        """Return the cached value, or load it and cache it for a limited time.

        Redis errors are raised to the caller. There is no fallback to the source.
        """
        with self._call():
            cached = await self._client.get(key)
        if cached is not None:
            return json.loads(cached)

        # Outside the Redis block, so a slow source is not counted against Redis.
        value = await load()
        with self._call():
            await self._client.set(key, json.dumps(value), ex=self._ttl)
        return value

    async def close(self) -> None:
        await self._client.aclose()

    @contextmanager
    def _call(self) -> Iterator[None]:
        """Record metrics for one Redis command and turn its errors into ours."""
        with track_dependency("redis"):
            try:
                yield
            except RedisTimeoutError as error:
                raise CacheTimeout(f"redis timed out: {error}") from error
            except (RedisConnectionError, OSError) as error:
                raise CacheUnavailable(f"redis connection failed: {error}") from error
            except RedisError as error:
                raise CacheCommandError(f"redis rejected the command: {error}") from error
