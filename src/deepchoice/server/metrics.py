"""In-process Prometheus metrics for the DeepChoice API (no new dependency).

The deployment exposes ``GET /metrics`` so a Prometheus server can scrape the
service without adding a metrics library: the registry is hand-written and the
renderer emits the Prometheus text exposition format (version 0.0.4).

Accounting lives in this process only (single uvicorn worker): counters reset on
restart and are not shared between instances. ``Metrics`` is thread-safe (one
lock) because FastAPI may serve requests from worker threads; label values are
escaped so a path cannot corrupt the exposition.

Integration: ``app.py`` records one request per HTTP response through
``MetricsMiddleware``, records each finished research run, and refreshes the
queue-depth gauge from the admission controller when ``/metrics`` is scraped.
"""
from __future__ import annotations

import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

# Prometheus text exposition format version this renderer speaks.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Fixed histogram buckets (seconds). HTTP latency and research-run duration share
# them: the first buckets resolve fast synthetic calls, the middle ones cover real
# runs (median ~260 s on the fixed 200-case set), and the top ones (600/900/1800)
# keep a slow run p95 above the 600 s alert threshold in a finite bucket instead
# of the +Inf bucket — histogram_quantile otherwise reports the highest finite
# bound (300 s) and DeepChoiceRunLatencyP95High could never fire. The set is fixed
# at import time and never extended per observation.
HISTOGRAM_BUCKETS: tuple[float, ...] = (
    0.1, 0.5, 1.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 900.0, 1800.0,
)


def _format_bound(bound: float) -> str:
    """Render a bucket bound without a spurious ``.0`` (``1`` not ``1.0``)."""
    return f"{bound:g}"


def _format_sample(value: float) -> str:
    """Render a float sample (sum/count): Prometheus accepts the shortest form."""
    return f"{value:.12g}"


def _escape_label(value: str) -> str:
    """Escape one Prometheus label value (backslash, quote, newline)."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


class Metrics:
    """Thread-safe registry for the service's HTTP and research-run metrics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, int], int] = {}
        self._runs: dict[str, int] = {}
        # Cumulative bucket counters; the last slot is always the +Inf bucket.
        self._request_buckets = [0] * (len(HISTOGRAM_BUCKETS) + 1)
        self._request_latency_sum = 0.0
        self._request_count = 0
        self._run_buckets = [0] * (len(HISTOGRAM_BUCKETS) + 1)
        self._run_duration_sum = 0.0
        self._run_count = 0
        self._queue_depth = 0

    @staticmethod
    def _observe(buckets: list[int], duration_s: float) -> None:
        """Add one observation to a cumulative bucket vector (last slot = +Inf)."""
        for index, bound in enumerate(HISTOGRAM_BUCKETS):
            if duration_s <= bound:
                buckets[index] += 1
        buckets[-1] += 1

    def record_request(self, endpoint: str, status: int, latency_s: float) -> None:
        """Record one served HTTP request (counter + latency histogram)."""
        latency = max(0.0, float(latency_s))
        with self._lock:
            key = (str(endpoint), int(status))
            self._requests[key] = self._requests.get(key, 0) + 1
            self._observe(self._request_buckets, latency)
            self._request_latency_sum += latency
            self._request_count += 1

    def record_run(self, duration_s: float, status: str) -> None:
        """Record one finished research run: terminal status + wall-clock duration."""
        duration = max(0.0, float(duration_s))
        with self._lock:
            key = str(status)
            self._runs[key] = self._runs.get(key, 0) + 1
            self._observe(self._run_buckets, duration)
            self._run_duration_sum += duration
            self._run_count += 1

    def set_queue_depth(self, n: int) -> None:
        """Set the waiting-queue gauge (the same count ``/admission`` reports)."""
        with self._lock:
            self._queue_depth = max(0, int(n))

    def _render_histogram(self, name: str, help_text: str,
                          buckets: list[int], total: float,
                          count: int) -> list[str]:
        lines = [f"# HELP {name} {help_text}", f"# TYPE {name} histogram"]
        for bound, observed in zip(HISTOGRAM_BUCKETS, buckets):
            lines.append(
                f'{name}_bucket{{le="{_format_bound(bound)}"}} {observed}')
        lines.append(f'{name}_bucket{{le="+Inf"}} {buckets[-1]}')
        lines.append(f"{name}_sum {_format_sample(total)}")
        lines.append(f"{name}_count {count}")
        return lines

    def render_prometheus(self) -> str:
        """Render the whole registry as Prometheus text exposition."""
        with self._lock:
            requests = dict(self._requests)
            runs = dict(self._runs)
            request_buckets = list(self._request_buckets)
            request_sum = self._request_latency_sum
            request_count = self._request_count
            run_buckets = list(self._run_buckets)
            run_sum = self._run_duration_sum
            run_count = self._run_count
            queue_depth = self._queue_depth
        lines = [
            "# HELP deepchoice_http_requests_total Total HTTP requests served, "
            "by endpoint and status code.",
            "# TYPE deepchoice_http_requests_total counter",
        ]
        for (endpoint, status), count in sorted(requests.items()):
            lines.append(
                "deepchoice_http_requests_total"
                f'{{endpoint="{_escape_label(endpoint)}",status="{status}"}} {count}'
            )
        lines.extend(self._render_histogram(
            "deepchoice_http_request_latency_seconds",
            "HTTP request latency in seconds.",
            request_buckets, request_sum, request_count))
        lines.extend([
            "# HELP deepchoice_runs_total Dispatched research runs that reached "
            "a terminal state, by status.",
            "# TYPE deepchoice_runs_total counter",
        ])
        for status, count in sorted(runs.items()):
            lines.append(
                f'deepchoice_runs_total{{status="{_escape_label(status)}"}} {count}')
        lines.extend(self._render_histogram(
            "deepchoice_run_duration_seconds",
            "Research run wall-clock duration in seconds.",
            run_buckets, run_sum, run_count))
        lines.append("# HELP deepchoice_queue_depth Queued research runs waiting "
                     "for an admission slot.")
        lines.append("# TYPE deepchoice_queue_depth gauge")
        lines.append(f"deepchoice_queue_depth {queue_depth}")
        return "\n".join(lines) + "\n"


# Constant endpoint label for requests that matched no route (404 scans, requests
# rejected before routing). One bounded series instead of one per raw path: a
# client walking random paths must never grow the label space.
UNMATCHED_ENDPOINT = "unmatched"


def _endpoint_label(request: Request) -> str:
    """Low-cardinality endpoint label: the matched route template, else ``unmatched``.

    A route template keeps ``/research/{task_id}/status`` to one series instead of
    one series per task id. Requests that never matched a route (404s, and 401/429
    responses produced before routing) share the single ``UNMATCHED_ENDPOINT``
    series: falling back to ``request.url.path`` would let any client grow the
    counter dict and the scraped series without bound.
    """
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    return str(template) if template else UNMATCHED_ENDPOINT


class MetricsMiddleware(BaseHTTPMiddleware):
    """Record one request counter sample and one latency histogram sample."""

    def __init__(self, app, metrics: Metrics | None = None) -> None:
        super().__init__(app)
        self.metrics = metrics if metrics is not None else Metrics()

    async def dispatch(self, request: Request, call_next):
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # An unhandled error still reaches the client as a 5xx.
            self.metrics.record_request(
                _endpoint_label(request), 500, time.perf_counter() - started)
            raise
        self.metrics.record_request(
            _endpoint_label(request), response.status_code,
            time.perf_counter() - started)
        return response
