import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from docs_search.cli import main
from docs_search.index import DocsIndex
from docs_search.server import TOOLS, handle, serve

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "docs"


def test_single_file_root_cli_search_list_and_read(tmp_path, capsys):
    selected = tmp_path / "guide.md"
    text = "# Guide\nSelectedneedle\n"
    selected.write_text(text)
    (tmp_path / "sibling.md").write_text("# Sibling\nOtherneedle\n")
    assert main(["search", "selectedneedle", "--root", str(selected), "--format", "json"]) == 0
    assert [hit["path"] for hit in json.loads(capsys.readouterr().out)] == ["guide.md"]
    assert main(["list", "--root", str(selected), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"path": "guide.md", "headings": ["Guide"]}]
    assert main(["read", "guide.md", "--root", str(selected), "--heading", "Guide"]) == 0
    assert capsys.readouterr().out == text
    assert main(["read", "sibling.md", "--root", str(selected)]) == 2
    assert "selected" in capsys.readouterr().err


def test_single_file_root_mcp_stdio_tools(tmp_path):
    selected = tmp_path / "guide.md"
    selected.write_text("# Guide\nSelectedneedle\n")
    (tmp_path / "sibling.md").write_text("otherneedle")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_docs", "arguments": {"query": "selectedneedle"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_docs", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "read_doc", "arguments": {"path": "guide.md"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "read_doc", "arguments": {"path": "sibling.md"}}},
    ]
    run = subprocess.run([sys.executable, "-m", "docs_search", "serve", "--root", str(selected)],
                         input="".join(json.dumps(message) + "\n" for message in messages),
                         capture_output=True, text=True, timeout=10, check=True)
    rows = [json.loads(line) for line in run.stdout.splitlines()]
    assert len(rows) == 5
    assert "guide.md" in rows[1]["result"]["content"][0]["text"]
    assert rows[2]["result"]["content"][0]["text"] == "guide.md\n  - Guide"
    assert rows[3]["result"]["content"][0]["text"] == selected.read_text()
    assert rows[4]["result"]["isError"] is True


@pytest.fixture()
def index():
    return DocsIndex(EXAMPLES)


def call(index, name, args, msg_id=1):
    return handle(index, {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": name, "arguments": args}})


def test_initialize_and_tools_list(index):
    r = handle(index, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert r["result"]["protocolVersion"] == "2025-03-26"
    names = {t["name"] for t in handle(index, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
    assert names == {"search_docs", "read_doc", "list_docs"}
    assert all(t["description"] and t["inputSchema"]["type"] == "object" for t in TOOLS)


def test_search_docs_result_format(index):
    text = call(index, "search_docs", {"query": "rotate keys", "top_k": 2})["result"]["content"][0]["text"]
    assert text.startswith("1. guides/authentication.md:") and "[Authentication > Rotating keys]" in text


def test_search_docs_snippet_width(index):
    narrow = call(index, "search_docs", {"query": "rotate keys", "top_k": 1, "snippet_width": 40})["result"]["content"][0]["text"]
    narrow_snippet = narrow.splitlines()[1].strip()
    assert narrow_snippet.endswith("…") and len(narrow_snippet) <= 42

    wide = call(index, "search_docs", {"query": "rotate keys", "top_k": 1, "snippet_width": 500})["result"]["content"][0]["text"]
    wide_snippet = wide.splitlines()[1].strip()
    assert len(wide_snippet) > len(narrow_snippet)

    assert call(index, "search_docs", {"query": "rotate keys", "snippet_width": 0})["result"]["isError"] is True
    assert call(index, "search_docs", {"query": "rotate keys", "snippet_width": -10})["result"]["isError"] is True


def test_read_doc_and_list_docs(index):
    assert "Retry-After" in call(index, "read_doc", {"path": "guides/rate-limits.md", "heading": "Retrying"})["result"]["content"][0]["text"]
    listing = call(index, "list_docs", {})["result"]["content"][0]["text"]
    assert "guides/authentication.md" in listing and "  - Authentication > OAuth" in listing


def test_errors_are_tool_results(index):
    assert call(index, "read_doc", {"path": "../x"})["result"]["isError"] is True
    assert call(index, "search_docs", {})["result"]["isError"] is True
    assert handle(index, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}})["error"]["code"] == -32602
    assert handle(index, {"jsonrpc": "2.0", "id": 4, "method": "x"})["error"]["code"] == -32601
    assert handle(index, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_serve_parse_error(index):
    out = io.StringIO()
    serve(index, io.StringIO('garbage\n\n{"jsonrpc":"2.0","id":9,"method":"ping"}\n'), out)
    rows = [json.loads(x) for x in out.getvalue().splitlines()]
    assert rows[0]["error"]["code"] == -32700 and rows[1]["result"] == {}


def test_cli_search(capsys):
    assert main(["search", "oauth refresh token", "--root", str(EXAMPLES)]) == 0
    assert "guides/authentication.md" in capsys.readouterr().out
    assert main(["search", "zzzz", "--root", str(EXAMPLES)]) == 1
    assert main(["search", "x", "--root", "/no/such/dir"]) == 2


def test_min_score_cli_filters_hits_and_all_filtered_is_normal_no_match(tmp_path, capsys):
    (tmp_path / "strong.md").write_text("# Rotate keys\nRotate keys safely.\n")
    (tmp_path / "weak.md").write_text("# Guide\nManage keys.\n")
    hits = DocsIndex(tmp_path).search("rotate keys")
    threshold = (hits[0][0] + hits[1][0]) / 2
    args = ["search", "rotate keys", "--root", str(tmp_path), "--format", "json"]
    assert main(args + ["--min-score", str(threshold)]) == 0
    assert [hit["path"] for hit in json.loads(capsys.readouterr().out)] == ["strong.md"]
    assert main(args + ["--min-score", "1000000"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == [] and captured.err == ""


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "nope"])
def test_min_score_cli_rejects_invalid_values(capsys, value):
    with pytest.raises(SystemExit) as raised:
        main(["search", "needle", "--root", str(EXAMPLES), "--min-score", value])
    assert raised.value.code == 2
    assert "positive finite number" in capsys.readouterr().err


def test_min_score_mcp_filters_and_returns_non_error_when_empty(tmp_path):
    (tmp_path / "strong.md").write_text("# Rotate keys\nRotate keys safely.\n")
    (tmp_path / "weak.md").write_text("# Guide\nManage keys.\n")
    index = DocsIndex(tmp_path)
    baseline = index.search("rotate keys")
    threshold = (baseline[0][0] + baseline[1][0]) / 2
    result = call(index, "search_docs", {"query": "rotate keys", "min_score": threshold})["result"]
    assert not result["isError"]
    assert "strong.md" in result["content"][0]["text"] and "weak.md" not in result["content"][0]["text"]
    empty = call(index, "search_docs", {"query": "rotate keys", "min_score": 1000000})["result"]
    assert empty["isError"] is False
    assert empty["content"][0]["text"] == "No matching sections."
    schema = TOOLS[0]["inputSchema"]
    assert schema["properties"]["min_score"]["type"] == "number"
    assert schema["properties"]["min_score"]["exclusiveMinimum"] == 0
    assert "min_score" not in schema["required"]


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "2", None])
def test_min_score_mcp_rejects_invalid_values(index, value):
    result = call(index, "search_docs", {"query": "keys", "min_score": value})["result"]
    assert result["isError"] is True
    assert "positive finite number" in result["content"][0]["text"]


def test_cli_search_json(capsys):
    assert main(["search", "rotate keys", "--root", str(EXAMPLES), "--format", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["path"] == "guides/authentication.md"
    assert rows[0]["heading"] == "Authentication > Rotating keys"
    assert {"path", "heading", "start_line", "end_line", "score", "snippet"} <= set(rows[0])
    assert isinstance(rows[0]["start_line"], int) and rows[0]["end_line"] >= rows[0]["start_line"]
    assert isinstance(rows[0]["score"], float) and rows[0]["snippet"]


def test_cli_search_json_no_matches(capsys):
    assert main(["search", "zzzz", "--root", str(EXAMPLES), "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out) == []


def test_cli_search_path_glob(capsys):
    # Without the glob, "api" also matches the top-level README.md.
    assert main(["search", "api", "--root", str(EXAMPLES)]) == 0
    assert "README.md" in capsys.readouterr().out
    assert main(["search", "api", "--root", str(EXAMPLES), "--path-glob", "guides/*"]) == 0
    out = capsys.readouterr().out
    assert "guides/" in out and "README.md" not in out
    assert all(line.split(". ", 1)[1].startswith("guides/") for line in out.splitlines() if line and line[0].isdigit())


def test_cli_search_path_glob_json(capsys):
    assert main(["search", "api", "--root", str(EXAMPLES), "--path-glob", "guides/*", "--format", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows and all(row["path"].startswith("guides/") for row in rows)


def test_cli_search_path_glob_no_matches(capsys):
    assert main(["search", "api", "--root", str(EXAMPLES), "--path-glob", "no-such-dir/*"]) == 1
    assert capsys.readouterr().out.strip() == "No matching sections."
    assert main(["search", "api", "--root", str(EXAMPLES), "--path-glob", "no-such-dir/*", "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out) == []


def test_cli_search_default_format_is_text(capsys):
    assert main(["search", "rotate keys", "--root", str(EXAMPLES)]) == 0
    assert capsys.readouterr().out.startswith("1. guides/authentication.md:")


def test_cli_search_rst(capsys):
    assert main(["search", "junction", "--root", str(EXAMPLES)]) == 0
    result, excerpt = capsys.readouterr().out.splitlines()
    assert result.startswith("1. timetable.rst:11  [Timetable > Weekdays > Express services]")
    assert excerpt.strip() == "The dawn express skips the junction."


def test_cli_read_whole_file(capsys):
    assert main(["read", "guides/rate-limits.md", "--root", str(EXAMPLES)]) == 0
    assert capsys.readouterr().out == (EXAMPLES / "guides/rate-limits.md").read_text()


def test_cli_read_section(capsys):
    assert main(["read", "guides/rate-limits.md", "--root", str(EXAMPLES), "--heading", "Retrying"]) == 0
    out = capsys.readouterr().out
    assert out == "## Retrying\n\nBack off exponentially and respect `Retry-After`. Batch endpoints count as one request.\n"
    # Full breadcrumb form reads the same section.
    assert main(["read", "guides/rate-limits.md", "--root", str(EXAMPLES), "--heading", "Rate limits > Retrying"]) == 0
    assert capsys.readouterr().out == out


def test_cli_read_missing_doc(capsys):
    assert main(["read", "guides/nope.md", "--root", str(EXAMPLES)]) == 2
    assert "error: no such doc: 'guides/nope.md'" in capsys.readouterr().err


def test_cli_read_missing_heading(capsys):
    assert main(["read", "guides/rate-limits.md", "--root", str(EXAMPLES), "--heading", "Nope"]) == 2
    assert "error: heading 'Nope' not found in guides/rate-limits.md" in capsys.readouterr().err


def test_stdio_subprocess_roundtrip():
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_docs", "arguments": {"query": "429"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "read_doc", "arguments": {
                "path": "timetable.rst", "heading": "Timetable > Weekdays > Express services",
            },
        }},
    ]
    proc = subprocess.run([sys.executable, "-m", "docs_search", "serve", "--root", str(EXAMPLES)],
                          input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True, timeout=30)
    rows = [json.loads(x) for x in proc.stdout.splitlines()]
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert "rate-limits.md" in rows[1]["result"]["content"][0]["text"]
    assert rows[2]["result"]["content"][0]["text"].splitlines() == [
        "Express services", "^^^^^^^^^^^^^^^^", "", "The dawn express skips the junction.",
    ]
    assert "indexed 4 docs" in proc.stderr


def test_cli_search_snippet_width(tmp_path: Path, capsys):
    from docs_search.cli import main

    (tmp_path / "long.md").write_text(
        "# Guide\n\n" + ("alpha beta gamma delta epsilon " * 12) + "\n",
        encoding="utf-8",
    )

    assert main(["search", "alpha", "--root", str(tmp_path), "--format", "json"]) == 0
    default_rows = json.loads(capsys.readouterr().out)
    assert len(default_rows[0]["snippet"]) <= 161

    assert main(["search", "alpha", "--root", str(tmp_path), "--format", "json", "--snippet-width", "40"]) == 0
    narrow_rows = json.loads(capsys.readouterr().out)
    assert len(narrow_rows[0]["snippet"]) <= 41
    assert len(narrow_rows[0]["snippet"]) < len(default_rows[0]["snippet"])

    assert main(["search", "alpha", "--root", str(tmp_path), "--snippet-width", "40"]) == 0
    text_out = capsys.readouterr().out
    assert len(text_out.splitlines()[1].strip()) <= 41

    assert main(["search", "alpha", "--root", str(tmp_path), "--snippet-width", "0"]) == 2
    assert "positive integer" in capsys.readouterr().err


def test_cli_list_and_filters(tmp_path, capsys):
    (tmp_path / "guide.md").write_text("# Setup\nHello\n")
    (tmp_path / "notes.md").write_text("Plain text\n")
    args = ["list", "--root", str(tmp_path)]
    assert main(args) == 0
    assert capsys.readouterr().out.splitlines() == ["guide.md", "  - Setup", "notes.md"]
    assert main(args + ["--format", "json", "--path-glob", "g*"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"path": "guide.md", "headings": ["Setup"]}]
    assert main(args + ["--format", "json", "--exclude", "g*"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"path": "notes.md", "headings": []}]


def test_cli_list_empty(tmp_path, capsys):
    assert main(["list", "--root", str(tmp_path), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
