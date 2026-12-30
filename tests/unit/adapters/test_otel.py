"""Use the seeded weekly report, never an exported customer trace."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from amber.adapters.otel import import_otel
from amber.cli.app import app
from amber.errors import AmberError, UsageError
from amber.project import init_project
from amber.trace.models import Trace

SEED = Path(__file__).parents[2] / "fixtures/traces/weekly-report/t1.json"


def _span(index: int, **attrs: Any) -> dict[str, Any]:
    return {
        "traceId": "ab" * 16,
        "spanId": f"{index:016x}",
        "startTimeUnixNano": str(index * 1_000_000),
        "endTimeUnixNano": str((index + 2) * 1_000_000),
        "attributes": [{"key": f"gen_ai.{k}", "value": v} for k, v in attrs.items()],
    }


def _export(path: Path, spans: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}))
    return path


def test_ordered_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    init_project(tmp_path)
    seed = Trace.model_validate_json(SEED.read_text())
    spans = [
        _span(
            i,
            **{
                "operation.name": {"stringValue": "execute_tool"},
                "tool.name": {"stringValue": call.tool},
                "tool.call.id": {"stringValue": call.call_id},
                "tool.call.arguments": {"stringValue": json.dumps(call.args)},
                "tool.call.result": {"stringValue": json.dumps(call.result)},
            },
        )
        for i, call in enumerate(seed.calls, 1)
    ]
    spans.append(
        _span(
            7,
            **{
                "operation.name": {"stringValue": "chat"},
                "usage.input_tokens": {"intValue": "42"},
                "usage.output_tokens": {"intValue": "7"},
            },
        )
    )
    path = _export(tmp_path / "export.json", spans[::-1])
    result = CliRunner().invoke(app, ["import", "weekly-report", "--otel", str(path), "--json"])
    assert result.exit_code == 0, result.output
    trace = Trace.model_validate_json(result.stdout)
    assert trace.adapter == "otel" and trace.origin == "import"
    assert trace.outcome.status == "unknown"
    assert trace.outcome.usage.input_tokens == 42 and trace.outcome.usage.output_tokens == 7
    for actual, expected in zip(trace.calls, seed.calls, strict=True):
        assert actual.call_id == expected.call_id
        assert (actual.tool, actual.args, actual.result) == (
            expected.tool,
            expected.args,
            expected.result,
        )
        assert actual.duration_ms == 2


def test_selection_failure_and_structured_arguments(tmp_path: Path) -> None:
    span = _span(
        2,
        **{
            "tool.name": {"stringValue": "lookup"},
            "tool.call.arguments": {
                "kvlistValue": {
                    "values": [
                        {"key": "ids", "value": {"arrayValue": {"values": [{"intValue": "1"}]}}}
                    ]
                }
            },
        },
    )
    span["status"] = {"code": 2}
    path = _export(tmp_path / "batch", [span, {**span, "traceId": "cd" * 16}])
    with pytest.raises(AmberError, match="multiple traces") as exc:
        import_otel(path, workflow="lookup")
    assert "--otel-trace-id" in (exc.value.hint or "")
    trace = import_otel(path, workflow="lookup", select="ab" * 16)
    assert trace.calls[0].is_error and trace.calls[0].args == {"ids": [1]}
    assert trace.calls[0].tool == "otel.lookup" and trace.calls[0].result is None
    assert trace.calls[0].call_id == span["spanId"]
    with pytest.raises(AmberError):
        import_otel(path, workflow="lookup", select="ff" * 16)
    with pytest.raises(AmberError):
        import_otel(_export(path, [span, span]), workflow="lookup")


@pytest.mark.parametrize("data", ["{", "{}", '{"resourceSpans":[null]}'])
def test_bad_input(tmp_path: Path, data: str) -> None:
    path = tmp_path / "broken"
    path.write_text(data)
    with pytest.raises(AmberError):
        import_otel(path, workflow="broken")


def test_reject_empty_and_missing_calls(tmp_path: Path) -> None:
    span = _span(1, **{"operation.name": {"stringValue": "chat"}})
    with pytest.raises(AmberError, match="no tool"):
        import_otel(_export(tmp_path / "empty", [span]), workflow="empty")
    span["attributes"] = [
        {"key": "gen_ai.operation.name", "value": {"stringValue": "execute_tool"}}
    ]
    with pytest.raises(AmberError):
        import_otel(_export(tmp_path / "unnamed", [span]), workflow="bad")


def test_trace_selector_needs_otel() -> None:
    result = CliRunner().invoke(
        app, ["import", "weekly-report", "--latest", "--otel-trace-id", "x"]
    )
    assert isinstance(result.exception, UsageError)
    assert "--otel-trace-id requires --otel" in str(result.exception)
