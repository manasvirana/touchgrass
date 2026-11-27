"""Checks that the right logs reach Loki, completely, and that faults show up in them.

Needs the stack running:   docker compose up -d --build --wait
Then, from the project folder:   python checks/check_logs.py

It stops Redis and restarts Alloy and the shop, then puts everything back.
It takes about 3 minutes. Only the Python standard library is used.
"""

import json
import sys
import time
import urllib.parse
from datetime import UTC, datetime, timedelta

from check_prometheus import (
    check_nothing_is_already_broken,
    compose,
    failed,
    get_json,
    passed,
    title,
)

LOKI = "http://127.0.0.1:3100/loki/api/v1"
ALLOY = "http://127.0.0.1:12345/api/v0/web/components"
EXPECTED_SERVICES = {"orders", "postgres", "redis"}


def nanoseconds(moment: datetime) -> int:
    return int(moment.timestamp() * 1_000_000) * 1000


def label_values(label: str) -> set[str]:
    return set(get_json(f"{LOKI}/label/{label}/values").get("data", []))


def log_lines(selector: str, start: datetime, end: datetime | None = None) -> list[str]:
    """The matching lines Loki holds between two moments, oldest first."""
    parameters = {
        "query": selector,
        "start": nanoseconds(start),
        "end": nanoseconds(end or datetime.now(UTC) + timedelta(seconds=5)),
        "limit": 5000,
        "direction": "forward",
    }
    url = f"{LOKI}/query_range?{urllib.parse.urlencode(parameters)}"
    streams = get_json(url)["data"]["result"]
    entries = sorted(entry for stream in streams for entry in stream["values"])
    return [line for _, line in entries]


def request_ids(lines: list[str]) -> list[str]:
    """The request ID of every finished request among these shop log lines."""
    records = [json.loads(line) for line in lines if line.startswith("{")]
    return [r["request_id"] for r in records if r["message"] == "request completed"]


def check_nothing_lost(start: datetime, end: datetime) -> None:
    """Every request Docker logged in this window must also be in Loki."""
    since, until = (moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ") for moment in (start, end))
    docker = request_ids(
        compose(f"logs --no-log-prefix --since {since} --until {until} orders").splitlines()
    )
    margin = timedelta(seconds=2)
    loki = request_ids(
        log_lines('{service="orders"} |= "request completed"', start - margin, end + margin)
    )
    missing = set(docker) - set(loki)
    repeated = len(loki) - len(set(loki))
    print(f"      Docker logged {len(docker)} requests; missing from Loki: {len(missing)}")
    # Loki hides exact copies in search results, so this counts only visible repeats.
    print(f"      lines returned twice: {repeated}")
    if len(docker) < 50:
        failed("too few requests to judge; is the load generator running?")
    if missing or repeated:
        failed("Loki does not match what the shop logged")


def wait_for_line(selector: str, text: str, start: datetime, timeout: float = 60) -> str:
    began = time.monotonic()
    while True:
        found = [line for line in log_lines(selector, start) if text in line]
        if found:
            print(f"      found after {time.monotonic() - began:.0f}s: {found[0][:230]}")
            return found[0]
        if time.monotonic() - began > timeout:
            failed(f"no line containing {text!r} after {timeout:.0f}s")
        time.sleep(2)


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    check_nothing_is_already_broken()

    title("1. Does Alloy accept its settings, and is every part healthy?")
    compose("exec -T alloy /bin/alloy validate /etc/alloy/config.alloy")
    for part in get_json(ALLOY):
        print(f"      {part['localID']}: {part['health']['state']}")
        if part["health"]["state"] != "healthy":
            failed(part["health"].get("message", "unhealthy"))
    passed("settings valid, all parts healthy")

    title("2. Did only the intended logs arrive?")
    services = label_values("service")
    print(f"      services in Loki: {sorted(services)}")
    if services != EXPECTED_SERVICES:
        failed(f"expected {sorted(EXPECTED_SERVICES)}")
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    leaks = log_lines('{service=~".+"} |~ "(?i)toxiproxy|load_generator"', hour_ago)
    print(f"      lines naming our test tools in the last hour: {len(leaks)}")
    if leaks:
        failed(leaks[0][:200])
    passed("only shop, Postgres and Redis, with no trace of the test tools")

    title("3. Are shop lines tagged with their level?")
    levels = label_values("level")
    print(f"      levels in Loki: {sorted(levels)}")
    if not levels or not levels <= {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        failed("unexpected levels")
    passed("lines can be filtered by level")

    title("4. Is every shop line delivered? (watching 30 seconds of traffic)")
    start = datetime.now(UTC)
    time.sleep(30)
    end = datetime.now(UTC)
    time.sleep(8)
    check_nothing_lost(start, end)
    passed("nothing missing")

    title("5. Stop Redis. Does the evidence reach Loki, and how fast?")
    broke_at = datetime.now(UTC)
    try:
        compose("stop redis")
        wait_for_line('{service="orders", level="ERROR"}', "redis call failed", broke_at)
        wait_for_line('{service="redis"}', "User requested shutdown", broke_at)
        passed("both the shop's errors and Redis's own message are searchable")
    finally:
        compose("start redis")
    time.sleep(15)
    recovered_at = datetime.now(UTC)
    time.sleep(10)
    errors = log_lines('{service="orders", level="ERROR"}', recovered_at)
    print(f"      new shop errors after recovery: {len(errors)}")
    if errors:
        failed(errors[0][:200])
    passed("errors stop once Redis is back")

    title("6. Restart Alloy while the shop is busy. Is anything lost?")
    start = datetime.now(UTC) - timedelta(seconds=10)
    compose("restart alloy")
    time.sleep(30)
    end = datetime.now(UTC) - timedelta(seconds=8)
    check_nothing_lost(start, end)
    passed("Alloy caught up on what it missed while restarting")

    title("7. Replace the shop's container, as a deploy would. Are its logs picked up?")
    start = datetime.now(UTC)
    compose("up -d --wait --no-deps --force-recreate orders")
    time.sleep(30)
    end = datetime.now(UTC)
    time.sleep(8)
    check_nothing_lost(start, end)
    wait_for_line('{service="orders"}', "service started", start)
    passed("the new container is followed from its first line")

    title("All checks passed. The shop is back to normal.")


if __name__ == "__main__":
    main()
