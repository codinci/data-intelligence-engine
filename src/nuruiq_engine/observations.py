"""From the sections of a document to its observations, whatever kind of file it was."""

import csv
import io
from collections.abc import Iterator

from nuruiq_engine.domains import Pack
from nuruiq_engine.finder import WORTHLESS, Context, Observation, Vocabulary
from nuruiq_engine.folding import fold
from nuruiq_engine.places import from_name
from nuruiq_engine.prose import observe_text
from nuruiq_engine.reading import CELL
from nuruiq_engine.sections import MAX_RECORD_CHARACTERS, ExtractedSection
from nuruiq_engine.tables import (
    ABRIDGED,
    MAX_LABEL,
    MISSING,
    NO_NUMBER,
    NOTE,
    NOTE_CELL,
    NOTED_YEAR,
    PLACES,
    TIMES,
    UNIT_CELL,
    YEARS,
    Grid,
    Row,
    TableReader,
    find_grids,
    find_header,
)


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
        self._group = ""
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
            above = [row for row in rows[:start] if any(cell.strip() for cell in row)]
            # A line with several cells is a part of the header, and one with a single cell a title.
            titles = [" ".join(row) for row in above if _filled(row) == 1]
            self._title = " ".join([*section.headings[-1:], self._last_line(section), *titles])
            self._columns = _join([*(row for row in above if _filled(row) > 1), *rows[start:][:1]])
            self._group = ""
            start += 1
        self._table = (section.block_start, first + len(rows))
        found: list[Row] = []
        notes: list[str] = []
        # What stands below the last number is perhaps a note about all of them.
        below: list[str] = []
        for i, row in enumerate(rows[start:], start):
            text = " ".join(filter(None, map(str.strip, row)))[: MAX_LABEL + 1]
            if not text:
                continue
            first_cell = next(cell for cell in row if cell.strip())
            if not found and UNIT_CELL.fullmatch(first_cell):
                # The second line of the header: "Unit, ha, %".
                units = _join([row])
                self._columns = {
                    i: f"{header} {units.get(i, '')}".strip() for i, header in self._columns.items()
                }
                continue
            is_note = NOTE.match(text) and not any(map(_is_value, row))
            if is_note or NOTE_CELL.fullmatch(first_cell):
                notes.append(text)
            elif is_header := _is_header(row, self._columns):
                # Another table below the first, without a title that we could know.
                yield from self.tables.read(Grid(self._title, self._columns, found, notes))
                found, notes, below = [], [], []
                self._columns, self._group = _join([row]), self._group or " "
            elif is_header is None:
                # Numbers like years, and nothing says which of both they are.
                self._group = text
            elif _filled(row) == 1 and _is_group(row, self._columns):
                # "Africa", "2020" or the title of what follows. It holds for the rows below.
                self._group = text
                below.append(text)
            else:
                found.append(Row(first + i, dict(enumerate(row)), group=self._group))
                below = []
        yield from self.tables.read(Grid(self._title, self._columns, found, notes + below))

    def _last_line(self, section: ExtractedSection) -> str:
        """The paragraph above a table in a Word file is often its title."""
        if section.block_start is None:
            return ""
        lines = self._before.strip().splitlines()
        return lines[-1] if lines and len(lines[-1]) < 300 else ""


def _filled(row: list[str]) -> int:
    return sum(1 for cell in row if cell.strip())


def _is_value(cell: str) -> bool:
    """A number, or what stands for one that is missing."""
    text = fold(cell).strip()
    return bool(text) and any(p.fullmatch(text) for p in (CELL, MISSING, NO_NUMBER))


def _is_header(row: list[str], columns: dict[int, str]) -> bool | None:
    """Whether a record names columns: only words, or words and years. None if it is unclear."""
    values = {i: fold(cell).strip() for i, cell in enumerate(row) if _is_value(cell)}
    if _filled(row) < 2 or not all(map(YEARS.fullmatch, values.values())):
        return False
    first = next(cell.strip() for cell in row if cell.strip())
    if any(p.fullmatch(first) for p in (PLACES, TIMES)) or first == columns.get(0, ""):
        return True
    # "Kenya, 2020, 1900" is a record too, and "Kenya, 2020, (no number)" as well.
    if from_name(fold(first)) or any(TIMES.search(columns.get(column, "")) for column in values):
        return False
    if len(values) == 1:
        return _filled(row) > 2
    return None if values else True


def _is_group(row: list[str], columns: dict[int, str]) -> bool:
    """Whether the only cell of a record is about the records below it."""
    column = next(i for i, cell in enumerate(row) if cell.strip())
    if not _is_value(row[column]):
        return True
    is_year = NOTED_YEAR.fullmatch(fold(row[column]).strip())
    return is_year is not None and not TIMES.search(columns.get(column, ""))


def _join(rows: list[list[str]]) -> dict[int, str]:
    """The columns of a header with one or more lines. A text goes on over empty cells."""
    columns: dict[int, str] = {}
    for line, row in enumerate(rows):
        above = ""
        for i, cell in enumerate(row):
            if len(above) > MAX_LABEL // 10:
                above = ABRIDGED
            above = cell if cell.strip() or line == len(rows) - 1 else above
            columns[i] = f"{columns.get(i, '')} {above}".strip()
    # Longer ones are not understood, and would be looked at again for every record.
    return {i: text[: MAX_LABEL + 1] for i, text in columns.items()}


def _records(content: str) -> list[list[str]]:
    """A cell of a Word table may be longer than one of a CSV file."""
    before = csv.field_size_limit(MAX_RECORD_CHARACTERS)
    try:
        return list(csv.reader(io.StringIO(content, newline="")))
    finally:
        csv.field_size_limit(before)
