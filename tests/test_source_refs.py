import json
import os
import subprocess
import sys

import pytest

from docs_search.cli import main
from docs_search.index import DocsError, DocsIndex
from docs_search.server import call_tool


def write_doc(root):
    doc = root / "notes.md"
    doc.write_bytes(b"Intro zebra\r\n\r\n## Fixes\r\nFirst entry.\r\n\r\n## Fixes\r\nResolver allows prereleases.\r\n")
    return doc


def test_same_breadcrumb_and_top_of_file(tmp_path):
    doc = write_doc(tmp_path)
    index = DocsIndex(doc)
    assert "First entry" in index.read("notes.md", "Fixes")
    hit = index.search("prereleases")[0][1]
    info = index.read_source("notes.md", hit.source_ref)
    assert (info["start_line"], info["end_line"]) == (6, 7)
    assert info["text"] == "## Fixes\nResolver allows prereleases."
    intro = index.search("zebra")[0][1]
    assert index.read_source("notes.md", intro.source_ref)["heading"] is None


def test_same_size_edit_at_same_mtime_and_recovery(tmp_path):
    doc = write_doc(tmp_path)
    index = DocsIndex(tmp_path)
    hit = index.search("prereleases")[0][1]
    stat = doc.stat()
    doc.write_bytes(doc.read_bytes().replace(b"allows", b"denies"))
    os.utime(doc, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(DocsError, match="search again"):
        index.read_source(doc.name, hit.source_ref)
    changed = index.search("prereleases")[0][1]
    assert changed.source_ref != hit.source_ref
    assert "denies" in index.read_source(doc.name, changed.source_ref)["text"]


def test_deleted_excluded_wrong_path_and_bad_data(tmp_path):
    doc = write_doc(tmp_path)
    other = tmp_path / "other.md"
    other.write_bytes(doc.read_bytes())
    index = DocsIndex(tmp_path)
    hit = index.search("prereleases", path_glob=doc.name)[0][1]
    for path, ref in [(other.name, hit.source_ref), (str(doc), hit.source_ref),
                      ("../notes.md", hit.source_ref), (doc.name, None),
                      (doc.name, hit.source_ref.replace("v1:6:", "v1:5:"))]:
        with pytest.raises(DocsError, match="search again"):
            index.read_source(path, ref)
    with pytest.raises(DocsError, match="search again"):
        DocsIndex(tmp_path, exclude=[doc.name]).read_source(doc.name, hit.source_ref)
    doc.unlink()
    with pytest.raises(DocsError, match="search again"):
        index.read_source(doc.name, hit.source_ref)


def test_cli_json_round_trip(tmp_path, capsys):
    doc = write_doc(tmp_path)
    root = ["--root", str(tmp_path)]
    main(["search", "prereleases", *root, "--source-refs", "--format", "json"])
    hit = json.loads(capsys.readouterr().out)["hits"][0]
    main(["read", doc.name, *root, "--source-ref", hit["source_ref"], "--format", "json"])
    result = json.loads(capsys.readouterr().out)
    assert result["start_line"] == hit["start_line"] == 6
    assert "Resolver allows prereleases." in result["text"]


def test_cli_unicode_source_ref_round_trip(tmp_path, capsys):
    folder = tmp_path / "guías"
    folder.mkdir()
    doc = folder / "índice.md"
    section = "## Configuración\nUse el parámetro timeout para las solicitudes."
    doc.write_text("Intro.\n\n" + section + "\n", encoding="utf-8")
    root = ["--root", str(tmp_path)]

    assert main(["search", "timeout", *root, "--source-refs", "--format", "json"]) == 0
    hit = json.loads(capsys.readouterr().out)["hits"][0]
    assert hit["path"] == "guías/índice.md"

    assert main(["read", hit["path"], *root, "--source-ref", hit["source_ref"],
                 "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["text"] == section


@pytest.mark.parametrize("protocol", ["2025-06-18", "2025-03-26", "2024-11-05"])
def test_mcp_stdio_search_to_read(tmp_path, protocol):
    write_doc(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "docs_search", "serve", "--root", str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        def request(method, params, seq):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())["result"]

        assert request("initialize", {"protocolVersion": protocol}, 1)["protocolVersion"] == protocol
        search = request("tools/call", {"name": "search_docs", "arguments": {
            "query": "prereleases", "source_refs": True}}, 2)
        hit = search["structuredContent"]["hits"][0]
        assert hit["source_ref"] in search["content"][0]["text"]
        read = request("tools/call", {"name": "read_doc", "arguments": {
            "path": hit["path"], "source_ref": hit["source_ref"]}}, 3)
        assert read["content"][0]["text"] == "## Fixes\nResolver allows prereleases."
    finally:
        proc.communicate(timeout=10)


def test_mcp_bad_selector(tmp_path):
    doc = write_doc(tmp_path)
    index = DocsIndex(tmp_path)
    result = call_tool(index, "read_doc", {"path": doc.name, "heading": "Fixes", "source_ref": "v1:!"})
    assert result["isError"] and "not both" in result["content"][0]["text"]
    result = call_tool(index, "search_docs", {"query": "prereleases", "source_refs": "true"})
    assert result["isError"]


def test_cli_read_rejects_source_ref_with_heading(tmp_path, capsys):
    doc = write_doc(tmp_path)
    root = ["--root", str(tmp_path)]
    with pytest.raises(SystemExit) as excinfo:
        main(["read", doc.name, *root, "--heading", "Fixes",
              "--source-ref", "v1:6:0:0"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "--source-ref" in err
    assert "--heading" in err
    # A single selector still works.
    assert main(["read", doc.name, *root, "--heading", "Fixes"]) == 0
    assert "First entry" in capsys.readouterr().out
