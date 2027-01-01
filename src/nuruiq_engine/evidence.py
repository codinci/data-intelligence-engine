"""Does a text prove what another one says? Only by its numbers, and by words that are numbers.

A number counts with what changes its size: the sign, a word such as "million", and the percent
sign. What is ambiguous proves nothing, so a right statement can be refused. Units are not
compared, and number words only in English.
"""

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, replace

_SAME = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "−": "-", "\u2010": "-"})

_SCALES = "hundred|thousand|million|billion|trillion"
_PERCENT = r"%|per ?cent\b"
_NUMBER = re.compile(
    # Not in a name such as CO2 or PM2.5.
    r"(?<!\w)(?<!\w[.,])"
    # In 2023-24 and CO2-5 it is no sign.
    r"(?P<sign>(?<![\w%)])-)?"
    # "1 234" is one number. It can also be two cells of a table, and then neither is proven.
    r"(?P<value>\d{1,3}(?: \d{3})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)*|\.\d+)"
    rf"(?: ?(?P<scale>{_SCALES})\b)?"
    rf"(?: ?(?P<percent>{_PERCENT}))?",
    re.IGNORECASE,
)
# "One" and "second" are left out, because most often they do not count anything.
_NUMBER_WORDS = frozenset(
    f"""
    zero two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen
    sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety
    half third quarter dozen twice double doubled triple tripled
    {_SCALES.replace("|", " ")}
    """.split()
)


@dataclass(frozen=True)
class _Number:
    value: str
    scale: str
    is_percent: bool
    # The end, if this is the start of a range: "5 to 10%" does not say 5%.
    until: str = ""


def plain(text: str) -> str:
    """Without what a model may write in another way, and that changes no meaning."""
    text = " ".join(unicodedata.normalize("NFKC", text).translate(_SAME).split())
    return re.sub(r"(?<=\d) ?bn\b", " billion", text)


def words(text: str) -> list[str]:
    # A word that is divided at the end of a line is one word for a model. 808,848 is also one.
    joined = re.sub(r"(?<=\w)- ?(?=\w)|(?<=\d),(?=\d{3}(?!\d))", "", plain(text))
    return re.findall(r"\w+", joined.casefold())


def supports(evidence: str, text: str) -> bool:
    """Whether every number of the text is in the evidence, and means the same there."""
    if not _NUMBER_WORDS.intersection(words(text)) <= set(words(evidence)):
        return False
    known = set(_numbers(evidence))
    # What stands for a whole table, such as "Share (%)" or "Million tonnes".
    alone = _NUMBER.sub(" ", plain(evidence)).casefold()
    for number in _numbers(text):
        meanings = {number}
        if number.is_percent and re.search(_PERCENT, alone):
            meanings |= {replace(one, is_percent=False) for one in meanings}
        if number.scale and re.search(rf"\b{number.scale}\b", alone):
            meanings |= {replace(one, scale="") for one in meanings}
        if not meanings & known:
            return False
    return True


def _numbers(text: str) -> Iterator[_Number]:
    # The mark of a footnote counts nothing.
    text = re.sub(r"\[\d[\d, -]*\]", "", plain(text))
    found = list(_NUMBER.finditer(text))
    numbers = [_read(one) for one in found]
    position = 0
    while position < len(numbers):
        first = numbers[position]
        if position + 1 < len(numbers):
            last = numbers[position + 1]
            before = text[: found[position].start()].casefold()
            between = text[found[position].end() : found[position + 1].start()].casefold()
            is_joined = re.fullmatch(r" ?- ?| to ", between) is not None
            if (is_joined or between == " and ") and not _is_year(first.value, before):
                # "5 to 10 million" are both millions.
                first = replace(
                    first,
                    scale=first.scale or last.scale,
                    is_percent=first.is_percent or last.is_percent,
                )
                is_range = before.endswith("between ") or (
                    is_joined and not before.endswith("from ")
                )
                if is_range:
                    yield replace(first, until=last.value)
                    position += 2
                    continue
        yield first
        position += 1


def _read(found: re.Match[str]) -> _Number:
    # 808,848 and 808 848 and 808848 are the same.
    value = re.sub(r",(?=\d{3}(?!\d))", "", found["value"].replace(" ", ""))
    if value.startswith("."):
        value = f"0{value}"
    return _Number(
        f"{found['sign'] or ''}{value}",
        (found["scale"] or "").casefold(),
        found["percent"] is not None,
    )


def _is_year(value: str, before: str) -> bool:
    """Also the second one of 2022-23."""
    return re.fullmatch(r"[12]\d{3}", value) is not None or (
        re.search(r"\b[12]\d{3}-$", before) is not None
    )
