"""Finding figures: mostly about the numbers that must not be taken for one."""

import time
from datetime import date
from decimal import Decimal

import pytest

from nuruiq_engine.domains import packs
from nuruiq_engine.finder import DOUBTS, Context
from nuruiq_engine.observations import Finder
from nuruiq_engine.sections import SECTION_CHARACTERS, ExtractedSection


def read(content, country=None, language="en", doubtful=False, **source):
    finder = Finder(packs()["environment"], Context(country, language, doubtful))
    return list(finder.read(ExtractedSection(0, content, **(source or {"page": 1}))))


def short(observation):
    """What a figure says, without the surroundings."""
    years = observation.period_start and str(observation.period_start.year)
    return (observation.measure_key, str(observation.value), years, observation.place_code)


# --- Sentences ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "In 2022, the forest area of Ireland was 808,848 ha.",
            ("area", "808848", "2022", "IE"),
        ),
        (
            "Forest cover in Kenya was 8.8% of the land area in 2021.",
            ("share", "8.8", "2021", "KE"),
        ),
        (
            "Greenhouse gas emissions in Ireland were 53.75 Mt CO2eq in 2024.",
            ("greenhouse_gases", "53750000", "2024", "IE"),
        ),
        (
            "The annual rainfall in Ethiopia was 1,493.03 mm in 2018.",
            ("total", "1493.03", "2018", "ET"),
        ),
        ("In 2020 the water in Nepal had a pH of 7.2.", ("ph", "7.2", "2020", "NP")),
    ],
)
def test_figures_in_sentences(text, expected):
    (found,) = read(text)
    assert (*short(found)[:1], Decimal(short(found)[1]), *short(found)[2:]) == (
        expected[0],
        Decimal(expected[1]),
        *expected[2:],
    )
    assert found.is_certain, found.doubts


@pytest.mark.parametrize(
    "text",
    [
        # Changes
        "Forest area in Kenya fell by 5,000 ha in 2020.",
        "In 2020 forest area in Kenya saw a decrease of 5,000 ha.",
        "In 2020 forest cover in Kenya was 3% higher.",
        # Parts, and other things
        "The forest area in Kenya that is privately owned was 5,000 ha in 2020.",
        "In 2020, household waste generated in Kenya was 5,000 tonnes.",
        "Greenhouse gas emissions from agriculture in Ireland were 20 Mt CO2eq in 2020.",
        "In 2020 greenhouse gas emissions per capita in Ireland were 11 t CO2eq.",
        # Not measured
        "The target for forest cover in Kenya is 30% of the land area in 2032.",
        "Forest area in Kenya could reach 5 million ha in 2030.",
        "The annual rainfall in Kenya ranged between 300 mm and 900 mm in 2020.",
        # Only a rate, a bound or a part of a number
        "In 2020 the waste generated in Kenya was 5 t/ha.",
        "In 2020 the forest area of Kenya was 5 000 ha.",
        # The unit of something else
        "In 2020 the forest area in Kenya had 5,000 visitors.",
        # No measure at all
        "In 2020 Kenya had 5,000 ha.",
    ],
)
def test_other_numbers_are_no_figures(text):
    assert read(text) == []


@pytest.mark.parametrize(
    ("text", "country", "doubt"),
    [
        ("Forest area in Kenya was 5,000,000 ha.", None, "period_missing"),
        ("In 2020 the forest area was 5,000,000 ha.", None, "place_missing"),
        ("In 2020 the forest area was 5,000,000 ha.", "KE", "place_from_document"),
        ("In 2020 the forest area of Bungo District was 5,000 ha.", "UG", "place_unknown"),
        ("In 2020 the forest area of Kenya was more than 5,000,000 ha.", None, "bound"),
        ("In 2020 the forest area of Kenya was about 5,000,000 ha.", None, "approximate"),
        ("In 2019/20 the forest area of Kenya was 5,000,000 ha.", None, "split_year"),
        ("In 2020 the forest cover of Kenya was 120% of the land area.", None, "out_of_range"),
    ],
)
def test_doubts_are_named(text, country, doubt):
    (found,) = read(text, country)
    assert found.doubts == [doubt]
    assert found.confidence == pytest.approx(0.95 * (1 - DOUBTS[doubt]), abs=0.01)


def test_an_unknown_place_is_not_its_country():
    (found,) = read("In 2020 the forest area of Bungo District was 5,000 ha.", "UG")
    assert (found.place_text, found.place_code) == ("Bungo District", None)
    assert not found.is_certain


def test_a_missing_period_stays_missing():
    (found,) = read("Forest area in Kenya was 5,000,000 ha.")
    assert found.period_text is found.period_start is found.period_end is None
    assert not found.is_certain


def test_several_figures_in_a_sentence():
    found = read("Forest area in Kenya was 4,000,000 ha in 2010 and 5,000,000 ha in 2020.")
    assert [short(o) for o in found] == [
        ("area", "4000000", "2010", "KE"),
        ("area", "5000000", "2020", "KE"),
    ]


def test_a_figure_keeps_its_source():
    content = "Introduction.\n\nIn 2022, the forest area of\nIreland was 808,848 ha. It grew.\n"
    (found,) = read(content)
    assert found.raw_text == "808,848 ha"
    assert content[found.position :].startswith("808,848 ha")
    assert found.quote == "In 2022, the forest area of Ireland was 808,848 ha."
    assert (found.period_text, found.place_text, found.method) == ("2022", "Ireland", "text")
    assert (found.period_start, found.period_end) == (date(2022, 1, 1), date(2023, 1, 1))


def test_conflicting_figures_are_both_kept():
    found = read(
        "In 2020 the forest area of Kenya was 5,000,000 ha."
        " In 2020 the forest area of Kenya was 3,500,000 ha."
    )
    assert [o.value for o in found] == [Decimal(5_000_000), Decimal(3_500_000)]


def test_nothing_in_a_doubtful_text_is_certain():
    (found,) = read("In 2022, the forest area of Ireland was 808,848 ha.", doubtful=True)
    assert found.doubts == ["doubtful_text"]
    assert not found.is_certain


def test_sentences_in_other_languages_are_not_read():
    assert read("In 2022, the forest area of Ireland was 808,848 ha.", language="fr") == []


# --- Tables ------------------------------------------------------------------

PAGE = """
Table 3: Forest area by country (thousand ha)

Country              2010       2020
Kenya               4,000      5,000
Uganda              2,753      2,338
Ethiopia              ...     17,069
"""


def test_a_table_on_a_page():
    found = read(PAGE)
    assert [short(o) for o in found] == [
        ("area", "4000000", "2010", "KE"),
        ("area", "5000000", "2020", "KE"),
        ("area", "2753000", "2010", "UG"),
        ("area", "2338000", "2020", "UG"),
        # "..." is a missing value, so there is none for 2010.
        ("area", "17069000", "2020", "ET"),
    ]
    assert all(o.is_certain and o.method == "table" for o in found)
    assert PAGE[found[1].position :].startswith("5,000")
    assert found[0].raw_text == "4,000 thousand ha"


CSV = """Country,Year,Forest area (ha),Population
Kenya,2020,5000000,53000000
Uganda,2020,2338000,45000000
"""


def test_a_table_in_a_file():
    found = read(CSV, row_start=1, row_end=3)
    assert [(*short(o), o.row, o.position) for o in found] == [
        ("area", "5000000", "2020", "KE", 2, 3),
        ("area", "2338000", "2020", "UG", 3, 3),
    ]


def test_a_long_table_keeps_its_header_in_the_next_section():
    finder = Finder(packs()["environment"], Context(None, "en"))
    first = ExtractedSection(0, CSV, row_start=1, row_end=3)
    second = ExtractedSection(1, "Ethiopia,2020,17069000,1\n", row_start=4, row_end=4)
    assert len(list(finder.read(first))) == 2
    (found,) = finder.read(second)
    assert (*short(found), found.row) == ("area", "17069000", "2020", "ET", 4)


def test_another_table_does_not_get_the_header_of_the_last():
    finder = Finder(packs()["environment"], Context(None, "en"))
    list(finder.read(ExtractedSection(0, CSV, row_start=1, row_end=3, block_start=1, block_end=1)))
    other = ExtractedSection(
        1, "Ethiopia,2020,17069000,1\n", row_start=1, row_end=1, block_start=2, block_end=2
    )
    assert list(finder.read(other)) == []


@pytest.mark.parametrize(
    "content",
    [
        # A part of the measure, in the label of the row or of the column
        "Kind,Forest area in Kenya in 2020 (ha)\nConifers,500\nBroadleaves,600\n",
        "Country,Year,Forest area lost (ha)\nKenya,2020,500\nUganda,2020,600\n",
        # Statistics and limits
        "Country,Year,Forest area minimum (ha)\nKenya,2020,500\nUganda,2020,600\n",
        "Station,Year,PM2.5 standard deviation (µg/m³)\nKenya,2020,5\nUganda,2020,6\n",
        # Missing values
        "Country,Year,Forest area (ha)\nKenya,2020,..\nUganda,2020,n/a\nEthiopia,2020,\n",
        "Country,Year,Forest area (ha)\nKenya,2020,<5\nUganda,2020,5-7\n",
    ],
)
def test_other_numbers_in_tables_are_no_figures(content):
    assert read(content, row_start=1, row_end=content.count("\n")) == []


def test_a_note_mark_is_no_digit():
    content = "Country,Year,Forest area (ha)\nKenya,2020,2544¹⁴\nUganda,2020,600\n"
    found = read(content, row_start=1, row_end=3)
    assert found[0].value == 2544
    assert "marked_value" in found[0].doubts


def test_tables_are_read_in_other_languages_with_a_doubt():
    content = 'Country,Year,Forest area (ha)\nKenya,2020,"1,234"\nUganda,2020,600\n'
    first, second = read(content, language="de", row_start=1, row_end=3)
    assert "decimal_comma" in first.doubts
    assert "decimal_comma" not in second.doubts


# --- Hostile text ------------------------------------------------------------


@pytest.mark.parametrize(
    "unit",
    [
        "forest area of ",
        "5 ha ",
        "A,\n",
        "(1",
        "5 5 5\n",
        "Year  2001\nKenya  5\n",
        "excluding ",
        "^1",
        " ",
    ],
)
@pytest.mark.parametrize("source", [{"page": 1}, {"row_start": 1, "row_end": 1}])
def test_a_long_section_takes_no_longer_than_its_size(unit, source):
    content = unit * (SECTION_CHARACTERS // len(unit))
    begin = time.perf_counter()
    read(content, "KE", **source)
    assert time.perf_counter() - begin < 20
