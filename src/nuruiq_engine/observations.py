"""From the sections of a document to its observations, whatever kind of file it was."""

import csv
import io
import re
from collections.abc import Iterator
from dataclasses import replace

from nuruiq_engine.domains import Pack
from nuruiq_engine.finder import WORTHLESS, Context, Observation, Vocabulary
from nuruiq_engine.folding import fold
from nuruiq_engine.places import from_name
from nuruiq_engine.prose import QUALIFIER, UNMEASURED, find_qualifier, observe_text
from nuruiq_engine.reading import CELL
from nuruiq_engine.sections import MAX_RECORD_CHARACTERS, ExtractedSection
from nuruiq_engine.tables import (
    ABOUT_NEXT,
    ABRIDGED,
    FOOTNOTE,
    MAX_LABEL,
    MISSING,
    NO_NUMBER,
    NOTE,
    NOTE_CELL,
    NOTE_RECORD,
    NOTED_YEAR,
    PLACES,
    TIMES,
    UNIT_CELL,
    YEARS,
    Grid,
    Row,
    TableReader,
    carry,
    find_grids,
    find_header,
    footnotes,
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
        # What groups above it said that still holds, and whether it has rows.
        self._carried, self._has_rows = "", False
        # The block of the table that is being read. A CSV file is one table.
        self._table: tuple[int | None, int] | None = None
        self._before = ""
        # The headings of texts and tables in a Word file that said that figures are projected or
        # in thousands. Nothing tells where that ends, so it holds for all below these headings.
        self._qualified: set[tuple[str, ...]] = set()
        # The section where it begins, and a note about it that is not understood.
        self._since = 0
        self._note: list[str] = []
        # A note about a table can come after sections that were read already. Then all figures
        # in tables from this section on have the doubt "note_not_understood" too.
        self.doubted_since: int | None = None

    def read(self, section: ExtractedSection) -> Iterator[Observation]:
        """The figures of a section. Those with nothing but doubts are left out."""
        path = tuple(section.headings)
        is_qualified = any(path[:i] in self._qualified for i in range(len(path) + 1))
        for found in self._read(section):
            # Two notes can cause the same doubt.
            doubts = list(dict.fromkeys(found.doubts))
            if is_qualified and "title_not_understood" not in doubts:
                doubts.append("title_not_understood")
            if doubts != found.doubts:
                found = replace(found, doubts=doubts)
            if found.confidence >= WORTHLESS:
                yield found

    def _read(self, section: ExtractedSection) -> Iterator[Observation]:
        if section.row_start is not None:
            yield from self._read_records(section, section.row_start)
            return
        if self._table and self._table[0] is not None:
            # The paragraph below a table in a Word file is often a note about it.
            self._add_notes(footnotes(section.content.split("\n"), 0))
        self._table = None
        grids = list(find_grids(section.content))
        skip = [span for _, span in grids]
        qualified = find_qualifier(section.content, skip)
        if any(map(QUALIFIER.search, section.headings)):
            qualified = 0
        is_about_table = False
        for grid, (start, end) in grids:
            is_about_table |= any(map(QUALIFIER.search, (grid.caption, *grid.columns.values())))
            says = (*grid.notes, *(text for row in grid.rows for text in (row.group, row.beside)))
            for figure in self.tables.read(grid):
                found = figure
                is_qualified = qualified is not None and start >= qualified
                if is_qualified and "title_not_understood" not in found.doubts:
                    found = replace(found, doubts=[*found.doubts, "title_not_understood"])
                yield found
            if any(map(QUALIFIER.search, says)):
                # The text below a table with projections is perhaps about them.
                qualified = end if qualified is None else min(qualified, end)
        if is_about_table:
            # The text can repeat what such a table says, before or after it.
            qualified = 0
        self._remember(section, qualified is not None)
        if self.context.is_english:
            yield from observe_text(section.content, self.vocabulary, self.context, skip, qualified)
        self._before = section.content

    def _remember(self, section: ExtractedSection, is_qualified: bool) -> None:
        """In a Word file each table is a section, and so is the text before it."""
        if is_qualified and section.block_start is not None:
            self._qualified.add(tuple(section.headings))

    def stop(self) -> None:
        """Nothing more is read. Perhaps the rest of the table had a note about it."""
        if self._table and self.doubted_since is None:
            self.doubted_since = self._since

    def _add_notes(self, notes: list[str]) -> None:
        strange = (note for note in notes if not self.tables.are_plain([note], self._title))
        if not self._note and (note := next(strange, None)):
            self._note, self.doubted_since = [note], self._since

    def _read_records(self, section: ExtractedSection, first: int) -> Iterator[Observation]:
        rows = _records(section.content)
        start = 0
        is_below_header = False
        if self._table != (section.block_start, first):
            start = find_header(rows)
            above = [row for row in rows[:start] if any(cell.strip() for cell in row)]
            # A line with several cells is a part of the header, and one with a single cell a title.
            titles = [" ".join(row) for row in above if _filled(row) == 1]
            headings = [text for text in section.headings[:-1] if QUALIFIER.search(text)]
            headings += section.headings[-1:]
            self._title = " ".join([*headings, self._last_line(section), *titles])
            self._columns = _join([*(row for row in above if _filled(row) > 1), *rows[start:][:1]])
            self._group = self._carried = ""
            self._since, self._note = section.ordinal, []
            start += 1
            is_below_header = True
            # It is not the title of the next table as well.
            self._before = ""
        self._table = (section.block_start, first + len(rows))
        found: list[Row] = []
        notes: list[str] = []
        # What stands below the last number is perhaps a note about all of them.
        below: list[str] = []
        # The next record with something in it, for each of them.
        following: list[list[str] | None] = [None] * len(rows)
        for i in range(len(rows) - 2, -1, -1):
            following[i] = rows[i + 1] if _filled(rows[i + 1]) else following[i + 1]
        last = max((i for i, row in enumerate(rows) if any(map(_is_value, row))), default=0)
        for i, row in enumerate(rows[start:], start):
            text = " ".join(filter(None, map(str.strip, row)))[: MAX_LABEL + 1]
            if not text:
                continue
            first_cell = next(cell for cell in row if cell.strip())
            was_below_header, is_below_header = is_below_header, False
            if was_below_header and UNIT_CELL.fullmatch(first_cell):
                # The second line of the header: "Unit, ha, %".
                units = _join([row])
                self._columns = {
                    i: f"{header} {units.get(i, '')}".strip() for i, header in self._columns.items()
                }
                continue
            if self._is_marked_note(row):
                # "1, Values in thousands": the number leads to the note.
                text = text.removeprefix(first_cell.strip()).strip()
                notes.append(text)
                continue
            is_note = NOTE.match(text) and not any(map(_is_value, row))
            is_note = is_note or self._is_note_over_header(row, following[i])
            if is_note or NOTE_RECORD.match(text) or NOTE_CELL.fullmatch(first_cell):
                notes.append(text)
            elif is_header := _is_header(row, self._columns):
                # Another table below the first, without a title that we could know. If it has no
                # numbers, it is perhaps a note in several cells.
                notes += [t for t in below if FOOTNOTE.match(t) or ABOUT_NEXT.search(t)]
                notes += [text] * (i > last)
                self._add_notes(notes)
                yield from self.tables.read(Grid(self._title, self._columns, found, self._note))
                found, notes, below = [], [], []
                columns = _join([row])
                if columns != self._columns:
                    self._since, self._note = section.ordinal, []
                self._begin(self._group or " ")
                self._columns = columns
            elif is_header is None:
                # Numbers like years, and nothing says which of both they are.
                self._begin(text)
            elif _filled(row) == 1 and _is_group(row, self._columns):
                # "Africa", "2020" or the title of what follows. It holds for the rows below.
                self._begin(text)
                below.append(text)
            elif not any(map(_is_value, row)):
                # "Kenya, projected"
                self._begin(text)
                below.append(text)
            else:
                cells = dict(enumerate(row))
                found.append(Row(first + i, cells, group=self._group, beside=self._carried))
                self._has_rows = True
                below = []
        self._add_notes(notes + below)
        says = (self._title, self._group, self._carried, *self._columns.values())
        self._remember(section, any(map(UNMEASURED.search, says)))
        yield from self.tables.read(Grid(self._title, self._columns, found, self._note))

    def _begin(self, group: str) -> None:
        """Another group of rows."""
        if group != self._group:
            self._carried = carry(self._carried, self._group, self._has_rows)
        self._group, self._has_rows = group, False

    def _is_note_over_header(self, row: list[str], following: list[str] | None) -> bool:
        """Whether a record without numbers is a note and no header, because one follows it."""
        text = " ".join(row)
        if any(map(_is_value, row)) or not (FOOTNOTE.match(text) or ABOUT_NEXT.search(text)):
            return False
        return following is not None and _is_header(following, self._columns) is True

    def _is_marked_note(self, row: list[str]) -> bool:
        """Whether a record is a note with its number before it, and no row without a figure."""
        first, *others = (cell.strip() for cell in row if cell.strip())
        return (
            re.fullmatch(r"\(?\d{1,2}[.)]?", first) is not None
            and bool(others)
            and not any(map(_is_value, others))
            # "Rank", with 1 and the name of a country below it.
            and not from_name(fold(others[0]))
        )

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
