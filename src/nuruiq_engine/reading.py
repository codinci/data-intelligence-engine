"""Finds amounts and periods in a text, and never guesses what a number is.

The words here and in the domain packs are English. Only numbers in tables are read in
other languages too.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, Inexact

from nuruiq_engine.domains import Pack, is_exact
from nuruiq_engine.folding import fold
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
SCALE = r"(?i:thousands?|millions?|billions?)"
NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
MONTH = (
    r"(?:(?i:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|June?|July?|Aug(?:ust)?"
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
    # "2019/20" is one year, but where it starts depends on the country.
    split: bool = False


PERIOD = re.compile(
    rf"(?<![\w.,/^$£€-])(?:"
    rf"(?P<ending>(?i:year|12 months) (?i:ending|ended|to)(?: in| on)? )?"
    rf"(?:(?P<day>[0-3]?\d)(?:st|nd|rd|th)? )?(?P<month>{MONTH}) (?P<month_year>{YEAR})"
    rf"|(?P<split>{YEAR})/(?P<split_end>\d\d(?:\d\d)?)"
    rf"|(?P<first>{YEAR})(?:\s?[-–—]\s?| to )(?P<last>{YEAR}|\d\d)"
    rf"|(?i:between) (?P<between>{YEAR}) and (?P<between_end>{YEAR})"
    rf"|(?P<year>{YEAR})"
    r")(?!\w|[.,]\d|\s?%|[/–-]\d)"
)


def find_periods(text: str) -> list[Period]:
    found = []
    for match in PERIOD.finditer(re.sub(r"\s", " ", text)):
        days = _days(match)
        if days:
            first, until = days
            found.append(Period(match[0], *match.span(), first, until, bool(match["split"])))
    return found


def _days(match: re.Match[str]) -> tuple[date, date] | None:
    if match["month"]:
        year = int(match["month_year"])
        month = MONTHS.index(match["month"][:3].lower()) + 1
        after = date(year + month // 12, month % 12 + 1, 1)
        if match["day"]:
            try:
                day = date(year, month, int(match["day"]))
            except ValueError:
                return None
            after = date.fromordinal(day.toordinal() + 1)
            return (_year_before(after) if match["ending"] else day), after
        if match["ending"]:
            # Up to the end of that month, or to the day that is given.
            return _year_before(after), after
        return date(year, month, 1), after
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


# What makes a number a part of something else: "1 000", "<5", "3 – 5", "- 5", "½".
BEFORE = rf"(?<![\w.,^$£€{MARK}/\u2044+×<>≤≥–—-])(?<![\d<>≤≥–—×-]\s)"
# "/ha", "per hectare", "ha-1" and "m^-2", but not a year.
NO_RATE = (
    r"(?!\s{0,9}/(?!\s{0,9}(?:y|yr|a|year|annum)\b)|\s{1,9}per\s{1,9}(?!year\b|annum\b)"
    r"|[\s·.]{0,9}(?!(?:y|yr|a|year)\b)[a-zA-Z]{1,5}\^?-\d)"
)


class Units:
    """Finds the units of a domain pack in folded text."""

    def __init__(self, pack: Pack, country: str | None = None) -> None:
        self.pack = pack
        self._symbols: dict[str, str] = {}
        patterns = []
        spellings = [(fold(s), unit.symbol) for unit in pack.units for s in unit.written(country)]
        for spelling, symbol in sorted(spellings, key=lambda s: len(s[0]), reverse=True):
            name = f"u{len(self._symbols)}"
            self._symbols[name] = symbol
            pattern = r"\s{0,9}".join(map(re.escape, spelling.split()))
            patterns.append(f"(?P<{name}>{pattern if is_exact(spelling) else f'(?i:{pattern})'})")
        # Looking at one letter first saves most of the time.
        letters = {c for spelling, _ in spellings for c in (spelling[0], spelling[0].swapcase())}
        first = f"(?=[{re.escape(''.join(sorted(letters)))}])" if letters else "(?!)"
        # Not in a word, and not in a rate: tonnes per hectare are no tonnes.
        unit = rf"{first}(?:{'|'.join(patterns)})(?![\w-]){NO_RATE}"
        self.pattern = re.compile(
            rf"{BEFORE}(?P<number>-?(?:{NUMBER}))(?![\d^{MARK}])"
            rf"(?:\s{{0,9}}(?:±|\+/-)\s{{0,9}}(?:{NUMBER}))?"
            rf"(?:[\s-]{{0,9}}(?P<scale>{SCALE})(?: of)?)?[\s-]{{0,9}}+{unit}"
        )
        self.label = re.compile(
            rf"(?<![\w,.-])(?:(?P<scale>{SCALE}|'?1?,?000)(?: of)?[\s-]{{0,9}}+)?{unit}"
        )

    def symbol(self, match: re.Match[str]) -> str:
        return next(self._symbols[k] for k, v in match.groupdict().items() if v and k[0] == "u")

    def convert(self, value: Decimal, scale: str | None, symbol: str) -> tuple[Decimal, str]:
        base, factor = self.pack.conversions[symbol]
        if scale:
            factor *= SCALES[scale.lower().strip("'").replace(",", "")]
        return EXACT.multiply(value, factor), base

    def amounts(self, text: str) -> list[Amount]:
        found = []
        for match in self.pattern.finditer(text):
            if len(match["number"]) > MAX_NUMBER:
                continue
            symbol = self.symbol(match)
            value, base = self.convert(to_decimal(match["number"]), match["scale"], symbol)
            found.append(Amount(match[0], *match.span(), value, symbol, base))
        return found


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
    if match["number"] == "10" and match["note"].startswith("^"):
        # A power of ten, and not a ten with a note.
        return None
    return to_decimal(match["number"]), bool(match["percent"]), bool(match["note"])
