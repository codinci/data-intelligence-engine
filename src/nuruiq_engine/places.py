"""Countries and other places, by the names that documents use for them.

Codes are ISO 3166-1 alpha-2 for countries, ISO 3166-2 for their parts and UN M49 for
regions. Most parts of a country are found only if the document is about that country,
because "Limburg" is in two. A place that is not in the list must not be mistaken for the
country around it.
"""

import csv
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files

from nuruiq_engine.folding import spaced


@dataclass(frozen=True)
class Place:
    text: str
    start: int
    end: int
    # None if the text names a place that is not in the list.
    code: str | None


# "Congo" is in no list, because there are two.
AMBIGUOUS = ("Congo", "Great Britain", "Korea")
KINDS = (
    "County|Counties|Sub-County|District|Province|State|Region|Prefecture|Department|Division|Ward|Municipality|City"
    "|Town|Village|Basin|Catchment|River|Lake|Reservoir|Dam|Delta|Estuary|Bay|Island|Islands|Mountains?|Hills|Forest"
    "|National Park|Reserve|Station|Airport|Valley|Plateau|Coast|Channel|Canal|Sea|Ocean|Strait"
    "|Desert|Peninsula|Highlands|Lowlands|Plains?|Floodplains?|Watershed|Wetlands?|Swamp|Glacier|Falls|Reef"
)
# A name before one of these is the same place as the name alone: "Nakuru County". The city of
# Mexico and the coast of Kenya are not.
OFFICIAL = re.compile(r" (?:County|Province|State|Region|Prefecture|Department|county|province)$")
# With a limit, or a long line of capitals would be read again from each of its letters.
WORD = r"[A-Z\u00c0-\u00de][\w'/-]{0,40}"
SIDE = (
    r"(?:[Nn]orth|[Ss]outh|[Ee]ast|[Ww]est|[Cc]entral|[Uu]pper|[Ll]ower|[Cc]oastal|[Rr]ural"
    r"|[Uu]rban|[Nn]ew|[Gg]reater|[Ii]nner|[Oo]uter)(?:-?(?:east|west))?(?:ern)?"
)
# "Lodwar station", "River Tana", "in Kampala": a place, whether we know it or not. Each is
# searched on its own, because "in Mount Kenya" is found by two of them.
SOMEWHERE = [
    re.compile(spaced(pattern))
    for pattern in (
        rf"\b(?P<kind>{WORD}(?: {WORD}){{0,3}} (?:{KINDS}|{KINDS.lower()}))\b(?! [A-Z])",
        rf"\b(?P<water>(?:Lake|River|Mount|Mt\.?(?! CO| C\b)|Port"
        rf"|(?:City|Gulf|Bay|Sea|Straits?|Coast|Port|Province|Region|Island) of(?: the)?"
        # Many reports are called "State of Kenya's Forests".
        rf"|State of(?! {WORD}'s)) {WORD}(?: {WORD})?)",
        # A part of a country: "northern Kenya".
        rf"\b(?P<side>{SIDE}(?: and {SIDE})? {WORD}(?: {WORD})?)",
        # The authors know where it is, and we do not.
        r"\b(?P<here>(?:study|sampling|monitoring|project) (?:area|site|sites|region|district"
        r"|station|stations))\b",
    )
]
NAME = re.compile(
    spaced(
        rf"\b(?:in|at|near|around|across|within|of|for|from) (?:the )?(?:city |town |village )?"
        rf"(?:of )?(?P<name>{WORD}(?: {WORD}){{0,2}})\b(?!,? et al)"
    )
)
# "Mexico City Metropolitan Area" is not in all of Mexico. The forest of Kenya is.
BEYOND = re.compile(rf"\s{{1,9}}(?:{KINDS}|{KINDS.lower()})\b")
# Capitals after "in" or "for" that are no places.
NO_PLACES = re.compile(
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul"
    r"|Aug|Sept?|Oct|Nov|Dec|Table|Figure|Fig|Chart|Section|Chapter|Annex|Appendix|Box|Part|Page"
    r"|Phase|Scope|The|This"
    r"|These|Total|Q[1-4]|GDP|I|II|III|IV|V)\b|[A-Z\d.-]{2,}\b"
)

# "National Forest", "Percent Forest", "Total Region": what stands before the kind is no name.
NO_NAMES = re.compile(
    r"(?:National|Percent|Percentage|Total|Number|The|This|Each|Every|All|Other|State|Local"
    r"|Capital|Study|Table|Annual|Mean|Average"
    r"|Public|Private|New|Urban|Rural|Protected|Planted|Natural)\b(?! [A-Z]\w* [A-Z])"
)


@lru_cache
def _rows() -> list[dict[str, str]]:
    source = files("nuruiq_engine").joinpath("reference/places.csv").read_text(encoding="utf-8")
    return list(csv.DictReader(source.splitlines()))


@lru_cache(maxsize=32)
def _names(country: str | None = None) -> dict[str, str]:
    """The code of every name, as a document about this country means it."""
    names: dict[str, str] = {}
    parts: dict[str, str] = {}
    for row in _rows():
        is_part = row["kind"] == "part"
        if is_part and row["parent"] != country:
            continue
        found = parts if is_part else names
        for name in (row["name"], *filter(None, row["other_names"].split("|"))):
            if found.setdefault(name, row["code"]) != row["code"]:
                raise ValueError(f"'{name}' is the name of two places")
    # In a document about the United States, Georgia is one of them.
    return names | parts


@lru_cache
def _regions() -> set[str]:
    return {name for name, code in _names().items() if code.isdigit() or code == "EU"}


@lru_cache
def _first_names() -> dict[str, str]:
    return {row["code"]: row["name"] for row in _rows()}


def name_of(code: str) -> str | None:
    return _first_names().get(code)


@lru_cache
def _codes() -> dict[str, str]:
    """What a column of codes can hold."""
    codes: dict[str, str] = {}
    for row in _rows():
        codes[row["code"]] = row["code"]
        if row["alpha3"]:
            codes[row["alpha3"]] = row["code"]
    return codes


@lru_cache(maxsize=32)
def _pattern(country: str | None) -> re.Pattern[str]:
    # The longest first, or "Guinea" would be found in "Papua New Guinea".
    names = sorted((*_names(country), *AMBIGUOUS), key=len, reverse=True)
    # A name may continue on the next line.
    patterns = (r"\s+".join(map(re.escape, name.split())) for name in names)
    return re.compile(rf"(?<![\w-])(?:{'|'.join(patterns)})(?!\w|-[A-Z])")


def from_code(text: str) -> str | None:
    return _codes().get(text.strip().upper())


def is_country(code: str) -> bool:
    return len(code) == 2 and any(r["code"] == code and r["kind"] == "country" for r in _rows())


def from_name(text: str, country: str | None = None) -> str | None:
    """For a text that is nothing but a name, as in a table."""
    text = " ".join(text.split())
    names = _names(country)
    # Only a part of a country can have such a word: "Kenya Region" is not Kenya.
    part = names.get(OFFICIAL.sub("", text), "")
    return names.get(text) or (part if "-" in part else None)


def find_places(text: str, country: str | None = None) -> list[Place]:
    """All places in a text about this country, in their order. Unknown ones have no code."""
    known = [
        _known(text, match, _names(country).get(" ".join(match[0].split())))
        for match in _pattern(country).finditer(text)
        if match[0] not in _regions() or not _is_in_a_name(text, *match.span())
    ]
    found = [
        (*match.span(group), None)
        for pattern in SOMEWHERE
        for group in pattern.groupindex
        for match in pattern.finditer(text)
        if _is_somewhere(" ".join(match[group].split()), group, country)
    ]
    # Capitals after "in" can go on with something else: "in Kenya Forest Service".
    named = [
        (*match.span("name"), None)
        for match in NAME.finditer(text)
        if not NO_PLACES.match(match["name"]) and not re.fullmatch(KINDS, match["name"])
    ]
    # A larger name wins: "Lake Turkana" and "Kenya Coast" are places of their own.
    placed: list[tuple[int, int, str | None]] = []
    ordered = sorted([*known, *found], key=lambda place: (place[0], -place[1])) + named
    for start, end, code in sorted(ordered, key=lambda place: place[0]):
        if not placed or start >= placed[-1][1]:
            placed.append((start, end, code))
        elif end > placed[-1][1] and placed[-1][2] is None:
            placed[-1] = (placed[-1][0], end, None)
    return [
        Place(" ".join(text[start:end].split()), start, end, code) for start, end, code in placed
    ]


def _known(text: str, match: re.Match[str], code: str | None) -> tuple[int, int, str | None]:
    """A name that we know, unless it goes on as the name of a place inside of it."""
    beyond = BEYOND.match(text, match.end())
    if code and beyond and not beyond[0].strip().lower().startswith("forest"):
        name = " ".join(text[match.start() : beyond.end()].split())
        # "Hebei Province" is all of Hebei.
        if "-" not in code or not OFFICIAL.search(name):
            return match.start(), beyond.end(), None
    return *match.span(), code


def _is_in_a_name(text: str, start: int, end: int) -> bool:
    """ "World Bank", "Arab World", "East Asia & Pacific": other names with a region in them."""
    return bool(
        re.match(r"(?:\s{1,9}&|,)?\s{1,9}[A-Z]", text[end : end + 20])
        or re.search(r"(?:\b[A-Z][\w']*|&)\s{1,9}$", text[max(0, start - 40) : start])
    )


def _is_somewhere(text: str, group: str, country: str | None) -> bool:
    if group == "kind" and (NO_NAMES.match(text) or re.fullmatch(KINDS, text.split()[0])):
        return False
    if group == "side":
        # "Northern Ireland" is known. "Northern Kenya" is not, and it is not Kenya.
        pattern = _pattern(country)
        return not pattern.match(text) and any(
            pattern.match(text, word.end()) for word in re.finditer(r"[\w-]+ ", text)
        )
    if re.search(" [Ff]orest$", text) and from_name(text[:-7], country):
        # "Kenya forest area"
        return False
    # "Nakuru County" is the Nakuru that we know, and "Lake Turkana" is not Turkana.
    return from_name(text, country) is None
