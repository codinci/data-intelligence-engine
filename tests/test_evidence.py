"""What a number in an answer needs in the document."""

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
        # A heading that holds for the whole table.
        ("Wales 12.1 | Recycled (%)", "12.1%"),
        ("Wales 12.1 | Million tonnes", "12.1 million tonnes"),
        ("It covers 178 Mha [6], and more.", "178 Mha"),
        ("The level of PM2.5 was 95.", "PM2.5 was 95"),
        ("One of the two", "one"),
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
    ],
)
def test_another_number(evidence, text):
    assert not supports(evidence, text)


def test_words():
    assert words("Long- term PM₂.₅: 808,848 ha") == ["longterm", "pm2", "5", "808848", "ha"]
