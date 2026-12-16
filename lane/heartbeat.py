"""Periodic heartbeat reporting and status timestamp refresh for active ticks."""

import contextlib
import threading
import time

from . import report
from . import status as status_mod


def _emit_heartbeat(cfg, issue_number: int, elapsed: int) -> None:
    """Refresh persisted heartbeat timestamp and send one heartbeat report."""
    with contextlib.suppress(OSError):
        status_mod.touch_heartbeat(cfg.workdir)
    report.send(
        cfg.report_url,
        "heartbeat",
        f"#{issue_number}: agent still working ({elapsed}s elapsed)",
        cfg.repo,
    )


@contextlib.contextmanager
def heartbeat(cfg, issue_number: int, interval=None):
    """Emit periodic heartbeat chat updates and refresh persisted heartbeat time."""
    period = cfg.heartbeat_seconds if interval is None else interval
    if period <= 0:
        yield None
        return
    stop = threading.Event()
    started = time.monotonic()

    def beat():
        """Wait for each period and send heartbeat status and chat updates."""
        while not stop.wait(period):
            elapsed = int(time.monotonic() - started)
            _emit_heartbeat(cfg, issue_number, elapsed)

    t = threading.Thread(target=beat, daemon=True)
    t.start()
    try:
        yield t
    finally:
        stop.set()
        t.join(timeout=5)
