"""From the sections of a document to its observations, whatever kind of file it was."""

import csv
import io
from collections.abc import Iterator

from nuruiq_engine.domains import Pack
from nuruiq_engine.finder import WORTHLESS, Context, Observation, Vocabulary
from nuruiq_engine.prose import observe_text
from nuruiq_engine.sections import MAX_RECORD_CHARACTERS, ExtractedSection
from nuruiq_engine.tables import Grid, Row, TableReader, find_grids, find_header


class Finder:
    """Reads the sections of one document in their order.

    A long table is spread over several sections, and only the first has its header.
    """

    def __init__(self, pack: Pack, context: Context) -> None:
        self.vocabulary = Vocabulary(pack, context.country)
        self.context = context
        self.tables = TableReader(self.vocabulary, context)
        self._title = ""
        self._columns: dict[int, str] = {}
        # The block of the table that is being read. A CSV file is one table.
        self._table: tuple[int | None, int] | None = None
        self._before = ""

    def read(self, section: ExtractedSection) -> Iterator[Observation]:
        """The figures of a section. Those with nothing but doubts are left out."""
        return (found for found in self._read(section) if found.confidence >= WORTHLESS)

    def _read(self, section: ExtractedSection) -> Iterator[Observation]:
        if section.row_start is not None:
            yield from self._read_records(section, section.row_start)
            return
        self._table = None
        skip = []
        for grid, span in find_grids(section.content):
            skip.append(span)
            yield from self.tables.read(grid)
        if self.context.is_english:
            yield from observe_text(section.content, self.vocabulary, self.context, skip)
        self._before = section.content

    def _read_records(self, section: ExtractedSection, first: int) -> Iterator[Observation]:
        rows = _records(section.content)
        start = 0
        if self._table != (section.block_start, first):
            start = find_header(rows)
            above = [" ".join(filter(None, row)) for row in rows[:start]]
            self._title = " ".join([*section.headings[-1:], self._last_line(section), *above])
            self._columns = dict(enumerate(rows[start])) if rows else {}
            start += 1
        self._table = (section.block_start, first + len(rows))
        yield from self.tables.read(
            Grid(
                self._title,
                self._columns,
                (Row(first + i, dict(enumerate(row))) for i, row in enumerate(rows[start:], start)),
            )
        )

    def _last_line(self, section: ExtractedSection) -> str:
        """The paragraph above a table in a Word file is often its title."""
        if section.block_start is None:
            return ""
        lines = self._before.strip().splitlines()
        return lines[-1] if lines and len(lines[-1]) < 300 else ""


def _records(content: str) -> list[list[str]]:
    """A cell of a Word table may be longer than one of a CSV file."""
    before = csv.field_size_limit(MAX_RECORD_CHARACTERS)
    try:
        return list(csv.reader(io.StringIO(content, newline="")))
    finally:
        csv.field_size_limit(before)
