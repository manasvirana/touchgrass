"""Sends a steady mix of requests to the orders service, as customers would.

Requests start on a fixed schedule and do not wait for earlier ones to finish.
When the service slows down, requests keep arriving and pile up, as they would
with real customers.

Run it with `python -m load_generator.main`.
"""

import asyncio
import logging
import random
import signal
from collections import Counter
from contextlib import suppress

import httpx
from pydantic import AnyHttpUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("load_generator")

ITEMS = ("keyboard", "mouse", "monitor")

# (weight, method, path): how often each request is sent, out of 100. Every
# endpoint gets a large enough share that breaking only that one is clearly
# visible in the overall error rate.
MIX = (
    (50, "GET", "/inventory/{item}"),
    (20, "GET", "/orders"),
    (15, "POST", "/orders"),
    (15, "POST", "/checkout"),
)
_WEIGHTS = tuple(weight for weight, _, _ in MIX)

# What can happen to a request, in the order it is reported.
_OUTCOMES = ("2xx", "4xx", "5xx", "no_response", "skipped")

# Shorter than the 5 seconds after which uvicorn closes an idle connection, so we
# never send a request on a connection the server is about to close.
_KEEPALIVE_SECONDS = 2.0
# After a pause, such as the laptop sleeping, catch up on at most this much.
_MAX_CATCH_UP_SECONDS = 1.0
# How long to wait for unfinished requests when stopping.
_DRAIN_SECONDS = 5.0


class LoadSettings(BaseSettings):
    """Read from environment variables that start with LOAD_."""

    model_config = SettingsConfigDict(env_prefix="LOAD_", frozen=True)

    target_url: AnyHttpUrl = AnyHttpUrl("http://127.0.0.1:8000")
    requests_per_second: float = Field(default=5.0, gt=0, le=200)
    # Protects this process's memory when the service stops answering quickly.
    max_in_flight: int = Field(default=100, ge=1, le=1000)
    timeout_seconds: float = Field(default=10.0, gt=0)
    report_interval_seconds: float = Field(default=10.0, gt=0)


def next_request() -> tuple[str, str, dict[str, object] | None]:
    """Pick the method, path and body of the next request."""
    _, method, path = random.choices(MIX, weights=_WEIGHTS)[0]
    item = random.choice(ITEMS)
    body = {"item": item, "quantity": random.randint(1, 3)} if method == "POST" else None
    return method, path.format(item=item), body


async def run(
    settings: LoadSettings,
    stop: asyncio.Event,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Counter[str]:
    """Send traffic until `stop` is set. Returns how many requests ended each way."""
    loop = asyncio.get_running_loop()
    interval = 1 / settings.requests_per_second
    recent: Counter[str] = Counter()
    total: Counter[str] = Counter()
    in_flight: set[asyncio.Task[None]] = set()
    limits = httpx.Limits(
        max_connections=settings.max_in_flight,
        max_keepalive_connections=settings.max_in_flight,
        keepalive_expiry=_KEEPALIVE_SECONDS,
    )

    async with httpx.AsyncClient(
        base_url=str(settings.target_url),
        timeout=settings.timeout_seconds,
        limits=limits,
        transport=transport,
        trust_env=False,
    ) as client:
        next_send = loop.time()
        next_report = next_send + settings.report_interval_seconds

        while not stop.is_set():
            # Before sending, so in_flight counts only requests still waiting.
            if loop.time() >= next_report:
                log.info("%s in_flight=%d", _summary(recent), len(in_flight))
                total.update(recent)
                recent.clear()
                next_report = loop.time() + settings.report_interval_seconds

            if len(in_flight) < settings.max_in_flight:
                task = asyncio.create_task(_send(client, recent, *next_request()))
                # Keeping a reference stops the task being garbage collected.
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
            else:
                recent["skipped"] += 1

            # Counting from the planned time, not from now, keeps the rate accurate.
            next_send = max(next_send + interval, loop.time() - _MAX_CATCH_UP_SECONDS)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=next_send - loop.time())

        if in_flight:
            _, unfinished = await asyncio.wait(in_flight, timeout=_DRAIN_SECONDS)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)

    total.update(recent)
    return total


async def _send(
    client: httpx.AsyncClient,
    outcomes: Counter[str],
    method: str,
    path: str,
    body: dict[str, object] | None,
) -> None:
    """Send one request and count how it ended. Failures are expected here."""
    try:
        response = await client.request(method, path, json=body)
    except httpx.HTTPError:
        outcomes["no_response"] += 1
    else:
        outcomes[f"{response.status_code // 100}xx"] += 1


def _summary(counts: Counter[str]) -> str:
    return " ".join(f"{outcome}={counts[outcome]}" for outcome in _OUTCOMES)


async def _main() -> None:
    settings = LoadSettings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(signum: int, frame: object) -> None:
        loop.call_soon_threadsafe(stop.set)

    # SIGINT is Ctrl+C. SIGTERM is what `docker stop` sends.
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    log.info("sending %g requests/second to %s", settings.requests_per_second, settings.target_url)
    total = await run(settings, stop)
    log.info("stopped. total: %s", _summary(total))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    # httpx logs every request at INFO, which would bury the summaries.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(_main())
