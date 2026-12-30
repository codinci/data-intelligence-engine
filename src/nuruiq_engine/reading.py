"""Finds amounts and periods in a text, and never guesses what a number is.

The words here and in the domain packs are English. Only numbers in tables are read in
other languages too.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from nuruiq_engine.domains import Pack, is_exact
from nuruiq_engine.sections import MARK

RAISED = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")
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
MONTH = r"(?:Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)[a-z]*\.?"
YEAR = r"(?:18|19|20)\d\d"


# A word that is divided at the end of a line.
BROKEN = re.compile(r"(?<=[a-z])(-\n[ \t]*)(?=[a-z])")


class Folded:
    """Text in which every sign has one form, with the way back to the original.

    A raised digit that follows a digit is no part of it: "10³" is not 103, and a note at
    the end of "2,544¹⁴" does not make it larger. Such a digit gets a "^". A word that is
    divided between two lines becomes whole again.
    """

    def __init__(self, original: str) -> None:
        self.original = original
        out: list[str] = []
        self.origin: list[int] = []
        broken = {i for match in BROKEN.finditer(original) for i in range(*match.span(1))}
        for i, character in enumerate(original):
            folded = (
                "" if i in broken else self._fold(character, out[-1] if out else "", original, i)
            )
            out.append(folded)
            self.origin.extend([i] * len(folded))
        self.origin.append(len(original))
        self.text = "".join(out)

    @staticmethod
    def _fold(character: str, before: str, original: str, i: int) -> str:
        if character.isascii():
            return character
        if character in RAISED:
            unit = (before[-1:] == "m" and character in "²³") or before == "-"
            again = i > 0 and original[i - 1] in RAISED
            return ("" if unit or again else "^") + unicodedata.normalize("NFKC", character)
        if character in "’‘\u02bc":
            return "'"
        if character in "−⁻₋\u2010\u2011":
            return "-"
        if character in "\u00ad\u200b\u2060\ufeff":
            return ""
        return unicodedata.normalize("NFKC", character).replace("\u2212", "-")

    def span(self, start: int, end: int) -> tuple[int, int]:
        """Where a part of the folded text is in the original."""
        return self.origin[start], self.origin[end - 1] + 1 if end > start else self.origin[start]


def fold(text: str) -> str:
    return Folded(text).text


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
        if match["ending"]:
            # Up to the end of that month, or the day that is given.
            return date(after.year - 1, after.month, 1), after
        if not match["day"]:
            return date(year, month, 1), after
        try:
            day = date(year, month, int(match["day"]))
        except ValueError:
            return None
        return day, date.fromordinal(day.toordinal() + 1)
    first = int(match["split"] or match["first"] or match["between"] or match["year"])
    end = match["split_end"] or match["last"] or match["between_end"]
    last = first if end is None else int(end) if len(end) == 4 else first // 100 * 100 + int(end)
    if last < first and end is not None and len(end) == 2:
        last += 100
    # "2010/11" is a year. "2010/18" is something else.
    if last < first or (match["split"] and last != first + 1):
        return None
    return date(first, 1, 1), date(last + 1, 1, 1)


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
            pattern = r"\s*".join(map(re.escape, spelling.split()))
            patterns.append(f"(?P<{name}>{pattern if is_exact(spelling) else f'(?i:{pattern})'})")
        # Not in a word, and not before "/": tonnes per hectare are no tonnes.
        unit = rf"(?:{'|'.join(patterns)})(?![\w-]|/(?!y))"
        self.pattern = re.compile(
            rf"(?<![\w.,^–$£€{MARK}/-])(?P<number>-?(?:{NUMBER}))(?![\d^{MARK}])"
            rf"(?:\s*(?:±|\+/-)\s*(?:{NUMBER}))?"
            rf"(?:[\s-]*(?P<scale>{SCALE})(?: of)?)?[\s-]*{unit}"
        )
        self.label = re.compile(rf"(?<![\w-])(?:(?P<scale>{SCALE}|'?1?,?000)(?: of)?[\s-]*)?{unit}")

    def symbol(self, match: re.Match[str]) -> str:
        return next(self._symbols[k] for k, v in match.groupdict().items() if v and k[0] == "u")

    def convert(self, value: Decimal, scale: str | None, symbol: str) -> tuple[Decimal, str]:
        base, factor = self.pack.conversions[symbol]
        if scale:
            factor *= SCALES[scale.lower().strip("'").replace(",", "")]
        return value * factor, base

    def amounts(self, text: str) -> list[Amount]:
        found = []
        for match in self.pattern.finditer(text):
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
    if not match:
        return None
    return to_decimal(match["number"]), bool(match["percent"]), bool(match["note"])
