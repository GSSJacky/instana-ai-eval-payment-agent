"""OpenTelemetry setup for Instana GenAI observability (plain OTel, OTLP/HTTP).

Follows the Instana `genai-instrumentation` skill: service.name plus the
resource attribute INSTANA_PLUGIN=genai, one TracerProvider, one MeterProvider.

There is no auto-instrumentor here on purpose. The skill's Gemini instrumentor
(opentelemetry-instrumentation-google-genai) only patches google-genai <3, and
the Decisions API needs google-genai >=3.2, so it would emit nothing. The LLM
spans are created by hand in llm.py instead (the skill's generic-otel path).
"""
import json

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)


class JsonlFileExporter(SpanExporter):
    """Writes one JSON object per span. Used by --export file for a local dry run."""

    def __init__(self, path: str):
        self._f = open(path, "a", encoding="utf-8")

    def export(self, spans):
        for s in spans:
            self._f.write(json.dumps({
                "trace_id": format(s.context.trace_id, "032x"),
                "name": s.name,
                "kind": s.kind.name,
                "status": s.status.status_code.name,
                "resource": dict(s.resource.attributes),
                "attributes": dict(s.attributes),
            }, ensure_ascii=False, default=str) + "\n")
        self._f.flush()
        return SpanExportResult.SUCCESS

    def shutdown(self):
        self._f.close()


def configure_telemetry(service_name: str, export: str, file_path: str | None = None):
    """Returns a flush-and-shutdown function to call before the process exits."""
    resource = Resource.create({"service.name": service_name, "INSTANA_PLUGIN": "genai"})
    tracer_provider = TracerProvider(resource=resource)
    meter_provider = None
    if export == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        # both read OTEL_EXPORTER_OTLP_ENDPOINT / OTEL_EXPORTER_OTLP_HEADERS from env
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        meter_provider = MeterProvider(
            resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())])
        metrics.set_meter_provider(meter_provider)
    else:
        tracer_provider.add_span_processor(SimpleSpanProcessor(JsonlFileExporter(file_path)))
    trace.set_tracer_provider(tracer_provider)

    def shutdown() -> None:
        tracer_provider.force_flush()
        tracer_provider.shutdown()
        if meter_provider:
            meter_provider.shutdown()  # flushes the last metric batch

    return shutdown
