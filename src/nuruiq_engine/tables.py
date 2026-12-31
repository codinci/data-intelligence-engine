"""Figures in tables: the records of a CSV or Word file, and the columns on a PDF page.

A cell says only a number. What it means is in the labels around it, so every label must
be understood. "Conifers" beside a number in a table of forest area says that it is only
a part of that area, and such a number is left out.
"""

import enum
import itertools
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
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
from nuruiq_engine.prose import UNMEASURED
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
# What takes the place of a long label that is not repeated.
ABRIDGED = "(abridged)"
# Looking for the header does not go further than this.
HEADER_ROWS = 20

# Words that change nothing about what a number means.
NEUTRAL = re.compile(
    r"(?i:\b(?:total|totals|all|overall|annual|annually|yearly|average|averages|mean|value"
    r"|values|amount|number|figure|figures|estimate"
    r"|estimates|estimated|year|years|calendar|date|period|time|country|countries|or|area|areas"
    r"|region|national|territory|and|of|the|in|by|for|from|at|to|on"
    r"|a|an|as|unit|units|indicator|name|with|net|territorial|percentage|share|proportion"
    r"|provisional|revised|final|latest|data|sources|source"
    r"|surface|within|percent|per cent|weight|quantity|generated|generation|produced|production"
    r"|recorded|measured)\b)|(?<=\w\()(?:s|es)(?=\))|\^\d+|[^\w%^+<>≤≥±~≈×]+|_"
)
# Words of a title that say nothing about the numbers either.
TITLE = re.compile(
    r"(?i:\b(?:tables?|tab|county|counties|province|provinces|district|districts|state|states"
    r"|regions|city|cities|station|stations|site|sites|type|summary|statistics|selected|main"
    r"|between|since|during|over|its|their|this|with|is|are|was|were|which|has|have"
    r"|comparison|development|evolution|respectively|various|different|each|land|also|shows?)\b)"
)
# "Table 3.2" and "4.1 Forest area", but not "100 ha".
NUMBERING = re.compile(
    r"(?i:\b(?:tables?|tab|annex|appendix)\b\.?)\s{0,9}[A-Z]?\d{1,3}(?:[.-]\d{1,3}){0,3}[a-z]?\b"
    r"|^\W*\d{1,2}(?:\.\d{1,2}){0,3}\.?(?=\s+[A-Z][a-z])"
)
# Marks that point to a note: "Forest area¹", "2020*".
MARKS = re.compile(rf"[*†‡§]|(?:(?<=[A-Za-z]{{4}})|(?<=\b{YEAR}))\^\d{{1,2}}(?!\d)")
# Where it is from: "(NFI, 2022)", of which the year is understood already.
SOURCE = re.compile(r"\([A-Z]{2,6}, *\)")
SOURCED = re.compile(rf"\([A-Z]{{2,6}}, *{YEAR}\)")
# Columns whose contents say nothing about the numbers beside them.
IGNORED = re.compile(
    r"(?i:\b(?:id|source|sources|rank|no|url|reference|references|last updated|income ?group)\b)"
)
# Columns whose contents can say anything about them. A number below "Scenario" is its name, and
# one below "Multiplier" changes the value.
NOTES = re.compile(r"(?i:\b(?:notes?|comments?|remarks?|footnotes?)\b)")
ABOUT_VALUES = re.compile(
    r"(?i:\b(?:scenarios?|variants?|multipliers?|multiply|scale|scaling|factors?|conversion"
    r"|percentiles?|thresholds?|baseline)\b)"
)
# Numbers that are about the values, or that are allowed or planned and not measured.
NO_VALUES = re.compile(
    r"(?i:\b(?:min|minimum|max|maximum|lowest|highest|peak|range|median|sd|s\.d|std|stdev"
    r"|standard|standards|deviation|standard error|cv|variance"
    r"|coefficient|confidence|ci|percentile|samples?|observations?|obs|count|limits?|guidelines?"
    r"|permissible|desirable|allowable|thresholds?"
    r"|targets?|planned|expected|BAU|scenarios?|baseline|projected|projections?"
    r"|forecasts?|forecasted|expectations?|plans?|predicted|predictions?|assumed|assumptions?|goals?"
    r"|simulated|simulations?|hypothetical|change|changes|growth|increase|decrease"
    r"|difference|trend|slope|p-value|ranking)\b)"
)
# A cell that says something about a value but is none: "<0.05", "6.5-8.5".
NO_NUMBER = re.compile(
    rf"[<>≤≥]\s*(?:{NUMBER})\s?%?|(?:{NUMBER})\s?%?\s*[<>≤≥]"
    rf"|(?:{NUMBER})\s?%?\s*[–—-]\s*(?:{NUMBER})\s?%?"
    r"|(?i:neg\.?|negligible|bdl|b\.d\.l\.?|trace)"
)
# "2020*" and "2019-20".
YEARS = re.compile(rf"(?:{YEAR})(?:\s?[/–—-]\s?\d\d(?:\d\d)?)?(?:\^\d+|[*†‡])*")
NOTED_YEAR = re.compile(rf"(?:{YEAR})(?:\^\d+|[*†‡])*")
CODES = re.compile(r"(?i:\b(?:codes?|iso\d?|alpha(?:-?[23])?|series)\b)")
# Places inside of a country. A number below such a word is the name of one: "Station 63740".
INSIDE = re.compile(
    r"(?i:\b(?:regions?|states?|county|counties|provinces?|districts?|city|cities|towns?|stations?"
    r"|sites?|locations?|places?)\b)"
)
IDENTIFIER = re.compile(rf"{CODES.pattern}|(?i:\b(?:ids?|identifiers?|no|numbers?)\b)")
# These codes are about the measure, which has a name too.
SERIES = re.compile(r"(?i:\b(?:series|indicator)\b)")
# What a column with the names of measures or their parts is called.
NAMES = re.compile(r"(?i:\b(?:variables?|items?|elements?|measures?|categor(?:y|ies)|types?)\b)")
PLACES = re.compile(
    r"(?i:\b(?:country|countries|area|areas|region|regions|territory|economy|nation|state|county"
    r"|counties|province|district|city|station|site|location|place|geography|entity)\b)"
)
TIMES = re.compile(
    r"(?i:\b(?:year|years|date|period|time|month)\b|^\W*(?:quarter|season|week|day|hour)\W*$)"
)
# A column for one month of many years. The value of a year is not in it.
MONTHLY = re.compile(rf"\W*(?:\w+ )?{MONTH}(?:\s?[–-]\s?{MONTH})?\W*")
# What stands below a table and is about it.
NOTE_WORD = r"\W*(?:Notes?|Remarks?|Comments?|N\.?B\.?)\b"
SOURCE_WORD = r"\W*(?:Data )?Sources?\b"
NOTE = re.compile(rf"{NOTE_WORD}|\s*[*†‡]", re.IGNORECASE)
SOURCES = re.compile(rf"{SOURCE_WORD}\s*:", re.IGNORECASE)
# Whatever else is in such a record, it is no figure.
NOTE_RECORD = re.compile(rf"(?:{NOTE_WORD}|{SOURCE_WORD}|\W*Units?)\s*:", re.IGNORECASE)
# A cell with only "Note:", and the text in the next one.
UNIT_CELL = re.compile(r"\W*Units?\W*", re.IGNORECASE)
NOTE_CELL = re.compile(rf"(?:{NOTE_WORD}|{SOURCE_WORD})\W*|{UNIT_CELL.pattern}", re.IGNORECASE)
FOOTNOTE = re.compile(
    rf"{NOTE_WORD}|{SOURCE_WORD}|\W*(?:Units?|Values?|Figures|Numbers|Data|All)\b"
    r"|\s*(?:[*†‡(]|[a-z\d]{1,2}[.)]\s|\^\d)"
    # "2020: projections"
    r"|[^:.]{1,40}:\s",
    re.IGNORECASE,
)
# What a source is called: "World Bank (2021)", but not "FAO, values in thousands".
SOURCE_NAME = re.compile(
    r"(?:[\s,;:.()&/'\"–-]*+(?!(?i:models?|modell?ed|outlook|values?|figures?|data|numbers?|units?|all|only|excluding|including|excludes?"
    r"|includes?|except|without|not|no|thousands?|millions?|billions?|hundreds?|refers?)\b)"
    r"(?:https?://\S+|www\.\S+|(?!0)\d{1,3}\b|(?:19|20)\d\d\b|[^\W\d_a-z][\w.-]*\b|(?:of|the|and|for|on|in|de|des|du|la"
    r"|et|al|by|from|accessed|low|lower|middle|upper|high|income)\b))*+[\s,;:.()&/'\"–-]*"
)
SENTENCE_END = re.compile(r"\w{2}[.;:!?]\s+\S")
MISSING = re.compile(r"(?i:\.{2,3}|…|-+|–|—|n/?a|n\.a\.?|na|nd|x|:|null|none|)")


class Kind(enum.Enum):
    """What a column has."""

    # Figures, or labels of the rows.
    VALUE = enum.auto()
    TIME = enum.auto()
    PLACE = enum.auto()
    CODE = enum.auto()
    # Numbers and codes that name a place inside of a country.
    IDENTIFIER = enum.auto()
    # Every word in it must be understood.
    NOTE = enum.auto()
    # Its numbers are no figures. Its words say something about those beside them.
    STATISTIC = enum.auto()
    HARMLESS = enum.auto()


def _is_year(number: Decimal) -> bool:
    return 1900 <= number <= 2100 and number == number.to_integral_value()


def is_flag(number: Decimal) -> bool:
    """1 can stand for "yes", and 1000 or 0.01 for a scale."""
    is_digit = number == number.to_integral_value() and abs(number) < 10
    return is_digit or number.normalize().as_tuple().digits == (1,)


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
    # The same if the label is the title of the table.
    title: str = ""
    # The signs that point to notes.
    marks: str = ""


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
    # What stands to the right of the numbers, or far above them. It can be about them.
    beside: str = ""


@dataclass
class Grid:
    caption: str
    columns: dict[int, str]
    rows: Iterable[Row]
    # The texts beside its columns or below its rows, if they are about the table.
    notes: Sequence[str] = ()


class Around:
    """What the labels of a row say together, for all of its numbers. The first counts most."""

    def __init__(self, labels: Sequence[Label], headers: Sequence[Label], items: set[str]) -> None:
        self.targets = tuple(dict.fromkeys(label.targets for label in labels if label.targets))
        self.named = {target for targets in self.targets for target in targets}
        self._fitting: dict[str | None, tuple[Target, ...]] = {}
        self.others = {target for label in labels for target in label.others}
        # Those of the first label that has any.
        self.units = next((label.units for label in labels if label.units), ())
        # What all of them name. Those above the labels say nothing certain about the numbers, but
        # may contradict.
        stated = {label.units for label in (*labels, *headers) if label.units}
        self.agreed = set.intersection(*map(set, stated)) if stated else None
        self.period = next((label for label in labels if label.period), None)
        self.place = next((label for label in labels if label.place), None)
        self.days = {(p.first, p.until) for label in labels if (p := label.period)}
        self.places = {q.code or q.text for label in labels if (q := label.place)}
        self.is_understood = not any(label.rest for label in labels)
        self.strange = next((label for label in labels if label.rest[:1].isupper()), None)
        # Each once, because this is looked at for every number.
        self.marks = "".join({mark for label in labels for mark in label.marks})
        # Whether one of them is a part of the title, if that is a list.
        self.is_listed = any(label.text.strip().lower() in items for label in labels)

    def fitting(self, base: str | None) -> tuple[Target, ...]:
        """What the nearest label names that a number with this unit can be."""
        if base not in self._fitting:
            fitting = (tuple(t for t in targets if t.fits(base)) for targets in self.targets)
            self._fitting[base] = next(filter(None, fitting), ())
        return self._fitting[base]


class TableReader:
    def __init__(self, vocabulary: Vocabulary, context: Context) -> None:
        self.vocabulary, self.context = vocabulary, context
        # The same labels stand in many rows.
        self.label = lru_cache(maxsize=4096)(self._label)

    def _label(self, text: str) -> Label:
        if len(text) > MAX_LABEL:
            return Label(text[:MAX_LABEL], rest="...", title="...")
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
        named = [match.span() for target in targets for match in target.named(folded)]
        # "Thousands Forest" in "Thousands Forest area" is no place.
        places = [
            p for p in places if p.code or not any(a < p.end and p.start < b for a, b in named)
        ]
        units = self.vocabulary.units.labels(folded)
        bases = self.vocabulary.pack.conversions
        known = [(unit.symbol, unit.scale, bases[unit.symbol][0]) for unit in units]

        spans = [(p.start, p.end) for p in periods] + [(p.start, p.end) for p in places]
        spans += [(unit.start, unit.end) for unit in units]
        spans += named
        for base in {unit[2] for unit in known}:
            # "% of land area" below a title that says "Forest area".
            wholes = [t.whole for t in self.vocabulary.fitting(base) if t.whole]
            spans += [match.span() for whole in wholes for match in whole.finditer(folded)]
        rest = _without(folded, spans)
        numbering = [match.span() for match in NUMBERING.finditer(folded)]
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
            _strange(rest),
            TITLE.sub(" ", _strange(_without(rest, numbering))).strip(),
            "".join(MARKS.findall(folded)),
        )

    def _is_plain_note(self, text: str, caption: Label | None = None) -> bool:
        """Whether a note changes nothing. "2019" beside the year 2020 would.

        It may repeat the unit of the title.
        """
        note = self.label(text)
        says = note.rest or note.period or note.place or note.others or note.marks
        units = note.units if caption is None or note.units != caption.units else ()
        return not says and not units and not NO_VALUES.search(text)

    def are_plain(self, notes: Iterable[str], caption: str) -> bool:
        """Whether nothing in the notes of a table says more than its title does."""
        return all(self._is_plain_footnote(note, self.label(caption)) for note in notes)

    def _is_plain_footnote(self, text: str, caption: Label) -> bool:
        """The same for a text below the table, which often names its source."""
        if match := SOURCES.match(text):
            return self._is_source(text[match.end() :])
        return self._is_plain_note(NOTE.sub("", text, count=1), caption)

    def _is_source(self, text: str) -> bool:
        """Whether a text only names where something is from, in one phrase of names."""
        return (
            len(text) <= MAX_LABEL
            and SOURCE_NAME.fullmatch(fold(text)) is not None
            and not SENTENCE_END.search(text)
            and not NO_VALUES.search(text)
            and not self.label(text).units
        )

    def _is_plain_header(self, label: Label) -> bool:
        """Whether the years or places below it are those of the values.

        They are not with "Fiscal year", "Published" or "Country of origin".
        """
        says = label.marks or label.period or label.units
        return not says and not PLACES.sub("", TIMES.sub("", label.rest)).strip()

    def read(self, grid: Grid) -> Iterator[Observation]:
        """All figures of a table, row by row."""
        found = list(self._read(grid))
        if not self.are_plain(grid.notes, grid.caption):
            # "Figures for 2020 are projected", "Values are in thousands".
            found = [replace(o, doubts=["note_not_understood", *o.doubts]) for o in found]
        yield from without_contradictions(found)

    def _read(self, grid: Grid) -> Iterator[Observation]:
        caption = self.label(grid.caption)
        items = _items(grid.caption)
        columns = {i: header[: MAX_LABEL + 1] for i, header in grid.columns.items()}
        # Each is looked at once: there can be more of them than the cache holds.
        heads = {column: self.label(header) for column, header in columns.items()}
        kinds = {column: self._kind(head) for column, head in heads.items()}
        # Nothing says what a number in such a column counts.
        unclear = {column for column, head in heads.items() if self._is_unclear(head)}
        title = " ".join(grid.caption[: 2 * MAX_LABEL].split())
        rows = list(grid.rows)
        is_year: dict[int, bool] = {}
        for row in rows:
            for column, cell in row.cells.items():
                if cell.strip() and is_year.get(column, True):
                    is_year[column] = bool(NOTED_YEAR.fullmatch(fold(cell).strip()))
        for column, only in is_year.items():
            if column not in columns:
                continue
            # An area of 1900 ha is no year.
            is_label = kinds[column] is Kind.PLACE and not INSIDE.search(columns[column])
            if only and column in unclear and (is_label or kinds[column] is Kind.VALUE):
                kinds[column] = Kind.TIME
        # A number there can be anything about its row, such as a depth or the name of a plot.
        unknown = {column for column, head in heads.items() if head.rest and not head.targets}
        # A word below "Item" is a name, but a number there is a code that nobody explains.
        unknown_words = {column for column in unknown if NAMES.sub("", heads[column].rest).strip()}
        # The first column often has no name. Another one can say anything.
        nameless = {column for column, header in columns.items() if column and not header.strip()}
        if all(column in nameless for column in columns if column):
            nameless = set()
        # An "x" there is a mark, and not a missing value.
        marked_columns = {
            column
            for column, kind in kinds.items()
            if kind in (Kind.STATISTIC, Kind.NOTE) or column in unknown or column in nameless
        }
        # Whether the years and places of a column are those of the values.
        is_strange = {
            column
            for column, kind in kinds.items()
            if kind in (Kind.TIME, Kind.PLACE) and not self._is_plain_header(heads[column])
        }

        for row in rows:
            group = row.group[: MAX_LABEL + 1]
            numbers: dict[int, tuple[Decimal, bool, bool]] = {}
            texts: list[tuple[int, str]] = []
            remarks = [row.beside] if row.beside else []
            is_noted = False
            for column, cell in row.cells.items():
                text = fold(cell).strip()
                if column not in columns:
                    # More cells than the header has. Nothing says what they are about.
                    is_noted = is_noted or bool(text)
                    continue
                kind = kinds[column]
                if kind is Kind.CODE:
                    # "NA" is Namibia, and "BAU" no place at all.
                    if from_code(text):
                        texts.append((column, cell))
                    elif not SERIES.search(columns[column]) or NO_VALUES.search(text):
                        remarks += [cell] if text else []
                    continue
                if MISSING.fullmatch(text):
                    is_noted = is_noted or (text in ("x", "X") and column in marked_columns)
                    continue
                number = read_cell(text)
                if kind is Kind.IDENTIFIER or (
                    kind is Kind.PLACE and INSIDE.search(columns[column])
                ):
                    texts.append((column, cell))
                    continue
                if kind is Kind.STATISTIC and column in unclear:
                    # "Target year: 2030", which a spreadsheet may write as "2030.0".
                    is_year_there = number is not None and _is_year(number[0])
                    is_noted = is_noted or is_year_there or bool(YEARS.fullmatch(text))
                if number and kind in (Kind.STATISTIC, Kind.VALUE, Kind.PLACE):
                    is_noted = is_noted or (column in unclear and is_flag(number[0]))
                    is_noted = is_noted or (kind is Kind.VALUE and column in unknown)
                    is_noted = is_noted or column in nameless
                if kind is Kind.NOTE:
                    remarks.append(cell)
                elif kind is Kind.HARMLESS:
                    is_noted = is_noted or not (number or self._is_source(cell))
                elif kind is Kind.STATISTIC:
                    remarks += [] if number or NO_NUMBER.fullmatch(text) else [cell]
                elif kind is Kind.TIME:
                    texts.append((column, cell))
                elif number:
                    numbers[column] = number
                elif not NO_NUMBER.fullmatch(text):
                    texts.append((column, cell))
                    # "Unit per capita", with "ha" below it.
                    is_noted = is_noted or (column in unknown_words and kind is Kind.VALUE)
                elif column in unknown:
                    is_noted = True
            if not numbers or any(
                NO_VALUES.search(text) for column, text in texts if kinds.get(column) != Kind.CODE
            ):
                continue
            labels = self._row_labels(texts, kinds)
            labels += [self.label(group)] if group else []
            above_texts = [heads[column] for column, _ in texts]
            around = Around(labels, above_texts, items)
            is_noted = is_noted or not all(map(self._is_plain_note, remarks))
            always = ("note_not_understood",) * is_noted
            always += ("label_not_understood",) * any(column in is_strange for column, _ in texts)
            about = " | ".join(
                " ".join(text.split())
                for text in (title, group, *(cell for _, cell in texts), *remarks)
                if text.strip()
            )[-MAX_QUOTE:]
            for column, (value, percent, marked) in numbers.items():
                above = heads[column]
                found = self._figure(value, percent, above, around, caption, items)
                if found is None:
                    continue
                target, amount, reading = found
                raw = " ".join(row.cells[column].split())
                doubts = reading.doubts + always + _noted(raw if marked else "")
                if row.below[:1].isalnum() and target in self.label(row.below).others:
                    # Perhaps the second line of the label of this row.
                    doubts += ("label_not_understood",)
                if "," in raw and not self.context.is_english:
                    doubts += ("decimal_comma",)
                yield assemble(
                    target,
                    amount,
                    Reading(reading.period, reading.place, doubts),
                    self.context,
                    raw_text=f"{raw} {amount.unit}" if amount.unit and not percent else raw,
                    # The figure stands at the end, and is never cut off.
                    quote=f"{about} | {above.text[: MAX_QUOTE // 2]} | {raw}"[-MAX_QUOTE:],
                    method="table",
                    position=row.positions.get(column, column + 1),
                    row=row.number,
                )

    def _kind(self, label: Label) -> Kind:
        """What the cells of a column are. Whatever is not known here stays a value or a label."""
        header = label.text
        if ABOUT_VALUES.search(header):
            return Kind.NOTE
        if NO_VALUES.search(header) or MONTHLY.fullmatch(header):
            return Kind.STATISTIC
        if IDENTIFIER.search(header) and INSIDE.search(header):
            return Kind.IDENTIFIER
        if CODES.search(header):
            strange = CODES.sub("", PLACES.sub("", label.rest)).strip()
            return Kind.NOTE if strange else Kind.CODE
        if label.targets:
            return Kind.VALUE
        if NOTES.search(header):
            return Kind.NOTE
        if TIMES.search(header):
            return Kind.TIME
        if PLACES.search(header):
            return Kind.PLACE
        if IGNORED.search(header):
            return Kind.NOTE if IGNORED.sub("", label.rest).strip() else Kind.HARMLESS
        return Kind.VALUE

    def _is_unclear(self, above: Label) -> bool:
        return bool(above.text.strip()) and not (
            above.units or above.targets or above.period or above.place
        )

    def _row_labels(self, texts: list[tuple[int, str]], kinds: dict[int, Kind]) -> list[Label]:
        labels = []
        by_code = {
            code: Label(text, place=Place(text, 0, len(text), code))
            for column, text in texts
            if kinds.get(column) == Kind.CODE and (code := from_code(fold(text).strip()))
        }
        for column, text in texts:
            if kinds.get(column) == Kind.CODE:
                continue
            kind = kinds.get(column)
            if kind is Kind.IDENTIFIER or (kind is Kind.PLACE and _is_number(text.strip())):
                code = from_code(fold(text).strip()) if "-" in text else None
                labels.append(Label(text, place=Place(text, 0, len(text), code)))
                continue
            label = self.label(text)
            is_known = label.place and not label.rest
            if (
                kind is Kind.PLACE
                and not label.others
                and not is_known
                and NEUTRAL.sub("", fold(text))
            ):
                # A place that we do not know, such as "Asia & Pacific". "Total" is none.
                label = replace(label, place=Place(text, 0, len(text), None), rest="")
            labels.append(label)
        # A name says the same as a code, and is easier to check. If it says something else, both
        # count. "Cork" is not in our list, and does not contradict "IE".
        names = [label.place.code for label in labels if label.place]
        known = [name for name in names if name]
        for code, label in by_code.items():
            if not names or (known and not any(name.startswith(code) for name in known)):
                labels.append(label)
        return labels

    def _figure(
        self,
        value: Decimal,
        percent: bool,
        header: Label,
        around: Around,
        caption: Label,
        items: set[str],
    ) -> tuple[Target, Amount, Reading] | None:
        """What a number says. "items" are the parts of the title, if it is a list."""
        units = header.units or around.units or caption.units
        named = {*header.targets, *around.named, *caption.targets}
        # "In millions of tonnes and percent": the first that a measure can have.
        unit = next(
            (u for u in units if any(t.fits(u[2]) for t in named)), units[-1:] and units[-1]
        )
        if percent:
            unit = ("%", None, "%")

        # The nearest label that names a measure decides.
        base = unit[2] if unit else None
        targets = tuple(t for t in header.targets if t.fits(base)) or around.fitting(base)
        named_near = bool(targets)
        targets = targets or tuple(t for t in caption.targets if t.fits(base))
        targets = tuple(t for t in targets if t not in header.others and t not in around.others)
        whole = tuple(t for t in targets if t not in caption.others)
        listed = around.is_listed or header.text.strip().lower() in items
        if not whole and not named_near and not listed:
            return None
        doubts: list[str] = ["part_in_title"] * (not whole)
        targets = whole or targets
        if not targets:
            return None
        doubts += ["several_measures"] * (len(targets) > 1)

        if header.rest or not around.is_understood:
            if not named_near:
                # Only the caption names the measure, so this is a part of it.
                return None
            doubts.append("label_not_understood")
        is_agreed = around.agreed is None or unit in around.agreed
        is_agreed &= all(unit in units for units in (header.units, caption.units) if units)
        if not percent and not is_agreed:
            # The title says "thousand ha", and the column "ha".
            doubts.append("label_not_understood")
        if NO_VALUES.search(caption.text) or caption.title:
            doubts.append("title_not_understood")
        for label in (header, caption):
            if len(set(label.units)) > len({base for _, _, base in label.units}):
                # "Thousand ha" or "Mha", and then "ha".
                doubts.append("label_not_understood")
        doubts += _noted(header.marks + around.marks + caption.marks)

        period = next((x for x in (header, around.period, caption) if x and x.period), None)
        place = next((x for x in (header, around.place, caption) if x and x.place), None)
        # A year in the row and another one above the column.
        days = (header.period.first, header.period.until) if header.period else None
        if len(around.days) + (days is not None and days not in around.days) > 1:
            doubts.append("several_periods")
        elif period and caption.period and not _covers(caption, period):
            # "Period: 2010-2015" above a column for 2020.
            doubts.append("several_periods")
        here = header.place and (header.place.code or header.place.text)
        if len(around.places) + bool(here and here not in around.places) > 1 or not _is_within(
            place, caption
        ):
            doubts.append("several_places")
        if place is None:
            # "Bungo" can be a place that we do not know. It is not the whole country.
            strange = header if header.rest[:1].isupper() else around.strange
            if strange:
                name = " ".join(strange.text.split())
                place = Label(name, place=Place(name, 0, len(name), None))
        for source, what in ((period, "several_periods"), (place, "several_places")):
            if source and what in source.several:
                doubts.append(what)

        symbol, scale, _ = unit or (None, None, None)
        converted = None
        if symbol:
            value, converted = self.vocabulary.units.convert(value, scale, symbol)
        text = " ".join(filter(None, (scale, symbol))) or None
        amount = Amount("", 0, 0, value, text, converted)
        return (
            targets[0],
            amount,
            Reading(
                period.period if period else None, place.place if place else None, tuple(doubts)
            ),
        )


def _without(text: str, spans: Iterable[tuple[int, int]]) -> str:
    rest = list(text)
    for start, end in spans:
        rest[start:end] = " " * (end - start)
    return "".join(rest)


def _is_within(place: Label | None, title: Label) -> bool:
    """Whether a place can be in a table with this title. Uganda is not in one about Kenya."""
    if not place or not place.place or not title.place or title.several:
        return True
    here, there = place.place.code, title.place.code
    if there is None:
        # A title about a basin or a region that we do not know.
        return place.place.text == title.place.text
    return not here or here[:2] == there[:2]


def _covers(title: Label, label: Label) -> bool:
    """Whether the period of a title has that of a figure in it."""
    whole, part = title.period, label.period
    if not whole or not part or title.several or SOURCED.search(title.text):
        return True
    return whole.first <= part.first and part.until <= whole.until


def _noted(marks: str) -> tuple[str, ...]:
    """A raised digit is mostly for a source, and any other mark for something to know."""
    has_sign = re.search(r"[*†‡§]", marks) is not None
    return ("note_not_understood",) * has_sign + ("marked_value",) * bool(marks and not has_sign)


def _strange(text: str) -> str:
    """The words that are not understood."""
    return NEUTRAL.sub(" ", SOURCE.sub(" ", MARKS.sub(" ", text))).strip()


def _items(title: str) -> set[str]:
    """What a title lists, if it does: "Generation, Recycling and ..."."""
    items = [item.strip().lower() for item in re.split(r"[,.:;]| and ", title)]
    return {item for item in items if len(item) > 3} if len(items) > 2 else set()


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
MAX_FOOTNOTE_LINES = 20
# A line with so few words says something about the table above it, and is no paragraph.
SHORT_NOTE = 8
# "x 1000" is a note, and no row with a missing value.
SCALE = re.compile(r"\s*[x×*]\s*10*(?:[ ,]000)*(?:\^\d+)?\s*")
PAGE_NUMBER = re.compile(r"\s*(?:Page )?\d{1,4}\s*")
# "4.2 Water quality", but "1. Values in thousands" is a note.
HEADING = re.compile(r"\s*\d{1,2}(?:\.\d{1,2})+\.?\s+[A-Z][a-z]")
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
        and not _are_years(row)
        and _is_aligned(row)
        and not SCALE.fullmatch(fold(line))
        and not _is_marked_note(row)
        for line, row in zip(lines, rows, strict=True)
    ]
    # What stands above it belongs to the table before.
    floor = at = 0
    while at < len(lines):
        if not is_data[at]:
            at += 1
            continue
        block = [at]
        for i in range(at + 1, len(lines)):
            if is_data[i]:
                block.append(i)
            elif i - block[-1] > 3 or _is_prose(rows[i]) or _are_years(rows[i], 2):
                # The years are the header of another table.
                break
        grid = _grid(lines, rows, offsets, block, floor)
        last = block[-1]
        if grid:
            first, table = grid
            yield table, (offsets[first], offsets[last + 1])
        floor = at = last + 1


def _are_years(row: list[Token], least: int = 0) -> bool:
    """Whether a line has years and no other numbers. "Kenya  1900  2000" has values."""
    numbers = [token for token in row if token.is_number]
    if row and not row[0].is_number and from_name(fold(row[0].text)):
        return False
    return len(numbers) >= least and all(YEARS.fullmatch(fold(t.text)) for t in numbers)


def _is_aligned(row: list[Token]) -> bool:
    """A row has its numbers after its label, each in a cell of its own."""
    first = next(i for i, token in enumerate(row) if token.is_number)
    count = sum(token.is_number for token in row)
    return (first <= 1 and count * 2 >= len(row) - first) or (count >= 3 and count * 2 >= len(row))


def _is_marked_note(row: list[Token]) -> bool:
    """Whether a line is a note with its number before it: "1   Values in thousands"."""
    return (
        len(row) > 1
        and re.fullmatch(r"\(?\d{1,2}[.)]?", row[0].text) is not None
        and not any(token.is_number for token in row[1:])
    )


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
        self.starts, self.ends = [s[0] for s in self.spans], [s[1] for s in self.spans]
        # In the middle of them, because a row can be shifted.
        self.left = sorted(row[0].start for row in self.full)[len(self.full) // 2]
        # Columns with something else than numbers, such as "5-7".
        self.others = {
            i
            for row in rows
            for token in row
            if not token.is_number and token.start > self.left
            for i in range(token.start, token.end)
        }

    def nearest(self, token: Token) -> int:
        middle = (token.start + token.end) / 2
        after = bisect_left(self.middles, middle)
        around = range(max(after - 1, 0), min(after + 1, self.count))
        return min(around, key=lambda i: abs(self.middles[i] - middle))

    def under(self, token: Token, margin: int = 0) -> range:
        """The columns below a part of the header. They stand in their order."""
        first = bisect_right(self.ends, token.start + margin)
        return range(first, max(first, bisect_left(self.starts, token.end - margin)))

    def place(self, row: list[Token]) -> dict[int, Token] | None:
        numbers = [token for token in row if token.is_number]
        if len(numbers) > self.count:
            # A dash that stands between the columns, such as the unit of a pH value.
            numbers = [
                token for token in numbers if CELL.fullmatch(fold(token.text)) or self.under(token)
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
        under = self.under(token, margin=1)
        if not under and not self.others.isdisjoint(range(token.start, token.end)):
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
        return [(i, token.text) for i in under]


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


def _years(rows: list[list[Token]], block: list[int], floor: int) -> list[Token]:
    """The years above the rows, if they are the header."""
    for line in range(block[0] - 1, max(block[0] - MAX_HEADER_LINES, floor - 1), -1):
        years = [token for token in rows[line] if NOTED_YEAR.fullmatch(fold(token.text))]
        if len(years) > 1:
            return years
    return []


def _grid(
    lines: list[str],
    rows: list[list[Token]],
    offsets: list[int],
    block: list[int],
    floor: int,
) -> tuple[int, Grid] | None:
    """The table of these rows. Its header and its title are not above the line "floor"."""
    if len(block) < 2:
        return None
    _without_index(rows, block)
    years = _years(rows, block, floor)
    columns = Columns([rows[i] for i in block], years)
    if len(columns.full) < 2 and len(block) > 2 and columns.full != [years]:
        return None

    headers: dict[int, list[str]] = {i: [] for i in range(columns.count)}
    stub: list[str] = []
    unit = ""
    # Parts of the header that belong to no column.
    aside: list[str] = []
    # The columns that one line of the header names all at once.
    named: set[int] = set()
    first = block[0]
    line, taken, blank = block[0] - 1, 0, 0
    while line >= floor and taken < MAX_HEADER_LINES and blank < 2:
        tokens = rows[line]
        if not tokens:
            blank += 1
            line -= 1
            continue
        inside = [
            token
            for token in tokens
            if token.end > columns.left and token.start < columns.ends[-1] + BESIDE
        ]
        if (
            not inside
            and line < block[0] - 1
            and named
            and len(lines[line].strip()) < columns.left
            and line > floor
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
        aside += [t.text for t in tokens if t.start >= columns.ends[-1] + BESIDE]
        if len(tokens) == 1 and named and columns.nearest(tokens[0]) in named:
            # Above a header that is complete, one text for all columns: mostly the unit.
            unit = f"{tokens[0].text} {unit}"
        elif len(years) == columns.count:
            for column, token in enumerate(years):
                headers[column].insert(0, token.text)
            aside += [t.text for t in inside if not t.is_number and t.start > columns.left]
            stub = [token.text for token in tokens if token.end <= columns.left] + stub
            named = set(headers)
        else:
            found: dict[int, list[str]] = {}
            for token in inside:
                over = columns.over(token)
                for column, word in over:
                    found.setdefault(column, []).append(word)
                if not over and NO_VALUES.search(token.text):
                    aside.append(token.text)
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
    while top >= floor and len(caption) < MAX_CAPTION_LINES:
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
    between: list[str] = []
    found_rows = list(_rows(lines, rows, offsets, block, first, columns, between))
    if not found_rows:
        return None
    return max(top, floor) if TABLE.match(title) else line + 1, Grid(
        f"{title} {unit}".strip(),
        {i + 1: " ".join(words) for i, words in headers.items()} | {0: " ".join(stub)},
        found_rows,
        [*aside, *between, *footnotes(lines, block[-1] + 1)],
    )


def footnotes(lines: list[str], line: int) -> list[str]:
    """The notes below a table: what stands directly below it, or looks like a note."""
    notes: list[str] = []
    is_new = False
    for text in lines[line : line + MAX_FOOTNOTE_LINES]:
        if not text.strip():
            is_new = True
            continue
        if TABLE.match(text) or FIGURE.match(text) or _are_years(_tokens(text), 2):
            break
        if PAGE_NUMBER.fullmatch(text):
            continue
        is_note = FOOTNOTE.match(fold(text[:MAX_LABEL])) or len(text.split()) <= SHORT_NOTE
        if is_new and (not is_note or HEADING.match(text)):
            # Another paragraph, which is no note.
            break
        if is_new or not notes or is_note:
            notes.append(text)
        else:
            notes[-1] += f" {text.strip()}"
        is_new = False
    return notes


# Such a line can be about the rows below it as well.
ABOUT_NEXT = re.compile(
    rf"{NO_VALUES.pattern}|{ABOUT_VALUES.pattern}"
    r"|(?i:\b(?:thousands?|millions?|modell?ed|per|excluding|including|of which)\b)"
)


# A line between the rows that says something about those above it, and names no group.
NOTE_BETWEEN = re.compile(
    rf"{NOTE_RECORD.pattern}|{NOTE.pattern}|\W*(?:Values?|Figures|Numbers|Data|Units?)\b",
    re.IGNORECASE,
)


def carry(before: str, group: str, has_rows: bool) -> str:
    """What still holds for the rows below when another group begins.

    "Projected values" stands above "2021", and nothing says where it ends. So does a line that
    has no rows of its own, if it may say something about the numbers.
    """
    is_lasting = UNMEASURED.search(group) or NO_VALUES.search(group)
    if is_lasting or (not has_rows and (ABOUT_NEXT.search(group) or NOTE_BETWEEN.match(group))):
        return f"{before} {group}".strip()[: MAX_LABEL + 1]
    return before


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
    notes: list[str],
) -> Iterator[Row]:
    """The rows of a table. Whatever between them may be about the rows above goes to "notes"."""
    group = carried = ""
    has_rows = False
    # The line that would be the group, if no row has followed it.
    waiting = ""
    used: set[int] = set()
    known = set(block)

    def text_of(line: int) -> str:
        """The label of a line without numbers."""
        if not 0 <= line < len(lines) or line in known:
            return ""
        return " ".join(token.text for token in rows[line] if token.start <= columns.left)

    for i in range(first, block[-1] + 1):
        if i not in known:
            whole = " ".join(token.text for token in rows[i])
            if whole and i > block[0]:
                if waiting and (FOOTNOTE.match(waiting) or ABOUT_NEXT.search(waiting)):
                    # Nothing came between them, so it is no group.
                    notes.append(waiting)
                waiting = whole
                if NOTE_BETWEEN.match(whole) or _is_marked_note(rows[i]):
                    notes.append(whole)
                    waiting = ""
            # Without what goes on to the right of the table. A line over the numbers is perhaps
            # another header, and changes what they are.
            over = [token for token in rows[i] if token.start <= columns.middles[-1]]
            text = " ".join(token.text for token in over)
            if text and (i not in used or over[-1].end > columns.left):
                carried = carry(carried, group, has_rows)
                group, has_rows = text, False
            continue
        waiting = ""
        placed = columns.place(rows[i])
        if placed is None:
            continue
        below = text_of(i + 1)
        start = min(token.start for token in placed.values())
        label = " ".join(
            token.text for token in rows[i] if not token.is_number and token.start < start
        )
        if label and _is_rest(below, label):
            if not ABOUT_NEXT.search(below):
                used.add(i + 1)
            label, below = f"{label} {below}", ""
        if not label and not NOTED_YEAR.fullmatch(
            fold(min(placed.values(), key=lambda t: t.start).text)
        ):
            # The label is higher than the row: "Northern" above it, and "Ireland" below.
            above = text_of(i - 1)
            label, below = f"{above} {below}".strip(), ""
            used |= {i - 1, i + 1}
            if above and group == above:
                group = ""
        has_rows = True
        beside = [t.text for t in rows[i] if not t.is_number and t.start >= start]
        yield Row(
            None,
            {0: label, **{column + 1: token.text for column, token in placed.items()}},
            {column + 1: offsets[i] + token.start for column, token in placed.items()},
            group,
            below,
            " ".join(filter(None, (carried, *beside))),
        )
