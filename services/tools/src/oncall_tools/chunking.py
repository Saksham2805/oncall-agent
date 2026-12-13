"""Splitting runbooks and postmortems into sections small enough to embed and to quote."""

import re

MAX_WORDS = 150
HEADING = re.compile(r"^#{1,6}\s+")


def _paragraphs(body: str) -> list[str]:
    paragraphs, current = [], []
    for line in body.splitlines():
        if not line.strip() or HEADING.match(line):
            if current:
                paragraphs.append("\n".join(current))
            current = [HEADING.sub("", line)] if HEADING.match(line) else []
        else:
            current.append(line)
    if current:
        paragraphs.append("\n".join(current))
    return [p.strip() for p in paragraphs if p.strip()]


def chunk_document(title: str, body: str, max_words: int = MAX_WORDS) -> list[str]:
    """Consecutive paragraphs merged up to `max_words`, each prefixed with the title so a
    chunk reads on its own. A single paragraph over the limit stays whole."""
    chunks, current, words = [], [], 0
    for paragraph in _paragraphs(body):
        size = len(paragraph.split())
        if current and words + size > max_words:
            chunks.append(current)
            current, words = [], 0
        current.append(paragraph)
        words += size
    if current:
        chunks.append(current)
    return [f"{title}\n\n" + "\n\n".join(parts) for parts in chunks] or [title]
