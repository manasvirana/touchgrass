"""Checks that Grafana is connected to Prometheus and Loki and shows what happens.

Needs the stack running, plus your Grafana:
    docker compose up -d --build --wait
    docker compose up -d --wait grafana
Then, from the project folder:   python checks/check_grafana.py

Your Grafana password is never needed. Logged-in checks use a temporary second
copy with the same settings and a random password, which is deleted afterwards.
It stops Redis for about half a minute, then starts it again. Only the Python
standard library is used.
"""

import base64
import json
import secrets
import subprocess
import sys
import time
import urllib.request
from http.client import HTTPException

from check_prometheus import (
    ROOT,
    check_nothing_is_already_broken,
    compose,
    failed,
    passed,
    title,
)

COPY_NAME = "touchgrass-grafana-check"
COPY_URL = "http://127.0.0.1:3001"
PASSWORD = secrets.token_hex(16)

REQUESTS_BY_RESULT = "sum by (route, status) (rate(http_requests_total[1m]))"
SHOP_ERRORS = '{service="orders", level="ERROR"}'
REDIS_LOGS = '{service="redis"}'


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["docker", *args], cwd=ROOT, capture_output=True, text=True, errors="replace"
    )
    if check and done.returncode != 0:
        failed(done.stderr.strip())
    return done.stdout


def grafana(path: str, body: dict | None = None) -> dict | list:
    """Call the temporary copy's API as its administrator."""
    login = base64.b64encode(f"admin:{PASSWORD}".encode()).decode()
    request = urllib.request.Request(
        COPY_URL + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Basic {login}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def run_query(source: str, expression: str, since_ms: int) -> list[dict]:
    """Ask a question through Grafana, the way its Explore page does."""
    question = {
        "refId": "A",
        "datasource": {"uid": source},
        "expr": expression,
        "range": True,
        "queryType": "range",
        "intervalMs": 5000,
        "maxDataPoints": 300,
        "maxLines": 100,
    }
    body = {"from": str(since_ms), "to": "now", "queries": [question]}
    answer = grafana("/api/ds/query", body)["results"]["A"]
    if answer.get("error"):
        failed(answer["error"])
    return answer.get("frames", [])


def rows(frames: list[dict]) -> int:
    return sum(len(f["data"]["values"][0]) for f in frames if f["data"]["values"])


def peak_rate(frames: list[dict], status: str) -> float:
    """The highest requests per second seen for one status, over all routes."""
    peaks = [
        max((v for v in frame["data"]["values"][1] if v is not None), default=0)
        for frame in frames
        if frame["data"]["values"]
        and frame["schema"]["fields"][1].get("labels", {}).get("status") == status
    ]
    return max(peaks, default=0)


def now_ms() -> int:
    return int(time.time() * 1000)


def start_copy() -> None:
    """Run a second Grafana, configured exactly as docker-compose.yml describes."""
    config = json.loads(compose("--profile dashboards config --format json"))
    service = config["services"]["grafana"]
    environment = service["environment"] | {"GF_SECURITY_ADMIN_PASSWORD": PASSWORD}
    command = ["run", "-d", "--rm", "--name", COPY_NAME, "--memory", str(service["mem_limit"])]
    command += ["--network", config["networks"]["default"]["name"]]
    command += ["-p", "127.0.0.1:3001:3000"]
    for key, value in environment.items():
        command += ["-e", f"{key}={value}"]
    for volume in service["volumes"]:
        if volume["type"] == "bind":
            command += ["-v", f"{volume['source']}:{volume['target']}:ro"]
    docker(*command, service["image"])


def wait_until_healthy(timeout: float = 120) -> dict:
    began = time.monotonic()
    while True:
        try:
            health = grafana("/api/health")
            if health["database"] == "ok":
                print(f"      ready after {time.monotonic() - began:.0f}s")
                return health
        except (OSError, HTTPException):
            pass
        if time.monotonic() - began > timeout:
            failed(f"the copy was not ready after {timeout:.0f}s")
        time.sleep(3)


def check_your_grafana() -> None:
    title("1. Your own Grafana: is it up, and can it reach both stores?")
    compose("exec -T grafana curl -fsS http://127.0.0.1:3000/api/health")
    for name, url in (
        ("Prometheus", "http://prometheus:9090/-/ready"),
        ("Loki", "http://loki:3100/ready"),
    ):
        answer = compose(f"exec -T grafana curl -fsS {url}").strip()
        print(f"      {name} answers: {answer}")
    log = compose("logs --no-log-prefix grafana")
    errors = [line for line in log.splitlines() if "level=error" in line]
    print(f"      error lines in its log: {len(errors)}")
    for line in errors[-5:]:
        print(f"        {line[:220]}")
    passed("your Grafana is running and connected to the network")


def check_copy() -> None:
    title("2. A fresh copy: does it start with these settings?")
    health = wait_until_healthy()
    print(f"      version {health['version']}, database {health['database']}")
    passed("it starts cleanly from nothing")

    title("3. Did our privacy and memory settings take effect?")
    settings = grafana("/api/admin/settings")
    expected = {
        ("analytics", "reporting_enabled"): "false",
        ("analytics", "check_for_updates"): "false",
        ("analytics", "check_for_plugin_updates"): "false",
        ("news", "news_feed_enabled"): "false",
        ("plugins", "preinstall_disabled"): "true",
    }
    for (section, key), wanted in expected.items():
        actual = settings.get(section, {}).get(key)
        print(f"      [{section}] {key} = {actual}")
        if actual != wanted:
            failed(f"[{section}] {key} should be {wanted}")
    passed("all five are applied")

    title("4. Are Prometheus and Loki connected automatically?")
    sources = {s["uid"]: s for s in grafana("/api/datasources")}
    if set(sources) != {"prometheus", "loki"}:
        failed(f"expected prometheus and loki, found {sorted(sources)}")
    for uid, source in sources.items():
        result = grafana(f"/api/datasources/uid/{uid}/health")
        print(f"      {source['name']} -> {source['url']}: {result['status']}")
        if result["status"] != "OK":
            failed(result.get("message", "not healthy"))
    passed("both connections work")

    title("5. Do the queries you were given return data?")
    start = now_ms() - 5 * 60 * 1000
    series = run_query("prometheus", REQUESTS_BY_RESULT, start)
    print(f"      {REQUESTS_BY_RESULT}")
    print(f"        {len(series)} lines on the graph, {rows(series)} points")
    shop = run_query("loki", '{service="orders"}', start)
    print(f"      shop log lines returned: {rows(shop)}")
    if not rows(series) or not rows(shop):
        failed("a query returned nothing")
    passed("graphs and logs both have data")

    title("6. Stop Redis. Does Grafana show it?")
    broke_at = now_ms()
    try:
        compose("stop redis")
        time.sleep(30)
        failing = peak_rate(run_query("prometheus", REQUESTS_BY_RESULT, broke_at), "503")
        errors = run_query("loki", SHOP_ERRORS, broke_at)
        redis = run_query("loki", REDIS_LOGS, broke_at)
        said_why = "redis call failed" in json.dumps(errors)
        shut_down = "User requested shutdown" in json.dumps(redis)
        print(f"      highest 503 rate on the graph: {failing:.2f} per second")
        print(f"      shop error lines: {rows(errors)} (mentions Redis: {said_why})")
        print(f"      Redis shutdown message visible: {shut_down}")
        if not (failing > 0 and said_why and shut_down):
            failed("Grafana did not show the failure")
        passed("the graph and both logs show the failure")
    finally:
        compose("start redis")

    # Checked after the outage, so that even the error panels have something to show.
    check_dashboard(since_ms=broke_at - 5 * 60 * 1000)


def check_dashboard(since_ms: int) -> None:
    title("7. Does the dashboard load, and does every panel have data?")
    board = grafana("/api/dashboards/uid/touchgrass-shop")["dashboard"]
    empty = []
    for panel in board["panels"]:
        found = [
            rows(run_query(panel["datasource"]["uid"], target["expr"], since_ms))
            for target in panel["targets"]
        ]
        print(f"      {panel['title']}: {sum(found)} points or lines")
        if not all(found):
            empty.append(panel["title"])
    if empty:
        failed(f"panels without data: {', '.join(empty)}")
    passed(f"all {len(board['panels'])} panels have data")


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    check_nothing_is_already_broken()
    check_your_grafana()
    docker("rm", "-f", COPY_NAME, check=False)
    try:
        start_copy()
        check_copy()
        usage = docker("stats", "--no-stream", "--format", "{{.Name}}  {{.MemUsage}}")
        title("Memory")
        for line in usage.splitlines():
            if "grafana" in line:
                print(f"      {line}")
    finally:
        docker("rm", "-f", COPY_NAME, check=False)
        print("\n      temporary copy removed")

    title("All checks passed.")


if __name__ == "__main__":
    main()
