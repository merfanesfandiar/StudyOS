"""Layout-aware chunking with real character and page provenance.

A chunk is not a fixed window slid over a blob. It is a span of one extracted
section, and every chunk records the section it came from, the page/slide it
sits on, and its character range inside that section. That is what makes a
citation verifiable: "page 4, section 'Method'" can be re-resolved to the exact
quote rather than approximated.

The splitter prefers sentence and line boundaries, caps at a target size, and
carries a small overlap so an argument split across a boundary is still
retrievable. ``CHUNKER_VERSION`` is stored on every row; changing the algorithm
means a new version and a deliberate re-index, never silently mixed chunks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.modules.analysis.extraction import ExtractedSection

CHUNKER_VERSION = "chunker-v1"

#: A sentence end followed by whitespace, or a line break. Keeping code lines
#: and prose sentences as the primary units avoids cutting mid-sentence.
_UNIT = re.compile(r"[^\n]+(?:\n|$)")
_SENTENCE = re.compile(r".+?(?:[.!?](?=\s|$)|$)\s*", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ChunkSpec:
    section_ordinal: int
    heading: str | None
    level: int
    page: int | None
    char_start: int
    char_end: int
    text: str

    @property
    def token_estimate(self) -> int:
        return max(1, len(self.text) // 4)


def _units(text: str) -> list[tuple[int, int]]:
    """Non-empty unit spans in reading order.

    Paragraph/line boundaries first; an overlong line is split at sentence
    punctuation; an overlong sentence is hard-split later. No unit is dropped,
    so the concatenated spans cover the section without inventing text.
    """
    spans: list[tuple[int, int]] = []
    for match in _UNIT.finditer(text):
        line_start, line_end = match.span()
        line = text[line_start:line_end]
        if not line.strip():
            continue
        if len(line) <= 2_000:
            spans.append((line_start, line_end))
            continue
        for sentence in _SENTENCE.finditer(line):
            start = line_start + sentence.start()
            end = line_start + sentence.end()
            if text[start:end].strip():
                spans.append((start, end))
    return spans


def _hard_split(
    text: str, spans: list[tuple[int, int]], target: int
) -> list[tuple[int, int]]:
    pieces: list[tuple[int, int]] = []
    for start, end in spans:
        cursor = start
        while end - cursor > target:
            pieces.append((cursor, cursor + target))
            cursor += target
        if end > cursor:
            pieces.append((cursor, end))
    return pieces


def chunk_sections(
    sections: tuple[ExtractedSection, ...] | list[ExtractedSection],
    *,
    target_chars: int,
    overlap_chars: int,
) -> list[ChunkSpec]:
    """Split located sections into overlapping, provenance-carrying chunks."""
    if target_chars < 50:
        target_chars = 50
    overlap = max(0, min(overlap_chars, target_chars // 2))
    chunks: list[ChunkSpec] = []

    for section in sections:
        text = section.text
        if not text.strip():
            continue
        spans = _units(text)
        if not spans:
            continue
        spans = _hard_split(text, spans, target_chars)

        index = 0
        while index < len(spans):
            start = spans[index][0]
            end_index = index
            # At least one unit is always included, even if it exceeds the
            # target after hard splitting.
            while (
                end_index + 1 < len(spans)
                and spans[end_index + 1][1] - start <= target_chars
            ):
                end_index += 1
            end = spans[end_index][1]
            body = text[start:end].strip()
            if body:
                chunks.append(
                    ChunkSpec(
                        section_ordinal=section.ordinal,
                        heading=section.heading,
                        level=section.level,
                        page=section.page_start,
                        char_start=start,
                        char_end=end,
                        text=body,
                    )
                )

            if end_index + 1 >= len(spans):
                break
            threshold = end - overlap
            next_index = end_index + 1
            # Rewind into the units already consumed, but never to or before
            # this chunk's own start: that would loop forever.
            while next_index - 1 > index and spans[next_index - 1][0] >= threshold:
                next_index -= 1
            index = max(next_index, index + 1)

    return chunks
