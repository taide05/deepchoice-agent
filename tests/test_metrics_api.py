"""Tests for the in-process Prometheus metrics (Phase 1, production hardening).

The registry is hand-written Prometheus text exposition (no new dependency): the
renderer is the only public seam between request/run accounting and the scrape
endpoint, so these tests pin the rendered text rather than internal structures.

``tests/test_server_security.py`` covers the middleware in isolation; the
endpoint tests here use the real app so the route and the public-path exemption
are exercised together.

Patch 2026-12-08 adds the histogram-bucket coverage for the run p95 alert and the
bounded ``endpoint`` label: matched routes keep their route template, unmatched
paths share one constant label instead of creating a series per raw path.
"""
from __future__ import annotations

import time
import types

from fastapi import FastAPI
from fastapi.testclient import TestClient

from deepchoice.server.metrics import Metrics, MetricsMiddleware


def _minimal_app() -> tuple[FastAPI, Metrics]:
    """A tiny app mounting MetricsMiddleware over one templated route."""
    metrics = Metrics()
    app = FastAPI()
    app.add_middleware(MetricsMiddleware, metrics=metrics)

    @app.get("/items/{item_id}")
    def read_item(item_id: str):
        return {"item_id": item_id}

    return app, metrics


def _sample_value(text: str, name: str) -> float:
    """Read one unlabelled sample value out of the rendered exposition text."""
    line = next(line for line in text.splitlines() if line.startswith(name + " "))
    return float(line.rsplit(" ", 1)[1])


def test_metrics_counts_requests():
    metrics = Metrics()
    metrics.record_request("/health", 200, 0.003)
    text = metrics.render_prometheus()
    assert 'deepchoice_http_requests_total{endpoint="/health",status="200"} 1' in text


def test_metrics_renders_histogram():
    metrics = Metrics()
    metrics.record_request("/health", 200, 0.05)
    metrics.record_request("/health", 200, 0.75)
    text = metrics.render_prometheus()
    # Fixed buckets are cumulative: 0.05 falls in le=0.1, both fall in le=1.
    assert 'deepchoice_http_request_latency_seconds_bucket{le="0.1"} 1' in text
    assert 'deepchoice_http_request_latency_seconds_bucket{le="0.5"} 1' in text
    assert 'deepchoice_http_request_latency_seconds_bucket{le="1"} 2' in text
    assert 'deepchoice_http_request_latency_seconds_bucket{le="+Inf"} 2' in text
    assert "deepchoice_http_request_latency_seconds_sum 0.8" in text
    assert "deepchoice_http_request_latency_seconds_count 2" in text


def test_metrics_queue_depth_gauge():
    metrics = Metrics()
    metrics.set_queue_depth(3)
    text = metrics.render_prometheus()
    assert "deepchoice_queue_depth 3" in text


def test_run_duration_histogram_covers_453_seconds():
    # EVALUATION.md reports a run p95 of 453.8 s. It must fall in a finite bucket
    # (le=600), not in +Inf: histogram_quantile otherwise reports the highest
    # finite bound (300 s) and the >600 s p95 alert can never fire.
    metrics = Metrics()
    metrics.record_run(453.8, "complete")
    text = metrics.render_prometheus()
    assert 'deepchoice_run_duration_seconds_bucket{le="300"} 0' in text
    assert 'deepchoice_run_duration_seconds_bucket{le="600"} 1' in text
    assert 'deepchoice_run_duration_seconds_bucket{le="900"} 1' in text
    assert 'deepchoice_run_duration_seconds_bucket{le="+Inf"} 1' in text


def test_run_duration_histogram_can_exceed_600():
    # The DeepChoiceRunLatencyP95High threshold is 600 s, so the bucket set must
    # contain bounds above it for a slow run to be observable at all.
    metrics = Metrics()
    metrics.record_run(700.0, "complete")
    text = metrics.render_prometheus()
    assert 'deepchoice_run_duration_seconds_bucket{le="600"} 0' in text
    assert 'deepchoice_run_duration_seconds_bucket{le="900"} 1' in text


async def test_metrics_endpoint_returns_prometheus_text():
    import httpx

    from deepchoice.server.app import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/metrics")
    assert response.status_code == 200
    assert "version=0.0.4" in response.headers["content-type"]
    body = response.text
    for name in (
        "deepchoice_http_requests_total",
        "deepchoice_http_request_latency_seconds",
        "deepchoice_runs_total",
        "deepchoice_run_duration_seconds",
        "deepchoice_queue_depth",
    ):
        assert name in body


def test_metrics_available_without_api_key(monkeypatch):
    import deepchoice.server.app as app_module

    # ApiSecurityMiddleware resolves DEEPCHOICE_API_KEY when it is constructed,
    # so a fresh middleware stack is required for the environment to take effect.
    monkeypatch.setenv("DEEPCHOICE_API_KEY", "secret-key")
    monkeypatch.setattr(app_module.app, "middleware_stack", None)
    client = TestClient(app_module.app)
    # /metrics is public like /health: Prometheus scrapes it without credentials.
    assert client.get("/metrics").status_code == 200
    # The key is still enforced everywhere else; this proves the env took effect.
    assert client.get("/admission").status_code == 401


def test_metrics_unmatched_paths_share_one_label():
    # Any client can request random paths: falling back to the raw path would let
    # a 404 scan grow the counter dict and the /metrics series without bound.
    app, metrics = _minimal_app()
    client = TestClient(app)
    paths = (
        "/definitely-not-a-route-aaa",
        "/definitely-not-a-route-bbb",
        "/definitely-not-a-route-ccc",
    )
    for path in paths:
        assert client.get(path).status_code == 404
    text = metrics.render_prometheus()
    assert 'deepchoice_http_requests_total{endpoint="unmatched",status="404"} 3' in text
    for path in paths:
        assert path not in text


def test_metrics_matched_route_uses_template():
    # The fix must not regress the matched-route label: one series per route, not
    # one per path parameter value.
    app, metrics = _minimal_app()
    client = TestClient(app)
    assert client.get("/items/abc").status_code == 200
    text = metrics.render_prometheus()
    assert 'endpoint="/items/{item_id}",status="200"' in text
    assert 'endpoint="/items/abc"' not in text


async def test_run_admitted_start_failure_counts_failed_run(monkeypatch):
    # A run dispatched from the queue that fails before _run_research still
    # reached a terminal state: it must show up in runs_total as failed. Pre-
    # dispatch queue rejections/timeouts stay in /admission and are never counted.
    import deepchoice.server.app as app_module

    async def broken_saver():
        raise RuntimeError("checkpoint store unavailable")

    metrics = Metrics()
    monkeypatch.setattr(app_module, "_METRICS", metrics)
    monkeypatch.setattr(app_module, "_get_sqlite_saver", broken_saver)

    task_id = "metrics-dispatched-failure"
    entry = app_module._new_task_entry(task_id, "test-client", status="running")
    entry["started_at"] = time.monotonic() - 0.5
    app_module._active_tasks[task_id] = entry
    run = types.SimpleNamespace(task_id=task_id, client="test-client",
                                task={"query": "x"}, resumed=False)

    await app_module._run_admitted(run)

    assert entry["status"] == "failed"
    text = metrics.render_prometheus()
    assert 'deepchoice_runs_total{status="failed"} 1' in text
    assert 'deepchoice_runs_total{status="complete"}' not in text
    assert "deepchoice_run_duration_seconds_count 1" in text
    # started_at is known here, so the recorded duration is the elapsed time.
    assert _sample_value(text, "deepchoice_run_duration_seconds_sum") > 0


async def test_fail_before_dispatch_counts_failed_run(monkeypatch):
    # _fail_before_dispatch runs from the _run_research early-exit path, which
    # skips the finally block that records the run outcome; the failure must be
    # counted explicitly instead of disappearing from /metrics.
    import deepchoice.server.app as app_module
    import run_limits

    def broken_begin_run(*args, **kwargs):
        raise RuntimeError("run record unavailable")

    metrics = Metrics()
    monkeypatch.setattr(app_module, "_METRICS", metrics)
    monkeypatch.setattr(run_limits, "begin_run", broken_begin_run)
    monkeypatch.setattr(run_limits, "persist_counts", lambda *args, **kwargs: None)

    task_id = "metrics-predispatch-failure"
    entry = app_module._new_task_entry(task_id, "test-client", status="running")
    app_module._active_tasks[task_id] = entry

    await app_module._run_research(task_id, None)

    assert entry["status"] == "failed"
    assert "run record unavailable" in entry["error"]
    text = metrics.render_prometheus()
    assert 'deepchoice_runs_total{status="failed"} 1' in text
    assert 'deepchoice_runs_total{status="complete"}' not in text
    # started_at is missing on this path: the duration falls back to 0.
    assert "deepchoice_run_duration_seconds_count 1" in text
