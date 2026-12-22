"""Smoke tests for the scripts/ directory.

These load each script as a module (without running main()) to verify it
imports cleanly, so a broken import is caught before anyone runs the script
against a live backend. The ingest script needs the OpenTelemetry packages,
which only ship with the `ingest` extra, so the test skips cleanly where
those are not installed.
"""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ingest_test_trace.py"


def _load_script():
    """Load a script as a module by path, relative to the repo root."""
    spec = importlib.util.spec_from_file_location("ingest_test_trace", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ingest_script_imports():
    """The ingest script imports without error (main() is never called)."""
    pytest.importorskip(
        "opentelemetry.sdk",
        reason="opentelemetry packages require: pip install -e '.[ingest]'",
    )
    pytest.importorskip(
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter",
        reason="opentelemetry packages require: pip install -e '.[ingest]'",
    )
    module = _load_script()
    assert callable(module.main)
