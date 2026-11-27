"""Prometheus metrics: the numbers the service publishes about itself."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    Info,
    disable_created_metrics,
    generate_latest,
)

# Drops the extra "*_created" series, which we never query.
disable_created_metrics()

_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

BUILD_INFO = Info("app_build", "Version of the running service")

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "Requests handled",
    ["method", "route", "status"],
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "Time taken to handle a request",
    ["method", "route"],
    buckets=_LATENCY_BUCKETS,
)
HTTP_IN_PROGRESS = Gauge("http_requests_in_progress", "Requests being handled right now")

DEPENDENCY_DURATION = Histogram(
    "dependency_call_duration_seconds",
    "Time spent calling a dependency",
    ["dependency"],
    buckets=_LATENCY_BUCKETS,
)
DEPENDENCY_ERRORS = Counter(
    "dependency_errors_total",
    "Failed calls to a dependency",
    ["dependency", "error_type"],
)

DB_POOL_IN_USE = Gauge("db_pool_connections_in_use", "Database connections currently borrowed")
DB_POOL_MAX = Gauge("db_pool_connections_max", "Most database connections the pool allows")


def observe_request(method: str, route: str | None, status: int, seconds: float) -> None:
    """Record one finished request.

    `route` must be the route template ("/orders/{order_id}"), never the raw URL.
    Each new label value creates a new time series, so values that callers
    control would make memory grow without limit.
    """
    method = method if method in _HTTP_METHODS else "OTHER"
    route = route or "unmatched"
    HTTP_REQUESTS.labels(method, route, str(status)).inc()
    HTTP_DURATION.labels(method, route).observe(seconds)


@contextmanager
def track_dependency(dependency: str) -> Iterator[None]:
    """Time one call to a dependency, and count it if it fails."""
    started = time.perf_counter()
    try:
        yield
    except Exception as error:
        DEPENDENCY_ERRORS.labels(dependency, type(error).__name__).inc()
        raise
    finally:
        DEPENDENCY_DURATION.labels(dependency).observe(time.perf_counter() - started)


def track_db_pool(in_use: Callable[[], float], max_connections: int) -> None:
    """Read the pool's current usage each time Prometheus asks for metrics."""
    DB_POOL_IN_USE.set_function(in_use)
    DB_POOL_MAX.set(max_connections)


def render_metrics() -> tuple[bytes, str]:
    """Return the current metrics in Prometheus text format, with its content type."""
    return generate_latest(), CONTENT_TYPE_LATEST
