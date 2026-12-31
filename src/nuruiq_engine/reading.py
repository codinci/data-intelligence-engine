"""Finds amounts and periods in a text, and never guesses what a number is.

The words here and in the domain packs are English. Only numbers in tables are read in
other languages too.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, Inexact

from nuruiq_engine.domains import Pack, is_exact
from nuruiq_engine.folding import fold, spaced
from nuruiq_engine.sections import MARK

SCALES = {
    "thousand": Decimal(10**3),
    "thousands": Decimal(10**3),
    "000": Decimal(10**3),
    "1000": Decimal(10**3),
    "million": Decimal(10**6),
    "millions": Decimal(10**6),
    "billion": Decimal(10**9),
    "billions": Decimal(10**9),
}
SCALE = r"(?ai:thousands?|millions?|billions?)"
# "0,005" has a decimal comma, and is not 5.
NUMBER = r"[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
MONTH = (
    r"(?:(?ai:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|June?|July?|Aug(?:ust)?"
    r"|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)|May|MAY)\b\.?"
)
YEAR = r"(?:18|19|20)\d\d"
# Nothing is counted with more digits, and a limit keeps every conversion exact.
MAX_NUMBER = 40
EXACT = Context(prec=200, traps=[Inexact])


@dataclass(frozen=True)
class Period:
    """From the first day to the day after the last."""

    text: str
    start: int
    end: int
    first: date
    until: date
    # "2019/20" or "financial year 2019", which starts at another time in each country.
    split: bool = False


DAY = r"[0-3]?\d(?ai:st|nd|rd|th)?"
PERIOD = re.compile(
    spaced(
        rf"(?<![\w.,/^$£€-])(?:"
        rf"(?P<ending>(?i:(?:year|12 months) (?:ending|ended|to)(?: in| on)?(?: the)?) )?"
        rf"(?:(?:(?P<day>{DAY})(?i: of)? )?(?P<month>{MONTH}),? (?P<month_year>{YEAR})"
        rf"|(?P<us_month>{MONTH}) (?P<us_day>{DAY}),? (?P<us_year>{YEAR}))"
        rf"|(?P<split>{YEAR})/(?P<split_end>\d\d(?:\d\d)?)"
        rf"|(?P<first>{YEAR})(?:\s?[-–—]\s?|(?i: to ))(?P<last>{YEAR}|\d\d)"
        rf"|(?i:between) (?P<between>{YEAR})(?i: and )(?P<between_end>{YEAR})"
        rf"|(?P<year>{YEAR})"
        r")(?!\w|[.,]\d|\s?%|[/–-]\d|(?<=0)'s\b)"
    )
)
# "The first quarter of 2024" is not that year.
PART_OF_YEAR = re.compile(
    r"(?i:\b(?:Q[1-4](?: of)?|quarters?(?: of)?|week \d+(?: of)?|half(?: of)?|H[12](?: of)?"
    r"|spring|summer|autumn|winter|season(?: of)?|months of))[\s,]*$"
)
PART_AFTER = re.compile(r"(?i)[\s,–—-]{0,9}(?:Q[1-4]|H[12])\b")
# "January to March 2024" and "10–12 May 2024" are not only what comes last.
RANGE = re.compile(rf"(?:\b\d\d?|{MONTH})\s?(?:(?:[–—-]|(?i:to|and|until)|,)\s?)?$")
MONTH_BEFORE = re.compile(rf"(?:{MONTH})[\s\d,–—-]*$")
FISCAL = r"(?i:\b(?:fiscal|financial|hydrological|water)(?: year)?|\bFY)"
FISCAL_BEFORE, FISCAL_AFTER = re.compile(rf"{FISCAL}\s?$"), re.compile(rf"\s{{0,9}}{FISCAL}\b")


def find_periods(text: str) -> list[Period]:
    found = []
    for match in PERIOD.finditer(text):
        before = re.sub(r"\s+", " ", text[max(0, match.start() - 30) : match.start()])
        is_month = match["month"] or match["us_month"]
        # With a month, but not one that belongs to the year in a way that is understood.
        cut = RANGE.search(before) if is_month else MONTH_BEFORE.search(before)
        if cut or PART_OF_YEAR.search(before) or PART_AFTER.match(text, match.end()):
            continue
        days = _days(match)
        if days:
            first, until = days
            words = " ".join(match[0].split())
            # "2024-25" can also be two years.
            is_next = len(match["last"] or "") == 2 and until.year == first.year + 2
            is_fiscal = FISCAL_BEFORE.search(before) or FISCAL_AFTER.match(text, match.end())
            split = bool(match["split"] or is_next or is_fiscal)
            found.append(Period(words, *match.span(), first, until, split))
    return found


def _days(match: re.Match[str]) -> tuple[date, date] | None:
    if name := match["month"] or match["us_month"]:
        year = int(match["month_year"] or match["us_year"])
        month = MONTHS.index(name[:3].lower()) + 1
        after = date(year + month // 12, month % 12 + 1, 1)
        if number := match["day"] or match["us_day"]:
            try:
                day = date(year, month, int(re.sub(r"\D", "", number)))
            except ValueError:
                return None
            after = date.fromordinal(day.toordinal() + 1)
            return (_year_before(after) if match["ending"] else day), after
        # Up to the end of that month.
        return (_year_before(after) if match["ending"] else date(year, month, 1)), after
    first = int(match["split"] or match["first"] or match["between"] or match["year"])
    end = match["split_end"] or match["last"] or match["between_end"]
    last = first if end is None else int(end) if len(end) == 4 else first // 100 * 100 + int(end)
    if match["last"] and len(match["last"]) == 2 and "-" in match[0] and 1 <= int(end or 0) <= 12:
        # "2010-12" can also be December 2010.
        return None
    if last < first and first % 100 >= 90 and end is not None and len(end) == 2:
        # "1999/00"
        last += 100
    # "2010/11" is a year. "2010/18" is something else.
    if last < first or (match["split"] and last != first + 1):
        return None
    return date(first, 1, 1), date(last + 1, 1, 1)


def _year_before(day: date) -> date:
    """The same day one year earlier. Before the first of March there may be no such day."""
    is_leap_day = (day.month, day.day) == (2, 29)
    return date(day.year - 1, 3, 1) if is_leap_day else day.replace(year=day.year - 1)


@dataclass(frozen=True)
class Amount:
    """A number with a unit, where it stands and what it is worth in the base unit."""

    text: str
    start: int
    end: int
    value: Decimal
    # The unit as the pack calls it, and the base unit that the value is converted to.
    unit: str | None
    base: str | None


# What makes a number a part of something else: "1 000", "<5", "3 – 5", "- 5", "1/2", "3 x 5".
PART = re.compile(r"(?:[\d<>≤≥–—×+/\u2044$£€±-]|\d ?[xX])$")
# "1, 234" is perhaps 1,234.
THOUSANDS = re.compile(r"(?<!\d)\d{1,3},$")
# "t/ha", "t per hectare", "t ha-1" and "t m^-2" are other units, but "t/year" is not.
RATE = re.compile(
    r"\s{0,9}[/\u2044]|[\s.()]{1,9}per\b|[\s·.()]{0,9}[a-z]{1,20}\^?-\d"
    r"|\s{1,9}(?:an?|each|every)\s{1,9}(?:hour|day|week|month|person)\b",
    re.IGNORECASE,
)
YEARLY = re.compile(
    r"(?:\s{0,9}[/\u2044]\s{0,9}(?:y|yr|a|year|annum)|[\s.()]{1,9}per\s{1,9}(?:year|annum)"
    r"|[\s·.]{0,9}(?:y|yr|a|year)\^?-1)\b",
    re.IGNORECASE,
)


# Before the unit that something is counted per: "/", "per" or "per 100".
PER = re.compile(r"(?:[/\u2044]|\bper)\s?\d*$", re.IGNORECASE)


def _is_rate(text: str, end: int) -> bool:
    if yearly := YEARLY.match(text, end):
        end = yearly.end()
    return RATE.match(text, end) is not None


def _before(text: str, start: int) -> str:
    """The last signs before a place in the text that are no spaces."""
    while start and text[start - 1].isspace():
        start -= 1
    return re.sub(r"\s+", " ", text[max(0, start - 12) : start])


@dataclass(frozen=True)
class Written:
    """A unit in a label, such as "Area (thousand ha)"."""

    start: int
    end: int
    symbol: str
    scale: str | None


class Units:
    """Finds the units of a domain pack in folded text."""

    def __init__(self, pack: Pack, country: str | None = None) -> None:
        self.pack = pack
        self._symbols: dict[str, str] = {}
        # By their first letter, because looking at that first saves most of the time. The longest
        # come first, and spellings that begin with different letters do not compete.
        patterns: dict[str, list[str]] = {}
        spellings = [(fold(s), unit.symbol) for unit in pack.units for s in unit.written(country)]
        for spelling, symbol in sorted(spellings, key=lambda s: len(s[0]), reverse=True):
            name = f"u{len(self._symbols)}"
            self._symbols[name] = symbol
            # "t CO2e" also stands for "tCO2e", "t-CO2e" and "t of CO2e".
            words = re.split(r"[\s-]+(?!\d)", spelling)
            pattern = r"[\s-]{0,9}(?:of[\s-]{1,9})?".join(map(re.escape, words))
            patterns.setdefault(spelling[0].lower(), []).append(
                f"(?P<{name}>{pattern if is_exact(spelling) else f'(?i:{pattern})'})"
            )
        groups = "|".join(
            f"(?=[{re.escape(letter + letter.upper())}])(?:{'|'.join(group)})"
            for letter, group in patterns.items()
        )
        # Not in a word. What is longer than a unit that we know is not cut: "t CO2e/ha" must
        # not become "t".
        unit = rf"(?>(?:{groups or '(?!)'})(?![\w-]))"
        self._amount = re.compile(
            rf"(?<!\d')(?<![\w.,·^$£€{MARK}/\u2044+×<>≤≥–—-])(?P<number>-?(?:{NUMBER}))(?![\d^{MARK}])"
            rf"(?:\s{{0,9}}(?:±|\+/-)\s{{0,9}}(?:{NUMBER}))?"
            rf"(?:[\s-]{{0,9}}(?P<scale>{SCALE})(?: of)?)?[\s-]{{0,9}}+{unit}"
        )
        self._label = re.compile(
            rf"(?<![\w,.-])(?:(?P<scale>{SCALE}|'?(?:1[,\s]?)?000|10\^\d\d?)(?: of)?"
            rf"[\s-]{{0,9}}+)?{unit}"
        )

    def _symbol(self, match: re.Match[str]) -> str:
        # The unit is the last group in both patterns.
        return self._symbols[str(match.lastgroup)]

    def convert(self, value: Decimal, scale: str | None, symbol: str) -> tuple[Decimal, str]:
        base, factor = self.pack.conversions[symbol]
        if scale:
            factor = EXACT.multiply(factor, _scale(scale))
        return EXACT.multiply(value, factor), base

    def amounts(self, text: str) -> list[Amount]:
        found = []
        for match in self._amount.finditer(text):
            number, before = match["number"], _before(text, match.start())
            if len(number) > MAX_NUMBER or PART.search(before):
                continue
            if re.match(r"\d{3}(?!\d)", number) and THOUSANDS.search(before):
                continue
            if _is_rate(text, match.end()):
                continue
            symbol = self._symbol(match)
            value, base = self.convert(to_decimal(number), match["scale"], symbol)
            found.append(Amount(match[0], *match.span(), value, symbol, base))
        return found

    def labels(self, text: str) -> list[Written]:
        """The units that a label names, without numbers of their own."""
        found = []
        for match in self._label.finditer(text):
            start, scale = match.start(), match["scale"]
            before = _before(text, start)
            if _is_rate(text, match.end()) or PER.search(before):
                continue
            if scale and scale[-1] == "0" and before[-1:].isdigit():
                # "2 000 ha" is an amount, and no column in thousands.
                start, scale = match.end("scale"), None
            found.append(Written(start, match.end(), self._symbol(match), scale))
        return found


def _scale(text: str) -> Decimal:
    if text.startswith("10^"):
        return Decimal(10) ** int(text[3:])
    return SCALES[re.sub(r"[\s',]", "", text.lower())]


def to_decimal(text: str) -> Decimal:
    return Decimal(text.replace(",", "").replace(" ", ""))


CELL = re.compile(
    rf"(?P<number>-?(?:{NUMBER}|\d{{1,3}}(?: \d{{3}})+(?:\.\d+)?))"
    rf"(?P<percent>\s?%)?(?:\s*(?:±|\+/-)\s*(?:{NUMBER}))?(?P<note>(?:\^\d+|\s?[*†‡])*)"
)


def read_cell(text: str) -> tuple[Decimal, bool, bool] | None:
    """The number in the cell of a table, if it holds nothing else.

    Also whether it has a percent sign, and whether it has a mark that points to a note.
    "..", "n/a" and empty cells are missing values, and stay missing.
    """
    match = CELL.fullmatch(text.strip())
    if not match or len(match["number"]) > MAX_NUMBER:
        return None
    if match["number"] in ("10", "-10") and match["note"].startswith("^"):
        # A power of ten, and not a ten with a note.
        return None
    return to_decimal(match["number"]), bool(match["percent"]), bool(match["note"])
