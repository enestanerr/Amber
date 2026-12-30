"""Read one trace from an OTLP/JSON export without running a collector."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amber.errors import AmberError
from amber.trace.canonical import normalize_result
from amber.trace.models import Outcome, Status, ToolCall, ToolSchema, Trace, Usage
from amber.util.json import loads, read_json
from amber.util.time import new_id, utcnow


def _value(value: dict[str, Any]) -> Any:
    if "arrayValue" in value:
        return [_value(v) for v in value["arrayValue"].get("values", [])]
    if "kvlistValue" in value:
        return _attributes(value["kvlistValue"].get("values", []))
    if "intValue" in value:
        return int(value["intValue"])
    for field in ("stringValue", "boolValue", "doubleValue", "bytesValue"):
        if field in value:
            return value[field]
    raise ValueError("unsupported AnyValue")


def _attributes(items: list[dict[str, Any]]) -> dict[str, Any]:
    values = {item["key"]: _value(item["value"]) for item in items}
    if len(values) != len(items):
        raise ValueError("duplicate attribute")
    return values


def _select(document: dict[str, Any], select: str | None) -> tuple[str, list[dict[str, Any]]]:
    batches: dict[str, list[dict[str, Any]]] = {}
    for resource in document["resourceSpans"]:
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                key = span["traceId"].lower()
                if not re.fullmatch("[a-f0-9]{32}", key) or int(key, 16) == 0:
                    raise ValueError("invalid trace ID")
                batches.setdefault(key, []).append(span)
    if not batches:
        raise AmberError("no OTLP spans found", hint="Export one trace as OTLP JSON.")
    if select is None and len(batches) > 1:
        raise AmberError("multiple traces in export", hint="Select one with --otel-trace-id ID.")
    key = select.lower() if select is not None else next(iter(batches))
    if key not in batches:
        raise AmberError("trace ID not found", hint="Check --otel-trace-id against the export.")
    spans = batches[key]
    spans.sort(key=lambda span: int(span.get("startTimeUnixNano", 0)))
    return key, spans


def _tokens(attrs: dict[str, Any], key: str) -> int:
    value = int(attrs.get(f"gen_ai.usage.{key}_tokens", 0))
    if value < 0:
        raise ValueError("negative token count")
    return value


def import_otel(
    path: Path,
    *,
    workflow: str,
    select: str | None = None,
    prompt: str = "",
    inputs: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    status: Status | None = None,
) -> Trace:
    """Map tool executions in start order; never infer approval or replay a call."""
    tools: dict[str, ToolSchema] = {}
    calls: list[ToolCall] = []
    seen: set[str] = set()
    usage = Usage()
    try:
        key, spans = _select(read_json(path), select)
        for span in spans:
            sid = span["spanId"].lower()
            if not re.fullmatch("[a-f0-9]{16}", sid) or not int(sid, 16) or sid in seen:
                raise ValueError("invalid or duplicate span ID")
            seen.add(sid)
            attrs = _attributes(span.get("attributes", []))
            op = attrs.get("gen_ai.operation.name")
            # Agent spans may repeat the usage already reported by their children.
            if op not in ("invoke_agent", "invoke_workflow", "execute_tool"):
                usage.input_tokens += _tokens(attrs, "input")
                usage.output_tokens += _tokens(attrs, "output")
            name = attrs.get("gen_ai.tool.name")
            if op != "execute_tool" and (op or not name):
                continue
            if not isinstance(name, str) or not name.strip():
                raise ValueError("missing tool name")
            server, dot, tool = name.partition(".")
            if dot and (not server or not tool):
                raise ValueError("incomplete tool name")
            schema = ToolSchema(server=server if dot else "otel", name=tool if dot else name)
            tools[schema.canonical] = schema
            args = attrs.get("gen_ai.tool.call.arguments", {})
            if isinstance(args, str):
                args = loads(args)
            if not isinstance(args, dict):
                raise ValueError("tool arguments must be an object")
            result, kind = normalize_result(attrs.get("gen_ai.tool.call.result"))
            start = int(span.get("startTimeUnixNano", 0))
            end = int(span.get("endTimeUnixNano", 0))
            if start < 0 or end < 0 or (end and end < start):
                raise ValueError("invalid span times")
            calls.append(
                ToolCall(
                    idx=len(calls),
                    call_id=attrs.get("gen_ai.tool.call.id") or sid,
                    tool=schema.canonical,
                    args=args,
                    result=result,
                    result_kind=kind,
                    is_error=span.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR")
                    or "error.type" in attrs,
                    started_at=datetime.fromtimestamp(start / 1e9, UTC) if start else None,
                    duration_ms=(end - start) // 1_000_000 if start and end else None,
                )
            )
        if not calls:
            raise AmberError("no tool executions found", hint="Export spans with gen_ai.tool.name.")
        return Trace(
            id=new_id("t"),
            workflow=workflow,
            adapter="otel",
            origin="import",
            created_at=calls[0].started_at or utcnow(),
            harness={"name": "otel", "trace_id": key},
            task_prompt=prompt,
            inputs=inputs or {},
            tags=tags or [],
            tools=list(tools.values()),
            events=list(calls),
            outcome=Outcome(status=status or "unknown", usage=usage),
        )
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        raise AmberError(
            "invalid OTLP JSON trace", hint="Check span IDs, times and attributes."
        ) from None
