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
    "|National Park|Reserve|Station|Airport|Valley|Plateau|Coast"
)
WORD = r"[A-Z\u00c0-\u00de][\w'/-]*"
# "Lodwar station", "River Tana", "in Kampala": a place, whether we know it or not.
SOMEWHERE = re.compile(
    rf"\b(?P<kind>{WORD}(?: {WORD}){{0,3}} (?:{KINDS}|{KINDS.lower()}))\b(?! [A-Z])"
    rf"|\b(?P<water>(?:Lake|River|Mount|Mt\.?(?! CO)|Port|City of|Gulf of) {WORD}(?: {WORD})?)"
    rf"|\b(?:in|at|near|around|across|within|of|for|from) (?:the )?(?:city |town "
    rf"|village )?(?:of )?"
    rf"(?P<name>{WORD}(?: {WORD}){{0,2}})\b(?!,? et al)"
    # The authors know where it is, and we do not.
    rf"|\b(?P<here>(?:study|sampling|monitoring|project) (?:area|site|sites|region|district"
    rf"|station|stations))\b"
)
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
    return re.compile(rf"(?<![\w-])(?:{'|'.join(patterns)})(?!\w)")


def from_code(text: str) -> str | None:
    return _codes().get(text.strip().upper())


def from_name(text: str, country: str | None = None) -> str | None:
    """For a text that is nothing but a name, as in a table."""
    text = " ".join(text.split())
    names = _names(country)
    return names.get(text) or names.get(re.sub(rf" (?:{KINDS}|city|county)$", "", text))


def find_places(text: str, country: str | None = None) -> list[Place]:
    """All places in a text about this country, in their order. Unknown ones have no code."""
    known = [
        Place(name := " ".join(match[0].split()), *match.span(), _names(country).get(name))
        for match in _pattern(country).finditer(text)
        # "World Bank", "Arab World", "East Asia & Pacific": other names with a region in them.
        if match[0] not in _regions()
        or not (
            re.match(r"(?: &|,)? [A-Z]", text[match.end() :])
            or re.search(r"(?:[A-Z][\w']*|&) $", text[: match.start()])
        )
    ]
    found = []
    for match in SOMEWHERE.finditer(text):
        group = match.lastgroup or "name"
        start, end = match.span(group)
        if group == "name":
            if NO_PLACES.match(match[group]) or re.fullmatch(KINDS, match[group]):
                continue
            if any(place.start < end and start < place.end for place in known):
                continue
        elif group == "kind" and (
            NO_NAMES.match(match[group]) or re.fullmatch(KINDS, match[group].split()[0])
        ):
            continue
        elif from_name(match[group], country):
            # "Nakuru County" is the Nakuru that we know, and "Lake Turkana" is not Turkana.
            continue
        elif any(place.start <= start and end <= place.end for place in known):
            # "Caicos Islands" in "Turks and Caicos Islands"
            continue
        found.append(Place(match[group], start, end, None))
    # A larger name wins: "Lake Turkana", "Kenya Coast".
    known = [k for k in known if not any(f.start <= k.start and k.end <= f.end for f in found)]
    return sorted(known + found, key=lambda place: place.start)
