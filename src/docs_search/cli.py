"""Command line: run the MCP server, or search from the terminal."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from . import __version__
from .index import DocsError, DocsIndex, snippet
from .server import serve


def _positive_score(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("min-score must be a positive finite number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("min-score must be a positive finite number")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mcp-server-docs-search", description="MCP server that lets AI coding agents search your local Markdown docs (BM25, no dependencies).")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command")
    s = sub.add_parser("serve", help="Run the MCP server on stdio (default)")
    s.add_argument("--root", default=".", help="Docs directory or single supported file to index (default: current directory)")
    s.add_argument("--exclude", action="append", default=None, help="Glob of docs to skip (repeatable)")
    q = sub.add_parser("search", help="Search from the terminal (no MCP client needed)")
    q.add_argument("query")
    q.add_argument("--root", default=".")
    q.add_argument("--exclude", action="append", default=None)
    q.add_argument("-k", "--top-k", type=int, default=5)
    q.add_argument("--min-score", type=_positive_score, default=None, help="Keep hits at or above this positive BM25 score (default: no cutoff)")
    q.add_argument("--path-glob", default=None, help="Only search docs matching this glob, e.g. 'guides/*' (default: search everything)")
    q.add_argument("--format", choices=["text", "json"], default="text", help="Output format (default: text)")
    q.add_argument("--snippet-width", type=int, default=160, help="Maximum snippet width in characters (default: 160)")
    r = sub.add_parser("read", help="Read a doc, or one section of it (no MCP client needed)")
    r.add_argument("path", help="Doc path relative to a directory root, or the selected file's basename")
    r.add_argument("--root", default=".")
    r.add_argument("--exclude", action="append", default=None)
    r.add_argument("--heading", default=None, help="Section heading, or 'Parent > Child' breadcrumb")
    listing = sub.add_parser("list", help="List indexed documents and their headings")
    listing.add_argument("--root", default=".")
    listing.add_argument("--exclude", action="append", default=None)
    listing.add_argument("--path-glob", help="Only list documents matching this glob")
    listing.add_argument("--format", choices=["text", "json"], default="text")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        index = DocsIndex(Path(getattr(args, "root", ".")), getattr(args, "exclude", None))
    except DocsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.command == "list":
        docs = index.list_docs(args.path_glob)
        if args.format == "json":
            print(json.dumps([{"path": path, "headings": headings}
                              for path, headings in docs.items()], indent=2))
        elif docs:
            for path, headings in docs.items():
                print(path)
                for heading in headings:
                    print(f"  - {heading}")
        else:
            print("(no docs found)")
        return 0
    if args.command == "read":
        try:
            text = index.read(args.path, args.heading)
        except DocsError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(text.rstrip("\n") + "\n", end="")
        return 0
    if args.command == "search":
        if args.snippet_width <= 0:
            print("error: --snippet-width must be a positive integer", file=sys.stderr)
            return 2
        hits = index.search(args.query, args.top_k, args.path_glob, min_score=args.min_score)
        if args.format == "json":
            print(json.dumps(
                [
                    {
                        "path": sec.path,
                        "heading": sec.heading,
                        "start_line": sec.start_line,
                        "end_line": sec.end_line,
                        "score": round(score, 2),
                        "snippet": snippet(sec, args.query, args.snippet_width),
                    }
                    for score, sec in hits
                ],
                indent=2,
            ))
            return 0 if hits else 1
        if not hits:
            print("No matching sections.")
            return 1
        for rank, (score, sec) in enumerate(hits, 1):
            print(f"{rank}. {sec.path}:{sec.start_line}  [{sec.heading or '(top of file)'}]  score={score:.2f}")
            print(f"   {snippet(sec, args.query, args.snippet_width)}")
        return 0
    print(f"mcp-server-docs-search: indexed {len(index.doc_paths)} docs, {len(index.sections)} sections under {index.root}", file=sys.stderr)
    serve(index)
    return 0
