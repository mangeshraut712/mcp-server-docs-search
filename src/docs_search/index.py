"""Section-level BM25 index over Markdown, reStructuredText and plain text.

Docs are split into sections at headings so results point at the exact
part of a page an agent needs, not a whole file.
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from string import punctuation

DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".rst", ".txt")
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".cache", "site-packages"}
MAX_FILE_BYTES = 1024 * 1024
STOPWORDS = frozenset(
    "a an and are as at be but by for from has have how i if in into is it its of on or that the this to was were what when where which who why will with you your".split()
)
_TOKEN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
_TOKEN_CASE = re.compile(_TOKEN.pattern.replace("a-z", "a-zA-Z"))
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST_ITEM = re.compile(r"( {0,3})([-+*]|([0-9]{1,9})[.)])(?:( +)|$)")
_BLOCK_QUOTE = re.compile(r" {0,3}> ?")
_THEMATIC_BREAK = re.compile(r" {0,3}(?P<marker>[-*_])(?: *(?P=marker)){2,} *$")
# Common single-line link definitions can precede a list without a blank line.
_ESCAPED_PUNCTUATION = re.compile(r"\\[" + re.escape(punctuation) + "]")
_LINK_DEFINITION = re.compile(
    r" {0,3}\[(?!\s*\])[^\[\]]{1,999}\]:[ \t]*(?:<[^<>]*>|(?P<bare>(?!<)[^\x00-\x20\x7f]+))"
    r"""(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^()]*\)))?[ \t]*"""
)
_SETEXT = re.compile(r"^ {0,3}(=+|-+)\s*$")
_RST_ADORNMENT = re.compile(rf"([{re.escape(punctuation)}])\1*")


_SOURCE_REF = re.compile(r"v1:([1-9][0-9]{0,9}):([0-9a-f]{64})")
_STALE_REF = "source reference is stale or unknown; search again"


def _source_revision(path: str, data: bytes) -> str:
    return sha256(path.encode("utf-8", errors="surrogatepass") + b"\0" + data).hexdigest()


class DocsError(Exception):
    """Expected, user-facing problem (bad path, escape attempt, unknown doc)."""


def _next_fence(line: str, fence: tuple[str, int] | None) -> tuple[str, int] | None:
    match = _FENCE.match(line)
    if not match:
        return fence
    marker, tail = match.groups()
    if fence is None:
        # Backtick info strings cannot themselves contain backticks.
        if marker[0] == "`" and "`" in tail:
            return None
        return marker[0], len(marker)
    char, length = fence
    if marker[0] == char and len(marker) >= length and not tail.strip():
        return None
    return fence


def _can_start_list(marker: re.Match[str], content_end: int, paragraph: bool,
                    following_list: bool) -> bool:
    if not paragraph:
        return True
    if following_list:
        return True  # A new list may follow an item, including a different marker kind.
    if marker.end() >= content_end:
        return False  # An empty item cannot interrupt a paragraph.
    return marker.group(3) is None or int(marker.group(3)) == 1


_HTML_RAW_START = re.compile(r"<(?:pre|script|style|textarea)(?=[ \t>]|$)", re.I)
_HTML_RAW_END = re.compile(r"</(?:pre|script|style|textarea)>", re.I)
_HTML_TAG_HEAD = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)")
_HTML_ATTRIBUTE = re.compile(r"[A-Za-z_:][A-Za-z0-9_.:-]*")
_HTML_SPACE = re.compile(r"[ \t]*")
_HTML_VALUE = re.compile(r'''[^ \t\r\n"'=<>`]+''')
_HTML_BLOCK_TAGS = frozenset(
    "address article aside base basefont blockquote body caption center col colgroup dd details "
    "dialog dir div dl dt fieldset figcaption figure footer form frame frameset h1 h2 h3 h4 h5 h6 "
    "head header hr html iframe legend li link main menu menuitem nav noframes ol optgroup option "
    "p param search section summary table tbody td tfoot th thead title tr track ul".split()
)


def _complete_html_tag(text: str, head: re.Match[str]) -> bool:
    """Read a standalone tag without backtracking across attribute suffixes."""
    pos = head.end()
    if text.startswith("</"):
        return text[pos:].strip(" \t") == ">"
    while pos < len(text):
        before_space = pos
        pos = _HTML_SPACE.match(text, pos).end()
        closing = 2 if text.startswith("/>", pos) else 1 if text.startswith(">", pos) else 0
        if closing:
            return not text[pos + closing:].strip(" \t")
        if pos == before_space:
            return False
        attribute = _HTML_ATTRIBUTE.match(text, pos)
        if attribute is None:
            return False
        pos = attribute.end()
        equals = _HTML_SPACE.match(text, pos).end()
        if equals == len(text) or text[equals] != "=":
            continue
        pos = _HTML_SPACE.match(text, equals + 1).end()
        if pos == len(text):
            return False
        if text[pos] in "\"'":
            end = text.find(text[pos], pos + 1)
            if end == -1:
                return False
            pos = end + 1
        else:
            value = _HTML_VALUE.match(text, pos)
            if value is None:
                return False
            pos = value.end()
    return False


def _html_block_start(text: str, paragraph: bool) -> str | None:
    """The HTML block's end condition; comments use the existing comment state."""
    indent = 0
    while indent < min(4, len(text)) and text[indent] == " ":
        indent += 1
    if indent == 4 or not text[indent:].startswith("<"):
        return None
    text = text[indent:]
    if _HTML_RAW_START.match(text):
        return "raw"
    if text.startswith("<?"):
        return "?>"
    if text.startswith("<![CDATA["):
        return "]]>"
    if len(text) > 2 and text.startswith("<!") and text[2] in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz":
        return ">"
    head = _HTML_TAG_HEAD.match(text)
    if head is None:
        return None
    tail = text[head.end():]
    if head.group(1).lower() in _HTML_BLOCK_TAGS and (
        not tail or tail[0] in " \t>" or tail.startswith("/>")
    ):
        return "blank"
    return "blank" if not paragraph and _complete_html_tag(text, head) else None


def _html_block_ended(text: str, end: str) -> bool:
    if end == "raw":
        return _HTML_RAW_END.search(text) is not None
    if end == "blank":
        return not text.strip()
    return end in text


def _is_link_definition(text: str) -> bool:
    if not text.startswith(("[", " ")):
        return False
    # Mask pairs left to right so escaped delimiters are literal, even when
    # preceded by additional backslashes. Keep the raw label length intact.
    match = _LINK_DEFINITION.fullmatch(_ESCAPED_PUNCTUATION.sub("xx", text))
    if not match:
        return False
    # Only bare destinations require balanced, unescaped parentheses.
    depth = 0
    for char in match.group("bare") or "":
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                return False
            depth -= 1
    return depth == 0


def _nonparagraph_block(text: str) -> bool:
    return bool(_THEMATIC_BREAK.fullmatch(text)
                or re.match(r"^ {0,3}(?:#{1,6}(?:\s|$)|>|<!--)", text)
                or _next_fence(text, None) is not None
                or _html_block_start(text, True) is not None)


def _interrupts_paragraph(text: str, following_list: bool) -> bool:
    # Lazy continuations cannot be Setext underlines. Thematic breaks still interrupt.
    if _nonparagraph_block(text):
        return True
    marker = _LIST_ITEM.match(text)
    return marker is not None and _can_start_list(marker, len(text.rstrip()), True, following_list)


@dataclass
class _Container:
    quote: bool
    indent: int
    first_quote: int | None
    last_quote: int | None
    empty: bool = False


def _push_container(
    containers: list[_Container], indent: int, *, quote: bool = False, empty: bool = False
) -> None:
    first_quote = containers[-1].first_quote if containers else None
    if quote and first_quote is None:
        first_quote = len(containers)
    last_quote = len(containers) if quote else (containers[-1].last_quote if containers else None)
    containers.append(_Container(quote, indent, first_quote, last_quote, empty))


def _container_content(
    line: str, containers: list[_Container], paragraph: bool, *, literal: bool = False
) -> tuple[str, bool, bool]:
    """Strip list/quote prefixes; report an ended container and paragraph context.

    Literal blocks continue existing containers but never open new ones. Lazy
    paragraph lines retain the stack without walking its unconsumed suffix.
    """
    expanded = line.expandtabs(4)
    if not expanded.strip(" "):
        # Blank lines may omit list indentation, but cannot omit quote markers.
        # Cache the first quote so empty lines do not repeatedly walk deep lists.
        first_quote = containers[-1].first_quote if containers else None
        ended = first_quote is not None
        if containers and containers[-1].empty:
            empty_item = len(containers) - 1
            first_quote = min(first_quote, empty_item) if ended else empty_item
            ended = True
        if ended:
            del containers[first_quote:]
        return "", ended, False
    content_end = len(expanded.rstrip(" "))
    pos = 0
    ended = False
    for depth, container in enumerate(containers):
        if container.quote:
            marker = _BLOCK_QUOTE.match(expanded, pos)
            if marker is not None:
                pos = marker.end()
                continue
        elif pos >= content_end:
            if container.empty:
                del containers[depth:]
                return expanded[pos:], True, False
            # Blank quoted lines can omit list indentation. Skip a list-only
            # suffix in constant time; missing inner quotes must still end.
            last_quote = containers[-1].last_quote
            if last_quote is None or last_quote < depth:
                return expanded[pos:], False, False
            continue
        elif expanded.startswith(" " * container.indent, pos):
            pos += container.indent
            container.empty = False
            continue
        if paragraph and not _interrupts_paragraph(expanded[pos:], True):
            return expanded[pos:], False, paragraph
        del containers[depth:]
        ended = True
        paragraph = False
        break
    if literal and not ended:
        return expanded[pos:], False, False

    thematic_start = len(expanded)
    tail_marker = expanded.rstrip(" ")[-1:]
    if tail_marker in ("-", "*", "_"):
        while thematic_start and expanded[thematic_start - 1] in (" ", tail_marker):
            thematic_start -= 1
    while True:
        quote = _BLOCK_QUOTE.match(expanded, pos)
        if quote is not None:
            _push_container(containers, 0, quote=True)
            pos = quote.end()
            paragraph = False
            continue
        if pos >= thematic_start and _THEMATIC_BREAK.fullmatch(expanded, pos):
            break
        marker = _LIST_ITEM.match(expanded, pos)
        if marker is None or not _can_start_list(marker, content_end, paragraph, False):
            break
        padding = len(marker.group(4) or "")
        # Empty items and padding over four spaces use one space of list indentation.
        content_padding = padding if marker.end() < content_end and 1 <= padding <= 4 else 1
        end = marker.end() - padding + content_padding
        _push_container(containers, end - pos, empty=marker.end() >= content_end)
        pos = end
        paragraph = False
    return expanded[pos:], ended, paragraph


def tokenize(text: str, case_sensitive: bool = False) -> list[str]:
    """Word tokens; keeps identifiers like ``max_tokens`` and ``v1.2`` intact, plus their parts.

    Lowercased by default; with ``case_sensitive`` the original case is kept
    (so ``AND`` the operator is not dropped as the stopword ``and``).
    """
    out: list[str] = []
    pattern = _TOKEN_CASE if case_sensitive else _TOKEN
    for tok in pattern.findall(text if case_sensitive else text.lower()):
        if tok in STOPWORDS:
            continue
        out.append(tok)
        if any(c in tok for c in "._-"):
            out.extend(p for p in re.split(r"[._-]", tok) if p and p not in STOPWORDS)
    return out


@dataclass
class Section:
    path: str          # repo-relative POSIX path
    heading: str       # "Install > With pip" style breadcrumb, "" for text before the first heading
    start_line: int    # 1-based
    end_line: int
    text: str
    tf: Counter = field(default_factory=Counter, repr=False)
    tf_case: Counter = field(default_factory=Counter, repr=False)
    length: int = 0
    _search_text: str = field(default="", repr=False)
    _revision: str = field(default="", repr=False, compare=False)

    @property
    def source_ref(self) -> str:
        return f"v1:{self.start_line}:{self._revision}"


def _markdown_headings(
    lines: list[str], fences: list[bool], allow_setext: bool = True
) -> Iterator[tuple[int, int, str, int]]:
    for i, (line, fenced) in enumerate(zip(lines, fences)):
        if fenced:
            continue

        # Existing ATX headings: # Heading
        m = _HEADING.match(line)
        if m:
            yield i, len(m.group(1)), m.group(2).strip(), 1
            continue

        # Setext headings: Heading followed by === or ---
        if allow_setext and i + 1 < len(lines):
            underline = _SETEXT.fullmatch(lines[i + 1])
            title = line.strip()

            if (
                underline
                and title
                and not line[0].isspace()
                and len(underline.group(1)) >= len(title)
            ):
                level = 1 if underline.group(1)[0] == "=" else 2
                yield i, level, title, 2



def _rst_headings(lines: list[str]) -> Iterator[tuple[int, int, str, int]]:
    levels: dict[str, int] = {}
    for i in range(len(lines) - 1):
        title = lines[i].rstrip()
        if not title or title[0].isspace() or _RST_ADORNMENT.fullmatch(title):
            continue
        underline = lines[i + 1].rstrip()
        adornment = _RST_ADORNMENT.fullmatch(underline)
        if adornment and len(underline) >= len(title):
            level = levels.setdefault(adornment.group(1), len(levels) + 1)
            yield i, level, title, 2


def _visible_source(lines: list[str], *, markdown_fences: bool) -> tuple[list[str], list[bool]]:
    """Remove comments and record source fences, keeping one entry per input line.

    Line numbers therefore still match the source file. Comments inside
    fenced code blocks are left untouched for display and reading, and
    fence markers inside a comment are comment content, not a fence.
    An unclosed comment blanks the rest of the file.
    """
    visible: list[str] = []
    fences: list[bool] = []
    fence = None
    html_end = None
    containers: list[_Container] = []
    paragraph = False
    in_comment = False
    standalone_comment = False
    inline_origin = False
    blank_in_comment = False
    hidden_fence = None

    for line in lines:
        # Inspect the original line once: stripping comments must not create a fence.
        following = fence
        content = line
        html_line = False
        hidden_code = False
        ended = continued = False
        if markdown_fences:
            content, ended, continued = _container_content(
                line, containers, paragraph,
                literal=in_comment or fence is not None or html_end is not None,
            )
            if ended:
                fence = None
                html_end = None
                hidden_fence = None
                standalone_comment = False
            # Preserve lazy prose through inline comments, until a blank line
            # or a container boundary. Literal lines otherwise end paragraphs.
            if not in_comment or html_end is not None or ended or not content.strip(" \t"):
                paragraph = continued
            # A replacement item can start an HTML block even in hidden text.
            # A fence inside an inline comment shields example tags, but must
            # never suppress the comment closer or escape into visible text.
            if fence is None and html_end is None and not standalone_comment:
                if in_comment:
                    previous = hidden_fence
                    hidden_fence = _next_fence(content, hidden_fence)
                    # Only a real fence should add hidden list or quote prefixes.
                    if (previous is None and hidden_fence is None
                            and ("```" in content or "~~~" in content)):
                        prefixes: list[_Container] = []
                        inner, _, _ = _container_content(content, prefixes, paragraph)
                        hidden_fence = _next_fence(inner, None)
                        if hidden_fence is not None:
                            for prefix in prefixes:
                                _push_container(containers, prefix.indent, quote=prefix.quote)
                    hidden_code = previous is not None or hidden_fence is not None
                if not hidden_code:
                    html_end = _html_block_start(content, paragraph)
            if html_end is not None:
                html_line = True
                paragraph = False
                if _html_block_ended(content, html_end):
                    html_end = None
                following = None
            elif not in_comment:
                following = _next_fence(content, fence)
        fenced = fence is not None or following is not None
        fence = following
        fences.append(fenced)
        if fenced:
            visible.append(line)
            paragraph = False
            continue
        current = line
        was_in_comment = in_comment
        closed_comment = False
        while True:
            if in_comment:
                end = current.find("-->")
                if end == -1:
                    current = ""
                    break
                in_comment = False
                closed_comment = True
                current = current[end + 3 :]
                # Anything after the closing marker is normal text again.
                continue
            start = current.find("<!--")
            if start == -1:
                break
            end = current.find("-->", start + 4)
            if end == -1:
                in_comment = True
                inline_origin = bool(current[:start].strip(" \t"))
                current = current[:start]
                break
            closed_comment = True
            current = current[:start] + current[end + 3 :]
        visible.append(current)
        # A replacement item can open a block on a later line while the
        # preceding comment still hides text. Keep it until the first close.
        if closed_comment:
            hidden_fence = None
        if in_comment and not standalone_comment and not html_line and not hidden_code and not closed_comment:
            standalone_comment = re.match(r" {0,3}<!--", content) is not None
        if standalone_comment:
            # A standalone comment is a block through its closing line. Hidden
            # text inside this block cannot start a lazy continuation.
            standalone_comment = in_comment and not closed_comment
            paragraph = False
        elif hidden_code and not current.strip():
            paragraph = False
        elif was_in_comment and continued:
            # A lazy continuation cannot be a Setext underline.
            paragraph = True
        elif current.strip() or (
            was_in_comment and (ended or containers or inline_origin or blank_in_comment
                                or content.strip(" \t") != "-->")
        ):
            # A closing line can resume inline prose even after a hidden heading.
            indented_code = not paragraph and content.startswith("    ")
            paragraph = (bool(content.strip(" \t")) and not html_line and not indented_code
                         and not _nonparagraph_block(content)
                         and not (paragraph and _SETEXT.fullmatch(content))
                         and not (not paragraph and _is_link_definition(content)))
        elif not was_in_comment:
            paragraph = False
        blank_in_comment = in_comment and not content.strip(" \t")
        if blank_in_comment or not in_comment:
            inline_origin = False

    return visible, fences


_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)|!\[([^\]]*)\]\[[^\]]*\]")
_IMAGE_TITLE = re.compile(r"""^[^ \t]+\s+(?:["']([^"']+)["']|\(([^)]+)\))$""")


def _image_replacement(match: re.Match[str]) -> str:
    alt = (match.group(1) or match.group(3) or "").strip()
    dest = match.group(2) or ""
    title_match = _IMAGE_TITLE.match(dest.strip())
    title = ""
    if title_match:
        title = title_match.group(1) or title_match.group(2) or ""
    return " ".join(part for part in (alt, title) if part)


def _expand_image_alt_text(lines: list[str], fences: list[bool]) -> list[str]:
    """Replace Markdown image markup with its alt text and optional title.

    One output line per input line, so line numbers still match the source
    file. Only the alt text (and title) become searchable words; the image
    path itself is not indexed. Fenced code is preserved for display;
    the scoring pass excludes it entirely.
    """
    expanded: list[str] = []
    for line, fenced in zip(lines, fences):
        if fenced:
            expanded.append(line)
            continue
        expanded.append(_IMAGE.sub(_image_replacement, line))
    return expanded


_FM_TITLE = re.compile(r"^title\s*:\s*(.+?)\s*$")


def _frontmatter_title(fm_lines: list[str]) -> str:
    """Return a plain or quoted `title:` value from leading YAML front matter."""
    for line in fm_lines:
        match = _FM_TITLE.match(line)
        if not match:
            continue
        raw = match.group(1).strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
            raw = raw[1:-1]
        return raw.strip()
    return ""


def split_sections(path: str, text: str) -> list[Section]:
    """Split one document at Markdown or reStructuredText section headings."""
    lines = text.splitlines()
    is_rst = path.lower().endswith(".rst")
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []

    body_start = 0
    frontmatter_title = ""
    if lines and lines[0].removeprefix("\ufeff").rstrip() == "---":
        for i in range(1, len(lines)):
            if lines[i].rstrip() == "---":
                body_start = i + 1
                frontmatter_title = _frontmatter_title(lines[1:i])
                break

    is_markdown = path.lower().endswith((".md", ".mdx", ".markdown"))

    # Strip HTML comments, then (for Markdown) expand image alt text.
    # Each step keeps one output line per source line, so start/end line
    # numbers cannot shift, and DocsIndex.read still slices the raw file.
    # Skipped metadata must not carry comment or fence state into the body.
    # Tilde/backtick adornments are valid reStructuredText headings, not fences.
    visible, fences = _visible_source([""] * body_start + lines[body_start:], markdown_fences=not is_rst)
    display = _expand_image_alt_text(visible, fences) if is_markdown else visible
    # Reuse source boundaries before transformations can manufacture a fence.
    scoring = ["" if fenced else line for line, fenced in zip(display, fences)]


    headings = (
        _rst_headings(visible)
        if is_rst
        else _markdown_headings(visible, fences, allow_setext=is_markdown)
    )
    cur_heading, cur_start = frontmatter_title, body_start
    seen_heading = False

    def flush(end: int) -> None:
        body = "\n".join(display[body_start:end]).strip()
        if body or (cur_heading and seen_heading):
            sections.append(Section(path, cur_heading, cur_start + 1, end, body,
                                    _search_text="\n".join(scoring[body_start:end])))

    for i, level, title, heading_lines in headings:
        if i < body_start:
            continue
        flush(i)
        seen_heading = True
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        cur_heading = " > ".join(t for _, t in stack)
        cur_start, body_start = i, i + heading_lines
    flush(len(lines))
    return sections


def resolve_inside(root: Path, rel: str) -> Path:
    root = root.resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise DocsError(f"path escapes the docs root: {rel!r}")
    return target


def normalize_extensions(extensions: Iterable[str] | None) -> tuple[str, ...]:
    """Normalize user-supplied file extensions (e.g. 'adoc' -> '.adoc')."""
    if extensions is None:
        return DOC_EXTENSIONS
    normalized: list[str] = []
    for raw in extensions:
        ext = raw.strip().lower()
        if not ext or ext == ".":
            raise DocsError(f"invalid file extension: {raw!r}")
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext not in normalized:
            normalized.append(ext)
    if not normalized:
        raise DocsError("at least one file extension must be specified")
    return tuple(normalized)


def iter_docs(
    root: Path,
    exclude: list[str] | None = None,
    extensions: Iterable[str] | None = None,
    on_skip: Callable[[str, str], None] | None = None,
    max_file_bytes: int = MAX_FILE_BYTES,
) -> list[str]:
    if max_file_bytes <= 0:
        raise DocsError(f"max_file_bytes must be positive, got {max_file_bytes}")
    exts = normalize_extensions(extensions)
    root = root.resolve()
    if root.is_file():
        name = root.name
        if not name.lower().endswith(exts):
            return []
        if root.is_symlink():
            if on_skip:
                on_skip(name, "symlink")
            return []
        if exclude and any(fnmatch.fnmatch(name, g) for g in exclude):
            if on_skip:
                on_skip(name, "excluded")
            return []
        try:
            if root.stat().st_size > max_file_bytes:
                if on_skip:
                    on_skip(name, "too large")
                return []
            return [name]
        except OSError:
            if on_skip:
                on_skip(name, "unreadable")
            return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            full_dir = base / d
            rel_dir = full_dir.relative_to(root).as_posix()
            if full_dir.is_symlink():
                if on_skip:
                    on_skip(rel_dir, "symlink")
            elif d.startswith("."):
                if on_skip:
                    on_skip(rel_dir, "hidden directory")
            elif d in SKIP_DIRS or d.endswith(".egg-info"):
                if on_skip:
                    on_skip(rel_dir, "ignored directory")
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            full = base / name
            rel = full.relative_to(root).as_posix()
            if not name.lower().endswith(exts):
                continue
            if full.is_symlink():
                if on_skip:
                    on_skip(rel, "symlink")
                continue
            if exclude and any(fnmatch.fnmatch(rel, g) for g in exclude):
                if on_skip:
                    on_skip(rel, "excluded")
                continue
            try:
                if full.stat().st_size > max_file_bytes:
                    if on_skip:
                        on_skip(rel, "too large")
                    continue
            except OSError:
                if on_skip:
                    on_skip(rel, "unreadable")
                continue
            found.append(rel)
    return sorted(found)


class DocsIndex:
    """BM25 (k1=1.5, b=0.75) over sections. Heading words count double. Rebuilds when files change."""

    K1 = 1.5
    B = 0.75
    HEADING_WEIGHT = 2

    def __init__(
        self,
        root: Path,
        exclude: list[str] | None = None,
        extensions: Iterable[str] | None = None,
        on_skip: Callable[[str, str], None] | None = None,
        max_file_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        if max_file_bytes <= 0:
            raise DocsError(f"max_file_bytes must be positive, got {max_file_bytes}")
        self.max_file_bytes = max_file_bytes
        self.extensions = normalize_extensions(extensions)
        self.root = root.resolve()
        if not self.root.exists():
            raise DocsError(f"docs root does not exist: {root}")
        self._single_file = self.root.is_file()
        if self._single_file and not self.root.name.lower().endswith(self.extensions):
            raise DocsError(f"unsupported documentation file type: {root}")
        if not self._single_file and not self.root.is_dir():
            raise DocsError(f"docs root is not a file or directory: {root}")
        self._base = self.root.parent if self._single_file else self.root
        self.exclude = exclude or []
        self.sections: list[Section] = []
        self.df: Counter = Counter()
        self.df_case: Counter = Counter()
        self.avgdl = 0.0
        self._signature: tuple = ()
        self._file_sigs: dict[str, tuple[int, int]] = {}
        self._file_sections: dict[str, list[Section]] = {}
        self.refresh(on_skip=on_skip)

    def _current_signature(self, on_skip: Callable[[str, str], None] | None = None) -> tuple:
        # A selected file must not silently become a directory root or follow a new symlink.
        if self._single_file:
            if not self.root.is_file() or self.root.is_symlink():
                return ()
        elif not self.root.is_dir():
            return ()
        sig = []
        for rel in iter_docs(self.root, self.exclude, self.extensions, on_skip=on_skip, max_file_bytes=self.max_file_bytes):
            st = (self._base / rel).stat()
            sig.append((rel, st.st_mtime_ns, st.st_size))
        return tuple(sig)

    def _parse_file(self, rel: str) -> list[Section]:
        data = (self._base / rel).read_bytes()
        text = data.decode("utf-8", errors="replace")
        revision = _source_revision(rel, data)
        parsed: list[Section] = []
        for sec in split_sections(rel, text):
            toks = tokenize(sec._search_text) + tokenize(sec.heading) * self.HEADING_WEIGHT + tokenize(Path(rel).stem)
            sec._revision = revision
            sec.tf = Counter(toks)
            toks_case = (tokenize(sec._search_text, True)
                         + tokenize(sec.heading, True) * self.HEADING_WEIGHT
                         + tokenize(Path(rel).stem, True))
            sec.tf_case = Counter(toks_case)
            sec.length = len(toks)
            parsed.append(sec)
        return parsed

    def refresh(self, force: bool = False, on_skip: Callable[[str, str], None] | None = None) -> bool:
        """Rebuild if any doc was added, removed, or modified. Returns True if rebuilt."""
        sig = self._current_signature(on_skip=on_skip)
        if sig == self._signature and not force:
            return False
        new_sigs = {rel: (mtime_ns, size) for rel, mtime_ns, size in sig}
        if force:
            self.df.clear()
            self.df_case.clear()
            self._file_sigs.clear()
            self._file_sections.clear()
        else:
            for removed in [rel for rel in self._file_sections if rel not in new_sigs]:
                for sec in self._file_sections.pop(removed):
                    self.df.subtract(sec.tf.keys())
                    self.df_case.subtract(sec.tf_case.keys())
                self._file_sigs.pop(removed, None)

        sections: list[Section] = []
        for rel, mtime_ns, size in sig:
            file_sig = (mtime_ns, size)
            if not force and self._file_sigs.get(rel) == file_sig and rel in self._file_sections:
                file_secs = self._file_sections[rel]
            else:
                if rel in self._file_sections:
                    for old_sec in self._file_sections[rel]:
                        self.df.subtract(old_sec.tf.keys())
                        self.df_case.subtract(old_sec.tf_case.keys())
                file_secs = self._parse_file(rel)
                for new_sec in file_secs:
                    self.df.update(new_sec.tf.keys())
                    self.df_case.update(new_sec.tf_case.keys())
                self._file_sigs[rel] = file_sig
                self._file_sections[rel] = file_secs
            sections.extend(file_secs)

        self.df = +self.df
        self.df_case = +self.df_case
        self.sections = sections
        self.avgdl = (sum(s.length for s in sections) / len(sections)) if sections else 0.0
        self._signature = sig
        return True

    @property
    def doc_paths(self) -> list[str]:
        return [rel for rel, _, _ in self._signature]

    def stats(self, path_glob: str | None = None) -> dict[str, int]:
        """Summarize the current index; characters count stored section text.

        A path_glob narrows the summary the way list_docs and search do, with
        the same matcher, so `stats --path-glob 'api/*'` counts one folder.
        """
        self.refresh()
        documents = [path for path in self.doc_paths
                     if not path_glob or fnmatch.fnmatch(path, path_glob)]
        sections = [section for section in self.sections
                    if not path_glob or fnmatch.fnmatch(section.path, path_glob)]
        return {
            "documents": len(documents),
            "sections": len(sections),
            "characters": sum(len(section.text) for section in sections),
        }

    def list_docs(self, path_glob: str | None = None) -> dict[str, list[str]]:
        """Return matching document paths and their headings in index order."""
        self.refresh()
        headings: dict[str, list[str]] = {
            path: [] for path in self.doc_paths
            if not path_glob or fnmatch.fnmatch(path, path_glob)
        }
        for section in self.sections:
            if section.heading and section.path in headings:
                headings[section.path].append(section.heading)
        return headings

    def search(self, query: str, top_k: int = 5, path_glob: str | None = None,
               min_score: float | None = None,
               case_sensitive: bool = False) -> list[tuple[float, Section]]:
        """Return the top matching sections, preserving the list-based API."""
        return self.search_with_total(query, top_k, path_glob, min_score,
                                      case_sensitive=case_sensitive)[0]

    def search_with_total(self, query: str, top_k: int = 5, path_glob: str | None = None,
                          min_score: float | None = None,
                          case_sensitive: bool = False) -> tuple[list[tuple[float, Section]], int]:
        """Return top hits and the filtered match count before truncation."""
        if min_score is not None:
            try:
                if isinstance(min_score, bool) or not isinstance(min_score, (int, float)):
                    raise ValueError
                min_score = float(min_score)
                if not math.isfinite(min_score) or min_score <= 0:
                    raise ValueError
            except (ValueError, OverflowError) as exc:
                raise DocsError("min_score must be a positive finite number") from exc
        self.refresh()
        terms = list(dict.fromkeys(tokenize(query, case_sensitive)))
        if not terms or not self.sections:
            return [], 0
        n = len(self.sections)
        scored: list[tuple[float, Section]] = []
        for sec in self.sections:
            if path_glob and not fnmatch.fnmatch(sec.path, path_glob):
                continue
            score = 0.0
            tf = sec.tf_case if case_sensitive else sec.tf
            df = self.df_case if case_sensitive else self.df
            for t in terms:
                f = tf.get(t, 0)
                if not f:
                    continue
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                denom = f + self.K1 * (1 - self.B + self.B * sec.length / (self.avgdl or 1))
                score += idf * f * (self.K1 + 1) / denom
            if score > 0 and (min_score is None or score >= min_score):
                scored.append((score, sec))
        scored.sort(key=lambda x: (-x[0], x[1].path, x[1].start_line))
        return scored[: max(1, top_k)], len(scored)

    def read_source(self, rel: str, source_ref: str) -> dict[str, Any]:
        """Open a search hit against the original indexed document revision."""
        match = _SOURCE_REF.fullmatch(source_ref) if isinstance(source_ref, str) else None
        if match is None:
            raise DocsError(_STALE_REF)
        self.refresh()
        start = int(match[1])
        section = next((sec for sec in self._file_sections.get(rel, ())
                        if sec.start_line == start and sec.source_ref == source_ref), None)
        if section is None:
            raise DocsError(_STALE_REF)
        try:
            target = resolve_inside(self._base, rel)
            if not target.is_file() or target != self._base / rel:
                raise DocsError(_STALE_REF)
            with target.open("rb") as handle:
                data = handle.read(self.max_file_bytes + 1)
        except OSError as exc:
            raise DocsError(_STALE_REF) from exc
        if len(data) > self.max_file_bytes or _source_revision(rel, data) != match[2]:
            # The signature cache can miss an edit if the old mtime is restored.
            # Refresh it now so the instruction to search again is actionable.
            self.refresh(force=True)
            raise DocsError(_STALE_REF)
        lines = data.decode("utf-8", errors="replace").splitlines()
        return {"path": rel, "heading": section.heading or None, "start_line": start,
                "end_line": section.end_line,
                "text": "\n".join(lines[start - 1:section.end_line])}

    def read(self, rel: str, heading: str | None = None) -> str:
        return self.read_info(rel, heading)["text"]

    def read_info(self, rel: str, heading: str | None = None) -> dict[str, Any]:
        target = resolve_inside(self._base, rel)
        if self._single_file and target != self.root:
            raise DocsError(f"path is outside the selected docs file: {rel!r}")
        if not target.is_file():
            raise DocsError(f"no such doc: {rel!r}")
        text = target.read_text(encoding="utf-8", errors="replace")
        rel_posix = Path(rel).as_posix()
        if not heading:
            return {
                "path": rel_posix,
                "heading": None,
                "start_line": 1,
                "end_line": len(text.splitlines()),
                "text": text,
            }
        want = heading.strip().lower()
        for sec in split_sections(rel_posix, text):
            if sec.heading.lower() == want or sec.heading.lower().split(" > ")[-1] == want:
                lines = text.splitlines()[sec.start_line - 1 : sec.end_line]
                return {
                    "path": rel_posix,
                    "heading": sec.heading or None,
                    "start_line": sec.start_line,
                    "end_line": sec.end_line,
                    "text": "\n".join(lines),
                }
        raise DocsError(f"heading {heading!r} not found in {rel}")


_PROTECTED_SPAN = re.compile(r"(`[^`]+`|\*\*[^*]+\*\*)")


def _highlight_terms(text: str, terms: list[str], case_sensitive: bool) -> str:
    if not terms or not text:
        return text
    ordered = sorted(set(terms), key=lambda t: (-len(t), t))
    flags = 0 if case_sensitive else re.IGNORECASE
    word_re = re.compile(
        r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(t) for t in ordered) + r")(?![A-Za-z0-9_])",
        flags,
    )
    parts: list[str] = []
    pos = 0
    for span in _PROTECTED_SPAN.finditer(text):
        if span.start() > pos:
            parts.append(word_re.sub(r"**\1**", text[pos : span.start()]))
        parts.append(span.group(0))
        pos = span.end()
    if pos < len(text):
        parts.append(word_re.sub(r"**\1**", text[pos:]))
    return "".join(parts)


def _trim_highlighted(text: str, width: int) -> tuple[str, bool]:
    if len(text) <= width:
        return text, False
    cut = text[:width]
    # Avoid leaving an unclosed `**` bold marker when trimming to width.
    if cut.count("**") % 2 == 1:
        last_open = cut.rfind("**")
        cut = cut[:last_open]
    elif cut.endswith("*"):
        cut = cut[:-1]
    return cut.rstrip(), True


def snippet(sec: Section, query: str, width: int = 240,
            case_sensitive: bool = False) -> str:
    """A short excerpt around the first query term in the section."""
    flat = " ".join(sec.text.split())
    terms = tokenize(query, case_sensitive)
    haystack = flat if case_sensitive else flat.lower()
    pos = min((haystack.find(t) for t in terms if haystack.find(t) >= 0), default=0)
    start = max(0, pos - width // 3)
    piece = flat[start : start + width]
    highlighted = _highlight_terms(piece, terms, case_sensitive)
    trimmed_piece, trimmed = _trim_highlighted(highlighted, width)
    more = trimmed or (start + width < len(flat))
    return ("…" if start else "") + trimmed_piece + ("…" if more else "")
