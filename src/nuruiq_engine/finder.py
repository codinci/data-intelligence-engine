"""Finds the figures of a domain pack in the sections of a document.

A number near the name of an indicator is mostly not its value. It is a change ("fell by
3%"), a part ("household waste"), a target, a limit, or a share of something else. So a
figure counts only if everything around it is understood. What is likely but not certain
is kept with the reasons for the doubt, and waits for a person.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal

from nuruiq_engine.domains import Indicator, Measure, Pack, is_exact
from nuruiq_engine.folding import fold
from nuruiq_engine.places import Place
from nuruiq_engine.reading import Amount, Period, Units

# How much each doubt takes from the confidence that is left. It is an order, not a
# probability: the evaluation shows how often a figure above the limit is right.
CERTAIN = 0.95
ACCEPTED = 0.8
# Below this there are so many doubts that it is not worth the time of a person.
WORTHLESS = 0.05
DOUBTS = {
    # The text of the document may be wrong.
    "doubtful_text": 0.5,
    "period_missing": 0.5,
    "place_missing": 0.5,
    # A place that is not in the list, such as a station or a district.
    "place_unknown": 0.4,
    # Impossible, or not seen anywhere so far.
    "out_of_range": 0.5,
    # "More than 5 million": the value itself is not given.
    "bound": 0.3,
    # There are more than one that it could belong to.
    "several_measures": 0.2,
    "several_periods": 0.2,
    "several_places": 0.2,
    # The same sentence or table gives another value for the same thing.
    "several_values": 0.3,
    # Nobody can have measured it when the document was published.
    "in_future": 0.5,
    # The title of the table also names a part of it, or something else.
    "part_in_title": 0.2,
    # The sentence also does, or it has a target or a limit, but not beside the number.
    "part_in_sentence": 0.2,
    # The sentence or the title has words that are not understood. "Not 5 ha" and "5 ha
    # (planned)" would be wrong, so nothing is certain with a word that could be such a one.
    "sentence_not_understood": 0.2,
    "title_not_understood": 0.2,
    # It stands in the sentence before.
    "measure_from_context": 0.2,
    "period_from_context": 0.2,
    "place_from_context": 0.1,
    # The document is about one country, says the CMS.
    "place_from_document": 0.1,
    # "2019/20" starts in January, in April or in July.
    "split_year": 0.2,
    # A label of the table has words that are not understood.
    "label_not_understood": 0.3,
    # 1,234 has four digits in English, and one in German.
    "decimal_comma": 0.3,
    # A note beside the number can say anything: "projected", "from another year". So can one
    # that a "*" points to.
    "note_not_understood": 0.3,
    # The number or one of its labels has a raised digit, mostly for its source.
    "marked_value": 0.1,
    "approximate": 0.05,
}


@dataclass(frozen=True)
class Observation:
    """One figure as a document states it, with everything that says what it is."""

    indicator_key: str
    measure_key: str
    # In the unit of the measure.
    value: Decimal
    unit: str
    # As printed: the number with its unit, and the sentence or the row around it.
    raw_text: str
    quote: str
    period_text: str | None
    period_start: date | None
    # The day after the last.
    period_end: date | None
    place_text: str | None
    place_code: str | None
    method: str
    # Where it starts in the text of the section. For a table, the record and the column.
    position: int
    row: int | None = None
    doubts: list[str] = field(default_factory=list)

    @property
    def confidence(self) -> float:
        left = CERTAIN
        for doubt in self.doubts:
            left *= 1 - DOUBTS[doubt]
        return round(left, 2)

    @property
    def is_certain(self) -> bool:
        return self.confidence >= ACCEPTED


def words(phrases: Iterable[str], before: str = r"(?<![\w-])") -> re.Pattern[str] | None:
    """Finds any of these phrases, the longest first, also with an "s" at the end."""
    patterns = []
    for phrase in sorted(map(fold, phrases), key=len, reverse=True):
        pattern = r"\s+".join(map(re.escape, phrase.split()))
        patterns.append(pattern if is_exact(phrase) else f"(?i:{pattern}s?)")
    return re.compile(rf"{before}(?:{'|'.join(patterns)})(?!\w)") if patterns else None


COMMON = frozenset(["than", "that", "this", "from", "with", "were", "was", "those", "total", "and"])
WITHOUT = re.compile(
    r"(?i:\b(?:excluding|excludes?|excluded|excl\.?|including|includes?|incl\.?|except(?: for)?"
    r"|without|with or without|other than))"
    r"(?: [^,.;:()\d]{0,40})?\s*$"
)


class Target:
    """A measure with everything that is needed to recognise it."""

    def __init__(self, indicator: Indicator, measure: Measure) -> None:
        self.indicator, self.measure = indicator, measure
        self.names = words(measure.names)
        # "State-owned" is excluded by "owned".
        self.excluded = words([*indicator.not_, *measure.not_], before=r"(?<!\w)")
        self.words = {w for name in measure.names for w in re.findall(r"[a-z]{4,}", name.lower())}
        self.whole = words(measure.of)
        self.units = {measure.unit, *measure.also}

    def fits(self, base: str | None) -> bool:
        return base in self.units if base else self.measure.bare

    def named(self, text: str) -> list[re.Match[str]]:
        return list(self.names.finditer(text)) if self.names else []

    def continues(self, text: str) -> bool:
        """Whether a text names the measure, or repeats a word of it: "emissions in 2023"."""
        words_ = {w for w in re.findall(r"[a-z]{4,}", text.lower())}
        return bool(self.named(text)) or (bool(words_) and words_ <= self.words | COMMON)

    def is_other(self, text: str) -> bool:
        """Whether the text is about a part of the measure, or about something else.

        A word that belongs to the name does not count: "chemical oxygen demand" is
        excluded, but it is also in "biochemical oxygen demand".
        """
        return bool(self.others(text))

    def others(self, text: str) -> list[re.Match[str]]:
        if self.excluded is None:
            return []
        names = [match.span() for match in self.named(text)]
        return [
            found
            for found in self.excluded.finditer(text)
            if not any(start <= found.start() and found.end() <= end for start, end in names)
            # "Emissions (excluding aviation)" are not those of aviation.
            and not WITHOUT.search(text[: found.start()])
        ]

    def is_plausible(self, value: Decimal) -> bool:
        return self.measure.minimum <= value <= self.measure.maximum


@dataclass(frozen=True)
class Context:
    """What is known about a document before its text is read."""

    # The only country that the document is about, if there is just one.
    country: str | None = None
    language: str | None = None
    # The text itself may be wrong, so nothing in it is certain.
    doubtful: bool = False
    published: date | None = None

    @property
    def is_english(self) -> bool:
        return self.language is None or self.language.split("-")[0].lower() in ("en", "und", "")


class Vocabulary:
    """A pack, ready to be used on text."""

    def __init__(self, pack: Pack, country: str | None = None) -> None:
        self.pack = pack
        self.units = Units(pack, country)
        self.targets = [Target(i, m) for i in pack.indicators for m in i.measures]

    def fitting(self, base: str | None) -> list[Target]:
        return [target for target in self.targets if target.fits(base)]


@dataclass(frozen=True)
class Reading:
    """What the text around an amount says about it."""

    period: Period | None = None
    place: Place | None = None
    doubts: tuple[str, ...] = ()


def assemble(
    target: Target,
    amount: Amount,
    reading: Reading,
    context: Context,
    *,
    raw_text: str,
    quote: str,
    method: str,
    position: int,
    row: int | None = None,
) -> Observation:
    """An observation with all its doubts, from whichever kind of text it came."""
    doubts = list(reading.doubts)
    period, place = reading.period, reading.place
    code, place_text = (place.code, place.text) if place else (None, None)
    if period is None:
        doubts.append("period_missing")
    elif period.split:
        doubts.append("split_year")
    if period and period.first > (context.published or datetime.now(UTC).date()):
        doubts.append("in_future")
    if place is None and context.country:
        code = context.country
        doubts.append("place_from_document")
    elif place is None:
        doubts.append("place_missing")
    elif code is None:
        doubts.append("place_unknown")
    if not target.is_plausible(amount.value):
        doubts.append("out_of_range")
    if context.doubtful:
        doubts.append("doubtful_text")
    return Observation(
        indicator_key=f"{target.indicator.key}",
        measure_key=target.measure.key,
        value=amount.value,
        unit=target.measure.unit,
        raw_text=raw_text,
        quote=quote,
        period_text=period.text if period else None,
        period_start=period.first if period else None,
        period_end=period.until if period else None,
        place_text=place_text,
        place_code=code,
        method=method,
        position=position,
        row=row,
        doubts=sorted(set(doubts), key=lambda doubt: -DOUBTS[doubt]),
    )


def without_contradictions(found: list[Observation]) -> list[Observation]:
    """The figures of a sentence or table, with a doubt if two are about the same thing."""

    def about(one: Observation) -> tuple[object, ...]:
        place = one.place_code or one.place_text
        return one.indicator_key, one.measure_key, one.period_start, one.period_end, place

    values: dict[tuple[object, ...], set[Decimal]] = {}
    for one in found:
        values.setdefault(about(one), set()).add(one.value)
    return [
        replace(one, doubts=[*one.doubts, "several_values"]) if len(values[about(one)]) > 1 else one
        for one in found
    ]
