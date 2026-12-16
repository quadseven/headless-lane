"""Sprite keep-alive integration via the local Tasks API socket.

Keeps a Sprite awake while a lane tick is in flight by registering a short-lived
task over ``/.sprite/api.sock``, refreshing its expiry on a background daemon
thread, and deleting the task when the context exits. All socket calls are
courtesy operations: transport errors and timeouts are logged to ``sys.stderr``
and never fail the caller.
"""

import contextlib
import json
import os
import subprocess
import sys
import threading

SOCK = "/.sprite/api.sock"


def _api_request(method: str, path: str, body: dict | None = None) -> None:
    """Send a single Tasks API request over ``SOCK``, logging transport errors."""
    cmd = [
        "curl",
        "-s",
        "--unix-socket",
        SOCK,
        "-X",
        method,
        "http://sprite" + path,
    ]
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    try:  # the hold is a courtesy: a slow Sprite API never fails a tick
        subprocess.run(cmd, check=False, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"sprite task {method} {path}: {err!r}", file=sys.stderr)


@contextlib.contextmanager
def hold(name: str = "headless-lane"):
    """Keep the Sprite awake for the duration of the context via the Tasks API.

    If ``SOCK`` does not exist, yields immediately without invoking ``curl``.
    Otherwise posts a 5-minute task to ``/v1/tasks``, spawns a daemon thread
    that refreshes ``/v1/tasks/{name}`` every 60 seconds, yields, and deletes
    the task on exit. ``OSError`` and ``subprocess.TimeoutExpired`` from
    ``curl`` are logged to ``sys.stderr`` and suppressed.
    """
    if not os.path.exists(SOCK):
        yield
        return
    stop = threading.Event()
    _api_request("POST", "/v1/tasks", {"name": name, "expire": "5m"})

    def beat() -> None:
        while not stop.wait(60):
            _api_request("PUT", f"/v1/tasks/{name}", {"expire": "5m"})

    t = threading.Thread(target=beat, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        _api_request("DELETE", f"/v1/tasks/{name}")
