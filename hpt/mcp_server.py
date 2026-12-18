"""MCP server (stdio, JSON-RPC 2.0) so Claude Desktop / any MCP client can use it.

    {
      "mcpServers": {
        "hot-products": {
          "command": "python",
          "args": ["C:/path/to/hot-tracker/run.py", "mcp"]
        }
      }
    }
"""

from __future__ import annotations

import json
import sys

from .agent_tools import TOOLS, call

SERVER_INFO = {"name": "hot-product-tracker", "version": "1.0.0"}
PROTOCOL = "2024-11-05"


def _send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(rid, payload):
    _send({"jsonrpc": "2.0", "id": rid, "result": payload})


def _error(rid, code, message):
    _send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})


def handle(msg):
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return _result(rid, {"protocolVersion": PROTOCOL,
                             "capabilities": {"tools": {}},
                             "serverInfo": SERVER_INFO})
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return _result(rid, {})
    if method == "tools/list":
        return _result(rid, {"tools": [
            {"name": t["name"], "description": t["description"], "inputSchema": t["parameters"]}
            for t in TOOLS]})
    if method == "tools/call":
        payload = call(params.get("name"), params.get("arguments") or {})
        return _result(rid, {"content": [{"type": "text",
                                          "text": json.dumps(payload, ensure_ascii=False)}],
                             "isError": not payload.get("ok", False)})
    if method in ("resources/list", "prompts/list"):
        return _result(rid, {method.split("/")[0]: []})
    return _error(rid, -32601, f"method not found: {method}")


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            handle(msg)
        except Exception as exc:
            _error(msg.get("id"), -32603, f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    main()
