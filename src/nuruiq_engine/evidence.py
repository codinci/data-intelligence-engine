"""Does a text prove the numbers of another one?

Everything with a digit, and every word that is a number, has to be read and found again, with all
that changes its size: the sign, "million", the percent sign, the other end of a range. What is
not understood or ambiguous proves nothing, and is not proven. So a right statement can be
refused, and a wrong one should not pass. Units are not compared, and number words are English.
"""

import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace

_SAME = str.maketrans(
    {
        **dict.fromkeys("‘’", "'"),
        **dict.fromkeys("“”", '"'),
        **dict.fromkeys("–—−\u2010\u2011", "-"),
        "\u2044": "/",
        "×": "x",
        "≤": "<",
        "≥": ">",
    }
)

_SCALE = r"(?:hundred|thousand|million|billion|trillion|lakh|crore|bn|mn|mln|tn|fold)s?(?![a-zA-Z])"
_MARK = r"%|per ?cent\b|percentage points?\b|pp\b|‰"
_VALUE = r"\d{1,3}(?: \d{3})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)*|\.\d+"
_NUMBER = re.compile(
    r"(?<!\w)(?<!\w[.,])"
    # In 2023-24 a hyphen is no sign. With a space it can be a sign or a dash, which stays open.
    r"(?P<sign>(?:(?<![\w%)])-|\b(?:minus|negative)|[<>±+]) ?)?"
    r"(?P<money>[$£€¥] ?)?"
    # "1 234" is one number, or two cells of a table. Then neither is proven.
    rf"(?P<value>{_VALUE})"
    rf"(?P<scale>(?:[ -]?{_SCALE})+|[kmx]\b)?"
    rf"(?: ?(?P<mark>{_MARK}))?",
    re.IGNORECASE,
)
# CO2, PM2.5, Q3 and USD12 are found again as they are.
_NAME = re.compile(
    rf"(?P<name>[^\W\d_]+) ?(?P<value>{_VALUE})(?P<scale>(?:[ -]?{_SCALE})+|[kmx]\b)?"
    rf"(?: ?(?P<mark>{_MARK}))?",
    re.IGNORECASE,
)
_WORDS = """
    zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen
    sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety
    hundred thousand million billion trillion lakh crore dozen half halves halved third fourth
    quarter fifth sixth seventh eighth ninth tenth twice thrice double doubled triple tripled
    quadrupled fold hundredth thousandth millionth twentieth
"""
# Longer ones first, or "six" would be read in "sixteen".
_ONE_WORD = rf"(?:{'|'.join(sorted(_WORDS.split(), key=len, reverse=True))})"
_NUMERAL = re.compile(
    rf"\b{_ONE_WORD}+s?(?:(?: ?- ?| and | point | ){_ONE_WORD}+s?)*\b",
    re.IGNORECASE,
)
# Between two numbers that belong together.
_JOINT = re.compile(r" ?(?:(?P<range>-|to)|(?P<other>[x*/^])) ?|(?P<time>:)")
_CHANGE = re.compile(
    r"\b(?:increas|decreas|r[oi]s[ei]|gr[eo]w|f[ea]ll|drop|declin|reduc|chang|went|improv|expand"
    r"|shr[aiu]nk|climb)"
)


@dataclass(frozen=True)
class _Number:
    value: str
    scale: str = ""
    mark: str = ""


# More than one is a range, or something like 5/10 or 5 x 10^6, with the signs between them.
type _Figure = tuple[_Number | str, ...]


def plain(text: str) -> str:
    """Without what a model may write in another way, and that changes no meaning."""
    # 10⁶ is not 106. But m³ is the same as m3.
    text = re.sub(r"(?<=\d)(?=[⁰¹²³⁴-⁹⁻])", "^", text)
    text = " ".join(unicodedata.normalize("NFKC", text).translate(_SAME).split())
    # The mark of a footnote counts nothing.
    return re.sub(r" ?\[\d[\d, -]*\]", "", text)


def words(text: str) -> list[str]:
    # A word that is divided at the end of a line is one word for a model. 808,848 is also one.
    joined = re.sub(r"(?<=\w)- ?(?=\w)|(?<=\d),(?=\d{3}(?!\d))", "", plain(text))
    return re.findall(r"\w+", joined.casefold())


def supports(quote: str, text: str, above: Sequence[str] = ()) -> bool:
    """Whether every number of the text is in the quote, or above it, and means the same there.

    Above are the title and the headings. A "(%)" or "million tonnes" there holds for the numbers
    of the quote.
    """
    evidence = [quote, *above]
    known = {figure for one in evidence for figure in figures(one)}
    names = {name for one in evidence for name in _names(one, apart=True)}
    numerals = {numeral for one in evidence for numeral in _numerals(one)}
    if not set(_names(text)) <= names or not set(_numerals(text)) <= numerals:
        return False
    if not _unread(text) <= {left for one in evidence for left in _unread(one)}:
        return False
    alone = " | ".join(_NUMBER.sub(" ", plain(one)) for one in above)
    alone = re.sub(r"\b(?:per|in a|every) \w+", " ", alone.replace("per cent", "%"), flags=re.I)
    scales = {_scale(one) for one in re.findall(_SCALE, alone, re.IGNORECASE)}
    marks = {_mark(one) for one in re.findall(_MARK, alone, re.IGNORECASE)}
    for figure in figures(text):
        meanings = {figure}
        if all(isinstance(one, str) or one.mark in marks for one in figure):
            meanings |= {_without(one, mark="") for one in meanings}
        if all(isinstance(one, str) or one.scale in scales for one in figure):
            meanings |= {_without(one, scale="") for one in meanings}
        if not meanings & known:
            return False
    return True


def values(text: str) -> set[str]:
    """The numbers that stand alone, with their sign, whatever follows them."""
    return {
        figure[0].value
        for figure in figures(text)
        if len(figure) == 1 and isinstance(figure[0], _Number)
    }


def figures(text: str) -> Iterator[_Figure]:
    text = plain(text)
    found = list(_NUMBER.finditer(text))
    position = 0
    while position < len(found):
        figure: list[_Number | str] = [_read(found[position])]
        while position + 1 < len(found):
            sign = _between(text, found[position], found[position + 1])
            if sign is None:
                break
            figure += [sign, _read(found[position + 1], is_joined=True)]
            position += 1
        position += 1
        if "to" in figure and isinstance(last := figure[-1], _Number):
            # "5 to 10 million" are both millions.
            figure = [
                one
                if isinstance(one, str)
                else replace(one, scale=one.scale or last.scale, mark=one.mark or last.mark)
                for one in figure
            ]
            before = text[: found[position - 2].start()].casefold()
            # "It rose from 5 to 10%" tells two numbers. "Estimates from 5 to 10%" tells none.
            if len(figure) == 3 and before.endswith("from ") and _CHANGE.search(before):
                yield (figure[0],)
                figure = figure[2:]
        yield tuple(figure)


def _between(text: str, first: re.Match[str], second: re.Match[str]) -> str | None:
    """What makes two numbers one figure, if something does."""
    # A dash with a space was taken for a sign of the second one.
    gap = text[first.end() : second.start("money" if second["money"] else "value")]
    joint = _JOINT.fullmatch(gap)
    if joint and (joint["other"] or joint["time"]):
        return joint["other"] or ":"
    if re.fullmatch(r"[12]\d{3}", first["value"]) or re.search(
        r"\b[12]\d{3}-$", text[: first.start()]
    ):
        # A year, as in "136.8 in 2023 to 143.7 in 2024" or "in 2022-23 to 66.6%".
        return None
    before = text[: first.start()].casefold()
    if joint or (gap == " and " and before.endswith("between ")):
        return "to"
    return None


def _read(found: re.Match[str], *, is_joined: bool = False) -> _Number:
    sign = (found["sign"] or "").casefold()
    if is_joined and sign.strip() == "-":
        sign = ""
    sign = re.sub("minus ?|negative ?", "-", sign).replace("+", "").replace("- ", "?")
    return _Number(
        f"{sign.strip()}{_value(found['value'])}", _scale(found["scale"]), _mark(found["mark"])
    )


def _value(text: str) -> str:
    # 808,848 and 808 848 and 808848 are the same.
    value = re.sub(r",(?=\d{3}(?!\d))", "", text.replace(" ", ""))
    return f"0{value}" if value.startswith(".") else value


def _scale(text: str | None) -> str:
    parts = re.findall(r"[a-z]+", (text or "").casefold())
    short = {"bn": "billion", "mn": "million", "mln": "million", "tn": "trillion"}
    return " ".join(short.get(one, one).removesuffix("s") for one in parts)


def _mark(text: str | None) -> str:
    mark = (text or "").casefold().replace(" ", "")
    return {"percent": "%", "percentagepoint": "pp", "percentagepoints": "pp"}.get(mark, mark)


def _without(figure: _Figure, **change: str) -> _Figure:
    return tuple(one if isinstance(one, str) else replace(one, **change) for one in figure)


def _names(text: str, *, apart: bool = False) -> Iterator[tuple[str, ...]]:
    """Letters with a number. In a document they can stand apart, such as in "CO 2"."""
    for found in _NAME.finditer(plain(text)):
        if apart or " " not in found.group()[: found.start("value") - found.start()]:
            yield (
                found["name"].casefold(),
                _value(found["value"]),
                _scale(found["scale"]),
                _mark(found["mark"]),
            )


def _numerals(text: str) -> Iterator[tuple[str, ...]]:
    """Numbers in words, each as a whole: "five hundred" is neither "five" nor "hundred"."""
    for found in _NUMERAL.finditer(_without_digits(text)):
        yield tuple(one.casefold() for one in re.findall(_ONE_WORD, found.group(), re.IGNORECASE))


def _without_digits(text: str) -> str:
    return _NAME.sub(" ", _NUMBER.sub(" ", plain(text)))


def _unread(text: str) -> set[str]:
    """Digits that neither a number nor a name has, and numbers in other scripts."""
    left = _without_digits(text)
    return set("".join(one if one.isnumeric() else " " for one in left).split())
