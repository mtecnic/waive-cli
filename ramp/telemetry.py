"""The telemetry seam: what ramp measures, said once, to whoever is listening.

Three things in the agent are worth a number: a provider request (which endpoint, how
long, how many tokens, did it fail over), a tool call (which tool, how long, did it
error), and a turn (how many iterations, how much context). Each site says so through
this module -- `span` around the work, `event` for a fact -- and every sink sees the
same records. The sinks are the vendor part: a JSONL file under the ramp home that
any pipeline can tail, and OTLP through the OpenTelemetry SDK when it is installed
(`ramp[otel]`). Nothing above this module knows which is configured, and a ramp with
no sinks configured pays a dictionary build per span and nothing else.

A record is flat and self-describing:

    {"kind": "span", "name": "provider.request", "ts": ..., "duration_ms": 812.4,
     "ok": true, "session": "…", "attrs": {"endpoint": "lan", "model": "…",
     "prompt_tokens": 61537, "completion_tokens": 212, "cache_read_tokens": 0}}

`ts` is wall-clock ISO-8601 in UTC; durations are monotonic. Attribute values are
scalars or short strings; a sink that wants structure gets it from the name and the
session, never from a payload dump -- a tool's arguments and a model's text are not
telemetry, and keeping them out is what makes the JSONL safe to ship anywhere.

Process-wide, like logging: `configure` at the composition root, `span`/`event` at the
sites. A test configures its own sink and restores the empty set after.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from ramp.util.log import get_logger

log = get_logger(__name__)

Scalar = str | int | float | bool | None

#: What `Span.fail` records: an error kind or an exception class name. No spaces, so no
#: sentence -- and so no command, path or server message -- fits.
_LABEL = re.compile(r"[A-Za-z_][\w.:-]{0,63}")


class Sink(Protocol):
    def emit(self, record: dict[str, Any]) -> None: ...

    def close(self) -> None: ...


@dataclass(slots=True)
class Span:
    """The live half of a span: attributes may be added while the work runs."""

    name: str
    attrs: dict[str, Scalar] = field(default_factory=dict)
    ok: bool = True
    error: str | None = None
    started: float = field(default_factory=time.monotonic)

    def set(self, **attrs: Scalar) -> None:
        self.attrs.update(attrs)

    def fail(self, kind: str) -> None:
        """Mark the span failed, with *what kind* of failure -- never what it said.

        It took the failure's text, and every caller gave it some: a failed tool call
        recorded the first 200 characters of its output -- a command's stderr, a refusal
        quoting the command, a file's contents -- and a provider error the server's own
        detail. That broke the promise above, that the JSONL is safe to ship anywhere.
        So the seam takes a label, and prose is refused here rather than trusted to every
        call site: a sentence becomes `unlabelled`.
        """
        self.ok = False
        self.error = kind if _LABEL.fullmatch(kind) else "unlabelled"


class Telemetry:
    """A set of sinks. `span` and `event` never raise: a sink that breaks is dropped
    with a log line, because bookkeeping must not fail the work it describes."""

    def __init__(self, sinks: list[Sink] | None = None) -> None:
        self._sinks: list[Sink] = list(sinks or [])

    @property
    def enabled(self) -> bool:
        return bool(self._sinks)

    def add(self, sink: Sink) -> None:
        self._sinks.append(sink)

    def event(self, name: str, *, session: str | None = None, **attrs: Scalar) -> None:
        if not self._sinks:
            return
        self._emit({"kind": "event", "name": name, "ts": _now(), "session": session, "attrs": attrs})

    @contextlib.asynccontextmanager
    async def span(
        self, name: str, *, session: str | None = None, **attrs: Scalar
    ) -> AsyncIterator[Span]:
        span = Span(name=name, attrs=dict(attrs))
        try:
            yield span
        except BaseException as exc:
            # Recorded, then re-raised untouched: a cancellation is a cancellation.
            if span.ok:
                span.fail(type(exc).__name__)
            raise
        finally:
            if self._sinks:
                self._emit(
                    {
                        "kind": "span",
                        "name": name,
                        "ts": _now(),
                        "duration_ms": round((time.monotonic() - span.started) * 1000, 1),
                        "ok": span.ok,
                        "error": span.error,
                        "session": session,
                        "attrs": span.attrs,
                    }
                )

    def _emit(self, record: dict[str, Any]) -> None:
        for sink in list(self._sinks):
            try:
                sink.emit(record)
            except Exception as exc:
                log.warning("telemetry sink %s failed and was dropped: %s", type(sink).__name__, exc)
                self._sinks.remove(sink)

    def close(self) -> None:
        for sink in self._sinks:
            with contextlib.suppress(Exception):
                sink.close()
        self._sinks.clear()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


# --- sinks ------------------------------------------------------------------------------


class JsonlSink:
    """One record per line, appended. Opened lazily, flushed per record: a tail sees
    each span as it ends, and a crash loses nothing already written."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any = None

    def emit(self, record: dict[str, Any]) -> None:
        if self._handle is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("a", encoding="utf-8")
        self._handle.write(json.dumps(record, default=str) + "\n")
        self._handle.flush()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


class LogSink:
    """Records as structured log lines, for `logging.format: json` pipelines."""

    def __init__(self) -> None:
        self._log = get_logger("ramp.telemetry")

    def emit(self, record: dict[str, Any]) -> None:
        self._log.info("%s %s", record["kind"], record["name"], extra={"telemetry": record})

    def close(self) -> None:
        return None


class OtlpSink:
    """Spans and events to an OTLP collector through the OpenTelemetry SDK.

    The SDK is an optional extra (`ramp[otel]`); constructing this without it raises
    a config error naming the install, not an ImportError at the first span. Spans
    are exported as they end -- the timing is ramp's own, set on the OTel span so
    the collector sees the real duration rather than the export moment.
    """

    def __init__(self, endpoint: str, *, headers: dict[str, str] | None = None) -> None:
        try:
            trace = importlib.import_module("opentelemetry.trace")
            exporters = importlib.import_module(
                "opentelemetry.exporter.otlp.proto.http.trace_exporter"
            )
            resources = importlib.import_module("opentelemetry.sdk.resources")
            sdk_trace = importlib.import_module("opentelemetry.sdk.trace")
            export = importlib.import_module("opentelemetry.sdk.trace.export")
        except ImportError as exc:
            raise RuntimeError(
                "telemetry.sinks includes otlp but the OpenTelemetry SDK is not installed; "
                "run `pip install 'ramp[otel]'`"
            ) from exc
        TracerProvider = sdk_trace.TracerProvider
        BatchSpanProcessor = export.BatchSpanProcessor
        OTLPSpanExporter = exporters.OTLPSpanExporter
        Resource = resources.Resource
        provider = TracerProvider(resource=Resource.create({"service.name": "ramp"}))
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, headers=headers or {}))
        )
        self._provider = provider
        self._tracer = provider.get_tracer("ramp")
        self._trace = trace

    def emit(self, record: dict[str, Any]) -> None:
        attrs = {k: v for k, v in record.get("attrs", {}).items() if v is not None}
        if record.get("session"):
            attrs["ramp.session"] = record["session"]
        end = time.time_ns()
        duration = float(record.get("duration_ms") or 0.0)
        start = end - int(duration * 1_000_000)
        span = self._tracer.start_span(record["name"], start_time=start, attributes=attrs)
        if record["kind"] == "event":
            span.add_event(record["name"], attributes=attrs)
        if record.get("ok") is False:
            span.set_status(self._trace.StatusCode.ERROR, record.get("error") or "")
        span.end(end_time=end)

    def close(self) -> None:
        self._provider.shutdown()


# --- the process-wide instance ----------------------------------------------------------

_default = Telemetry()


def configure(sinks: list[Sink]) -> Telemetry:
    """Install the process's sinks. Called once, at the composition root; a test calls
    it with its own sink and again with none when it is done."""
    global _default
    _default.close()
    _default = Telemetry(sinks)
    return _default


def current() -> Telemetry:
    return _default


def event(name: str, *, session: str | None = None, **attrs: Scalar) -> None:
    current().event(name, session=session, **attrs)


def span(name: str, *, session: str | None = None, **attrs: Scalar) -> Any:
    return current().span(name, session=session, **attrs)


SinkFactory = Callable[[], Sink]


def build_sinks(names: list[str], *, home: Path, jsonl_path: Path | None, otlp_endpoint: str | None, otlp_headers: dict[str, str]) -> list[Sink]:
    """Sinks from config. An unknown name or an unusable one raises: telemetry that is
    configured and silently absent is worse than none."""
    sinks: list[Sink] = []
    for name in names:
        if name == "jsonl":
            sinks.append(JsonlSink(jsonl_path or home / "telemetry.jsonl"))
        elif name == "log":
            sinks.append(LogSink())
        elif name == "otlp":
            if not otlp_endpoint:
                raise RuntimeError("telemetry.sinks includes otlp but telemetry.otlp_endpoint is unset")
            sinks.append(OtlpSink(otlp_endpoint, headers=otlp_headers))
        else:
            raise RuntimeError(f"unknown telemetry sink {name!r} (known: jsonl, log, otlp)")
    return sinks
