import time
from datetime import date
from decimal import Decimal

import pytest

from nuruiq_engine.domains import packs
from nuruiq_engine.folding import Folded, fold
from nuruiq_engine.reading import Units, find_periods, read_cell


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
        ("5 Mt C", "5000000", "t C"),
        ("5 Mt of carbon", "5000000", "t C"),
        ("5 Mt of carbon dioxide", "5000000", "t CO₂"),
        ("5 tonnes of carbon dioxide equivalents", "5", "t CO₂e"),
        ("5 Mt CO₂-equivalents", "5000000", "t CO₂e"),
        ("5 million tonnes CO₂e", "5000000", "t CO₂e"),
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
        "1 000 ha",  # One thousand, or a note and nothing?
        "1\u00a0234 ha",
        "1½ ha",
        "5e+3 ha",
        "3 × 5 ha",
        "− 5 mm",  # Below zero, or after a dash?
        "5 – 7 ha",
        "<5 ha",
        "≥ 5 ha",
        "5 t / ha",
        "5 t per hectare",
        "5 t/yield",
        "5 t ha⁻¹",
        "5 Mg/L",
        "5 µg m³",
        "9" * 41 + " ha",
        "1  234 ha",
        "−  5 mm",
        "<  5 ha",
        "5 –\n 7 ha",
        "1 / 2 ha",
        "3 x 5 ha",
        "5 t CO₂e/ha",
        "5 Mt CO₂ per capita",
        "5 t PER HECTARE",
        "5 t\u2044ha",
        "5 t/yr/ha",
        "5·2 t",
        "0,005 mg/L",
        "5'000 ha",
        "5 mm a day",
        "5 t CO₂e capita⁻¹",
        "5 Mt CO₂ eq. per capita",
        "5 Mt CO₂-equivalent (per person)",
        "1, 234 ha",
        "1,\n234 ha",
        "1  x 5 ha",
        "5 MİLLİON ha",
        "5 t ha⁻¹ yr⁻¹",
    ],
)
def test_what_is_not_certain_is_no_amount(units, text):
    assert units.amounts(fold(text)) == []


def test_an_amount_per_year_is_no_rate(units):
    for text in ("5 t/year", "5 t per year", "5 t yr⁻¹", "5 t / yr", "5 t a⁻¹"):
        assert [a.value for a in units.amounts(fold(text))] == [5]


def test_long_numbers_are_not_rounded(units):
    (amount,) = units.amounts("12345678901234567890123456789 km2")
    assert amount.value == Decimal("1234567890123456789012345678900")
    pack = packs()["environment"].model_copy(deep=True)
    pack.conversions["km²"] = ("ha", Decimal("1.23456789012345678901234567890123456789"))
    assert Units(pack).convert(Decimal(1), "million", "km²") == (
        Decimal("1234567.89012345678901234567890123456789"),
        "ha",
    )


def test_a_scale_is_no_part_of_a_number(units):
    for text in ("2,000 ha", "2 000 ha", "2  000 ha"):
        assert [unit.scale for unit in units.labels(text)] == [None]
    assert [unit.scale for unit in units.labels("('000 ha)")] == ["'000"]
    (unit,) = units.labels(fold("Area (10³ ha)"))
    assert units.convert(Decimal(5), unit.scale, unit.symbol) == (5000, "ha")
    (unit,) = units.labels(fold("Area (1\u202f000 ha)"))
    assert units.convert(Decimal(5), unit.scale, unit.symbol) == (5000, "ha")
    for text in ("t CO₂e/ha", "t CO₂e per ha", "kg per 100 ha", "kg/ha"):
        assert units.labels(fold(text)) == []
    assert [unit.scale for unit in units.labels("(1,000 ha)")] == ["1,000"]


def test_a_pack_without_spellings_finds_nothing():
    pack = packs()["environment"]
    empty = pack.model_copy(update={"units": [u for u in pack.units if not u.spellings]})
    assert Units(empty).amounts("42") == []


def test_a_long_text_takes_no_longer_than_its_size(units):
    begin = time.perf_counter()
    for text in ("5" + " " * 199_998 + "!", "5 " * 100_000, "5 million-" * 20_000):
        units.amounts(text)
        units.labels(text)
    assert time.perf_counter() - begin < 10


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
        ("year ending 15 March 2024", date(2023, 3, 16), date(2024, 3, 16)),
        ("year ended 28 February 2024", date(2023, 3, 1), date(2024, 2, 29)),
        ("2019/20", date(2019, 1, 1), date(2021, 1, 1)),
        ("1999/00", date(1999, 1, 1), date(2001, 1, 1)),
        ("YEAR ENDING ON 15 MARCH 2024", date(2023, 3, 16), date(2024, 3, 16)),
        ("year ending 15  March\n2024", date(2023, 3, 16), date(2024, 3, 16)),
        ("year ending March 15, 2024", date(2023, 3, 16), date(2024, 3, 16)),
        ("March 15th, 2024", date(2024, 3, 15), date(2024, 3, 16)),
        ("YEAR ENDING 15TH MARCH 2024", date(2023, 3, 16), date(2024, 3, 16)),
        ("MARCH 2022", date(2022, 3, 1), date(2022, 4, 1)),
        ("Market 2022", date(2022, 1, 1), date(2023, 1, 1)),
    ],
)
def test_periods(text, first, until):
    (period,) = find_periods(text)
    assert (period.first, period.until, period.split) == (first, until, "/" in text)


@pytest.mark.parametrize(
    "text", ["the financial year 2023", "FY 2023", "2024–25 financial year", "2024–25", "2024-25"]
)
def test_where_a_financial_year_starts_is_not_known(text):
    (period,) = find_periods(text)
    assert period.split


@pytest.mark.parametrize(
    "text",
    [
        "2,022",
        "$2022",
        "2022%",
        "12022",
        "2010/18",
        "2020-2010",
        "31 February 2020",
        "year ended 31 February 2023",
        "2024-03",  # A month
        "2010-12",  # A month, or three years
        "2024–03",
        "Q1 2024",
        "the first three quarters of 2024",
        "the 1990's",
        "January to March 2024",
        "January-March 2024",
        "JANUARY TO MARCH 2024",
        "15-20 March 2024",
        "2024 Q1",
        "2024–q1",
        "March 15–20, 2024",
        "Q1 of 2024",
        "10–12 May 2024",
        "the first half of 2024",
    ],
)
def test_other_numbers_are_no_periods(text):
    assert find_periods(text) == []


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


@pytest.mark.parametrize(
    "cell", ["", "..", "n/a", "-", "<5", "5-7", "5 or 6", "1,2", "Total 5", "0,005", "10³", "−10³"]
)
def test_a_missing_value_stays_missing(cell):
    assert read_cell(fold(cell)) is None


def test_folded_text_knows_where_it_was():
    original = "Prov-\n  ince: 5 μg/m³"
    folded = Folded(original)
    assert folded.text == "Province: 5 μg/m3"
    at = folded.text.index("5")
    assert original[slice(*folded.span(at, len(folded.text)))] == "5 μg/m³"
