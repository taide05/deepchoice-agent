"""Tests for the in-process Prometheus metrics (Phase 1, production hardening).

The registry is hand-written Prometheus text exposition (no new dependency): the
renderer is the only public seam between request/run accounting and the scrape
endpoint, so these tests pin the rendered text rather than internal structures.

``tests/test_server_security.py`` covers the middleware in isolation; the
endpoint tests here use the real app so the route and the public-path exemption
are exercised together.
"""
from deepchoice.server.metrics import Metrics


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
    from fastapi.testclient import TestClient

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
