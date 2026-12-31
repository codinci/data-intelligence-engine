"""Figures in sentences."""

import itertools
import re
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from nuruiq_engine.finder import (
    Context,
    Observation,
    Reading,
    Target,
    Vocabulary,
    assemble,
    without_contradictions,
)
from nuruiq_engine.folding import Folded
from nuruiq_engine.places import Place, find_places
from nuruiq_engine.reading import (
    NUMBER,
    YEAR,
    Amount,
    Period,
    Written,
    find_periods,
    to_decimal,
)

MAX_SENTENCE = 1_500
MAX_QUOTE = 500

ABBREVIATION = re.compile(
    r"(?:\b(?:e\.g|i\.e|cf|vs|approx|ca|al|Fig|Figs|No|Nos|Eq|Dr|Mr|Mrs|Ms|Prof|St|Mt|U\.S|U\.K"
    r"|Rep|Dem|Fed)|\b[A-Z])\.$"
)
# A bullet, a heading or a new paragraph ends a sentence too, whether or not it has a full stop.
BREAK = re.compile(
    r"(?P<stop>[.!?])(?:[\"')\]]|\^\d+)*\s+(?=[\"'(\[]?[A-Z0-9])|\n\s*\n"
    r"|\n\s*(?=[•●▪◦\uf0b7�–-]\s)|\n\s*(?=\(?[a-z\d]{1,2}[.)]\s)"
)
SHORT_LINE = 0.6

CHANGE_BEFORE = re.compile(
    r"\b(?:by|up|down|(?:an?|the|this|total|further|annual|overall|net|small|large|slight)\s+)?"
    r"(?i:\bby|increase of|decrease of|decline of|reduction of|rise of|fall of|drop of|growth of"
    r"|gain of|loss of|change of"
    r"|difference of|increased|decreased|declined|reduced|grew|\bup|\bdown|additional|extra"
    r"|a further|another|saving of"
    r"|savings of|more than doubled|fell|rose|gained|lost|dropped|shrank|shrunk|expanded)"
    r"\s*(?:of\s+)?(?:an?\s+)?(?:about|around|approximately|over"
    r"|almost|nearly|some|roughly|only|just|more than|less than|at least|up to"
    r"|an estimated)?\s*\(?$"
)
CHANGE_AFTER = re.compile(
    r"^\s*\)?\s*(?:\([^)]*\)\s*)?(?i:increase|decrease|decline|reduction|rise|fall|drop|growth"
    r"|higher|lower|more|less|fewer|greater"
    r"|than\b|above|below|over the|year[- ]on[- ]year|points?\b|per\s+(?!year\b|annum\b)|/"
    r"|each\b|every\b|a day|target|limit)"
)
# Not what was measured, but what is planned, allowed or expected.
NOT_MEASURED = re.compile(
    r"(?i:\b(?:targets?|goals?|aims?|aimed|pledged?|commit(?:s|ted|ment)?|project(?:ed|ions?)"
    r"|forecasts?|scenarios?|predicted|will"
    r"|would|could|should|may reach|might|expected to|is set to|are set to|plans? to|planned"
    r"|potential|guidelines?|limits?"
    r"|thresholds?|permissible|recommend(?:s|ed|ation|ations)?|not exceed|maximum allowable"
    r"|acceptable|standards?|baseline|business[- ]as[- ]usual|BAU"
    r"|if |assum(?:e|es|ed|ing)|ranged?|ranges|ranging|varied|varies|vary|between \d)\b)"
)
BOUND = re.compile(
    r"(?i:\b(?:over|more than|less than|under|below|above|at least|at most|up to|exceed(?:s|ed"
    r"|ing)?|nearly|almost|fewer than"
    r"|higher than|lower than|in excess of|beyond|a maximum of|a minimum of|greater than"
    r"|as (?:high|low|much|little) as)|[<>≤≥])\s*(?:an?\s+)?$"
)
BOUND_AFTER = re.compile(
    r"\s*(?:\([^()]*\)\s*)?,?\s*(?:(?:or|and)\s+(?:more|less|above|below|over|under|higher|lower"
    r"|fewer|greater|so|thereabouts|beyond|up|upwards?)|at (?:most|least|best|worst)|plus|maximum"
    r"|minimum)\b",
    re.IGNORECASE,
)
APPROXIMATE = re.compile(
    r"(?i:\b(?:about|around|approximately|roughly|some|circa|an estimated|c\.)|[~≈])\s*$"
)
RANGE_BEFORE = re.compile(rf"(?:{NUMBER})\D{{0,20}}?\s*[–—-]\s*$")
FROM_TO = re.compile(rf"\bfrom\s+(?:{NUMBER})\s+to\s+$")
TO = re.compile(rf"(?<!\d)(?!{YEAR})(?:{NUMBER})\s+(?:to|or)\s+$")
# "in", "during" and the like, with nothing else between the amount and what follows.
DIRECT = re.compile(
    r"^\s*\)?(?:\s*\([^)]*\))?[^,;:()\d]{0,40}?\b(?:in|during|for|at|by|as of|on|across|between"
    r"|from|over|within)\s+"
    r"(?:the\s+)?(?:whole of\s+)?(?:year\s+)?$",
    re.IGNORECASE,
)
# After such words the amount is about the same as the sentence before.
IN_BRACKETS = re.compile(r"^\s*\(\s*(?:(?:in|during|for|as of)\s+)?$")
# "Of the total area, 5 ha are ..." is about parts, whatever comes.
OF_WHOLE = re.compile(r"\W*Of (?:the|this|these|those|all|total)\b[^,.;]*,")
# "Rose to 5 ha between 2010 and 2020": it was as much only at the end.
CHANGED = re.compile(
    r"\b(?:increased|decreased|declined|rose|risen|fell|fallen|grew|grown|dropped|reached)\b",
    re.IGNORECASE,
)
# A new thought, or the reason for something. What it names is not what was counted.
CLAUSE = re.compile(
    r";|,?\s+\b(?:but|while|whilst|whereas|although|though|however)\b|,\s+(?:and|with"
    r"|compared)\b",
    re.IGNORECASE,
)
CAUSE = re.compile(
    r"\b(?:due to|because of|driven by|owing to|thanks to|as a result of|caused by)\b[^,.;]*",
    re.IGNORECASE,
)
SAME = re.compile(
    r"^\s*(?:[•●▪◦\uf0b7-]\s*)?(?:This|It|That) (?:represents?|represented|is|was|equals"
    r"|corresponds|amounts)\b"
)
# After a change: "fell by 3% (11 Mt) from 2023 and 53% (417 Mt)".
STILL_CHANGE = re.compile(
    r"^\s*\)?\s*(?:(?:from|since|on|in|between|compared (?:to|with))\s+[^,;()]{1,30}?)??\s*(?:,"
    r"|and|or|,\s*and|\(|,?\s*and\s*\()?\s*$"
)
# An amount after another one that has a name of its own: "BOD (5 mg/L), TDS (47 mg/L)".
OWN_NAME = re.compile(
    r"(?!.*\b(?:it|this|that|they|which|figure|total)\s+\w+\s*$)[A-Za-z][^,;]*"
    r"(?:\(|[=:]|\b(?:was|were|is|are|had|has|reached|totalled|accounted for|contributed"
    r"|with))\s*"
    r"(?:about |around |approximately |only |an estimated )?$",
    re.DOTALL,
)
# "Kinney et al. (2011)" and "(WHO, 2021)" are no periods.
CITED = re.compile(
    r"\((?!(?:in|during|by|since|until|for|from|as of|year|the|between|end of|early|late"
    r"|mid)\s)[^()]*[A-Za-z.&],?\s+$|[A-Za-z.]\s*\($|;\s[^();]*,\s+$",
    re.IGNORECASE,
)
SOURCE = re.compile(r"^\s*(?:Sources?|Data sources?)\s*:")
# What a share is a share of.
WHOLE = re.compile(
    r"\s*\)?\s*of\s+([^.,;:()]*?)(?=\s+(?:in|is|was|are|were|at|by|and|as|for|on|to|has|had|came"
    r"|comes)\b|[.,;:()]|$)"
)
# "0.1% of total renewable generation": the name says what the share is a part of.
PART_OF = re.compile(
    r"(?:%|\bper ?cent|\bshare|\bproportion|\bpart|\bthird|\bhalf) of (?:(?:the|its|all|total"
    r"|overall|annual|national|net)\s+)*$",
    re.IGNORECASE,
)
# Other amounts, which have words of their own beside them.
ASIDE = re.compile(r"\([^()]*\d[^()]*\)")
LIST = re.compile(r"^\s*(?:±[^,;]{0,20})?(?:,|and|,\s*and)\s*$")
# What stands between a name and a number without a unit: "pH values were 7.2".
LINK = (
    rf"(?:\s*\((?!\s*(?:{NUMBER})\s*\))[^()]{{0,60}}\)"
    r"|\s+(?:values?|levels?|index|was|is|were|are|of|at|averaged?|a|an|the|mean"
    r"|recorded|as|to|be|stood|number|=)\b|\s*[:=(])*+\s*"
)

# Words that change nothing about what a number means. With any other word in the sentence, a
# person has to look. "Over" and "about" are understood only before an amount, and not in "5 ha
# or above".
PLAIN = re.compile(
    r"(?i:\b(?:(?:estimated|calculated|reported|measured) to be"
    r"|an?|the|of(?! which)|in|on|at|for|and|with|as|was|were|is|are|had|has|have|been"
    r"|its|it|total|totals|overall|annual|mean|average|averaged|national|country|land|area|surface"
    r"|territory|nationally|value|values|level|levels|concentration|concentrations"
    r"|amounted to|equal to|equivalent to|corresponding to|equals?|stood|reached|covered|covers"
    r"|covering|accounted|accounts|made up|makes up|recorded|measured|reported|estimated"
    r"|calculated|during|year|respectively|per cent"
    r"|percent|generated|produced"
    # The change itself is no figure, and what it leads to is one.
    r"|(?:increased|decreased|declined|rose|fell|grew|dropped)(?: slightly)? (?:by|from|to)"
    r"|from|to|(?<!of )which|represents?|representing|share)\b)"
    r"|\[[\d ,–-]+\]|\((?:see )?(?:Table|Figure|Fig\.) [\dA-Z.]+\)|\^\d+|'s\b"
    r"|[^\w%(\[^+<>≤≥±~≈×?]+|[(\[^]"
)
LISTED = re.compile(r"\s*(?:,|/|–|&|,?\s*(?:and|or))\s*(?:(?:in|for|of) )?(?:the )?")


# What such a word is about was not measured.
UNMEASURED = re.compile(
    r"(?i:\b(?:project(?:ed|ions?)|forecast(?:s|ed)?|predict(?:ed|ions?)|scenarios?|targets?"
    r"|planned|goals?|expected|assum(?:ed|ptions?)|modell?ed|simulat(?:ed|ions?)|hypothetical"
    r"|outlook|BAU|business[- ]as[- ]usual|commitments?|future|potential"
    r"|ambitions?|illustrative|fictitious|dummy|model)\b)"
)
# A heading with such a word says that what follows is not measured, or not all of it.
QUALIFIER = re.compile(
    rf"{UNMEASURED.pattern}|(?i:\b(?:thousands?|millions?|billions?|excluding|without"
    r"|per capita|would)\b"
    # "1000", "1,000", "1 000s", "10³", "10^3", "in 103 ha" and "'000".
    # Also in "Table 2,1000 ha", where another cell ends before the comma, and in "x1000ha".
    r"|(?<!\d)(?:10{3,}(?!\d)|1(?:[\s,.'’]000)+(?:\.0+)?(?![.,]?\d))"
    r"|(?:\b|x)10(?:\s?\^\s?\d|[²³⁴-⁹])|\b(?:in|x|×)\s*10[369]\b|(?<!\d)(?<!\d[\s,.'’])000s?\b)"
)
MAX_HEADING_WORDS = 12
# "All values are in thousands", which can be about the figures before it as well.
STATEMENT = re.compile(
    r"(?:\A\W*these|\b(?:figures|values|numbers|data|estimates|amounts|quantities|units|results"
    r"|following|section|chapter|table))\b[^.;]{0,60}?"
    r"\b(?:are|were|is|was|be|in|refer|represent|shows?|gives?|include|exclude)\b",
    re.IGNORECASE,
)
# The same without such a word, if the figures are what the sentence is about: "The figures
# refer to 2019". It counts unless it only says where they are from.
ABOUT_FIGURES = re.compile(
    r"\W*(?:Notes?:?\s+)?(?:(?:all|the|these|our|both)\s+)?(?:of the\s+)?(?:\w+\s+)?"
    r"(?:figures|values|numbers|estimates|amounts|data)\s+(?:\w+\s+){0,3}?"
    r"(?:are|were|is|was|refers?|excludes?|includes?|represents?|covers?|relates?)\b"
    r"(?!\s+(?:\w+\s+){0,2}?(?:(?:collected|obtained|taken|analy[sz]ed|available|based|from"
    r"|sourced|rounded|described|published|compiled|gathered|used|checked|compared)\b"
    # "Shown in Table 2", but not "shown in '000 ha".
    r"|(?:provided|presented|shown|given|listed|calculated|recorded|expressed|reported)\b"
    r"(?!\s+(?:in|as|per)\b(?!\s+(?:the\s+)?(?:tables?|figures?|fig|appendix|annex)\b))))",
    re.IGNORECASE,
)
MAX_ABOUT_WORDS = 14
MAX_STATEMENT_WORDS = 30
CAPTION = re.compile(r"\s*(?:Table|Tab\.|Figure|Fig\.|Chart|Graph|Map)\s", re.IGNORECASE)


@dataclass(frozen=True)
class Sentence:
    text: str
    start: int
    periods: list[Period]
    places: list[Place]


def sentences(text: str) -> Iterator[tuple[int, int]]:
    """Where the sentences of a folded text are. Line breaks inside of one stay."""
    start = 0
    width = max((len(line.strip()) for line in text.split("\n")), default=0)
    for match in BREAK.finditer(text):
        # The longest of them has seven characters.
        near = max(start, match.start() - 10)
        if match["stop"] and ABBREVIATION.search(text[near : match.start() + 1]):
            continue
        yield from _headings(
            text, start, match.start("stop") + 1 if match["stop"] else match.start(), width
        )
        start = match.end()
    yield from _headings(text, start, len(text), width)


def _headings(text: str, start: int, end: int, width: int) -> Iterator[tuple[int, int]]:
    """Cut off lines that end long before the others, with a capital after them."""
    at = start
    for match in re.finditer(r"\n[ \t]*(?=[A-Z])", text[start:end]):
        last_break = max(text.rfind("\n", at, start + match.start()) + 1, at)
        last = text[last_break : start + match.start()].strip()
        if (
            last
            and len(last) < width * SHORT_LINE
            and not last.endswith((",", ";", "-", "and", "of", "the"))
        ):
            yield at, start + match.start()
            at = start + match.end()
    if text[at:end].strip():
        yield at, end


def _is_heading(text: str) -> bool:
    if CAPTION.match(text):
        return False
    words = len(text.split())
    return words <= 4 or (words <= MAX_HEADING_WORDS and not text.rstrip().endswith((".", "!")))


def _without(content: str, skip: Sequence[tuple[int, int]]) -> tuple[Folded, str]:
    """A text with blanks in place of those parts of it."""
    folded = Folded(content)
    text = folded.text
    for start, end in skip:
        first, last = bisect_left(folded.origin, start), bisect_left(folded.origin, end)
        text = text[:first] + re.sub(r"[^\n]", " ", text[first:last]) + text[last:]
    return folded, text


def find_qualifier(content: str, skip: Sequence[tuple[int, int]] = ()) -> int | None:
    """Where the first heading ends that says that what follows was not measured.

    Nothing says where the part below it ends, so it holds for the rest of the section. A
    sentence about all figures holds for the whole section.
    """
    folded, text = _without(content, skip)
    first: int | None = None
    for start, end in sentences(text):
        if end - start > MAX_SENTENCE:
            continue
        part = text[start:end]
        if ABOUT_FIGURES.match(part) and len(part.split()) <= MAX_ABOUT_WORDS:
            return 0
        if not QUALIFIER.search(part):
            continue
        if len(part.split()) <= MAX_STATEMENT_WORDS and STATEMENT.search(part):
            return 0
        if first is None and _is_heading(part):
            first = folded.span(start, end)[1]
    return first


def observe_text(
    content: str,
    vocabulary: Vocabulary,
    context: Context,
    skip: Sequence[tuple[int, int]] = (),
    qualified: int | None = None,
) -> Iterator[Observation]:
    """All figures in the running text of a section, without those parts of it.

    From the position "qualified" on, a heading says that they are not measured.
    """
    folded, text = _without(content, skip)
    previous: Sentence | None = None
    for start, end in sentences(text):
        if end - start > MAX_SENTENCE or SOURCE.match(text[start:end]):
            previous = None
            continue
        part = text[start:end]
        periods = [
            period
            for period in find_periods(part)
            if not (
                CITED.search(part[: period.start])
                and re.match(r"[a-z]?\s*[);,]", part[period.end :])
            )
        ]
        sentence = Sentence(part, start, periods, find_places(part, context.country))
        observations = []
        for target, amount, reading in _read(sentence, previous, vocabulary):
            if qualified is not None and folded.span(start, end)[0] >= qualified:
                reading = replace(reading, doubts=(*reading.doubts, "title_not_understood"))
            first, last = folded.span(start + amount.start, start + amount.end)
            q = folded.span(start, end)
            one = assemble(
                target,
                amount,
                reading,
                context,
                raw_text=" ".join(content[first:last].split()),
                quote=_quote(content, *q, last),
                method="text",
                position=first,
            )
            observations.append(one)
        yield from without_contradictions(observations)
        previous = sentence


def _quote(content: str, start: int, end: int, figure: int) -> str:
    """The sentence, or as much of it as fits before the end of the figure and a bit after."""
    text = " ".join(content[start:end].split())
    if len(text) <= MAX_QUOTE:
        return text
    text = " ".join(content[start : min(end, figure + MAX_QUOTE // 5)].split())
    return text[-MAX_QUOTE:]


def _read(
    sentence: Sentence, previous: Sentence | None, vocabulary: Vocabulary
) -> Iterator[tuple[Target, Amount, Reading]]:
    text = sentence.text
    found: list[tuple[Amount, Target | None]] = [
        (amount, None) for amount in vocabulary.units.amounts(text)
    ]
    found += _bare(sentence, [amount for amount, _ in found], vocabulary)
    found.sort(key=lambda item: item[0].start)
    if OF_WHOLE.match(text):
        return
    # In "2000 ha and 3000 ha" the first number is no year.
    years = [
        p
        for p in sentence.periods
        if not any(a.start < p.end and p.start < a.end for a, _ in found)
    ]
    changed = False
    whole = ""
    for i, (amount, only) in enumerate(found):
        begin = found[i - 1][0].end if i else 0
        stop = found[i + 1][0].start if i + 1 < len(found) else len(text)
        before = text[: amount.start]
        near = text[amount.end : stop]
        if remark := re.match(r"[^,;:()]{0,20}\([^()]*\)", text[amount.end :]):
            # A remark in brackets does not end the thought: "5 tonnes (10%) of waste".
            stop = next(
                (a.start for a, _ in found[i + 1 :] if a.start >= amount.end + remark.end()),
                len(text),
            )
            near = re.sub(r"\([^()]*\)", lambda m: " " * len(m[0]), text[amount.end : stop])
        if before.strip() not in ("At", "With"):
            near = re.split(r"[,;:(]", near, maxsplit=1)[0]
        changed = changed and bool(STILL_CHANGE.match(text[begin : amount.start]))
        doubts = _qualify(before, text[amount.end :])
        changed = changed or doubts is None
        if amount.base and (of := WHOLE.match(text[amount.end :])):
            # In "19% of the land in Scotland, 15% in Wales" it holds for both.
            whole = of[1].rstrip()
        if changed or doubts is None:
            continue
        doubts += _unmeasured(text[: amount.end] + near, amount.start)
        if "" in doubts:
            continue
        targets = [only] if only else vocabulary.fitting(amount.base)
        named = _named(sentence, previous, amount, near, targets, whole)
        if named is None:
            continue
        target, more = named
        if (
            i
            and OWN_NAME.search(between := text[begin : amount.start])
            and not target.continues(between)
        ):
            continue
        doubts += more

        together = _together(found, i, text)
        # "5 ha and 6 ha in 2020": the first is perhaps also about 2020.
        beside = [found[k][0] for k in (i - 1, i + 1) if 0 <= k < len(found)]
        if any(
            other.base == amount.base
            and LIST.match(text[min(other.end, amount.end) : max(other.start, amount.start)])
            for other in beside
        ):
            doubts.append("several_values")
        period, several = _nearest(years, text, amount, begin, stop, together)
        is_long = period is not None and (period.until - period.first).days > 366
        if several or (is_long and CHANGED.search(text)):
            doubts.append("several_periods")
        if period is None and previous and len({p.text for p in previous.periods}) == 1:
            period = previous.periods[0]
            doubts.append("period_from_context")
        place, several = _nearest(sentence.places, text, amount, begin, stop, together)
        doubts += ["several_places"] * several
        if place is None and previous and len({p.text for p in previous.places}) == 1:
            place = previous.places[0]
            doubts.append("place_from_context")
        units = vocabulary.units.labels(text)
        if _rest(sentence, [*(a for a, _ in found), *units], target):
            doubts.append("sentence_not_understood")
        yield target, amount, Reading(period, place, tuple(doubts))


def _rest(sentence: Sentence, amounts: Sequence[Amount | Written], target: Target) -> str:
    """What is left of a sentence without everything that is understood."""
    text = sentence.text
    spans = [match.span() for match in target.named(text)]
    spans += [match.span() for match in (target.whole.finditer(text) if target.whole else [])]
    spans += [(amount.start, amount.end) for amount in amounts]
    for amount in amounts:
        found = [p.search(text[: amount.start]) for p in (BOUND, APPROXIMATE)]
        spans += [match.span() for match in found if match]
    spans += [(period.start, period.end) for period in sentence.periods]
    spans += [(place.start, place.end) for place in sentence.places]
    for start, end in spans:
        text = text[:start] + " " * (end - start) + text[end:]
    return PLAIN.sub(" ", text).strip()


def _together(
    found: list[tuple[Amount, Target | None]], i: int, text: str
) -> tuple[int, int, int] | None:
    """For "5 and 6 in A and B respectively": where the amounts start, how many, and which."""
    if not re.search(r"\brespectively\b", text[found[i][0].end :]):
        return None
    first = last = i
    while first and LIST.match(text[found[first - 1][0].end : found[first][0].start]):
        first -= 1
    while last + 1 < len(found) and LIST.match(text[found[last][0].end : found[last + 1][0].start]):
        last += 1
    return found[first][0].start, last - first + 1, i - first


def _qualify(before: str, after: str) -> list[str] | None:
    """Doubts from the words beside an amount, or None if it is no value at all."""
    if (
        CHANGE_BEFORE.search(before)
        or CHANGE_AFTER.search(after)
        or RANGE_BEFORE.search(before)
        or FROM_TO.search(before)
        or (
            re.match(rf"\s*(?:[–—-]|to|and|or)\s*(?:{NUMBER})\s*\D{{0,3}}(?:$|\s)", after)
            and re.search(r"\b(?:between|from)\s+$", before)
        )
        or re.search(r"[±]\s*$", before)
    ):
        return None
    doubts = []
    if BOUND.search(before) or TO.search(before) or BOUND_AFTER.match(after):
        doubts.append("bound")
    if APPROXIMATE.search(before):
        doubts.append("approximate")
    return doubts


def _unmeasured(scope: str, amount: int) -> list[str]:
    """Doubts from words such as "target". An empty one means that it is no measured value."""
    breaks = [match.end() for match in CLAUSE.finditer(scope, 0, amount)]
    found = [match.start() for match in NOT_MEASURED.finditer(scope)]
    if any(start >= max(breaks, default=0) for start in found):
        return [""]
    return ["part_in_sentence"] * bool(found)


def _named(
    sentence: Sentence,
    previous: Sentence | None,
    amount: Amount,
    near: str,
    targets: list[Target],
    whole: str,
) -> tuple[Target, list[str]] | None:
    """The measure that an amount belongs to. "whole" is what a share is a share of."""
    text = sentence.text
    scope = text[: amount.end + len(near)]
    # For each measure the name that is nearest to the amount.
    named: dict[Target, tuple[int, int]] = {}
    known_whole = []
    for target in targets:
        if target.whole and whole:
            if len(whole) not in [match.end() for match in target.whole.finditer(whole)]:
                # "44% of the woodland area": the name says what it is a part of.
                continue
            known_whole.append(target)
        spans = [
            match.span()
            for match in target.named(scope)
            if target.whole or not PART_OF.search(scope[: match.start()])
        ]
        if spans:
            named[target] = min(
                spans,
                key=lambda s: amount.start - s[1] if s[1] <= amount.start else s[0] - amount.end,
            )
    # "Municipal waste generated" also contains "waste generated".
    for target, (start, end) in list(named.items()):
        if any(s <= start and end <= e and e - s > end - start for s, e in named.values()):
            del named[target]
    doubtful = set()
    for target, (start, _) in list(named.items()):
        aside = [m.span() for m in ASIDE.finditer(scope) if not m.start() < amount.start < m.end()]
        others = [m for m in target.others(scope) if not any(s <= m.start() < e for s, e in aside)]
        breaks = [m.end() for m in CLAUSE.finditer(scope, 0, min(start, amount.start))]
        causes = [m.span() for m in CAUSE.finditer(scope)]
        if any(
            m.start() >= max(breaks, default=0) and not any(s <= m.start() < e for s, e in causes)
            for m in others
        ):
            del named[target]
        elif others:
            doubtful.add(target)
    if named:
        best = min(named, key=lambda t: abs(amount.start - named[t][1]))
        return best, ["several_measures"] * (len(named) > 1) + ["part_in_sentence"] * (
            best in doubtful
        )
    if previous is None or not (known_whole or SAME.match(text)):
        return None
    earlier = [
        target
        for target in (known_whole or [t for t in targets if not t.whole])
        if target.named(previous.text)
        and not target.is_other(previous.text)
        and not target.is_other(scope)
    ]
    return (earlier[0], ["measure_from_context"]) if len(earlier) == 1 else None


def _nearest[T: (Period, Place)](
    items: list[T],
    text: str,
    amount: Amount,
    begin: int,
    stop: int,
    together: tuple[int, int, int] | None,
) -> tuple[T | None, bool]:
    """The period or the place that an amount belongs to, and whether that is a guess."""
    if together and len(items) > 1:
        start, count, index = together
        before = [item for item in items if item.end <= start][-count:]
        after = [item for item in items if item.start >= amount.end][:count]
        for list_ in (before, after):
            if len(list_) == count > 1:
                return list_[index], True
    # "In Kenya and Uganda" and "in 2020 and 2021": the amount may be about both.
    listed = {
        id(item)
        for one, other in itertools.pairwise(items)
        if LISTED.fullmatch(text, one.end, other.start)
        for item in (one, other)
    }
    # In "4 ha in 2010 and 5 ha in 2020", 2010 belongs to the first amount.
    taken = {
        id(item)
        for item in items
        if 0 < begin <= item.start < amount.start and DIRECT.match(text[begin : item.start])
    }
    free = [item for item in items if begin <= item.start < amount.start and id(item) not in taken]
    # "8.8% in 2021"
    for item in items:
        between = text[amount.end : item.start]
        if text[item.end : item.end + 1] == ":" or re.search(r"\b(?:and|or|but)\b", between):
            # "500 ha (2019: 400 ha)", "5 t in Kenya and in Uganda 3 t": it begins something else.
            continue
        if amount.end <= item.start < stop and (
            DIRECT.match(between) or IN_BRACKETS.match(between)
        ):
            # "In 2020, it was 5 ha in 2010" is not understood.
            other = any(one.text != item.text for one in free)
            return item, other or id(item) in listed
    earlier = [item for item in items if item.end <= amount.start]
    if earlier:
        last = earlier[-1]
        close = last.start >= begin and not re.search(r"[,;:]", text[last.end : amount.start])
        # What stands before the amount in front of this one belongs to that.
        near = {item.text for item in free}
        is_guess = len(near) > 1 or (len({item.text for item in earlier}) > 1 and not close)
        return last, is_guess or id(last) in listed
    # A period after the next amount belongs to that one, if there is a choice.
    later = [item for item in items if item.start >= amount.end]
    return (later[0], True) if later else (None, False)


def _bare(
    sentence: Sentence, amounts: list[Amount], vocabulary: Vocabulary
) -> list[tuple[Amount, Target | None]]:
    """Numbers without a unit, for measures that have none: "a pH of 7.2"."""
    found: list[tuple[Amount, Target | None]] = []
    text = sentence.text
    taken = [(a.start, a.end) for a in amounts] + [(p.start, p.end) for p in sentence.periods]
    for target in vocabulary.fitting(None):
        for name in target.named(text):
            after = re.compile(rf"{LINK}(?P<n>{NUMBER})(?![\d^%\w]|\.\d|\s*[–-]\s*\d)").match(
                text, name.end()
            )
            before = re.search(rf"(?<![\w.,^–-])(?P<n>{NUMBER})\s+$", text[: name.start()])
            for match in (after, before):
                if match is None:
                    continue
                start, end = match.span("n")
                if any(s < end and start < e for s, e in taken):
                    continue
                taken.append((start, end))
                value = Decimal(to_decimal(match["n"]))
                found.append((Amount(match["n"], start, end, value, None, None), target))
    return found
