"""Figures in tables: the records of a CSV or Word file, and the columns on a PDF page.

A cell says only a number. What it means is in the labels around it, so every label must
be understood. "Conifers" beside a number in a table of forest area says that it is only
a part of that area, and such a number is left out.
"""

import itertools
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache

from nuruiq_engine.finder import (
    Context,
    Observation,
    Reading,
    Target,
    Vocabulary,
    assemble,
    without_contradictions,
)
from nuruiq_engine.folding import fold
from nuruiq_engine.places import Place, find_places, from_code, from_name
from nuruiq_engine.reading import (
    CELL,
    MONTH,
    NUMBER,
    YEAR,
    Amount,
    Period,
    find_periods,
    read_cell,
)

MAX_QUOTE = 500
# A cell with more than this holds prose, and says nothing certain about the numbers beside it.
MAX_LABEL = 1_000
# Looking for the header does not go further than this.
HEADER_ROWS = 20

# Words that change nothing about what a number means.
NEUTRAL = re.compile(
    r"(?i:\b(?:total|totals|all|overall|annual|annually|yearly|average|averages|mean|value"
    r"|values|amount|number|figure|figures|estimate"
    r"|estimates|estimated|year|years|calendar|date|period|time|country|countries|or|area|areas"
    r"|region|national|territory|and|of|the|in|per|by|for|from|at|to|on"
    r"|a|an|as|unit|units|indicator|name|with|net|territorial|percentage|share|proportion"
    r"|provisional|revised|final|latest|data|sources|source"
    r"|surface|within|percent|weight|quantity|generated|generation|produced|production|total"
    r"|recorded|measured|n|s|e)\b)|\^\d+|[^\w%^]+|_"
)
# Words of a title that say nothing about the numbers either.
TITLE = re.compile(
    r"(?i:\b(?:tables?|tab|county|counties|province|provinces|district|districts|state|states"
    r"|regions|city|cities|station|stations|site|sites|type|summary|statistics|selected|main"
    r"|between|since|during|over|its|their|this|with|is|are|was|were|which|has|have"
    r"|comparison|development|evolution|respectively|various|different|each|every|other|land|also|shows?)\b)"
    r"|\b[A-Z]?\d{1,3}\b"
)
# Where it is from: "(NFI, 2022)", of which the year is understood already.
SOURCE = re.compile(r"\([A-Z]{2,6}, *\)")
# Columns whose contents say nothing about the numbers beside them.
IGNORED = re.compile(
    r"(?i:\b(?:code|codes|id|iso\d?|notes?|comments?|remarks?|source|sources|footnotes?|rank|no"
    r"|url|reference|references|last updated|income ?group)\b)"
)
# Numbers that are about the values, or that are allowed or planned and not measured.
NO_VALUES = re.compile(
    r"(?i:\b(?:min|minimum|max|maximum|lowest|highest|peak|range|median|sd|s\.d|std|stdev"
    r"|standard|standards|deviation|standard error|cv|variance"
    r"|coefficient|confidence|ci|percentile|samples?|observations?|obs|count|limits?|guidelines?"
    r"|permissible|desirable|allowable|thresholds?"
    r"|targets?|planned|expected|BAU|scenarios?|baseline|projected|projections?|forecast|change|changes|growth|increase|decrease"
    r"|difference|trend|slope|p-value|ranking)\b)"
)
# A cell that says something about a value but is none: "<0.05", "6.5-8.5".
NO_NUMBER = re.compile(
    rf"[<>≤≥]\s*(?:{NUMBER})\s?%?|(?:{NUMBER})\s?%?\s*[<>≤≥]"
    rf"|(?:{NUMBER})\s?%?\s*[–—-]\s*(?:{NUMBER})\s?%?"
    r"|(?i:neg\.?|negligible|bdl|b\.d\.l\.?|trace)"
)
NOTED_YEAR = re.compile(rf"(?:{YEAR})(?:\^\d+|[*†‡])*")
CODES = re.compile(r"(?i:\b(?:code|iso\d?|iso2|iso3|alpha)\b)")
PLACES = re.compile(
    r"(?i:\b(?:country|countries|area|areas|region|regions|territory|economy|nation|state|county"
    r"|counties|province|district|city|station|site|location|place|geography|entity)\b)"
)
TIMES = re.compile(r"(?i:\b(?:year|years|date|period|time|month)\b)")
# A column for one month of many years. The value of a year is not in it.
MONTHLY = re.compile(rf"\W*(?:\w+ )?{MONTH}(?:\s?[–-]\s?{MONTH})?\W*")
MISSING = re.compile(r"(?i:\.{2,3}|…|-+|–|—|n/?a|n\.a\.?|na|nd|x|:|null|none|)")


@dataclass(frozen=True)
class Label:
    """What a label of a table says, and what of it is not understood."""

    text: str
    targets: tuple[Target, ...] = ()
    # Targets that this label excludes, because it names a part or something else.
    others: tuple[Target, ...] = ()
    # Every unit with its scale and its base unit.
    units: tuple[tuple[str, str | None, str], ...] = ()
    period: Period | None = None
    place: Place | None = None
    several: tuple[str, ...] = ()
    rest: str = ""


@dataclass
class Row:
    """One line of a table: its texts and its numbers, by column."""

    number: int | None
    cells: dict[int, str]
    # Where each cell starts in the text of the section, if it was not a record.
    positions: dict[int, int] = field(default_factory=dict)
    group: str = ""
    # A text below the row. It may belong to its label, or begin something new.
    below: str = ""


@dataclass
class Grid:
    caption: str
    columns: dict[int, str]
    rows: Iterable[Row]


class TableReader:
    def __init__(self, vocabulary: Vocabulary, context: Context) -> None:
        self.vocabulary, self.context = vocabulary, context
        # The same labels stand in many rows.
        self.label = lru_cache(maxsize=4096)(self._label)

    def _label(self, text: str) -> Label:
        if len(text) > MAX_LABEL:
            return Label(text[:MAX_LABEL], rest="...")
        folded = fold(text)
        targets = tuple(t for t in self.vocabulary.targets if t.named(folded))
        # "Municipal waste generated" also contains "waste generated".
        if len(targets) > 1:
            longest = {t: max(len(m[0]) for m in t.named(folded)) for t in targets}
            targets = tuple(
                t
                for t in targets
                if not any(
                    longest[o] > longest[t]
                    and any(m[0] in n[0] for m in t.named(folded) for n in o.named(folded))
                    for o in targets
                )
            )
        others = tuple(t for t in self.vocabulary.targets if t.is_other(folded))
        periods, places = find_periods(folded), find_places(folded, self.context.country)
        if code := from_name(folded, self.context.country):
            places = [Place(text, 0, len(folded), code)]
        units = self.vocabulary.units.labels(folded)
        bases = self.vocabulary.pack.conversions
        known = [(unit.symbol, unit.scale, bases[unit.symbol][0]) for unit in units]

        spans = [(p.start, p.end) for p in periods] + [(p.start, p.end) for p in places]
        spans += [(unit.start, unit.end) for unit in units]
        for target in targets:
            spans += [match.span() for match in target.named(folded)]
        for base in {unit[2] for unit in known}:
            # "% of land area" below a title that says "Forest area".
            wholes = [t.whole for t in self.vocabulary.fitting(base) if t.whole]
            spans += [match.span() for whole in wholes for match in whole.finditer(folded)]
        rest = list(folded)
        for start, end in spans:
            rest[start:end] = " " * (end - start)
        several = ["several_periods"] * (len({p.text for p in periods}) > 1)
        several += ["several_places"] * (len({p.text for p in places}) > 1)
        return Label(
            text,
            targets,
            others,
            tuple(known),
            periods[0] if periods else None,
            places[0] if places else None,
            tuple(several),
            NEUTRAL.sub(" ", SOURCE.sub(" ", "".join(rest))).strip(),
        )

    def read(self, grid: Grid) -> Iterator[Observation]:
        """All figures of a table, row by row."""
        caption = self.label(grid.caption)
        ignored: set[int] = set()
        codes: set[int] = set()
        places: set[int] = set()
        times: set[int] = set()
        for column, header in grid.columns.items():
            if CODES.search(header):
                codes.add(column)
            elif NO_VALUES.search(header) or MONTHLY.fullmatch(header):
                ignored.add(column)
            elif self.label(header).targets:
                continue
            elif TIMES.search(header):
                times.add(column)
            elif PLACES.search(header):
                places.add(column)
            elif IGNORED.search(header):
                ignored.add(column)

        rows = list(grid.rows)
        is_year: dict[int, bool] = {}
        for row in rows:
            for column, cell in row.cells.items():
                if cell.strip() and is_year.get(column, True):
                    is_year[column] = bool(NOTED_YEAR.fullmatch(fold(cell).strip()))
        times |= {column for column, only in is_year.items() if only and column in grid.columns}

        for row in rows:
            numbers: dict[int, tuple[Decimal, bool, bool]] = {}
            texts: list[tuple[int, str]] = []
            for column, cell in row.cells.items():
                if column in ignored or MISSING.fullmatch(cell.strip()):
                    continue
                if NO_NUMBER.fullmatch(fold(cell).strip()):
                    continue
                number = None if column in times | codes else read_cell(fold(cell))
                if number is None:
                    texts.append((column, cell))
                else:
                    numbers[column] = number
            if not numbers or any(
                NO_VALUES.search(text) for column, text in texts if column not in codes
            ):
                continue
            labels = self._row_labels(texts, codes, places)
            group = self.label(row.group) if row.group else None
            about = " | ".join(
                " ".join(text.split())
                for text in (grid.caption, row.group, *(cell for _, cell in texts))
                if text.strip()
            )
            observations = []
            for column, (value, percent, marked) in numbers.items():
                above = self.label(grid.columns.get(column, ""))
                found = self._figure(value, percent, above, labels, group, caption)
                if found is None:
                    continue
                target, amount, reading = found
                raw = " ".join(row.cells[column].split())
                doubts = reading.doubts + ("marked_value",) * marked
                if row.below[:1].isalnum() and target in self.label(row.below).others:
                    # Perhaps the second line of the label of this row.
                    doubts += ("label_not_understood",)
                if "," in raw and not self.context.is_english:
                    doubts += ("decimal_comma",)
                one = assemble(
                    target,
                    amount,
                    Reading(reading.period, reading.place, doubts),
                    self.context,
                    raw_text=f"{raw} {amount.unit}" if amount.unit and not percent else raw,
                    quote=f"{about} | {above.text} | {raw}"[:MAX_QUOTE],
                    method="table",
                    position=row.positions.get(column, column + 1),
                    row=row.number,
                )
                observations.append(one)
            yield from without_contradictions(observations)

    def _row_labels(
        self, texts: list[tuple[int, str]], codes: set[int], places: set[int]
    ) -> list[Label]:
        labels = []
        named = any(column in places for column, _ in texts)
        for column, text in texts:
            if column in codes:
                # A name says the same and is easier to check. Other codes say nothing.
                if not named and (code := from_code(text)):
                    labels.append(Label(text, place=Place(text, 0, len(text), code)))
                continue
            label = self.label(text)
            is_known = label.place and not label.rest
            if (
                column in places
                and not label.others
                and not is_known
                and NEUTRAL.sub("", fold(text))
            ):
                # A place that we do not know, such as "Asia & Pacific". "Total" is none.
                label = Label(text, place=Place(text, 0, len(text), None))
            labels.append(label)
        return labels

    def _figure(
        self,
        value: Decimal,
        percent: bool,
        header: Label,
        row: list[Label],
        group: Label | None,
        caption: Label,
    ) -> tuple[Target, Amount, Reading] | None:
        near = [header, *row, *([group] if group else [])]
        everything = [*near, caption]
        units = next((label.units for label in everything if label.units), ())
        named = [t for label in everything for t in label.targets]
        # "In millions of tonnes and percent": the first that a measure can have.
        unit = next(
            (u for u in units if any(t.fits(u[2]) for t in named)), units[-1:] and units[-1]
        )
        if percent:
            unit = ("%", None, "%")

        # The nearest label that names a measure decides.
        targets: tuple[Target, ...] = ()
        named_near = False
        for label in everything:
            fitting = tuple(t for t in label.targets if t.fits(unit[2] if unit else None))
            if fitting:
                targets, named_near = fitting, label is not caption
                break
        targets = tuple(t for t in targets if not any(t in label.others for label in near))
        whole = tuple(t for t in targets if t not in caption.others)
        listed = any(_is_listed(label.text, caption.text) for label in near)
        if not whole and not named_near and not listed:
            return None
        doubts: list[str] = ["part_in_title"] * (not whole)
        targets = whole or targets
        if not targets:
            return None
        doubts += ["several_measures"] * (len(targets) > 1)

        if any(label.rest for label in near):
            if not named_near:
                # Only the caption names the measure, so this is a part of it.
                return None
            doubts.append("label_not_understood")
        others = [label.units for label in everything if label.units]
        if not percent and any(unit not in units for units in others):
            # The title says "thousand ha", and the column "ha".
            doubts.append("label_not_understood")
        if NO_VALUES.search(caption.text) or TITLE.sub(" ", caption.rest).strip():
            doubts.append("title_not_understood")

        period = next((label for label in everything if label.period), None)
        place = next((label for label in everything if label.place), None)
        if place is None:
            # "Bungo" can be a place that we do not know. It is not the whole country.
            strange = next((label for label in near if label.rest[:1].isupper()), None)
            if strange:
                name = " ".join(strange.text.split())
                place = Label(name, place=Place(name, 0, len(name), None))
        for source, what in ((period, "several_periods"), (place, "several_places")):
            if source and what in source.several:
                doubts.append(what)

        symbol, scale, _ = unit or (None, None, None)
        base = None
        if symbol:
            value, base = self.vocabulary.units.convert(value, scale, symbol)
        amount = Amount("", 0, 0, value, " ".join(filter(None, (scale, symbol))) or None, base)
        return (
            targets[0],
            amount,
            Reading(
                period.period if period else None, place.place if place else None, tuple(doubts)
            ),
        )


def _is_listed(text: str, title: str) -> bool:
    """Whether the title is a list with this label in it: "Generation, Recycling and ..."."""
    items = [item.strip().lower() for item in re.split(r"[,.:;]| and ", title)]
    return len(items) > 2 and len(text) > 3 and text.strip().lower() in items


# --- Records of a file -------------------------------------------------------


def find_header(rows: Sequence[list[str]]) -> int:
    """The first record as wide as most of the others. What is above it is a title."""
    widths = [sum(1 for cell in row if cell.strip()) for row in rows[:HEADER_ROWS]]
    if not widths:
        return 0
    usual = max(set(widths), key=lambda width: (widths.count(width), width))
    return next(
        i for i, width in enumerate(widths) if width >= max(2, usual) or width == max(widths)
    )


# --- Columns on a page -------------------------------------------------------

TOKEN = re.compile(r"\S+(?: \S+)*")
WORD = re.compile(r"\S+")
FIGURE = re.compile(r"\s*(?:Figure|Fig\.|Chart|Graph|Map)\s", re.IGNORECASE)
TABLE = re.compile(r"\s*(?:Table|Tab\.)\s", re.IGNORECASE)
MAX_HEADER_LINES = 10
MAX_CAPTION_LINES = 6
# A text this far to the right of the last column is not above it.
BESIDE = 8


@dataclass(frozen=True)
class Token:
    start: int
    end: int
    text: str
    is_number: bool


def _is_number(text: str) -> bool:
    """A number, or what stands in its place."""
    folded = fold(text)
    return bool(text) and any(p.fullmatch(folded) for p in (CELL, MISSING, NO_NUMBER))


def _tokens(line: str) -> list[Token]:
    """The cells of a line. Numbers one space apart are cells of their own."""
    tokens = []
    for match in TOKEN.finditer(line):
        parts = list(WORD.finditer(match[0]))
        if not _is_number(match[0]) and all(_is_number(part[0]) for part in parts):
            tokens += [
                Token(match.start() + p.start(), match.start() + p.end(), p[0], True) for p in parts
            ]
        else:
            tokens.append(Token(*match.span(), match[0], _is_number(match[0])))
    return tokens


def find_grids(content: str) -> Iterator[tuple[Grid, tuple[int, int]]]:
    """Tables on a page, and which part of its text they are."""
    lines = content.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    rows = [_tokens(line) for line in lines]
    is_data = [
        sum(token.is_number for token in row) >= 1
        and any(CELL.fullmatch(fold(token.text)) for token in row)
        and not all(re.fullmatch(YEAR, token.text) for token in row if token.is_number)
        and _is_aligned(row)
        for row in rows
    ]
    at = 0
    while at < len(lines):
        if not is_data[at]:
            at += 1
            continue
        block = [at]
        for i in range(at + 1, len(lines)):
            if is_data[i]:
                block.append(i)
            elif i - block[-1] > 3 or _is_prose(rows[i]):
                break
        grid = _grid(lines, rows, offsets, block)
        last = block[-1]
        if grid:
            first, table = grid
            yield table, (offsets[first], offsets[last + 1])
        at = last + 1


def _is_aligned(row: list[Token]) -> bool:
    """A row has its numbers after its label, each in a cell of its own."""
    first = next(i for i, token in enumerate(row) if token.is_number)
    count = sum(token.is_number for token in row)
    return (first <= 1 and count * 2 >= len(row) - first) or (count >= 3 and count * 2 >= len(row))


def _is_prose(row: list[Token]) -> bool:
    return len(row) <= 2 and any(len(token.text.split()) > 8 for token in row)


class Columns:
    """Where the columns of a table are, and which number is in which.

    Letters differ in width, so numbers of one column do not stand exactly below each
    other. Rows that have a number in every column show the order. Any other row must
    fit between them, or it is left out: a value in the wrong year is worse than none.
    """

    def __init__(self, rows: Sequence[list[Token]], years: list[Token]) -> None:
        numbers = [[token for token in row if token.is_number] for row in rows]
        counts = Counter(map(len, numbers))
        # The usual number of cells. Of two that are as common, the larger.
        self.count = max(counts, key=lambda n: (counts[n] * n, n))
        if len(years) > self.count:
            # Most rows have a cell without anything, so the header shows where the columns are.
            self.count = len(years)
            numbers = [years]
        self.full = [row for row in numbers if len(row) == self.count]
        self.spans = [
            (min(token.start for token in column), max(token.end for token in column))
            for column in zip(*self.full, strict=True)
        ]
        self.middles = [
            sum(token.start + token.end for token in column) / len(column) / 2
            for column in zip(*self.full, strict=True)
        ]
        # In the middle of them, because a row can be shifted.
        self.left = sorted(row[0].start for row in self.full)[len(self.full) // 2]
        # Columns with something else than numbers, such as "5-7".
        self.others = [
            (token.start, token.end)
            for row in rows
            for token in row
            if not token.is_number and token.start > self.left
        ]

    def nearest(self, token: Token) -> int:
        middle = (token.start + token.end) / 2
        return min(range(self.count), key=lambda i: abs(self.middles[i] - middle))

    def place(self, row: list[Token]) -> dict[int, Token] | None:
        numbers = [token for token in row if token.is_number]
        if len(numbers) > self.count:
            # A dash that stands between the columns, such as the unit of a pH value.
            numbers = [
                token
                for token in numbers
                if CELL.fullmatch(fold(token.text))
                or any(token.start < end and start < token.end for start, end in self.spans)
            ]
        if len(numbers) == self.count:
            return dict(enumerate(numbers))
        found: dict[int, Token] = {}
        for token in numbers:
            column = self.nearest(token)
            start, end = self.spans[column]
            if column in found or token.end <= start or token.start >= end:
                return None
            found[column] = token
        return found if len(numbers) < self.count else None

    def over(self, token: Token) -> list[tuple[int, str]]:
        """Which columns a part of the header stands over, with its words."""
        under = [s for s in self.spans if token.start + 1 < s[1] and s[0] + 1 < token.end]
        if not under and any(token.start < s[1] and s[0] < token.end for s in self.others):
            return []
        if len(under) < 2:
            return [(self.nearest(token), token.text)]
        words = list(WORD.finditer(token.text))
        if len(words) == len(under):
            return [
                (
                    self.nearest(Token(token.start + w.start(), token.start + w.end(), "", False)),
                    w[0],
                )
                for w in words
            ]
        # It says something about all of them.
        return [(i, token.text) for i, span in enumerate(self.spans) if span in under]


def _without_index(rows: list[list[Token]], block: list[int]) -> None:
    """The numbers 1, 2, 3 before the labels of the rows are part of the labels."""
    numbered = [i for i in block if len(rows[i]) > 2 and not rows[i][1].is_number]
    first = [rows[i][0].text.rstrip(".") for i in numbered]
    if len(first) < 2 or len(first) * 2 < len(block):
        return
    if not all(re.fullmatch(r"[0-9]{1,4}", text) for text in first):
        return
    values = list(map(int, first))
    if any(b <= a or b - a > 3 for a, b in itertools.pairwise(values)):
        return
    for i in numbered:
        del rows[i][0]


def _years(rows: list[list[Token]], block: list[int]) -> list[Token]:
    """The years above the rows, if they are the header."""
    for line in range(block[0] - 1, max(block[0] - MAX_HEADER_LINES, -1), -1):
        years = [token for token in rows[line] if NOTED_YEAR.fullmatch(fold(token.text))]
        if len(years) > 1:
            return years
    return []


def _grid(
    lines: list[str], rows: list[list[Token]], offsets: list[int], block: list[int]
) -> tuple[int, Grid] | None:
    """The table of these rows."""
    if len(block) < 2:
        return None
    _without_index(rows, block)
    years = _years(rows, block)
    columns = Columns([rows[i] for i in block], years)
    if len(columns.full) < 2 and len(block) > 2 and columns.full != [years]:
        return None

    headers: dict[int, list[str]] = {i: [] for i in range(columns.count)}
    stub: list[str] = []
    unit = ""
    # The columns that one line of the header names all at once.
    named: set[int] = set()
    first = block[0]
    line, taken, blank = block[0] - 1, 0, 0
    while line >= 0 and taken < MAX_HEADER_LINES and blank < 2:
        tokens = rows[line]
        if not tokens:
            blank += 1
            line -= 1
            continue
        inside = [
            token
            for token in tokens
            if token.end > columns.left and token.start < columns.spans[-1][1] + BESIDE
        ]
        if (
            not inside
            and line < block[0] - 1
            and named
            and len(lines[line].strip()) < columns.left
            and any(token.start >= columns.left for token in rows[line - 1])
        ):
            # The name of the first column, between two lines about the others.
            stub = [token.text for token in tokens] + stub
            line -= 1
            continue
        alone = len(tokens) == 1 and columns.count > 2 and tokens[0].start <= columns.left
        if (alone or not inside) and line == block[0] - 1:
            # "Kenya" above the first row, which begins with "Forest".
            first = line
            line -= 1
            continue
        if (
            not inside
            or TABLE.match(lines[line])
            or FIGURE.match(lines[line])
            or _is_prose(tokens)
            # A title begins at the margin and runs over the columns.
            or alone
            or (len(tokens) == 1 and tokens[0].start < columns.left * 0.6 and columns.count > 1)
        ):
            break
        years = [token for token in inside if token.is_number]
        if len(tokens) == 1 and named and columns.nearest(tokens[0]) in named:
            # Above a header that is complete, one text for all columns: mostly the unit.
            unit = f"{tokens[0].text} {unit}"
        elif len(years) == columns.count:
            for column, token in enumerate(years):
                headers[column].insert(0, token.text)
            stub = [token.text for token in tokens if token.end <= columns.left] + stub
            named = set(headers)
        else:
            found: dict[int, list[str]] = {}
            for token in inside:
                for column, word in columns.over(token):
                    found.setdefault(column, []).append(word)
            for column, words in found.items():
                headers[column][:0] = words
            stub = [token.text for token in tokens if token.end <= columns.left] + stub
            if len(found) >= max(2, columns.count - 1):
                named |= set(found)
        taken += 1
        blank = 0
        line -= 1

    caption: list[str] = []
    top = line
    while top >= 0 and len(caption) < MAX_CAPTION_LINES:
        text = lines[top].strip()
        if not text and caption:
            break
        if text:
            caption.insert(0, text)
        if TABLE.match(text) or FIGURE.match(text):
            break
        top -= 1
    title = " ".join(caption)
    if FIGURE.match(title):
        return None
    found_rows = list(_rows(lines, rows, offsets, block, first, columns))
    if not found_rows:
        return None
    return max(top, 0) if TABLE.match(title) else line + 1, Grid(
        f"{title} {unit}".strip(),
        {i + 1: " ".join(words) for i, words in headers.items()} | {0: " ".join(stub)},
        found_rows,
    )


def _is_rest(text: str, label: str) -> bool:
    """Whether a line is the end of the label above: "Oxygen (in %" and "saturation)"."""
    open_ = label.count("(") > label.count(")")
    return bool(text) and (open_ or text[0].islower() or text[0] == "(")


def _rows(
    lines: list[str],
    rows: list[list[Token]],
    offsets: list[int],
    block: list[int],
    first: int,
    columns: Columns,
) -> Iterator[Row]:
    group = ""
    used: set[int] = set()
    known = set(block)

    def text_of(line: int) -> str:
        """The label of a line without numbers."""
        if not 0 <= line < len(lines) or line in known:
            return ""
        return " ".join(token.text for token in rows[line] if token.start <= columns.left)

    for i in range(first, block[-1] + 1):
        if i not in known:
            if i not in used and (text := text_of(i)):
                group = text
            continue
        placed = columns.place(rows[i])
        if placed is None:
            continue
        below = text_of(i + 1)
        start = min(token.start for token in placed.values())
        label = " ".join(
            token.text for token in rows[i] if not token.is_number and token.start < start
        )
        if label and _is_rest(below, label):
            label, below = f"{label} {below}", ""
            used.add(i + 1)
        if not label and not NOTED_YEAR.fullmatch(
            fold(min(placed.values(), key=lambda t: t.start).text)
        ):
            # The label is higher than the row: "Northern" above it, and "Ireland" below.
            above = text_of(i - 1)
            label, below = f"{above} {below}".strip(), ""
            used |= {i - 1, i + 1}
            if above and group == above:
                group = ""
        yield Row(
            None,
            {0: label, **{column + 1: token.text for column, token in placed.items()}},
            {column + 1: offsets[i] + token.start for column, token in placed.items()},
            group,
            below,
        )
