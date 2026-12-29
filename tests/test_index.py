import os
import time
from pathlib import Path

import pytest

from docs_search.index import DocsError, DocsIndex, iter_docs, snippet, split_sections, tokenize

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "docs"


@pytest.mark.parametrize("extension", [".md", ".mdx", ".markdown", ".rst", ".txt", ".MD"])
def test_single_file_root_indexes_only_selected_document(tmp_path, extension):
    selected = tmp_path / f"guide{extension}"
    text = "# Guide\nSelectedneedle\n"
    selected.write_text(text)
    (tmp_path / "sibling.md").write_text("# Sibling\nOtherneedle\n")
    index = DocsIndex(selected)
    assert index.doc_paths == [selected.name]
    assert list(index.list_docs()) == [selected.name]
    assert index.search("selectedneedle")[0][1].path == selected.name
    assert index.search("otherneedle") == []
    assert index.read(selected.name) == text
    with pytest.raises(DocsError):
        index.read("sibling.md")


def test_single_file_root_refreshes_only_that_file(tmp_path):
    selected = tmp_path / "guide.md"
    selected.write_text("# Guide\nFirstneedle\n")
    index = DocsIndex(selected)
    selected.write_text("# Guide\nSecondneedle now\n")
    assert index.search("secondneedle")
    assert index.search("firstneedle") == []
    selected.unlink()
    assert index.search("secondneedle") == []
    assert index.doc_paths == []
    selected.write_text("# Guide\nRestoredneedle\n")
    assert index.search("restoredneedle")


def test_single_file_root_keeps_exclude_and_size_filters(tmp_path):
    selected = tmp_path / "guide.md"
    selected.write_text("needle")
    assert iter_docs(selected) == ["guide.md"]
    assert DocsIndex(selected, exclude=["*.md"]).doc_paths == []
    selected.write_text("x" * (1024 * 1024 + 1))
    assert DocsIndex(selected).doc_paths == []


def test_single_file_root_does_not_expand_if_replaced_by_directory_or_symlink(tmp_path):
    selected = tmp_path / "guide.md"
    selected.write_text("selectedneedle")
    index = DocsIndex(selected)
    selected.unlink()
    selected.mkdir()
    (selected / "nested.md").write_text("otherneedle")
    assert index.search("otherneedle") == []
    (selected / "nested.md").unlink()
    selected.rmdir()
    sibling = tmp_path / "sibling.md"
    sibling.write_text("otherneedle")
    selected.symlink_to(sibling)
    assert index.search("otherneedle") == []
    with pytest.raises(DocsError):
        index.read("guide.md")


@pytest.mark.parametrize("name, message", [("missing.md", "does not exist"), ("binary.pdf", "unsupported")])
def test_single_file_root_rejects_missing_or_unsupported_path(tmp_path, name, message):
    path = tmp_path / name
    if name == "binary.pdf":
        path.write_bytes(b"not a documentation file")
    with pytest.raises(DocsError, match=message):
        DocsIndex(path)


def test_min_score_drops_weak_hits_and_keeps_equal_boundary(tmp_path):
    (tmp_path / "strong.md").write_text("# Rotate keys\nRotate keys safely.\n")
    (tmp_path / "weak.md").write_text("# Guide\nManage keys.\n")
    index = DocsIndex(tmp_path)
    baseline = index.search("rotate keys")
    assert [section.path for _, section in baseline] == ["strong.md", "weak.md"]
    threshold = (baseline[0][0] + baseline[1][0]) / 2
    assert [section.path for _, section in index.search("rotate keys", min_score=threshold)] == ["strong.md"]
    assert index.search("rotate keys", min_score=baseline[-1][0]) == baseline
    assert index.search("rotate keys", min_score=None) == baseline
    assert index.search("rotate keys", min_score=baseline[0][0] + 1) == []


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "2", [], {}])
def test_min_score_rejects_invalid_thresholds(tmp_path, value):
    with pytest.raises(DocsError, match="positive finite number"):
        DocsIndex(tmp_path).search("needle", min_score=value)


def test_tokenize_keeps_identifiers_and_parts():
    toks = tokenize("Set max_tokens to v1.2 for the API")
    assert "max_tokens" in toks and "max" in toks and "tokens" in toks
    assert "v1.2" in toks and "the" not in toks


def test_split_sections_breadcrumbs_and_code_fences():
    text = "intro\n# A\none\n## B\ntwo\n```\n# not heading\n```\n# C\nthree\n"
    secs = split_sections("x.md", text)
    assert [s.heading for s in secs] == ["", "A", "A > B", "C"]
    assert "# not heading" in secs[2].text
    assert secs[2].start_line == 4 and secs[2].end_line == 8


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_search_skips_front_matter_and_keeps_source_lines(tmp_path, encoding):
    text = "---\nslug: private-metadata\n# yaml comment\n---\nIntro text.\n# Install\nRun setup.\n"
    (tmp_path / "guide.md").write_text(text, encoding=encoding)
    idx = DocsIndex(tmp_path)

    assert idx.search("private-metadata") == []
    intro = idx.search("intro")[0][1]
    assert (intro.heading, intro.start_line, intro.end_line, intro.text) == ("", 5, 5, "Intro text.")
    install = idx.search("setup")[0][1]
    assert (install.heading, install.start_line, install.end_line) == ("Install", 6, 7)
    assert idx.read("guide.md", "Install") == "# Install\nRun setup."


@pytest.mark.parametrize("text", [
    "---\nKeep this unclosed block.",
    "Intro\n---\nKeep this between horizontal rules.\n---",
])
def test_unpaired_or_nonleading_delimiters_remain_content(text):
    section, = split_sections("guide.md", text)
    assert section.text == text
    assert section.start_line == 1


def test_split_rst_sections_breadcrumbs_and_line_numbers():
    path = "timetable.rst"
    text = (EXAMPLES / path).read_text(encoding="utf-8")
    secs = split_sections(path, text)
    assert [(s.heading, s.start_line, s.end_line) for s in secs] == [
        ("Timetable", 1, 5),
        ("Timetable > Weekdays", 6, 10),
        ("Timetable > Weekdays > Express services", 11, 15),
        ("Timetable > Weekends", 16, 20),
        ("Fares", 21, 24),
    ]
    assert secs[2].text == "The dawn express skips the junction."


def test_split_rst_ignores_non_headings():
    text = (
        "Introductory text.\n\n"
        "# Plain text\n\n"
        "Long title\n----\n\n"
        "An example::\n\n"
        "    Indented title\n    ^^^^^^^^^^^^^^\n\n"
        "-----\n\n"
        "Mixed\n=~=~=\n\n"
        "Title\n======   \n\n"
        "Child\n-----"
    )
    secs = split_sections("doc.RST", text)
    assert [(s.heading, s.start_line, s.end_line) for s in secs] == [
        ("", 1, 17),
        ("Title", 18, 20),
        ("Title > Child", 21, 22),
    ]
    assert secs[0].text == "\n".join(text.splitlines()[:17]).strip()
    assert secs[-1].text == ""


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("doc.md", ["Title", "Markdown"]),
        ("doc.txt", ["", "Markdown"]),
    ],
)
def test_setext_headings_are_limited_to_markdown_extensions(path, expected):
    text = "Title\n=====\n\n# Markdown\nContent"
    secs = split_sections(path, text)

    assert [s.heading for s in secs] == expected

    if path == "doc.txt":
        assert secs[0].text == "Title\n====="

def test_iter_docs_filters(tmp_path):
    (tmp_path / "a.md").write_text("# A")
    (tmp_path / "b.py").write_text("x")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "c.md").write_text("x")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "d.md").write_text("x")
    (tmp_path / "e.rst").write_text("x")
    (tmp_path / "pkg.egg-info").mkdir()
    (tmp_path / "pkg.egg-info" / "SOURCES.txt").write_text("x")
    assert iter_docs(tmp_path) == ["a.md", "e.rst"]
    assert iter_docs(tmp_path, exclude=["e.*"]) == ["a.md"]


def test_search_ranks_the_right_section():
    idx = DocsIndex(EXAMPLES)
    top = idx.search("how do I rotate api keys")[0][1]
    assert top.path == "guides/authentication.md" and top.heading == "Authentication > Rotating keys"
    assert idx.search("429 retry")[0][1].path == "guides/rate-limits.md"
    assert idx.search("ACME_TIMEOUT")[0][1].heading == "Acme Widgets docs > Configuration"


def test_search_prefers_heading_match_over_body_mentions(tmp_path):
    (tmp_path / "a-overview.md").write_text(
        "# Account overview\n"
        "Rotate access keys during maintenance. Operators can rotate access keys "
        "after a staff change or when a service moves across environments.\n",
        encoding="utf-8",
    )
    (tmp_path / "z-guide.md").write_text(
        "# Rotate access keys\n"
        "Create a replacement credential before revoking the old one.\n",
        encoding="utf-8",
    )

    results = DocsIndex(tmp_path).search("rotate access keys")

    assert [(section.path, section.heading) for _, section in results] == [
        ("z-guide.md", "Rotate access keys"),
        ("a-overview.md", "Account overview"),
    ]


def test_search_path_glob_and_no_match():
    idx = DocsIndex(EXAMPLES)
    assert all(s.path.startswith("guides/") for _, s in idx.search("api", 10, "guides/*"))
    assert idx.search("zzzz-nothing") == []
    assert idx.search("the and of") == []  # only stopwords


def test_index_refreshes_on_change(tmp_path):
    doc = tmp_path / "a.md"
    doc.write_text("# A\napples\n")
    idx = DocsIndex(tmp_path)
    assert idx.search("bananas") == []
    doc.write_text("# A\nbananas\n")
    os.utime(doc, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    assert idx.search("bananas")
    (tmp_path / "b.md").write_text("# B\ncherries\n")
    assert idx.search("cherries")[0][1].path == "b.md"
    assert idx.refresh() is False


def test_read_whole_doc_and_section():
    idx = DocsIndex(EXAMPLES)
    assert idx.read("guides/rate-limits.md").startswith("# Rate limits")
    sec = idx.read("guides/authentication.md", "OAuth")
    assert sec.startswith("## OAuth") and "Rotate" not in sec
    assert idx.read("guides/authentication.md", "Authentication > API keys").startswith("## API keys")


def test_read_errors():
    idx = DocsIndex(EXAMPLES)
    with pytest.raises(DocsError):
        idx.read("../../etc/passwd")
    with pytest.raises(DocsError):
        idx.read("missing.md")
    with pytest.raises(DocsError):
        idx.read("README.md", "No Such Heading")


def test_symlink_outside_root_is_not_readable(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.md").write_text("# secret")
    (tmp_path / "link").symlink_to(outside)
    idx = DocsIndex(tmp_path)
    with pytest.raises(DocsError):
        idx.read("link/secret.md")


def test_bad_root():
    with pytest.raises(DocsError):
        DocsIndex(Path("/definitely/not/here"))


def test_snippet_centers_on_term():
    sec = split_sections("x.md", "# T\n" + "filler " * 100 + "needle here")[0]
    assert "needle" in snippet(sec, "needle")


def test_split_markdown_setext_headings_and_breadcrumbs():
    text = (
        "Intro\n"
        "# A\n"
        "body A\n"
        "B\n"
        "---\n"
        "body B\n"
        "C\n"
        "===\n"
        "body C\n"
    )

    secs = split_sections("x.md", text)

    assert [s.heading for s in secs] == ["", "A", "A > B", "C"]
    assert [(s.start_line, s.end_line) for s in secs] == [
        (1, 1),
        (2, 3),
        (4, 6),
        (7, 9),
    ]


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_split_markdown_ignores_setext_inside_code_fences(fence):
    text = (
        f"{fence}\n"
        "Fake heading\n"
        "============\n"
        f"{fence}\n"
        "Real heading\n"
        "============\n"
        "Content\n"
    )

    secs = split_sections("x.md", text)

    assert [s.heading for s in secs] == ["", "Real heading"]
    assert "Fake heading" in secs[0].text


def test_split_markdown_ignores_horizontal_rule():
    text = "Intro\n\n---\n\nAfter the rule\n"

    secs = split_sections("x.md", text)

    assert [s.heading for s in secs] == [""]
    assert secs[0].text == text.strip()


@pytest.mark.parametrize("path", ["doc.md", "doc.mdx", "doc.markdown"])
def test_setext_headings_supported_in_markdown_extensions(path):
    text = "Title\n=====\nContent"

    secs = split_sections(path, text)

    assert [s.heading for s in secs] == ["Title"]
    assert secs[0].start_line == 1
    assert secs[0].text == "Content"


def test_atx_heading_does_not_consume_following_horizontal_rule():
    text = "# Heading\n---\nContent"

    secs = split_sections("doc.md", text)

    assert [s.heading for s in secs] == ["Heading"]
    assert secs[0].text == "---\nContent"


def test_search_strips_single_line_html_comment(tmp_path):
    text = (
        "# Guide\n"
        "Intro text.\n"
        "<!-- secret-phrase hidden note -->\n"
        "Visible words here.\n"
    )
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)

    assert idx.search("secret-phrase") == []
    assert idx.search("visible")[0][1].heading == "Guide"
    sec = idx.search("intro")[0][1]
    assert (sec.heading, sec.start_line, sec.end_line) == ("Guide", 1, 4)
    assert "secret-phrase" not in sec.text


def test_search_strips_multiline_html_comment_keeps_line_numbers(tmp_path):
    text = (
        "# Guide\n"
        "<!--\n"
        "multi-line-secret hidden note\n"
        "-->\n"
        "Visible text.\n"
        "More text.\n"
    )
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)

    assert idx.search("multi-line-secret") == []
    sec = idx.search("visible")[0][1]
    assert (sec.heading, sec.start_line, sec.end_line) == ("Guide", 1, 6)
    assert "multi-line-secret" not in sec.text


def test_search_omits_fenced_comment_but_preserves_section_and_read(tmp_path):
    text = (
        "# Guide\n"
        "```\n"
        "<!-- fence-secret -->\n"
        "```\n"
        "Visible text.\n"
    )
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)

    assert idx.search("fence-secret") == []
    sec = idx.search("visible")[0][1]
    assert "fence-secret" in sec.text
    assert idx.read("guide.md") == text


@pytest.mark.parametrize("fence", ["```python", "~~~python", "````python", "~~~~python"])
def test_code_only_terms_do_not_outrank_prose_and_read_is_unchanged(tmp_path, fence):
    closing = fence.removesuffix("python")
    text = f"# Example\nVisible context.\n{fence}\n" + "needle " * 100 + f"\n{closing}\n"
    (tmp_path / "example.md").write_text(text)
    (tmp_path / "answer.md").write_text("# Answer\nThe needle setting controls retries.\n")
    idx = DocsIndex(tmp_path)

    assert [sec.path for _, sec in idx.search("needle")] == ["answer.md"]
    section = next(sec for sec in idx.sections if sec.path == "example.md")
    assert "needle " * 100 in section.text
    assert section.tf["needle"] == 0
    assert section.tf["python"] == 0
    assert idx.read("example.md") == text
    assert idx.read("example.md", "Example") == text.rstrip("\n")
    assert (section.start_line, section.end_line) == (1, 5)


@pytest.mark.parametrize("opening,inner", [("````", "```"), ("```", "~~~"), ("~~~", "```")])
def test_shorter_or_other_fences_do_not_end_a_code_block(tmp_path, opening, inner):
    text = f"# Guide\n{opening}\n{inner}\n# bogusneedle\ncodeword\n{opening}\nProseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("bogusneedle") == []
    assert idx.search("codeword") == []
    assert idx.search("proseword")[0][1].heading == "Guide"
    assert idx.read("guide.md", "Guide") == text.rstrip("\n")


def test_unclosed_fence_hides_remaining_tokens_but_not_read_content(tmp_path):
    text = "# Guide\nProseword\n```text\nhiddenword\n# Not a heading\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenword") == []
    assert idx.search("proseword")[0][1].heading == "Guide"
    assert idx.read("guide.md") == text


def test_longer_closer_ends_the_fence_but_trailing_text_does_not(tmp_path):
    text = "# Guide\n```python\n``` not a closer\nhiddenword\n````  \nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenword") == []
    assert idx.search("proseword")[0][1].heading == "Guide"


def test_unfenced_indented_code_is_still_searchable(tmp_path):
    (tmp_path / "guide.md").write_text("# Guide\n\n    indentedword\n")
    assert DocsIndex(tmp_path).search("indentedword")[0][1].heading == "Guide"


def test_section_trimming_does_not_turn_indented_backticks_into_a_fence(tmp_path):
    text = "# Guide\n\n    ```\n    indentedneedle\n    ```\n\nVisible proseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("indentedneedle")[0][1].heading == "Guide"
    assert idx.search("proseword")[0][1].heading == "Guide"
    assert idx.read("guide.md") == text


def test_image_alt_expansion_does_not_create_a_scoring_fence(tmp_path):
    (tmp_path / "guide.md").write_text("# Guide\n![~~~ diagramword](diagram.png)\nVisible proseword\n")
    idx = DocsIndex(tmp_path)
    assert idx.search("diagramword")[0][1].heading == "Guide"
    assert idx.search("proseword")[0][1].heading == "Guide"


@pytest.mark.parametrize("marker", ["~", "`"])
def test_rst_adornments_do_not_mask_section_prose(tmp_path, marker):
    text = f"Guide\n{marker * 5}\nFirstneedle text.\n\nSecond\n{marker * 6}\nSecondneedle text.\n"
    (tmp_path / "guide.rst").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("firstneedle")[0][1].heading == "Guide"
    assert idx.search("secondneedle")[0][1].heading == "Second"
    assert idx.read("guide.rst") == text


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_front_matter_fences_cannot_hide_document_body(tmp_path, fence):
    text = f"---\nexample: |\n  {fence}\n---\n# Guide\nVisible needle\n<!-- hiddenword -->\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("needle")[0][1].heading == "Guide"
    assert idx.search("hiddenword") == []
    assert idx.search("example") == []
    assert idx.read("guide.md") == text


@pytest.mark.parametrize("fence", ["~~~", "```"])
def test_comment_removal_cannot_manufacture_a_source_fence(tmp_path, fence):
    text = f"# Guide\n<!-- note -->{fence}\n\nVisible needle\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("needle")[0][1].heading == "Guide"
    assert idx.read("guide.md") == text


def test_rst_different_adornment_lengths_do_not_expose_comments(tmp_path):
    text = "Overview\n~~~~~~~~\nVisible firstword\n\nShort\n~~~~~\n<!-- hiddenneedle -->\nVisible secondword\n"
    (tmp_path / "guide.rst").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("firstword")[0][1].heading == "Overview"
    assert idx.search("secondword")[0][1].heading == "Short"
    assert idx.read("guide.rst") == text


@pytest.mark.parametrize("marker", ["-", "+", "*", "1.", "12)"])
@pytest.mark.parametrize("extra_indent", [0, 1, 2, 3])
def test_list_fence_indentation_is_relative_to_item(tmp_path, marker, extra_indent):
    indent = " " * (len(marker) + 1)
    text = (f"# Guide\n{marker} Example:\n{indent}```python\n{indent}hiddenneedle\n"
            f"{indent}{' ' * extra_indent}```\nOutside proseword\n\n# Later\nlaterword\n")
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Guide"
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.read("guide.md", "Later") == "# Later\nlaterword"


def test_nested_list_inline_fence_uses_the_nested_content_indent(tmp_path):
    text = "# Guide\n- Outer:\n\n  10. ~~~\n      hiddenneedle\n         ~~~\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_unclosed_list_fence_ends_when_its_container_ends(tmp_path):
    text = "# Guide\n- Example:\n  ```\n  hiddenneedle\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_thematic_break_is_not_a_list_container_for_indented_literals(tmp_path):
    text = "# Guide\n- - -\n\n    ```\n    indentedneedle\n    ```\n\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("indentedneedle")
    assert idx.search("proseword")


def test_empty_list_marker_and_tab_indentation_keep_later_prose(tmp_path):
    text = "# Guide\n-\n\t```\n\thiddenneedle\n\t```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_extra_list_marker_padding_remains_indented_code(tmp_path):
    text = "# Guide\n-     ```\n      indentedneedle\n      ```\n\nOutside proseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("indentedneedle")
    assert idx.search("proseword")


@pytest.mark.parametrize("marker", ["-", "1.", "12)"])
def test_lazy_list_paragraph_retains_fence_container(tmp_path, marker):
    indent = " " * (len(marker) + 1)
    text = (f"# Guide\n{marker} Example\ncontinued text\n{indent}```\n"
            f"{indent}hiddenneedle\n{indent}  ```\n# Later\nproseword\n")
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


@pytest.mark.parametrize("marker", ["2.", "0)", "003."])
def test_non_one_ordered_marker_does_not_interrupt_root_paragraph(tmp_path, marker):
    text = f"# Guide\nIntro paragraph\n{marker} Not a list\n   ```\nhiddenneedle\n```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


@pytest.mark.parametrize("prefix", ["Intro\n1. Example", "Intro\n\n2. Example", "1. First\n2. Example"])
def test_valid_ordered_list_starts_and_siblings_still_open_containers(tmp_path, prefix):
    text = f"# Guide\n{prefix}\n   ```\n   hiddenneedle\n     ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


@pytest.mark.parametrize("prefix", ["- Outer\n  - Inner\ncontinued text"])
def test_lazy_continuations_keep_the_existing_list_kind_and_depth(tmp_path, prefix):
    width = 4 if "Inner" in prefix else 2
    indent = " " * width
    text = f"# Guide\n{prefix}\n{indent}```\n{indent}hiddenneedle\n{indent}  ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_blank_line_ends_lazy_paragraph_continuation(tmp_path):
    text = "# Guide\n- Example\n\ncontinued text\n  ```\nhiddenneedle\n```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_fenced_image_markup_is_preserved_without_contributing_tokens(tmp_path):
    text = "# Guide\nVisible context.\n```markdown\n![hiddenalt](hiddenpath.png)\n```\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenalt hiddenpath") == []
    assert "![hiddenalt](hiddenpath.png)" in idx.search("visible")[0][1].text


def test_split_sections_strips_inline_html_comment():
    text = "# T\nIntro <!-- hidden-phrase --> tail.\nNext line.\n"

    secs = split_sections("x.md", text)

    assert len(secs) == 1
    assert secs[0].heading == "T"
    assert secs[0].text == "Intro  tail.\nNext line."
    assert (secs[0].start_line, secs[0].end_line) == (1, 3)


def test_search_matches_image_alt_text_and_title(tmp_path):
    (tmp_path / "guide.md").write_text(
        "# Setup\n"
        "General setup notes.\n"
        '![Rotate access keys](images/credential-rotation.png "Key rotation diagram")\n',
        encoding="utf-8",
    )
    idx = DocsIndex(tmp_path)

    hit = idx.search("rotate access keys")[0][1]
    assert hit.heading == "Setup"
    assert "Rotate access keys" in hit.text
    assert "Key rotation diagram" in idx.search("rotation diagram")[0][1].text
    assert "rotate" in snippet(hit, "rotate access keys").lower()
    assert idx.search("credential") == []  # the image path itself is not indexed


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_search_ignores_image_alt_text_inside_code_fence(tmp_path, fence):
    (tmp_path / "guide.md").write_text(
        "# Setup\n"
        f"{fence}\n"
        "![Rotate access keys](images/rotate.png)\n"
        f"{fence}\n",
        encoding="utf-8",
    )
    assert DocsIndex(tmp_path).search("rotate access keys") == []


def test_search_image_alt_text_keeps_line_numbers(tmp_path):
    text = (
        "# Setup\n"
        "General setup notes.\n"
        "\n"
        "![Rotate access keys](images/rotate.png)\n"
        "More notes.\n"
    )
    (tmp_path / "guide.md").write_text(text, encoding="utf-8")
    idx = DocsIndex(tmp_path)

    hit = idx.search("rotate access keys")[0][1]
    assert (hit.heading, hit.start_line, hit.end_line) == ("Setup", 1, 5)
    assert "Rotate access keys" in hit.text
    assert "![" not in hit.text
    assert idx.read("guide.md") == text  # the source file is unchanged


def test_split_sections_expands_image_alt_text():
    text = (
        "# Guide\n"
        "![Architecture overview](diagrams/arch.png 'System layout')\n"
        "![Logo][logo]\n"
        "![](images/blank.png)\n"
    )
    sec, = split_sections("x.md", text)

    assert sec.text == "Architecture overview System layout\nLogo"
    assert "![" not in sec.text
    assert sec.start_line == 1 and sec.end_line == 4



def test_indented_code_does_not_prevent_following_ordered_list(tmp_path):
    text = "# Guide\n\n    literal text\n2. Example\n   ```\n   hiddenneedle\n     ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


@pytest.mark.parametrize("padding", [1, 2, 3, 4, 5])
def test_empty_list_trailing_spaces_do_not_change_content_indent(tmp_path, padding):
    text = "# Guide\n-" + " " * padding + "\n  ```\n  hiddenneedle\n    ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


@pytest.mark.parametrize("prefix", ["  - First", "- First", "1) First", "  1. First"])
def test_non_one_ordered_list_can_follow_another_list_kind(tmp_path, prefix):
    text = f"# Guide\n{prefix}\n2. Example\n   ```\n   hiddenneedle\n     ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


def test_deep_inline_list_avoids_rescanning_and_copying_suffixes(monkeypatch):
    import docs_search.index as index
    source = "- " * 8000 + "payload ---"
    thematic = index._THEMATIC_BREAK
    markers = index._LIST_ITEM
    scanned = []
    inputs = []

    class ThematicProbe:
        def fullmatch(self, text, pos=0):
            scanned.append(len(text) - pos)
            return thematic.fullmatch(text, pos)

    class MarkerProbe:
        def match(self, text, pos=0):
            inputs.append(text)
            return markers.match(text, pos)

    monkeypatch.setattr(index, "_THEMATIC_BREAK", ThematicProbe())
    monkeypatch.setattr(index, "_LIST_ITEM", MarkerProbe())
    containers = []
    content, ended, _ = index._container_content(source, containers, False)
    assert content == "payload ---"
    assert not ended and len(containers) == 8000
    assert sum(scanned) <= len(source) * 2
    assert all(text is inputs[0] for text in inputs)


@pytest.mark.parametrize("marker", ["- ", "> "])
@pytest.mark.parametrize("continuation", ["x", ""])
def test_lazy_continuations_do_not_walk_or_copy_the_whole_list_stack(marker, continuation):
    import docs_search.index as index

    class CountingStack(list):
        visited = 0

        def __iter__(self):
            for value in super().__iter__():
                self.visited += 1
                yield value

        def __reversed__(self):
            for value in super().__reversed__():
                self.visited += 1
                yield value

        def __getitem__(self, key):
            self.visited += 1
            return super().__getitem__(key)

    containers = CountingStack()
    index._container_content(marker * 8000 + "item", containers, False)
    containers.visited = 0
    for _ in range(8000):
        content, _, _ = index._container_content(continuation, containers, True)
        assert content == continuation
    assert len(containers) == (0 if marker == "> " and not continuation else 8000)
    assert containers.visited < 8000 * 40


@pytest.mark.parametrize(("opening", "closing"), [
    ("<pre/>", "\n"), ("<script/>", "\n"),
    ("<style/>", "\n"), ("<textarea/>", "\n"),
    ("<pre>", "</pre>"), ("<script>", "</script>"),
    ("<style>", "</style>"), ("<textarea>", "</textarea>"),
    ('<PRE class="sample">', "</STYLE>"),
    ("<?example", "?>"), ("<!DOCTYPE", ">"), ("<![CDATA[", "]]>"),
    ("<div>", "</div>\n"), ("</table>", "\n"),
    ('<widget data-note="a > b" disabled>', "</widget>\n"),
    ("<widget a=example b='value' />", "\n"), ("</widget>", "\n"),
])
def test_raw_html_delimiters_do_not_hide_following_prose(tmp_path, opening, closing):
    text = f"# Guide\n{opening}\n```python\nrawneedle\n{closing}\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.search("rawneedle")  # Raw HTML remains searchable; it is not a Markdown fence.
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.read("guide.md", "Later") == "# Later\nproseword"
    assert idx.read("guide.md") == text


@pytest.mark.parametrize("prefix", [
    "Intro paragraph\n<widget>", "Intro paragraph\n<pre/>",
    "Intro paragraph\n<script/>", "Intro paragraph\n<style/>",
    "Intro paragraph\n<textarea/>",
    '<widget broken="unterminated>',
    "<prelude> inline text", "    <pre>",
])
def test_inline_or_invalid_html_does_not_suppress_real_fences(tmp_path, prefix):
    text = f"# Guide\n{prefix}\n```python\nhiddenneedle\n```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_html_tags_inside_markdown_fences_do_not_leak_html_state(tmp_path):
    text = "# Guide\n```html\n<pre>\nhiddenneedle\n```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


def test_list_contained_raw_html_ends_with_its_list_item(tmp_path):
    text = "# Guide\n- <pre>\n  ```\n  rawneedle\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("rawneedle")
    assert idx.search("proseword")[0][1].heading == "Later"


def test_real_fence_after_one_line_raw_html_is_still_excluded(tmp_path):
    text = "# Guide\n<pre></textarea>\n```python\nhiddenneedle\n```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"


def test_new_list_item_html_does_not_inherit_previous_paragraph_state(tmp_path):
    text = "# Guide\n- First\n- <widget>\n  ```\n  rawneedle\n\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("rawneedle")
    assert idx.search("proseword")[0][1].heading == "Later"


@pytest.mark.parametrize("prefix", ["> ", ">> ", "> > ", "   > ", "   >   > "])
@pytest.mark.parametrize("fence", ["```python", "~~~python"])
def test_blockquoted_fences_exclude_code_and_keep_read_output(tmp_path, prefix, fence):
    closing = fence[:3]
    text = f"# Guide\nContext word.\n{prefix}{fence}\n{prefix}hiddenneedle\n{prefix}{closing}\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle python") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert f"{prefix}hiddenneedle" in idx.search("context")[0][1].text
    assert idx.read("guide.md") == text
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


@pytest.mark.parametrize(("opener", "body", "closer"), [
    ("> - ```python", ">   hiddenneedle", ">     ```"),
    ("- > ```python", "  > hiddenneedle", "  > ```"),
    ("- > - > ```python", "  >   > hiddenneedle", "  >   > ```"),
    ("> 1. > ```python", ">    > hiddenneedle", ">    > ```"),
    ("  > ```python", "> hiddenneedle", "   > ```"),
])
def test_mixed_list_and_quote_containers_keep_fences(tmp_path, opener, body, closer):
    text = f"# Guide\n{opener}\n{body}\n{closer}\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle python") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.read("guide.md") == text


def test_unclosed_quote_fence_ends_when_quote_container_ends(tmp_path):
    text = "# Guide\n> ```python\n> hiddenneedle\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.list_docs() == {"guide.md": ["Guide", "Later"]}
    assert idx.search("proseword")[0][1].heading == "Later"


def test_leaving_inner_quote_does_not_hide_outer_quote_prose(tmp_path):
    text = "# Guide\n> > ```python\n> > hiddenneedle\n> outerword\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("outerword")
    assert idx.search("proseword")[0][1].heading == "Later"


def test_quote_indented_code_is_not_a_fenced_block(tmp_path):
    text = "# Guide\n>     ```\n>     literalneedle\n>     ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("literalneedle")
    assert idx.search("proseword")[0][1].heading == "Later"


def test_quoted_raw_html_keeps_literal_delimiters_and_following_prose(tmp_path):
    text = "# Guide\n> <pre>\n> ```\n> rawneedle\n> </pre>\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("rawneedle")
    assert idx.search("proseword")[0][1].heading == "Later"


def test_quoted_example_does_not_outrank_a_prose_match(tmp_path):
    (tmp_path / "quoted.md").write_text("# Example\nContext.\n> ```python\n> " + "needle " * 100 + "\n> ```\n")
    (tmp_path / "prose.md").write_text("# Explanation\nThe needle is documented here.\n")
    idx = DocsIndex(tmp_path)
    hits = idx.search("needle")
    assert [section.path for _, section in hits] == ["prose.md"]
    assert idx.search("python") == []


@pytest.mark.parametrize('blank', ['>', '> ', '>  ', '>\t'])
@pytest.mark.parametrize('fence', ['~~~', '```'])
def test_blank_quoted_list_lines_preserve_fences(tmp_path, blank, fence):
    text = f'# Guide\n> - {fence}python\n>   hiddenbefore\n{blank}\n>   hiddenafter\n>   {fence}\n>   visibleprose\n'
    (tmp_path / 'guide.md').write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search('hiddenbefore hiddenafter python') == []
    assert idx.search('visibleprose')
    assert idx.read('guide.md') == text


def test_blank_quoted_list_line_still_ends_missing_inner_quote(tmp_path):
    text = '# Guide\n> - > ~~~python\n>   > hiddenneedle\n>\n>   visibleprose\n'
    (tmp_path / 'guide.md').write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search('hiddenneedle') == []
    assert idx.search('visibleprose')


def test_blank_quoted_lines_do_not_walk_deep_list_suffix():
    import docs_search.index as index

    class CountingStack(list):
        visited = 0

        def __iter__(self):
            for value in super().__iter__():
                self.visited += 1
                yield value

    containers = CountingStack()
    index._container_content('> ' + '- ' * 8000 + '~~~', containers, False)
    containers.visited = 0
    for _ in range(8000):
        content, ended, _ = index._container_content('>', containers, False, literal=True)
        assert content == '' and not ended
    assert len(containers) == 8001
    assert containers.visited < 8000 * 4


@pytest.mark.parametrize('marker', ['10.', '2)', '-'])
def test_new_root_list_ends_a_lazy_blockquote_before_a_fence(tmp_path, marker):
    indent = ' ' * (len(marker) + 1)
    text = f'# Guide\n> Quoted paragraph\n{marker} Step\n{indent}```python\n{indent}hiddenneedle\n{indent}```\n{indent}visibleprose\n'
    (tmp_path / 'guide.md').write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search('hiddenneedle python') == []
    assert idx.search('visibleprose')
    assert idx.read('guide.md') == text


@pytest.mark.parametrize('marker', ['-', '1.'])
def test_empty_quoted_item_ends_at_blank_so_indented_code_stays_searchable(tmp_path, marker):
    text = f'# Guide\n> {marker}\n>\n>     ~~~\n>     literalneedle\n>     ~~~\n'
    (tmp_path / 'guide.md').write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search('literalneedle')
    assert idx.read('guide.md') == text


def test_empty_root_item_ends_at_blank_before_indented_code(tmp_path):
    text = '# Guide\n-\n\n    ~~~\n    literalneedle\n    ~~~\n'
    (tmp_path / 'guide.md').write_text(text)
    assert DocsIndex(tmp_path).search('literalneedle')


def test_empty_quoted_item_that_acquires_content_survives_later_blank(tmp_path):
    text = '# Guide\n> -\n>   paragraph\n>\n>   ~~~python\n>   hiddenneedle\n>   ~~~\n>   visibleprose\n'
    (tmp_path / 'guide.md').write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search('hiddenneedle python') == []
    assert idx.search('visibleprose')


@pytest.mark.parametrize("prefix, opener, closer", [
    ("===\n2. Not a list", "   ", ""),
    ("Title\n===\n2. Example", "   ", "     "),
    ("[ref]: /url\n2. Example", "   ", "     "),
    ('[ref]: <a b> "Title"\n2. Example', "   ", "     "),
    ("Intro\n[ref]: /url\n2. Not a list", "   ", ""),
    ("- <!-- note\n-->", "  ", ""),
    ("- <!-- note\n  -->", "  ", "    "),
    ("- Item <!-- note\nunindented\n  -->", "    ", "    "),
    ("- Item <!-- note\nunindented\n  -->", "  ", "    "),
    ("[ref]: /url(unclosed\n2. Not a list", "   ", ""),
    ("[ref]: /url)(\n2. Not a list", "   ", ""),
    ("[ref]: /url(a(b))\n2. Example", "   ", "     "),
    ("[ref]: /url\\(\n2. Example", "   ", "     "),
    ("[ref]: /url\\\\(\n2. Not a list", "   ", ""),
])
def test_fence_context_after_block_boundaries(tmp_path, prefix, opener, closer):
    _assert_fence_context(tmp_path, prefix, opener, closer)


def _assert_fence_context(tmp_path, prefix, opener, closer):
    text = f"# Guide\n{prefix}\n{opener}```\n{opener}hiddenneedle\n{closer}```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword")[0][1].heading == "Later"
    assert idx.read("guide.md", "Later") == "# Later\nproseword"


@pytest.mark.parametrize("line, definition", [
    (r"[ref\]: /url", False),
    (r"[ref\\]: /url", True),
    (r"[a\]b]: /url", True),
    (r"[ref]: <url\>", False),
    (r"[ref]: <url\>>", True),
    (r'[ref]: /url "Title\"', False),
    (r'[ref]: /url "Title\"" ', True),
    (r"[ref]: /url 'Title\'", False),
    (r"[ref]: /url (Title\)", False),
    (r"[ref]: /url (Title\))", True),
    (r"[ref]: /url\ ", True),
])
def test_reference_delimiters_and_fence_context(tmp_path, line, definition):
    closer = "     " if definition else ""
    _assert_fence_context(tmp_path, line + "\n2. Item", "   ", closer)


@pytest.mark.parametrize("indent", [0, 3, 4, 5])
def test_quoted_list_comment_indentation_boundary(tmp_path, indent):
    prefix = "> - Item\n>   " + " " * indent + "<!-- note\n> lazy\n>   -->"
    opener = ">     " if indent >= 4 else ">   "
    closer = ">     " if indent >= 4 else "> "
    _assert_fence_context(tmp_path, prefix, opener, closer)


@pytest.mark.parametrize("line", ["=", "===", " === ", "--", "> ==="])
def test_lazy_underlines_in_inline_comments_preserve_list_context(tmp_path, line):
    quote = "> " if line.startswith(">") else ""
    prefix = f"{quote}- Item <!-- note\n{line}\n{quote}  -->"
    _assert_fence_context(tmp_path, prefix, quote + "  ", quote + "    ")


@pytest.mark.parametrize("line", ["---", "# Heading"])
def test_interrupting_comment_lines_still_end_list_context(tmp_path, line):
    _assert_fence_context(tmp_path, f"- Item <!-- note\n{line}\n  -->", "  ", "")


@pytest.mark.parametrize("other", ["- Other", "1. Other", "- Other\n- More"])
def test_comment_sibling_allows_lazy_closing_line(tmp_path, other):
    indent = "   " if other.startswith("1.") else "  "
    _assert_fence_context(tmp_path, f"- <!-- note\n{other}\n-->", indent, indent + "  ")


@pytest.mark.parametrize("other", ["- # Heading", "- ---", "- ", "- [ref]: /url", "- Other\n"])
def test_nonparagraph_sibling_cannot_keep_lazy_closing_line(tmp_path, other):
    _assert_fence_context(tmp_path, f"- <!-- note\n{other}\n-->", "  ", "")


@pytest.mark.parametrize("opener", ["  ", "    "])
@pytest.mark.parametrize("quote", ["", "> "])
def test_new_paragraph_in_inline_comment_keeps_lazy_list_context(tmp_path, opener, quote):
    prefix = "\n".join(quote + line for line in ["- Item <!-- note", "", "  continued", "lazy", "  -->"])
    _assert_fence_context(tmp_path, prefix, quote + opener, quote + "    ")


@pytest.mark.parametrize("line", ["  # Heading", "      indented code", "  ---", "  [ref]: /url"])
def test_nonparagraph_after_blank_comment_line_drops_lazy_list_context(tmp_path, line):
    prefix = f"- Item <!-- note\n\n{line}\nlazy\n  -->"
    _assert_fence_context(tmp_path, prefix, "  ", "")


@pytest.mark.parametrize("quote", ["", "> "])
@pytest.mark.parametrize("middle", ["", "  hidden prose\n", "\n  more prose\n"])
def test_standalone_comment_does_not_start_lazy_paragraph(tmp_path, quote, middle):
    lines = f"- <!-- note\n{middle}  -->\nordinary paragraph"
    prefix = "\n".join(quote + line for line in lines.splitlines())
    _assert_fence_context(tmp_path, prefix, quote + "   ", quote)


@pytest.mark.parametrize("line", [
    "continued", "   continued", "# Heading", "    indented code", "[ref]: /url",
])
def test_inline_comment_resumes_root_prose_after_blank(tmp_path, line):
    prefix = f"Intro <!-- note\n\n{line}\n-->\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("line", ["# Heading", "    indented code", "[ref]: /url"])
def test_inline_closer_prevents_list_indented_fence_close(tmp_path, line):
    # The closing marker starts prose, so 2. cannot interrupt it with a list.
    # Five spaces are too many to close a root fence.
    prefix = f"Intro <!-- note\n\n{line}\n-->\n2. Not a list"
    text = f"# Guide\n{prefix}\n   ```\n   hiddenneedle\n     ```\n# Later\nproseword\n"
    (tmp_path / "guide.md").write_text(text)
    idx = DocsIndex(tmp_path)
    assert idx.search("hiddenneedle") == []
    assert idx.search("proseword") == []


@pytest.mark.parametrize("first", [
    "<!-- first --> <!-- second",
    "<!-- first --><!-- second",
    "   <!-- first --> <!-- second --> <!-- third",
    "<!-- first\n--> <!-- second",
    "Intro <!-- first --> <!-- second",
])
def test_later_comment_opener_is_inline(tmp_path, first):
    prefix = f"{first}\n--> visible paragraph\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("first", ["<!-- first", "   <!-- first", "<!-- first <!-- second"])
def test_initial_comment_remains_standalone_until_first_close(tmp_path, first):
    prefix = f"{first}\n--> still part of the block\n2. List"
    _assert_fence_context(tmp_path, prefix, "   ", "     ")


@pytest.mark.parametrize("quote", ["", "> "])
@pytest.mark.parametrize("marker", ["- ", "1. "])
@pytest.mark.parametrize("first", ["- <!-- first", "- Intro <!-- first"])
def test_replacement_item_restarts_standalone_comment(tmp_path, first, marker, quote):
    indent = " " * len(marker)
    lines = [first, marker + "<!-- second", indent + "hidden", indent + "-->", "ordinary paragraph"]
    prefix = "\n".join(quote + line for line in lines)
    _assert_fence_context(tmp_path, prefix, quote + "   ", quote)


@pytest.mark.parametrize("marker", ["- ", "1. "])
def test_inline_comment_in_replacement_item_keeps_lazy_prose(tmp_path, marker):
    indent = " " * len(marker)
    prefix = f"- <!-- first\n{marker}Intro <!-- second\n{indent}hidden\n{indent}-->\nordinary paragraph"
    _assert_fence_context(tmp_path, prefix, indent + "  ", indent + "  ")


@pytest.mark.parametrize("opening, end", [("<div>", ""), ("<pre>", "</pre>")])
def test_comment_opened_inside_html_does_not_extend_block(tmp_path, opening, end):
    prefix = f"{opening}\n<!-- note\n{end}\n--> visible paragraph\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("quote", ["", "> "])
@pytest.mark.parametrize("first", ["- <!-- note", "- Intro <!-- note"])
def test_html_in_replacement_item_prevents_lazy_paragraph(tmp_path, first, quote):
    lines = [first, "- <div>", "  hidden", "  -->", "ordinary paragraph"]
    prefix = "\n".join(quote + line for line in lines)
    _assert_fence_context(tmp_path, prefix, quote + "   ", quote)


def test_raw_tag_inside_standalone_comment_does_not_start_html_block(tmp_path):
    _assert_fence_context(tmp_path, "<!-- note\n<pre>\n-->", "", "")


@pytest.mark.parametrize("indent", ["    ", "\t"])
def test_indented_code_comment_does_not_suppress_outdented_prose(tmp_path, indent):
    prefix = f"{indent}<!-- note\n--> visible paragraph\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("quote", ["", "> "])
@pytest.mark.parametrize("marker", ["- ", "1. "])
def test_delayed_comment_opener_in_replacement_item(tmp_path, quote, marker):
    indent = " " * len(marker)
    lines = ["- <!-- first", marker + "Other", indent + "<!-- second",
             indent + "hidden", indent + "-->", "ordinary paragraph"]
    _assert_fence_context(tmp_path, "\n".join(quote + line for line in lines), quote + "   ", quote)


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_unicode_whitespace_is_not_comment_indentation(tmp_path, space):
    prefix = f"{space}<!-- note\n--> visible paragraph\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("label", ["\u00a0", " \u2003\t", "a\u00a0"])
def test_reference_requires_non_whitespace_label(tmp_path, label):
    prefix = f"[{label}]: /url\n2. Item"
    _assert_fence_context(tmp_path, prefix, "   ", "     " if label.strip() else "")


@pytest.mark.parametrize("quote", ["", "> "])
@pytest.mark.parametrize("block", ["# Heading", "---"])
def test_hidden_block_ends_replacement_paragraph(tmp_path, quote, block):
    lines = ["- <!-- note", "- Other", "  " + block, "-->", "ordinary paragraph"]
    prefix = "\n".join(quote + line for line in lines)
    _assert_fence_context(tmp_path, prefix, quote + "   ", quote)


@pytest.mark.parametrize("blank", ["", "  ", "\n"])
def test_inline_close_after_blank_starts_raw_paragraph(tmp_path, blank):
    prefix = f"Intro <!-- note\n{blank}\n-->\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("quote", ["", "> "])
def test_hidden_html_item_cannot_start_lazy_paragraph(tmp_path, quote):
    lines = ["- <!-- note", "- <div>", "  hidden", "  -->", "ordinary paragraph"]
    _assert_fence_context(tmp_path, "\n".join(quote + line for line in lines), quote + "   ", quote)


@pytest.mark.parametrize("marker", ["~~~", "`" * 3])
def test_inline_comment_fence_contains_raw_html(tmp_path, marker):
    prefix = f"Intro <!-- note\n{marker}html\n<pre>\n{marker}\n-->"
    _assert_fence_context(tmp_path, prefix, "", "")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_non_ascii_space_in_reference_destination(tmp_path, space):
    prefix = f"- <!-- note\n- [ref]: /two{space}words\n-->\nordinary paragraph"
    _assert_fence_context(tmp_path, prefix, "   ", "")


def test_unclosed_hidden_fence_stops_at_comment_end(tmp_path):
    _assert_fence_context(tmp_path, "Intro <!-- note\n~~~html\n<pre>\n--> visible", "", "")


@pytest.mark.parametrize("char", [" ", "\t", "\x01", "\x7f"])
def test_bare_reference_rejects_ascii_space_and_control_characters(char):
    from docs_search.index import _is_link_definition

    assert not _is_link_definition(f"[ref]: /two{char}words")


@pytest.mark.parametrize("destination", ["/a>b", "/a<b", ">path"])
def test_bare_reference_with_angle_brackets_ends_list_paragraph(tmp_path, destination):
    prefix = f"- <!-- note\n- [ref]: {destination}\n-->\nordinary paragraph"
    _assert_fence_context(tmp_path, prefix, "   ", "")


def test_unclosed_angle_destination_is_not_a_bare_reference():
    from docs_search.index import _is_link_definition

    assert not _is_link_definition("[ref]: <unfinished")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_unicode_space_keeps_inline_comment_in_list_paragraph(tmp_path, space):
    prefix = f"- Item <!-- note\n{space}\nlazy\n  -->"
    _assert_fence_context(tmp_path, prefix, "    ", "  ")


@pytest.mark.parametrize("suffix", ["===\nlazy\n  -->", "  # Heading\n  -->\nordinary paragraph"])
def test_inline_comment_retains_lazy_list_prose(tmp_path, suffix):
    _assert_fence_context(tmp_path, "- Item <!-- note\n" + suffix, "    ", "  ")


def test_root_inline_closer_after_heading_starts_prose(tmp_path):
    _assert_fence_context(tmp_path, "Intro <!-- note\n# Hidden\n-->\n2. Not a list", "   ", "")


@pytest.mark.parametrize("marker", ["- ", "1. ", "> "])
def test_hidden_container_fence_does_not_start_raw_html(tmp_path, marker):
    indent = marker if marker == "> " else " " * len(marker)
    prefix = f"Intro <!-- note\n{marker}~~~html\n{indent}<pre>\n{indent}~~~\n-->"
    _assert_fence_context(tmp_path, prefix, "", "")


@pytest.mark.parametrize("marker", ["- ", "1. "])
def test_hidden_list_item_before_example_fence(tmp_path, marker):
    indent = " " * len(marker)
    prefix = f"Intro <!-- note\n{marker}Example\n{indent}  ~~~html\n{indent}<pre>\n{indent}~~~\n-->"
    _assert_fence_context(tmp_path, prefix, "", "")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_hidden_equals_with_unicode_space_keeps_lazy_prose(tmp_path, space):
    prefix = f"- Item <!-- note\n  ==={space}\nlazy\n  -->"
    _assert_fence_context(tmp_path, prefix, "    ", "  ")


@pytest.mark.parametrize("blank", [">", "> \t"])
def test_blank_outer_quote_ends_hidden_nested_paragraph(tmp_path, blank):
    prefix = f"Intro <!-- note\n> > Quote\n{blank}\n-->\n2. Not a list"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_unicode_space_keeps_hidden_html_block_open(tmp_path, space):
    prefix = f"- <!-- note\n- <div>\n  {space}\n  -->\nordinary paragraph"
    _assert_fence_context(tmp_path, prefix, "   ", "")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_hidden_hash_with_unicode_space_keeps_lazy_prose(tmp_path, space):
    prefix = f"- Item <!-- note\n#{space}not a heading\nlazy\n  -->"
    _assert_fence_context(tmp_path, prefix, "    ", "  ")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_unicode_space_does_not_close_hidden_fence(tmp_path, space):
    prefix = f"Intro <!-- note\n~~~html\n~~~{space}\n<pre>\n~~~\n-->"
    _assert_fence_context(tmp_path, prefix, "", "")


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"])
def test_unicode_space_before_comment_starts_paragraph(tmp_path, space):
    prefix = f"{space}<!-- note\n2. Not a list\n-->"
    _assert_fence_context(tmp_path, prefix, "   ", "")
