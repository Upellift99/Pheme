"""Docker healthcheck: healthy iff the CPE answers and the inbound loop is alive.

Reaching the CPE is not enough. This check opens its own session, so it keeps
succeeding while the bridge process itself is stuck on a call that never
returns — a container that reported ``healthy`` for weeks without relaying
anything. The inbound loop therefore leaves a heartbeat in the state file, and
a heartbeat that stops moving is reported as unhealthy.
"""

from __future__ import annotations

import datetime
import os
import sys

from .huawei_client import HuaweiClient
from .store import read_last_poll

# The loop reports in before every cycle. Between two cycles it waits at most
# POLL_INTERVAL (success) or the 300 s backoff ceiling (failure), plus the time
# the cycle itself takes; anything well past that is a stall, not a slow cycle.
_MIN_STALE_AFTER = 900.0
_STALE_POLL_INTERVALS = 5

# Docker allows the whole check 15 s (see the Dockerfile).
_CPE_TIMEOUT = 10.0


def _stale_after() -> float:
    try:
        poll_interval = float(os.environ.get("POLL_INTERVAL", "60"))
    except ValueError:
        poll_interval = 60.0
    return max(_MIN_STALE_AFTER, _STALE_POLL_INTERVALS * poll_interval)


def main() -> int:
    host = os.environ.get("HUAWEI_HOST", "192.168.8.1")
    user = os.environ.get("HUAWEI_USER", "admin")
    password = os.environ.get("HUAWEI_PASSWORD")
    if not password:
        print("UNHEALTHY: HUAWEI_PASSWORD not set", file=sys.stderr)
        return 1
    try:
        counts = HuaweiClient(host, user, password, _CPE_TIMEOUT).sms_count()
    except Exception as exc:  # noqa: BLE001
        print(f"UNHEALTHY: {exc}", file=sys.stderr)
        return 1

    last_poll = read_last_poll(os.environ.get("STATE_DB", "/data/state.db"))
    if last_poll is not None:
        age = (datetime.datetime.now(datetime.UTC) - last_poll).total_seconds()
        if age > _stale_after():
            print(
                f"UNHEALTHY: CPE reachable but the inbound loop has not polled for "
                f"{age:.0f}s — it is stuck, restart the container",
                file=sys.stderr,
            )
            return 1

    print(f"OK: CPE reachable, sms_count={counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
