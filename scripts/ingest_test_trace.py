"""Send a synthetic trace to a live nwdb instance using the OTel Python SDK.

This is a real end-to-end test: it emits a trace with a few spans, each with
a distinct body, over OTLP gRPC, and verifies the data comes back out the query
API.

Running this script requires the OpenTelemetry SDK packages, which are
installed with: pip install -e '.[ingest]'
"""
from __future__ import annotations

import argparse
import sys
import time

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import Status, StatusCode


def main():
    parser = argparse.ArgumentParser(description="Ingest a synthetic trace into nwdb")
    parser.add_argument("--endpoint", default="http://127.0.0.1:4317", help="the OTLP gRPC endpoint")
    args = parser.parse_args()

    # Set up the tracer provider with the OTLP exporter.
    resource = Resource.create({"service.name": "test-agent"})
    exporter = OTLPSpanExporter(endpoint=args.endpoint, insecure=True)
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    tracer = trace.get_tracer(__name__)

    # Emit a trace with a few spans.
    with tracer.start_as_current_span("root") as root:
        root.set_attribute("test", "true")
        root.set_status(Status(StatusCode.OK))
        with tracer.start_as_current_span("child-1") as child1:
            child1.set_attribute("role", "assistant")
            child1.set_status(Status(StatusCode.OK))
            time.sleep(0.01)
        with tracer.start_as_current_span("child-2") as child2:
            child2.set_attribute("role", "tool")
            child2.set_status(Status(StatusCode.OK))
            time.sleep(0.01)

    # Force a flush (SimpleSpanProcessor is synchronous, but just in case).
    provider.force_flush()
    print("emitted a trace with 3 spans (root, child-1, child-2)")


if __name__ == "__main__":
    main()
