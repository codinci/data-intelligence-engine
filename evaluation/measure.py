"""How many figures the finder gets right, against labels that were written by hand.

    python -m evaluation.measure [--details] > evaluation/results.md

A figure is right only if its measure, value, period and place are all right. A label with
an empty period means that the page does not say it, so a finder that names one is wrong.
"""

import csv
import re
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from nuruiq_engine.domains import packs
from nuruiq_engine.finder import Context, Observation
from nuruiq_engine.observations import Finder
from nuruiq_engine.sections import ExtractedSection

HERE = Path(__file__).parent
SETS = ("first", "second", "third")


@dataclass(frozen=True)
class Label:
    document: str
    page: int
    measure: str
    value: Decimal
    # The first and the last year. Nothing if the page does not say it.
    period: str
    # A code, or "?" and words of the name if the place is in no list of ours.
    place: str
    note: str

    @property
    def is_optional(self) -> bool:
        return self.note.startswith("optional")

    @property
    def days(self) -> tuple[date, date] | None:
        if not self.period:
            return None
        first, _, last = self.period.partition("/")
        return date(int(first), 1, 1), date(int(last or first) + 1, 1, 1)


def labels(folder: Path) -> list[Label]:
    with (folder / "labels.csv").open(encoding="utf-8", newline="") as file:
        return [
            Label(
                row["document"],
                int(row["page"]),
                row["measure"],
                Decimal(row["value"]),
                row["period"],
                row["place"],
                row["note"],
            )
            for row in csv.DictReader(file)
        ]


def grade(found: Observation, label: Label) -> str:
    """Whether a figure with the right measure and value also has the right rest."""
    period = found.period_start and (found.period_start, found.period_end)
    period_right = period == label.days
    if label.place.startswith("?"):
        names = label.place[1:].split("|")
        text = found.place_text or ""
        place_right = found.place_code is None and any(name in text for name in names)
    else:
        place_right = found.place_code == label.place
    if period_right and place_right:
        return "right"
    unsaid = found.place_code is None and found.place_text is None
    if (period_right or period is None) and (place_right or unsaid):
        return "incomplete"
    return "wrong"


@dataclass
class Result:
    # Each figure of the finder with its grade: right, incomplete, wrong or repeated.
    found: list[tuple[int, Observation, str]]
    missed: list[Label]
    expected: int

    def count(self, grade: str, accepted: bool | None = None) -> int:
        return sum(1 for _, o, g in self.found if g == grade and accepted in (None, o.is_certain))


def score(found: list[Observation], expected: list[Label]) -> tuple[list[str], list[Label]]:
    """Grade the figures of one page. Returns the grades and the labels that nothing matched."""
    open_, done = list(expected), []
    grades: dict[int, str] = {}
    for wanted in ("right", "incomplete", "wrong"):
        for i, observation in enumerate(found):
            if i in grades:
                continue
            for label in open_:
                if is_same(observation, label) and grade(observation, label) == wanted:
                    open_.remove(label)
                    done.append(label)
                    # A wrong place is a mistake, also where nothing had to be found.
                    is_extra = label.is_optional and wanted == "right"
                    grades[i] = "optional" if is_extra else wanted
                    break
            else:
                # The same figure again on the same page, in a sentence and in a table.
                if any(is_same(observation, o) and grade(observation, o) == "right" for o in done):
                    grades[i] = "repeated"
    missed = [label for label in open_ if not label.is_optional]
    return [grades.get(i, "wrong") for i in range(len(found))], missed


def is_same(found: Observation, label: Label) -> bool:
    key = f"{found.indicator_key}.{found.measure_key}"
    return label.measure == key and label.value == found.value


def measure(folder: Path, document: str, country: str | None, expected: list[Label]) -> Result:
    finder = Finder(packs()["environment"], Context(country=country, language="en"))
    result = Result([], [], sum(not label.is_optional for label in expected))
    for path in sorted((folder / "pages").glob(f"{document}-p*.txt")):
        page = int(re.search(r"-p(\d+)$", path.stem)[1])  # type: ignore[index]
        section = ExtractedSection(ordinal=0, content=path.read_text(encoding="utf-8"), page=page)
        found = list(finder.read(section))
        grades, missed = score(found, [label for label in expected if label.page == page])
        result.found += [(page, o, g) for o, g in zip(found, grades, strict=True)]
        result.missed += missed
    return result


def share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}% ({part}/{whole})" if whole else "–"


def report(folder: Path, details: bool = False) -> Iterator[str]:
    """One set of reports as a table in Markdown."""
    documents = tomllib.loads((folder / "documents.toml").read_text(encoding="utf-8"))
    by_document: dict[str, list[Label]] = defaultdict(list)
    for label in labels(folder):
        by_document[label.document].append(label)
    total: Counter[str] = Counter()
    yield "| Report | Figures | Accepted, right | All, right | Found |"
    yield "|---|---|---|---|---|"
    for name, about in documents.items():
        result = measure(folder, name, about.get("country"), by_document[name])
        numbers = Counter(
            expected=result.expected,
            right=result.count("right"),
            all=sum(result.count(g) for g in ("right", "incomplete", "wrong")),
            accepted_right=result.count("right", True),
            accepted=sum(result.count(g, True) for g in ("right", "incomplete", "wrong")),
        )
        total += numbers
        yield _line(name, numbers)
        if details:
            for page, o, g in result.found:
                if g != "right":
                    yield (
                        f"  {g} p{page} {o.confidence} {o.measure_key} {o.value} | {o.period_text}"
                        f" | {o.place_code}/{o.place_text} | {o.quote[-160:]}"
                    )
            for label in result.missed:
                yield (
                    f"  missed p{label.page} {label.measure} {label.value} {label.period}"
                    f" {label.place}"
                )
    yield _line("All", total)


def main() -> None:
    for name in SETS:
        print(f"## {name.capitalize()} set\n")
        print(*report(HERE / name, "--details" in sys.argv), sep="\n", end="\n\n")


def _line(name: str, n: Counter[str]) -> str:
    cells = (
        str(n["expected"]),
        share(n["accepted_right"], n["accepted"]),
        share(n["right"], n["all"]),
        share(n["right"], n["expected"]),
    )
    return f"| {name} | {' | '.join(cells)} |"


if __name__ == "__main__":
    main()
