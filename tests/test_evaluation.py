"""The published numbers are what the finder does now, and the labels are sound."""

import hashlib
import tomllib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from evaluation.measure import HERE, SETS, Label, labels, report, score

from nuruiq_engine.domains import packs
from nuruiq_engine.finder import Context
from nuruiq_engine.observations import Finder
from nuruiq_engine.sections import ExtractedSection


def test_the_published_results_are_those_of_this_finder():
    published = (HERE / "results.md").read_text(encoding="utf-8")
    for name in SETS:
        table = "\n".join(report(HERE / name))
        assert table in published, f"Run evaluation.measure again:\n{table}"


@pytest.mark.parametrize("name", SETS)
def test_labels_are_about_measures_and_pages_that_exist(name):
    known = {f"{i.key}.{m.key}" for i in packs()["environment"].indicators for m in i.measures}
    documents = tomllib.loads((HERE / name / "documents.toml").read_text(encoding="utf-8"))
    assert all(
        {"title", "author", "url", "licence", "sha256"} <= d.keys() for d in documents.values()
    )
    for label in labels(HERE / name):
        assert label.document in documents
        assert label.measure in known
        assert Path(HERE / name / "pages" / f"{label.document}-p{label.page}.txt").is_file()


def test_the_labels_of_the_third_set_are_as_they_were_before_the_finder_saw_it():
    digest = hashlib.sha256((HERE / "third" / "labels.csv").read_bytes()).hexdigest()
    assert digest == "541366f4662cc04082fdb7ce0c1ed9a2c00337e077b9599ea9ce851f88f5ee42"


def label(value, period="2020", place="KE", note=""):
    return Label("report", 1, "forest_cover.area", Decimal(value), period, place, note)


@pytest.mark.parametrize(
    ("text", "expected", "grades", "missed"),
    [
        ("Forest area in Kenya was 500 ha in 2020.", label(500), ["right"], 0),
        ("Forest area in Kenya was 500 ha in 2020.", label(600), ["wrong"], 1),
        ("Forest area in Kenya was 500 ha in 2020.", label(500, "2021"), ["wrong"], 0),
        ("Forest area in Kenya was 500 ha.", label(500), ["incomplete"], 0),
        ("Forest area in Kenya was 500 ha in 2020.", label(500, place="?Mau"), ["wrong"], 0),
        # What need not be found is not counted, unless it is wrong.
        ("Forest area in Kenya was 500 ha in 2020.", label(500, note="optional"), ["optional"], 0),
        ("Forest area in Kenya was 500 ha.", label(500, note="optional"), ["incomplete"], 0),
        ("Forest area was 5 ha.", label(500, note="optional"), ["wrong"], 0),
        # The second time adds nothing, but it has to be right as well.
        (
            "Forest area in Kenya was 500 ha in 2020. Forest area in Kenya was 500 ha in 2020.",
            label(500),
            ["right", "repeated"],
            0,
        ),
        (
            "Forest area in Kenya was 500 ha in 2020. Forest area in Kenya was 500 ha in 2021.",
            label(500),
            ["right", "wrong"],
            0,
        ),
    ],
)
def test_what_counts_as_right(text, expected, grades, missed):
    finder = Finder(packs()["environment"], Context(None, "en", published=date(2022, 1, 1)))
    found = list(finder.read(ExtractedSection(0, text, page=1)))
    result, rest = score(found, [expected])
    assert result == grades
    assert len(rest) == missed
