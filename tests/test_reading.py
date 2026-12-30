from datetime import date
from decimal import Decimal

import pytest

from nuruiq_engine.domains import packs
from nuruiq_engine.reading import Folded, Units, find_periods, fold, read_cell


@pytest.fixture(scope="module")
def units():
    return Units(packs()["environment"])


@pytest.mark.parametrize(
    ("text", "value", "base"),
    [
        ("3.29 million hectares", "3290000", "ha"),
        ("12 km²", "1200", "ha"),
        ("373 million tonnes carbon dioxide equivalent", "373000000", "t CO₂e"),
        ("53.93 Mt CO₂eq", "53930000", "t CO₂e"),
        ("53.93 MtCO2e", "53930000", "t CO₂e"),
        ("384,900 kt", "384900000", "t"),
        ("12 per cent", "12", "%"),
        ("7.5 ± 0.2 µg/m³", "7.5", "µg/m³"),
        ("7.5 μg m⁻³", "7.5", "µg/m³"),
        ("0.02 mg/m³", "20", "µg/m³"),
        ("153.0 TWh", "153000", "GWh"),
        ("292 million short tons", "264897944.08", "t"),
        ("1,493.03mm", "1493.03", "mm"),
    ],
)
def test_amounts_are_converted_exactly(units, text, value, base):
    (amount,) = units.amounts(fold(text))
    assert (amount.value, amount.base) == (Decimal(value), base)


@pytest.mark.parametrize(
    "text",
    [
        "5 tons",  # Which ton?
        "5 t/ha",
        "5 mt",
        "CO₂ 5",
        "$5 million",
        "2010-15 ha",
        "10³ ha",  # Not 103.
        "1\N{REPLACEMENT CHARACTER}5 ha",  # A sign that could not be read.
        "1.2.3 ha",
    ],
)
def test_what_is_not_certain_is_no_amount(units, text):
    assert units.amounts(fold(text)) == []


def test_a_ton_is_known_in_a_document_about_the_united_states():
    pack = packs()["environment"]
    (amount,) = Units(pack, "US").amounts("5 tons")
    assert amount.value == Decimal("4.5359237")
    assert Units(pack, "GB").amounts("5 tons") == []


@pytest.mark.parametrize(
    ("text", "first", "until"),
    [
        ("in 2022", date(2022, 1, 1), date(2023, 1, 1)),
        ("from 1990 to 2024", date(1990, 1, 1), date(2025, 1, 1)),
        ("1990–2024", date(1990, 1, 1), date(2025, 1, 1)),
        ("2015-20", date(2015, 1, 1), date(2021, 1, 1)),
        ("between 2010 and 2015", date(2010, 1, 1), date(2016, 1, 1)),
        ("31 March 2025", date(2025, 3, 31), date(2025, 4, 1)),
        ("December 2023", date(2023, 12, 1), date(2024, 1, 1)),
        ("year ending March 2024", date(2023, 4, 1), date(2024, 4, 1)),
        ("2019/20", date(2019, 1, 1), date(2021, 1, 1)),
    ],
)
def test_periods(text, first, until):
    (period,) = find_periods(text)
    assert (period.first, period.until, period.split) == (first, until, "/" in text)


@pytest.mark.parametrize(
    "text", ["2,022", "$2022", "2022%", "12022", "2010/18", "2020-2010", "31 February 2020"]
)
def test_other_numbers_are_no_periods(text):
    assert [p.text for p in find_periods(text)] in ([], ["2020"])
    assert text.startswith("31") or not find_periods(text)


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("1,234.5", ("1234.5", False, False)),
        ("1 234", ("1234", False, False)),
        ("-5", ("-5", False, False)),
        ("12.5%", ("12.5", True, False)),
        ("43 ± 19", ("43", False, False)),
        ("2,544¹⁴", ("2544", False, True)),
        ("12*", ("12", False, True)),
    ],
)
def test_a_cell_with_one_number(cell, expected):
    value, percent, note = read_cell(fold(cell))
    assert (str(value), percent, note) == expected


@pytest.mark.parametrize("cell", ["", "..", "n/a", "-", "<5", "5-7", "5 or 6", "1,2", "Total 5"])
def test_a_missing_value_stays_missing(cell):
    assert read_cell(fold(cell)) is None


def test_folded_text_knows_where_it_was():
    original = "Prov-\n  ince: 5 μg/m³"
    folded = Folded(original)
    assert folded.text == "Province: 5 μg/m3"
    at = folded.text.index("5")
    assert original[slice(*folded.span(at, len(folded.text)))] == "5 μg/m³"
