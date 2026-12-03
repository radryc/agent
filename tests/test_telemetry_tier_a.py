import asyncio
import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.telemetry import otel  # noqa: E402


# ---------------------------------------------------------------------------
# app.telemetry.metrics imports prometheus_client, which is optional in the
# dev venv. Provide an in-process stub so the middleware logic is still
# exercised without adding a runtime dependency.
# ---------------------------------------------------------------------------
class _MetricStub:
    def labels(self, *args, **kwargs):
        return self

    def inc(self, *args, **kwargs):
        pass

    def observe(self, *args, **kwargs):
        pass

    def set(self, *args, **kwargs):
        pass


def _load_metrics_module():
    if "app.telemetry.metrics" in sys.modules:
        return sys.modules["app.telemetry.metrics"]
    fake = types.ModuleType("prometheus_client")
    fake.CONTENT_TYPE_LATEST = "text/plain; version=0.0.4"
    fake.Counter = lambda *a, **k: _MetricStub()
    fake.Gauge = lambda *a, **k: _MetricStub()
    fake.Histogram = lambda *a, **k: _MetricStub()
    fake.generate_latest = lambda *a, **k: b"agent_http_requests_total 1\n"
    with patch.dict(sys.modules, {"prometheus_client": fake}):
        return importlib.import_module("app.telemetry.metrics")


metrics = _load_metrics_module()


class MetricsMiddlewareTest(unittest.TestCase):
    def _middleware(self):
        return metrics.MetricsMiddleware(app=None)

    def test_dispatch_records_normal_request(self):
        request = MagicMock()
        request.url.path = "/api/foo"
        request.method = "GET"
        response = MagicMock(status_code=201)
        call_next = AsyncMock(return_value=response)
        out = asyncio.run(self._middleware().dispatch(request, call_next))
        self.assertIs(out, response)
        call_next.assert_awaited_once_with(request)

    def test_dispatch_skips_health_paths(self):
        for path in ("/metrics", "/healthz", "/ready"):
            request = MagicMock()
            request.url.path = path
            request.method = "GET"
            call_next = AsyncMock(return_value=MagicMock(status_code=200))
            out = asyncio.run(self._middleware().dispatch(request, call_next))
            self.assertEqual(out.status_code, 200)

    def test_dispatch_records_500_on_exception(self):
        request = MagicMock()
        request.url.path = "/boom"
        request.method = "POST"
        call_next = AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            asyncio.run(self._middleware().dispatch(request, call_next))

    def test_render_metrics(self):
        response = metrics.render_metrics()
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.media_type)
        self.assertIn(b"agent_http_requests_total", response.body)


class OtelHelpersTest(unittest.TestCase):
    def test_resolve_otlp_insecure(self):
        self.assertTrue(otel.resolve_otlp_insecure("http://collector:4317", None))
        self.assertFalse(otel.resolve_otlp_insecure("https://collector:4317", None))
        self.assertFalse(otel.resolve_otlp_insecure("http://collector", False))
        self.assertTrue(otel.resolve_otlp_insecure("https://collector", True))

    def test_otlp_headers_parsing(self):
        saved = {
            key: __import__("os").environ.get(key)
            for key in (
                "OTEL_EXPORTER_OTLP_HEADERS",
                "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
            )
        }
        import os

        try:
            os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = (
                "authorization=Bearer%20generic,badpair,x-tenant=default"
            )
            os.environ["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] = (
                "authorization=Bearer%20trace"
            )
            headers = otel.otlp_headers(
                "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"
            )
            self.assertEqual(
                headers,
                {"authorization": "Bearer trace", "x-tenant": "default"},
            )
            self.assertEqual(
                otel.otlp_headers("OTEL_EXPORTER_OTLP_HEADERS")["authorization"],
                "Bearer generic",
            )
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _build_fake_otel_modules(resource_create=None):
    def module(name, **attrs):
        m = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(m, key, value)
        return m

    exporter = MagicMock()
    tracer_provider = MagicMock()
    metric_provider = MagicMock()
    resource = MagicMock()
    resource_cls = MagicMock()
    resource_cls.create.return_value = resource
    if resource_create is not None:
        resource_cls.create.side_effect = resource_create
    mods = {
        "opentelemetry": module("opentelemetry"),
        "opentelemetry.metrics": module(
            "opentelemetry.metrics", set_meter_provider=MagicMock()
        ),
        "opentelemetry.trace": module(
            "opentelemetry.trace", set_tracer_provider=MagicMock(), get_tracer=MagicMock()
        ),
        "opentelemetry.exporter": module("opentelemetry.exporter"),
        "opentelemetry.exporter.otlp": module("opentelemetry.exporter.otlp"),
        "opentelemetry.exporter.otlp.proto": module(
            "opentelemetry.exporter.otlp.proto"
        ),
        "opentelemetry.exporter.otlp.proto.grpc": module(
            "opentelemetry.exporter.otlp.proto.grpc"
        ),
        "opentelemetry.exporter.otlp.proto.grpc.metric_exporter": module(
            "opentelemetry.exporter.otlp.proto.grpc.metric_exporter",
            OTLPMetricExporter=MagicMock(return_value=exporter),
        ),
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": module(
            "opentelemetry.exporter.otlp.proto.grpc.trace_exporter",
            OTLPSpanExporter=MagicMock(return_value=exporter),
        ),
        "opentelemetry.sdk": module("opentelemetry.sdk"),
        "opentelemetry.sdk.trace": module(
            "opentelemetry.sdk.trace",
            TracerProvider=MagicMock(return_value=tracer_provider),
        ),
        "opentelemetry.sdk.trace.export": module(
            "opentelemetry.sdk.trace.export", BatchSpanProcessor=MagicMock()
        ),
        "opentelemetry.sdk.metrics": module(
            "opentelemetry.sdk.metrics",
            MeterProvider=MagicMock(return_value=metric_provider),
        ),
        "opentelemetry.sdk.metrics.export": module(
            "opentelemetry.sdk.metrics.export", PeriodicExportingMetricReader=MagicMock()
        ),
        "opentelemetry.sdk.resources": module(
            "opentelemetry.sdk.resources",
            Resource=resource_cls,
        ),
    }
    for name, mod in list(mods.items()):
        if "." in name:
            parent, _, child = name.rpartition(".")
            if parent in mods:
                setattr(mods[parent], child, mod)
    return mods


class OtelInitTest(unittest.TestCase):
    def setUp(self):
        otel._initialized = False
        otel._instrumented = False
        otel._tracer_provider = None
        otel._meter_provider = None
        self._saved = otel.settings.otel_enabled

    def tearDown(self):
        otel._initialized = False
        otel._instrumented = False
        otel._tracer_provider = None
        otel._meter_provider = None
        otel.settings.otel_enabled = self._saved

    def test_init_disabled(self):
        otel.settings.otel_enabled = False
        otel.init_telemetry("x")
        self.assertFalse(otel._initialized)

    def test_init_success(self):
        otel.settings.otel_enabled = True
        fake = _build_fake_otel_modules()
        with patch.dict(sys.modules, fake):
            otel.init_telemetry("component")
        self.assertTrue(otel._initialized)
        self.assertIsNotNone(otel._tracer_provider)
        self.assertIsNotNone(otel._meter_provider)

    def test_init_failure_is_swallowed(self):
        otel.settings.otel_enabled = True
        fake = _build_fake_otel_modules(resource_create=RuntimeError("boom"))
        with patch.dict(sys.modules, fake):
            otel.init_telemetry("component")
        self.assertFalse(otel._initialized)

    def test_instrument_app_paths(self):
        app = MagicMock()
        otel.settings.otel_enabled = True
        # Disabled because not initialized yet.
        otel.instrument_app(app)
        self.assertFalse(otel._instrumented)

        otel._initialized = True
        fake_instrumentor = MagicMock()
        fake_module = types.ModuleType("opentelemetry.instrumentation.fastapi")
        fake_module.FastAPIInstrumentor = fake_instrumentor
        fake_pkg = types.ModuleType("opentelemetry.instrumentation")
        fake_pkg.fastapi = fake_module
        with patch.dict(
            sys.modules,
            {
                "opentelemetry.instrumentation": fake_pkg,
                "opentelemetry.instrumentation.fastapi": fake_module,
            },
        ):
            otel.instrument_app(app)
        self.assertTrue(otel._instrumented)
        fake_instrumentor.instrument_app.assert_called_once()

        # Second call is a no-op.
        otel.instrument_app(app)
        self.assertEqual(fake_instrumentor.instrument_app.call_count, 1)

    def test_instrument_app_failure(self):
        otel.settings.otel_enabled = True
        otel._initialized = True
        fake_instrumentor = MagicMock()
        fake_instrumentor.instrument_app.side_effect = RuntimeError("boom")
        fake_module = types.ModuleType("opentelemetry.instrumentation.fastapi")
        fake_module.FastAPIInstrumentor = fake_instrumentor
        fake_pkg = types.ModuleType("opentelemetry.instrumentation")
        fake_pkg.fastapi = fake_module
        with patch.dict(
            sys.modules,
            {
                "opentelemetry.instrumentation": fake_pkg,
                "opentelemetry.instrumentation.fastapi": fake_module,
            },
        ):
            otel.instrument_app(MagicMock())
        self.assertFalse(otel._instrumented)

    def test_get_tracer(self):
        fake_trace = types.ModuleType("opentelemetry.trace")
        fake_trace.get_tracer = MagicMock(return_value="tracer")
        fake_otel = types.ModuleType("opentelemetry")
        fake_otel.trace = fake_trace
        with patch.dict(
            sys.modules,
            {"opentelemetry": fake_otel, "opentelemetry.trace": fake_trace},
        ):
            self.assertEqual(otel.get_tracer("x"), "tracer")
        fake_trace.get_tracer.assert_called_once_with("x")


if __name__ == "__main__":
    unittest.main()
