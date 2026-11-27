"""The orders API: endpoints, request tracking and error handling."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Annotated, NamedTuple
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.cache import Cache, CacheError
from app.config import Settings, get_settings
from app.db import Database, DatabaseError
from app.logs import configure_logging, request_id_var
from app.metrics import BUILD_INFO, HTTP_IN_PROGRESS, observe_request, render_metrics
from app.payments import PaymentClient, PaymentError, PaymentRejected, PaymentTimeout

log = logging.getLogger("app")

# Called every few seconds by monitoring, so they would drown out real traffic.
_UNOBSERVED_PATHS = frozenset({"/health", "/metrics"})
# Longest piece of caller-supplied text that is written to a log line.
_MAX_LOGGED_TEXT = 200
_SCHEMA_RETRY_SECONDS = 2.0


class Product(NamedTuple):
    price_cents: int
    stock: int


CATALOGUE = {
    "keyboard": Product(price_cents=4999, stock=12),
    "mouse": Product(price_cents=999, stock=40),
    "monitor": Product(price_cents=18999, stock=7),
}


class OrderRequest(BaseModel):
    item: str = Field(max_length=_MAX_LOGGED_TEXT)
    quantity: int = Field(ge=1, le=100)


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    item: str
    quantity: int
    amount_cents: int
    created_at: datetime


def _database(request: Request) -> Database:
    return request.app.state.database


def _cache(request: Request) -> Cache:
    return request.app.state.cache


def _payments(request: Request) -> PaymentClient:
    return request.app.state.payments


DatabaseDep = Annotated[Database, Depends(_database)]
CacheDep = Annotated[Cache, Depends(_cache)]
PaymentsDep = Annotated[PaymentClient, Depends(_payments)]

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    """Says the process is alive. It deliberately checks no dependencies."""
    return {"status": "ok"}


@router.get("/version")
async def version(request: Request) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    return {"service": settings.service_name, "version": settings.app_version}


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    body, content_type = render_metrics()
    return Response(body, headers={"Content-Type": content_type})


@router.get("/orders")
async def list_orders(
    database: DatabaseDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[OrderResponse]:
    return [OrderResponse.model_validate(o) for o in await database.recent_orders(limit)]


@router.post("/orders", status_code=201)
async def create_order(order: OrderRequest, database: DatabaseDep) -> OrderResponse:
    amount = _find_product(order.item).price_cents * order.quantity
    saved = await database.add_order(order.item, order.quantity, amount)
    return OrderResponse.model_validate(saved)


@router.get("/inventory/{item}")
async def inventory(item: str, cache: CacheDep) -> dict[str, object]:
    product = _find_product(item)

    async def load() -> dict[str, object]:
        return {"item": item, "stock": product.stock}

    return await cache.get_or_load(f"inventory:{item}", load)


@router.post("/checkout")
async def checkout(order: OrderRequest, payments: PaymentsDep) -> dict[str, object]:
    amount = _find_product(order.item).price_cents * order.quantity
    payment_id = await payments.charge(amount)
    log.info("payment accepted", extra={"payment_id": payment_id, "amount_cents": amount})
    return {"payment_id": payment_id, "amount_cents": amount}


def _find_product(item: str) -> Product:
    product = CATALOGUE.get(item)
    if product is None:
        log.warning("unknown item requested", extra={"item": item[:_MAX_LOGGED_TEXT]})
        raise HTTPException(status_code=404, detail="unknown item")
    return product


async def _track_request(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Give each request an ID, then record its metrics and one log line."""
    if request.url.path in _UNOBSERVED_PATHS:
        return await call_next(request)

    request_id = uuid4().hex[:16]
    token = request_id_var.set(request_id)
    started = time.perf_counter()
    try:
        with HTTP_IN_PROGRESS.track_inprogress():
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled error")
                response = JSONResponse({"error": "internal server error"}, status_code=500)

        seconds = time.perf_counter() - started
        # Set by the router when a route matched, for example "/inventory/{item}".
        route = getattr(request.scope.get("route"), "path", None)
        observe_request(request.method, route, response.status_code, seconds)
        log.log(
            logging.WARNING if response.status_code >= 500 else logging.INFO,
            "request completed",
            extra={
                "method": request.method,
                "route": route,
                "path": request.url.path[:_MAX_LOGGED_TEXT],
                "status": response.status_code,
                "duration_ms": round(seconds * 1000, 1),
            },
        )
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        request_id_var.reset(token)


def _dependency_failure(
    status_code: int, dependency: str
) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    """Build a handler that logs a dependency failure and answers with `status_code`."""

    async def handle(request: Request, error: Exception) -> JSONResponse:
        # The log gets the detail. The caller only learns which part failed.
        log.error(
            "%s call failed: %s",
            dependency,
            error,
            extra={"dependency": dependency, "error_type": type(error).__name__},
        )
        return JSONResponse({"error": f"{dependency} error"}, status_code=status_code)

    return handle


async def _create_schema_when_ready(database: Database) -> None:
    """Create the tables, retrying while the database is not reachable."""
    while True:
        try:
            await database.create_schema()
            return
        except DatabaseError as error:
            log.warning("database not ready: %s", error)
            await asyncio.sleep(_SCHEMA_RETRY_SECONDS)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open connections when the app starts and close them when it stops."""
    settings: Settings = app.state.settings
    app.state.database = Database(settings)
    app.state.cache = Cache(settings)
    app.state.payments = PaymentClient(settings, transport=app.state.payment_transport)
    schema_task = asyncio.create_task(_create_schema_when_ready(app.state.database))
    log.info("service started")
    try:
        yield
    finally:
        schema_task.cancel()
        with suppress(asyncio.CancelledError):
            await schema_task
        await app.state.payments.close()
        await app.state.cache.close()
        await app.state.database.close()
        log.info("service stopped")


def create_app(
    settings: Settings | None = None,
    payment_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the application. Run it with `uvicorn app.main:create_app --factory`."""
    settings = settings or get_settings()
    configure_logging(settings.service_name, settings.app_version, settings.log_level)
    BUILD_INFO.info({"version": settings.app_version})

    app = FastAPI(title=settings.service_name, version=settings.app_version, lifespan=_lifespan)
    app.state.settings = settings
    app.state.payment_transport = payment_transport
    app.include_router(router)
    app.middleware("http")(_track_request)

    # The most specific error class wins, whatever the order here.
    app.add_exception_handler(DatabaseError, _dependency_failure(503, "postgres"))
    app.add_exception_handler(CacheError, _dependency_failure(503, "redis"))
    app.add_exception_handler(PaymentError, _dependency_failure(502, "payments"))
    app.add_exception_handler(PaymentTimeout, _dependency_failure(504, "payments"))
    app.add_exception_handler(PaymentRejected, _dependency_failure(402, "payments"))
    return app
