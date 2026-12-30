"""Run the seeded shop, then import the calls as OTLP. No collector required."""

from __future__ import annotations

import argparse
from pathlib import Path
from time import time_ns
from typing import Any
from uuid import uuid4

import server_shop

from amber.util.json import dumps_compact, write_json


def record() -> list[dict[str, Any]]:
    """Use the example's read-only SQLite tools."""
    spans = []
    trace_id = uuid4().hex
    args = {"week": "2026-W42"}
    for name in ("week_range", "top_products"):
        start = time_ns()
        if name == "week_range":
            result = server_shop.week_range(args["week"])
        else:
            result = server_shop.top_products(args["since"], args["until"])
        attributes = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": f"shop.{name}",
            "gen_ai.tool.call.arguments": dumps_compact(args),
            "gen_ai.tool.call.result": dumps_compact(result),
        }
        spans.append(
            {
                "traceId": trace_id,
                "spanId": uuid4().hex[:16],
                "name": f"execute_tool shop.{name}",
                "startTimeUnixNano": str(start),
                "endTimeUnixNano": str(time_ns()),
                "attributes": [
                    {"key": k, "value": {"stringValue": v}} for k, v in attributes.items()
                ],
            }
        )
        if name == "week_range":
            args = {"since": result["start"], "until": result["end"]}
    return spans


def main() -> None:
    """Export directly or let a fresh reader reconstruct the same two calls."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record", action="store_true", help="Save a local Hexagon run")
    mode.add_argument(
        "--read", metavar="RUN_ID", help="Export a saved shop run without calling tools"
    )
    options = parser.parse_args()
    if options.record or options.read:
        from hexagon import Hexagon

        client = Hexagon.local()
        if options.record:
            run = client.track("amber-shop", uuid4().hex)
            run.claim()
            spans = record()
            for span in spans:
                run.emit(span["spanId"], "shop.span", span)
            run.finish("completed", {"count": len(spans)})
            print(run.id)
        else:
            head = client.external_run(options.read)
            if head["executor"] != "amber-shop" or head["state"] != "completed":
                parser.error("expected a completed amber-shop run")
            events = client.external_events(options.read)["events"]
            spans = [e["data"] for e in events if e["type"] == "shop.span"]
            if len(spans) != 2:
                parser.error("expected both shop calls")
    else:
        spans = record()
    write_json(options.output, {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})


if __name__ == "__main__":
    main()
