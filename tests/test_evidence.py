"""What a number in an answer needs in the document."""

import json
import re
from pathlib import Path

import pytest

from nuruiq_engine.evidence import supports, words


@pytest.mark.parametrize(
    ("evidence", "text"),
    [
        ("The area was 808,848 ha.", "808848 ha"),
        ("The area was 808 848 ha.", "808,848 ha"),
        ("Net change was −5%.", "It was -5 per cent."),
        ("The change was .5%.", "0.5%"),
        ("It rose from 5.0 to 5.3 Mt.", "It was 5.3 Mt."),
        ("It rose from 5 to 10%.", "It was 5%."),
        ("It rose from 136.8 TWh in 2023 to 143.7 TWh in 2024.", "143.7 TWh in 2024"),
        ("It rose from 65.7% in 2022-23 to 66.6% in 2023-24.", "66.6% in 2023-24"),
        ("The rate was 5 to 10%.", "Between 5% and 10%"),
        ("The rate was 5–10%.", "5 to 10%"),
        ("In the season 2023-24", "2023"),
        ("It cost £5bn.", "5 billion pounds"),
        ("About 30 million trees", "30 million"),
        ("It covers 178 Mha [6], and more.", "178 Mha"),
        ("The level of PM2.5 was 95.", "PM2.5 was 95"),
        ("It fell by $5 million", "by 5 million"),
        ("Net change was -$5 million.", "-$5 million"),
        ("It covers twenty-\n five villages.", "Twenty five villages"),
        ("The cost was USD 12 million.", "USD12 million"),
        ("The CO 2 level was 421 ppm.", "CO2 was at 421 ppm"),
        ("It emits 3 × 10⁶ t.", "3 x 10^6 t"),
        ("It was 95 µg/m³.", "95 μg/m3"),
        ("五 trees", "五"),
        ("Area in 2022: 808,848 ha", "808,848 ha in 2022"),
    ],
)
def test_the_same_number(evidence, text):
    assert supports(evidence, text)


@pytest.mark.parametrize(
    ("evidence", "text"),
    [
        ("Net change was −5%.", "Net change was +5%."),
        ("Net change was 5%.", "Net change was -5%."),
        ("The change was .5%.", "The change was 5%."),
        ("Total count was 1 234.", "Total count was 234."),
        ("There were 5 trees.", "There were 5 million trees."),
        ("There were 5 million trees.", "There were 5 trees."),
        ("There were 5 trees and 3 million bushes.", "There were 5 million trees."),
        ("There were 5 trees.", "There were five hundred trees."),
        ("The area was 123 ha.", "The area was 123%."),
        ("The area was 123 ha, or 4%.", "The area was 123%."),
        ("It rose by 5 percentage points.", "It rose by 5%."),
        ("The concentration of CO2 fell.", "It fell by 2%."),
        ("The level of PM2.5 fell.", "It fell to 5."),
        ("The rate was 5 to 10%.", "The rate was 5%."),
        ("The rate was 5-10%.", "The rate was 10%."),
        ("Between 5 and 10 sites", "5 sites"),
        ("It covers 178 Mha [6].", "6 Mha"),
        ("It was 1,23.", "It was 1.23."),
        ("It was 11.6.", "It was 11."),
        ("It was 5.", "It doubled."),
        # A rate is no count.
        ("The survey recorded 5 cases per million.", "It recorded 5 million cases."),
        ("The change was - 5%.", "The change was 5%."),
        ("The change was minus 5%.", "The change was 5%."),
        ("It was -$5 million.", "It was $5 million."),
        ("It was <5%.", "It was 5%."),
        ("It was 5% ± 2%.", "It was 2%."),
        ("The survey covered several villages.", "It covered twenty-five villages."),
        ("It covered twenty villages and five towns.", "It covered twenty-five villages."),
        ("It covered five hundred villages.", "It covered five villages."),
        ("It covered five villages.", "It covered one village."),
        ("It was three times as high.", "It rose threefold."),
        ("It was 5 million to 10 billion.", "It was 5 million to 10 million."),
        ("It was 5 to 10 million.", "It was 10 million."),
        ("Estimates go from 5 to 10%.", "It was 5%."),
        ("The budget was USD 12 million.", "The budget was USD99 million."),
        ("The budget was USD12 million.", "The budget was USD12 billion."),
        ("It was 5/10.", "It was 5."),
        ("It was 10:30.", "It was 30."),
        ("It was 5 × 10⁶ t.", "It was 106 t."),
        ("It was 5k.", "It was 5."),
        ("It rose 5-fold.", "It rose by 5."),
        ("It rose 5x.", "It rose by 5."),
        ("It was 5 lakh.", "It was 5."),
        ("It was 5 hundred thousand.", "It was 5 thousand."),
        ("It was 5‰.", "It was 5%."),
    ],
)
def test_another_number(evidence, text):
    assert not supports(evidence, text)


def test_words():
    assert words("Long- term PM₂.₅: 808,848 ha") == ["longterm", "pm2", "5", "808848", "ha"]


def test_what_stands_above_a_table_holds_for_its_numbers():
    assert supports("Wales 12.1", "12.1% in 2022", ["Report", "2022", "Recycled (%)"])
    assert supports("Wales 12.1", "12.1 million tonnes", ["Waste (million tonnes)"])
    assert not supports("Wales 12.1", "12.1 million tonnes", ["Waste (%)"])
    assert not supports("Wales 12.1", "12.1 million cases", ["Cases per million"])


QUOTES = [
    statement["quote"]
    for line in Path("evaluation/answers/replies/building-granite4.2-3b.jsonl")
    .read_text(encoding="utf-8")
    .splitlines()
    for statement in json.loads(line)["statements"]
]


@pytest.mark.parametrize("quote", QUOTES)
def test_no_change_of_a_real_number_passes(quote):
    assert supports(quote, quote)
    for found in re.finditer(r"(?<![\w.,\[-])\d+(?:[.,]\d+)*(?! ?(?:million|%|-))", quote):
        number = found.group()
        for other in (f"9{number}", f"{number}7", f"-{number}", f"{number} trillion", f"{number}‰",
                      f"USD{number}", f"{number}/3"):  # fmt: skip
            changed = f"{quote[: found.start()]}{other}{quote[found.end() :]}"
            assert not supports(quote, changed), changed
