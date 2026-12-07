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
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from string import punctuation

DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".rst", ".txt")
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".cache", "site-packages"}
MAX_FILE_BYTES = 1024 * 1024
STOPWORDS = frozenset(
    "a an and are as at be but by for from has have how i if in into is it its of on or that the this to was were what when where which who why will with you your".split()
)
_TOKEN = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)\s*$")
_RST_ADORNMENT = re.compile(rf"([{re.escape(punctuation)}])\1*")


class DocsError(Exception):
    """Expected, user-facing problem (bad path, escape attempt, unknown doc)."""


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens; keeps identifiers like ``max_tokens`` and ``v1.2`` intact, plus their parts."""
    out: list[str] = []
    for tok in _TOKEN.findall(text.lower()):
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
    length: int = 0


def _markdown_headings(
    lines: list[str], allow_setext: bool = True
) -> Iterator[tuple[int, int, str, int]]:
    in_fence = False

    for i, line in enumerate(lines):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue

        if in_fence:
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


def _strip_html_comments(lines: list[str]) -> list[str]:
    """Remove ``<!-- ... -->`` spans, keeping one output line per input line.

    Line numbers therefore still match the source file. Comments inside
    fenced code blocks are left untouched so code stays searchable, and
    fence markers inside a comment are comment content, not a fence.
    An unclosed comment blanks the rest of the file.
    """
    visible: list[str] = []
    in_fence = False
    in_comment = False

    for line in lines:
        current = line
        # A line that is entirely inside a multi-line comment.
        while True:
            if in_comment:
                end = current.find("-->")
                if end == -1:
                    current = ""
                    break
                in_comment = False
                current = current[end + 3 :]
                # Anything after the closing marker is normal text again.
                continue
            if _FENCE.match(current):
                in_fence = not in_fence
                break
            if in_fence:
                break
            start = current.find("<!--")
            if start == -1:
                break
            end = current.find("-->", start + 4)
            if end == -1:
                in_comment = True
                current = current[:start]
                break
            current = current[:start] + current[end + 3 :]
        visible.append(current)

    return visible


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


def _expand_image_alt_text(lines: list[str]) -> list[str]:
    """Replace Markdown image markup with its alt text and optional title.

    One output line per input line, so line numbers still match the source
    file. Only the alt text (and title) become searchable words; the image
    path itself is not indexed. Inside fenced code blocks the markup is
    dropped instead of expanded: the raw ``![alt](url)`` text would
    otherwise leak the alt words into the index, so a code example showing
    image syntax must not match. The rest of the fenced code is left
    untouched and stays searchable as before.
    """
    expanded: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE.match(line):
            in_fence = not in_fence
            expanded.append(line)
            continue
        if in_fence:
            expanded.append(_IMAGE.sub("", line))
            continue
        expanded.append(_IMAGE.sub(_image_replacement, line))
    return expanded


def split_sections(path: str, text: str) -> list[Section]:
    """Split one document at Markdown or reStructuredText section headings."""
    lines = text.splitlines()
    is_rst = path.lower().endswith(".rst")
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []

    body_start = 0
    if lines and lines[0].removeprefix("\ufeff").rstrip() == "---":
        for i in range(1, len(lines)):
            if lines[i].rstrip() == "---":
                body_start = i + 1
                break

    is_markdown = path.lower().endswith((".md", ".mdx", ".markdown"))

    # Strip HTML comments, then (for Markdown) expand image alt text.
    # Each step keeps one output line per source line, so start/end line
    # numbers cannot shift, and DocsIndex.read still slices the raw file.
    visible = _strip_html_comments(lines)
    display = _expand_image_alt_text(visible) if is_markdown else visible


    headings = (
        _rst_headings(visible)
        if is_rst
        else _markdown_headings(visible, allow_setext=is_markdown)
    )
    cur_heading, cur_start = "", body_start

    def flush(end: int) -> None:
        body = "\n".join(display[body_start:end]).strip()
        if body or cur_heading:
            sections.append(Section(path, cur_heading, cur_start + 1, end, body))

    for i, level, title, heading_lines in headings:
        if i < body_start:
            continue
        flush(i)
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


def iter_docs(root: Path, exclude: list[str] | None = None) -> list[str]:
    root = root.resolve()
    if root.is_file():
        name = root.name
        if not name.lower().endswith(DOC_EXTENSIONS):
            return []
        if exclude and any(fnmatch.fnmatch(name, g) for g in exclude):
            return []
        try:
            return [name] if root.stat().st_size <= MAX_FILE_BYTES else []
        except OSError:
            return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".") and not d.endswith(".egg-info"))
        base = Path(dirpath)
        for name in sorted(filenames):
            full = base / name
            rel = full.relative_to(root).as_posix()
            if not name.lower().endswith(DOC_EXTENSIONS) or full.is_symlink():
                continue
            if exclude and any(fnmatch.fnmatch(rel, g) for g in exclude):
                continue
            try:
                if full.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            found.append(rel)
    return sorted(found)


class DocsIndex:
    """BM25 (k1=1.5, b=0.75) over sections. Heading words count double. Rebuilds when files change."""

    K1 = 1.5
    B = 0.75
    HEADING_WEIGHT = 2

    def __init__(self, root: Path, exclude: list[str] | None = None) -> None:
        self.root = root.resolve()
        if not self.root.exists():
            raise DocsError(f"docs root does not exist: {root}")
        self._single_file = self.root.is_file()
        if self._single_file and not self.root.name.lower().endswith(DOC_EXTENSIONS):
            raise DocsError(f"unsupported documentation file type: {root}")
        if not self._single_file and not self.root.is_dir():
            raise DocsError(f"docs root is not a file or directory: {root}")
        self._base = self.root.parent if self._single_file else self.root
        self.exclude = exclude or []
        self.sections: list[Section] = []
        self.df: Counter = Counter()
        self.avgdl = 0.0
        self._signature: tuple = ()
        self.refresh()

    def _current_signature(self) -> tuple:
        # A selected file must not silently become a directory root or follow a new symlink.
        if self._single_file:
            if not self.root.is_file() or self.root.is_symlink():
                return ()
        elif not self.root.is_dir():
            return ()
        sig = []
        for rel in iter_docs(self.root, self.exclude):
            st = (self._base / rel).stat()
            sig.append((rel, st.st_mtime_ns, st.st_size))
        return tuple(sig)

    def refresh(self, force: bool = False) -> bool:
        """Rebuild if any doc was added, removed, or modified. Returns True if rebuilt."""
        sig = self._current_signature()
        if sig == self._signature and not force:
            return False
        sections: list[Section] = []
        for rel, _, _ in sig:
            text = (self._base / rel).read_text(encoding="utf-8", errors="replace")
            for sec in split_sections(rel, text):
                toks = tokenize(sec.text) + tokenize(sec.heading) * self.HEADING_WEIGHT + tokenize(Path(rel).stem)
                sec.tf = Counter(toks)
                sec.length = len(toks)
                sections.append(sec)
        self.sections = sections
        self.df = Counter()
        for sec in sections:
            self.df.update(sec.tf.keys())
        self.avgdl = (sum(s.length for s in sections) / len(sections)) if sections else 0.0
        self._signature = sig
        return True

    @property
    def doc_paths(self) -> list[str]:
        return [rel for rel, _, _ in self._signature]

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

    def search(self, query: str, top_k: int = 5, path_glob: str | None = None) -> list[tuple[float, Section]]:
        self.refresh()
        terms = list(dict.fromkeys(tokenize(query)))
        if not terms or not self.sections:
            return []
        n = len(self.sections)
        scored: list[tuple[float, Section]] = []
        for sec in self.sections:
            if path_glob and not fnmatch.fnmatch(sec.path, path_glob):
                continue
            score = 0.0
            for t in terms:
                f = sec.tf.get(t, 0)
                if not f:
                    continue
                idf = math.log(1 + (n - self.df[t] + 0.5) / (self.df[t] + 0.5))
                denom = f + self.K1 * (1 - self.B + self.B * sec.length / (self.avgdl or 1))
                score += idf * f * (self.K1 + 1) / denom
            if score > 0:
                scored.append((score, sec))
        scored.sort(key=lambda x: (-x[0], x[1].path, x[1].start_line))
        return scored[: max(1, top_k)]

    def read(self, rel: str, heading: str | None = None) -> str:
        target = resolve_inside(self._base, rel)
        if self._single_file and target != self.root:
            raise DocsError(f"path is outside the selected docs file: {rel!r}")
        if not target.is_file():
            raise DocsError(f"no such doc: {rel!r}")
        text = target.read_text(encoding="utf-8", errors="replace")
        if not heading:
            return text
        want = heading.strip().lower()
        for sec in split_sections(Path(rel).as_posix(), text):
            if sec.heading.lower() == want or sec.heading.lower().split(" > ")[-1] == want:
                lines = text.splitlines()[sec.start_line - 1 : sec.end_line]
                return "\n".join(lines)
        raise DocsError(f"heading {heading!r} not found in {rel}")


def snippet(sec: Section, query: str, width: int = 240) -> str:
    """A short excerpt around the first query term in the section."""
    flat = " ".join(sec.text.split())
    terms = tokenize(query)
    low = flat.lower()
    pos = min((low.find(t) for t in terms if low.find(t) >= 0), default=0)
    start = max(0, pos - width // 3)
    piece = flat[start : start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(flat) else "")
