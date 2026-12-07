"""Minimal Model Context Protocol server over stdio (newline-delimited JSON-RPC 2.0). No dependencies."""

from __future__ import annotations

import json
import sys
from typing import IO, Any

from . import __version__
from .index import DocsError, DocsIndex, snippet

SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_docs",
        "description": "Search the project's local documentation (Markdown, MDX, reStructuredText, text) by keywords. Returns the best-matching sections with path, heading, line numbers and a snippet. Use before answering questions about how this project works.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords or a natural-language question"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Number of results (default 5)"},
                "path_glob": {"type": "string", "description": "Only search docs matching this glob, e.g. 'guides/*'"},
                "snippet_width": {"type": "integer", "minimum": 1, "description": "Maximum character width for each snippet (default 240)"},
                "min_score": {"type": "number", "exclusiveMinimum": 0, "description": "Only return hits at or above this BM25 score (default: no cutoff)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_doc",
        "description": "Read a whole doc, or just one section of it by heading (as returned by search_docs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Doc path relative to the docs root"},
                "heading": {"type": "string", "description": "Optional heading or 'Parent > Child' breadcrumb"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_docs",
        "description": "List every indexed doc with its section headings, to see what documentation exists.",
        "inputSchema": {"type": "object", "properties": {"path_glob": {"type": "string", "description": "Only list docs matching this glob, e.g. 'guides/*'"}}},
    },
]


def _text(value: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": value}], "isError": is_error}


def call_tool(index: DocsIndex, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == "search_docs":
            query = str(args["query"])
            raw_width = args.get("snippet_width", 240)
            if isinstance(raw_width, bool):
                raise ValueError("snippet_width must be a positive integer")
            snippet_width = int(raw_width)
            if snippet_width <= 0:
                raise ValueError("snippet_width must be a positive integer")
            if "min_score" in args and args["min_score"] is None:
                raise ValueError("min_score must be a positive finite number")
            hits = index.search(query, int(args.get("top_k", 5)), args.get("path_glob"), min_score=args.get("min_score"))
            if not hits:
                return _text("No matching sections.")
            parts = []
            for rank, (score, sec) in enumerate(hits, 1):
                title = sec.heading or "(top of file)"
                parts.append(f"{rank}. {sec.path}:{sec.start_line}-{sec.end_line}  [{title}]  score={score:.2f}\n   {snippet(sec, query, width=snippet_width)}")
            return _text("\n".join(parts))
        if name == "read_doc":
            return _text(index.read(str(args["path"]), args.get("heading")))
        if name == "list_docs":
            lines = []
            for path, headings in index.list_docs(args.get("path_glob")).items():
                lines.append(path)
                lines.extend(f"  - {heading}" for heading in headings)
            return _text("\n".join(lines) or "(no docs found)")
    except KeyError as exc:
        return _text(f"missing required argument: {exc.args[0]}", True)
    except (DocsError, ValueError, OSError) as exc:
        return _text(str(exc), True)
    return _text(f"unknown tool: {name}", True)


def handle(index: DocsIndex, message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    if msg_id is None:
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def err(code: int, text: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": text}}

    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({
            "protocolVersion": asked if asked in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "mcp-server-docs-search", "version": __version__},
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if not any(t["name"] == name for t in TOOLS):
            return err(-32602, f"unknown tool: {name}")
        return ok(call_tool(index, name, params.get("arguments") or {}))
    return err(-32601, f"method not found: {method}")


def serve(index: DocsIndex, stdin: IO[str] = sys.stdin, stdout: IO[str] = sys.stdout) -> None:
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("not an object")
        except ValueError:
            reply: dict[str, Any] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(index, message)
        if reply is not None:
            stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stdout.flush()
