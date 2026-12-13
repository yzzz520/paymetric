"""Markdown chunking for the knowledge base.

Two-level strategy, because business documents are read two ways:

1. **heading-aware** — a `## 常见失败码` section is a coherent unit; splitting it
   mid-table produces chunks that are individually useless.
2. **sliding window** — a long section is cut into ~400-character windows with 80
   characters of overlap, so a sentence that straddles a boundary still appears
   whole in one of the two windows.

400/80 is a deliberate fit for `nomic-embed-text` (768-d, 8192-token context) and
for the questions this corpus answers: a metric definition or a failure-code table
is 200-500 characters; 400 keeps one concept per chunk without losing the heading
context, and 20% overlap is enough for a two-sentence conclusion.

Every chunk keeps its `heading_path` (`H1 > H2 > H3`) so a citation in an answer can
point at "渠道成本率口径说明 > SCD2 与费率变更" rather than at a bare file.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

TARGET_CHARS = 400
OVERLAP_CHARS = 80
MIN_CHARS = 40

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_FENCE_RE = re.compile(r"```")


@dataclass
class Chunk:
    ordinal: int
    heading_path: str
    text: str
    doc_path: str
    title: str

    @property
    def n_chars(self) -> int:
        return len(self.text)

    @property
    def chunk_id(self) -> str:
        raw = f"{self.doc_path}|{self.ordinal}|{self.text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    @property
    def ref(self) -> str:
        """Human-readable citation handle: ``doc.md > heading > subheading``."""
        return f"{self.doc_path} > {self.heading_path}" if self.heading_path else self.doc_path

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.chunk_id,
            "ordinal": self.ordinal,
            "doc_path": self.doc_path,
            "title": self.title,
            "heading_path": self.heading_path,
            "n_chars": self.n_chars,
            "text": self.text,
        }


@dataclass
class _Section:
    heading_path: str
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines).strip()


def split_sections(markdown: str) -> list[_Section]:
    """Split on headings, keeping the parent chain as ``heading_path``.

    Code fences are tracked so a ``#`` inside a shell snippet never starts a
    section (a real hazard in runbooks).
    """
    sections: list[_Section] = []
    stack: list[tuple[int, str]] = []
    current = _Section(heading_path="")
    in_fence = False

    for line in markdown.splitlines():
        if _FENCE_RE.match(line.strip()):
            in_fence = not in_fence
        m = None if in_fence else _HEADING_RE.match(line)
        if m:
            if current.text:
                sections.append(current)
            level = len(m.group(1))
            title = m.group(2).strip()
            stack = [(lv, tt) for lv, tt in stack if lv < level]
            stack.append((level, title))
            current = _Section(heading_path=" > ".join(tt for _, tt in stack))
            continue
        current.lines.append(line)
    if current.text:
        sections.append(current)
    return [s for s in sections if s.text]


def _window(text: str, target: int, overlap: int) -> list[str]:
    """Split on paragraph boundaries first, then hard-wrap what is still too long."""
    text = text.strip()
    if len(text) <= target:
        return [text]
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    windows: list[str] = []
    buf = ""
    for para in paras:
        if not buf:
            buf = para
        elif len(buf) + 2 + len(para) <= target:
            buf = f"{buf}\n\n{para}"
        else:
            windows.append(buf)
            tail = buf[-overlap:] if overlap else ""
            buf = f"{tail}\n\n{para}" if tail else para
    if buf:
        windows.append(buf)

    out: list[str] = []
    for w in windows:
        if len(w) <= target * 1.6:
            out.append(w)
            continue
        step = max(1, target - overlap)
        for start in range(0, len(w), step):
            piece = w[start : start + target]
            if piece.strip():
                out.append(piece.strip())
    return out


def chunk_markdown(markdown: str, doc_path: str, title: str = "") -> list[Chunk]:
    chunks: list[Chunk] = []
    ordinal = 0
    for section in split_sections(markdown):
        for piece in _window(section.text, TARGET_CHARS, OVERLAP_CHARS):
            if len(piece) < MIN_CHARS:
                continue
            # prefix the heading so a windowed fragment stays self-describing
            body = f"[{section.heading_path}]\n{piece}" if section.heading_path else piece
            chunks.append(
                Chunk(
                    ordinal=ordinal,
                    heading_path=section.heading_path,
                    text=body,
                    doc_path=doc_path,
                    title=title or doc_path,
                )
            )
            ordinal += 1
    return chunks


def chunk_file(path: str | Path, root: str | Path | None = None) -> list[Chunk]:
    p = Path(path)
    rel = p.relative_to(root).as_posix() if root else p.name
    text = p.read_text(encoding="utf-8")
    title = next(
        (line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("# ")),
        p.stem,
    )
    return chunk_markdown(text, rel, title)


def chunk_corpus(corpus_dir: str | Path) -> list[Chunk]:
    d = Path(corpus_dir)
    out: list[Chunk] = []
    for path in sorted(d.rglob("*.md")):
        out.extend(chunk_file(path, root=d))
    return out


def stats(chunks: Iterable[Chunk]) -> dict[str, float]:
    items = list(chunks)
    if not items:
        return {"chunks": 0, "avg_chars": 0.0, "max_chars": 0.0, "docs": 0}
    lengths = [c.n_chars for c in items]
    return {
        "chunks": len(items),
        "docs": len({c.doc_path for c in items}),
        "avg_chars": round(sum(lengths) / len(lengths), 1),
        "max_chars": float(max(lengths)),
        "min_chars": float(min(lengths)),
    }
