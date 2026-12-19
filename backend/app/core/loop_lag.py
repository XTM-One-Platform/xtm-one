# SPDX-License-Identifier: Apache-2.0

"""How late an event loop runs, as a Prometheus histogram (#6288).

A loop that runs late cannot schedule anything in between: on a worker it is what
let the presence lapse while the pod was up. Each process observes its own loop
(``xtmone_event_loop_lag_seconds``, labelled by role); the worker's lag also
travels in its presence record, which the web's ``/metrics`` reads at scrape time
(``xtmone_worker_loop_lag_seconds``), so the worker's figure reaches Prometheus
even though no scrape reaches the worker process.
"""

from __future__ import annotations

from app.core.metrics import get_or_create_histogram

LOOP_LAG_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0)

LOOP_LAG = get_or_create_histogram(
    "xtmone_event_loop_lag_seconds",
    "How much later than asked the event loop ran a 1 s heartbeat, per process role",
    ["role"],
    LOOP_LAG_BUCKETS,
)


def observe_loop_lag(role: str, seconds: float) -> None:
    """Record one heartbeat's lag for *role*. Never raises."""
    try:
        LOOP_LAG.labels(role=role).observe(max(0.0, float(seconds)))
    except Exception:  # a metric must never break the heartbeat
        return
