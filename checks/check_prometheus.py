"""Checks that Prometheus sees what happens to the shop.

Needs the stack running:   docker compose up -d --build --wait
Then, from the project folder:   python checks/check_prometheus.py

It breaks the shop on purpose, one fault at a time, and puts everything back.
It takes about 4 minutes. Only the Python standard library is used.
"""

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROMETHEUS = "http://127.0.0.1:9090"
TOXIPROXY = "http://127.0.0.1:8474"
# Adds or removes a slowdown on one of the Toxiproxy switches.
TOXIC = "exec -T toxiproxy /toxiproxy-cli toxic"

REQUEST_RATE = "sum(rate(http_requests_total[30s]))"
ERROR_RATIO = (
    '(sum(rate(http_requests_total{status=~"5.."}[30s])) or vector(0))'
    " / sum(rate(http_requests_total[30s]))"
)
REDIS_ERRORS = 'sum(rate(dependency_errors_total{dependency="redis"}[30s])) or vector(0)'
ORDERS_P95 = (
    "histogram_quantile(0.95, sum by (le)"
    ' (rate(http_request_duration_seconds_bucket{route="/orders"}[30s])))'
)
SHOP_UP = 'up{job="orders"}'
SHOP_STARTED_AT = 'process_start_time_seconds{job="orders"}'


def title(text: str) -> None:
    print(f"\n=== {text}")


def passed(text: str) -> None:
    print(f"    PASS  {text}")


def failed(text: str) -> None:
    raise SystemExit(f"    FAIL  {text}")


def compose(command: str, show: bool = False) -> str:
    """Run `docker compose <command>`, printing the command first."""
    print(f"    $ docker compose {command}")
    done = subprocess.run(
        ["docker", "compose", *command.split()],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if done.returncode != 0:
        failed(done.stderr.strip())
    if show:
        for line in (done.stdout + done.stderr).strip().splitlines():
            print(f"      {line}")
    return done.stdout


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def query(expression: str, at: float | None = None) -> float | None:
    """Ask Prometheus one question. None means it has no data."""
    parameters = {"query": expression}
    if at is not None:
        parameters["time"] = str(at)
    url = f"{PROMETHEUS}/api/v1/query?{urllib.parse.urlencode(parameters)}"
    result = get_json(url)["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def wait_for(
    label: str, expression: str, good: Callable[[float], bool], timeout: float = 90
) -> float:
    """Ask every 5 seconds, printing each answer, until it is good."""
    print(f"    query: {expression}")
    deadline = time.monotonic() + timeout
    while True:
        value = query(expression)
        shown = "no data" if value is None else f"{value:.3f}"
        print(f"      {label}: {shown}")
        if value is not None and good(value):
            return value
        if time.monotonic() > deadline:
            failed(f"{label} did not reach the expected value in {timeout:.0f}s")
        time.sleep(5)


def wait_until_no_errors() -> None:
    wait_for("share of failed requests", ERROR_RATIO, lambda v: v == 0)
    passed("shop recovered")


def check_nothing_is_already_broken() -> None:
    title("Before starting: is any fault still switched on?")
    for name, proxy in get_json(f"{TOXIPROXY}/proxies").items():
        state = "on" if proxy["enabled"] else "OFF"
        print(f"      {name}: switch {state}, slowdowns added: {len(proxy['toxics'])}")
        if not proxy["enabled"] or proxy["toxics"]:
            failed(f"fix the {name} switch first (see docker compose exec toxiproxy ...)")
    running = compose("ps --status running --services").split()
    missing = {"orders", "postgres", "redis", "payments", "prometheus"} - set(running)
    if missing:
        failed(f"not running: {', '.join(sorted(missing))}")
    passed("everything is on and running")


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    check_nothing_is_already_broken()

    title("1. Is the Prometheus config file valid?")
    compose("exec -T prometheus promtool check config /etc/prometheus/prometheus.yml", show=True)
    passed("config accepted")

    title("2. Will it keep data for 30 days?")
    retention = get_json(f"{PROMETHEUS}/api/v1/status/runtimeinfo")["data"]["storageRetention"]
    print(f"      Prometheus reports: {retention}")
    if "30d" not in retention:
        failed("retention is not 30 days")
    passed("30 day retention is active")

    title("3. Is it reading the shop?")
    wait_for("shop up (1 = yes)", SHOP_UP, lambda v: v == 1)
    passed("Prometheus reads the shop")

    title("4. What does a healthy shop look like?")
    wait_for("requests per second", REQUEST_RATE, lambda v: v > 3)
    wait_for("share of failed requests", ERROR_RATIO, lambda v: v == 0)
    passed("steady traffic and no failures")
    # Step 9 asks about this moment again. The shop is healthy and reporting now,
    # unlike during the later stops and restarts, which leave gaps in the data.
    healthy_moment = time.time() - 5

    title("5. Stop Redis. Does the failure show up, and point at Redis?")
    try:
        compose("stop redis")
        wait_for("share of failed requests", ERROR_RATIO, lambda v: v > 0.3)
        wait_for("Redis errors per second", REDIS_ERRORS, lambda v: v > 0)
        passed("about half of requests fail, and the errors are blamed on Redis")
    finally:
        compose("start redis")
    wait_until_no_errors()

    title("6. Slow the database by 0.5s. Does response time rise?")
    normal = wait_for("slowest 5% of /orders, seconds", ORDERS_P95, lambda v: v < 0.5)
    try:
        compose(f"{TOXIC} add -t latency -a latency=500 postgres")
        slow = wait_for("slowest 5% of /orders, seconds", ORDERS_P95, lambda v: v > 0.5)
        passed(f"response time went from {normal:.3f}s to {slow:.3f}s")
    finally:
        compose(f"{TOXIC} remove -n latency_downstream postgres")
    wait_for("slowest 5% of /orders, seconds", ORDERS_P95, lambda v: v < 0.5)
    passed("response time is back to normal")

    title("7. Stop the shop itself. Does Prometheus notice?")
    try:
        compose("stop orders")
        wait_for("shop up (1 = yes)", SHOP_UP, lambda v: v == 0)
        passed("a dead shop is detected")
    finally:
        compose("start orders")
    wait_for("shop up (1 = yes)", SHOP_UP, lambda v: v == 1)

    title("8. Restart the shop. Can a restart be detected?")
    before = wait_for("shop start time", SHOP_STARTED_AT, lambda v: v > 0)
    compose("restart orders")
    wait_for("shop start time", SHOP_STARTED_AT, lambda v: v > before)
    passed("the start time changed (a later alert rule will watch this)")

    title("9. Restart Prometheus. Is the old data still there?")
    total = "sum(http_requests_total)"
    stored = query(total, at=healthy_moment)
    print(f"      total requests at the healthy moment from step 4: {stored}")
    compose("restart prometheus")
    compose("up -d --wait prometheus")
    again = query(total, at=healthy_moment)
    print(f"      same question after restart: {again}")
    if stored is None or again != stored:
        failed("history changed or was lost")
    passed("history survives a restart")

    title("All checks passed. The shop is back to normal.")


if __name__ == "__main__":
    main()
