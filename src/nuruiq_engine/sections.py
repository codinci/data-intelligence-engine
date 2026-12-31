"""What every extractor produces: text, and where it came from."""

import csv
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

MAX_COLUMNS = 1_000
MAX_RECORD_CHARACTERS = 1_000_000
ROWS_PER_SECTION = 200
# A section also ends here, so that wide rows do not fill the memory.
SECTION_CHARACTERS = 200_000

# Stands for something that was there and could not be read.
MARK = "\N{REPLACEMENT CHARACTER}"

# "10" with a raised 3 is not 103, and log with a lowered 10 before a 5 is not log105.
SUPERSCRIPT = str.maketrans("0123456789+-\u2212=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿ")
SUBSCRIPT = str.maketrans("0123456789+-\u2212=()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎")
# In these fonts "m" looks like "µ", or like a bomb.
SYMBOL_FONTS = {"symbol", "webdings", "wingdings", "wingdings 2", "wingdings 3"}


class ExtractionError(Exception):
    """The file itself is the problem, so trying again cannot help."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class ExtractedSection:
    """Has a place in the file: a page, or rows of a table, blocks, or both."""

    ordinal: int
    content: str
    # Records of a table, counted from 1, including the header.
    row_start: int | None = None
    row_end: int | None = None
    # Paragraphs and tables that are not empty, counted from 1.
    block_start: int | None = None
    block_end: int | None = None
    # The headings above it, from the outermost to the nearest.
    headings: list[str] = field(default_factory=list)
    # Counted from 1, whatever number is printed on it.
    page: int | None = None


@dataclass
class Extraction:
    """Sections are produced lazily: a large table never sits in memory."""

    sections: Iterator[ExtractedSection]
    # How the file was read, so that a person can check and repeat it.
    source_format: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    # The text may be wrong. Do not use it until a person has looked.
    needs_review: bool = False


def table_text(rows: Iterable[list[str]]) -> str:
    """Tables are stored as CSV, whatever file they came from."""
    out = io.StringIO(newline="")
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def table_rows(content: str) -> list[list[str]]:
    """A cell of a Word table may be longer than one of a CSV file."""
    before = csv.field_size_limit(MAX_RECORD_CHARACTERS)
    try:
        return list(csv.reader(io.StringIO(content, newline="")))
    finally:
        csv.field_size_limit(before)
