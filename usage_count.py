#!/usr/bin/env python3
"""MCP tool-call counter (no PII).

Every MCP tool invocation appends one JSON line
{"ts": ..., "tool": ...} to mcp_usage.jsonl next to billing.jsonl
(same BILLING_DATA_DIR resolution via billing.DATA_DIR). Aggregates
are exposed on GET /stats as mcp_calls_total / mcp_calls_by_tool.
Counting must never break a tool call: all errors are swallowed.
"""
import json
import os
import time

import billing

USAGE_FILE = os.path.join(billing.DATA_DIR, "mcp_usage.jsonl")


def record(tool: str) -> None:
    try:
        os.makedirs(billing.DATA_DIR, exist_ok=True)
        with open(USAGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "tool": tool,
            }) + "\n")
    except OSError:
        pass


def counts():
    total = 0
    by_tool = {}
    try:
        with open(USAGE_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                tool = rec.get("tool") if isinstance(rec, dict) else None
                if not tool:
                    continue
                total += 1
                by_tool[tool] = by_tool.get(tool, 0) + 1
    except OSError:
        pass
    return total, by_tool
