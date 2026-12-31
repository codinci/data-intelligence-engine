"""Finding figures: mostly about the numbers that must not be taken for one."""

import itertools
import time
from dataclasses import replace
from datetime import date
from decimal import Decimal
from string import ascii_lowercase

import pytest

from nuruiq_engine.domains import packs
from nuruiq_engine.finder import DOUBTS, Context
from nuruiq_engine.observations import Finder
from nuruiq_engine.prose import QUALIFIER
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
        (
            "Forest area in Kenya fell by 500 ha to 4,500 ha in 2020.",
            ("area", "4500", "2020", "KE"),
        ),
        (
            "In 2020, the annual rainfall of Kenya was estimated to be 700 mm (Table 3).",
            ("total", "700", "2020", "KE"),
        ),
        ("In 2020 Nepal had a mean pH of 7.2.", ("ph", "7.2", "2020", "NP")),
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
        "Forest area in Kenya fell 500 ha in 2020.",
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
    assert all(o.is_certain for o in found)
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


@pytest.mark.parametrize(
    "text",
    [
        "In 2020, forest area in Kenya was 500 ha (target).",
        "In 2020, the forest area of Kenya was not 500 ha.",
        "Forest area in Kenya and Uganda was 500 ha in 2020.",
        "The annual rainfall in Kenya was 800 mm in 2020 and 2021 combined.",
        "The annual rainfall in Kenya was 800 mm in 2020 and 2021.",
        "In 2020 the forest area of Kenya was 500 ha, according to our model.",
        "In 2020, forest area in Kenya was 500 ha and 300 ha.",
        "In 2020 the forest area of Kenya was reported in 2021 as 500 ha.",
        "In 2090 the forest area of Kenya was 500 ha.",
        "In 2020, annual rainfall in Kenya was 800 mm or below.",
        "In 2020, annual rainfall in Kenya was 800 mm (or more).",
        "In 2020, annual rainfall in Kenya was 800 mm at most.",
        "In 2020, annual rainfall in Kenya was above the average of 800 mm.",
        "The forest area of Kenya is to be 500 ha in 2020.",
        "Up to 2020, forest area in Kenya was 500 ha.",
        "Was the forest area of Kenya 500 ha in 2020?",
        "Between 2010 and 2020, forest area in Kenya rose to 500 ha.",
    ],
)
def test_with_a_word_that_is_not_understood_nothing_is_certain(text):
    assert not any(found.is_certain for found in read(text))


def test_figures_of_two_places_in_a_sentence():
    found = read(
        "In 2020, waste generated in Kenya was 5 million tonnes and in Uganda 3 million tonnes."
    )
    assert [short(o) for o in found] == [
        ("total", "5000000", "2020", "KE"),
        ("total", "3000000", "2020", "UG"),
    ]


def test_an_amount_beside_another_may_share_its_year():
    found = read("Forest area in Kenya was 500 ha in 2010, 600 ha and 700 ha in 2020.")
    assert not any(o.is_certain for o in found if o.value != 500)


def test_nothing_is_measured_after_the_publication():
    section = ExtractedSection(0, "In 2020 the forest area of Kenya was 500 ha.", page=1)
    finder = Finder(packs()["environment"], Context(None, "en", published=date(2018, 5, 1)))
    (found,) = finder.read(section)
    assert found.doubts == ["in_future"]


def test_a_part_after_the_whole_is_left_out():
    found = read("In 2020, forest area in Kenya was 500 ha, including 100 ha of plantations.")
    assert [o.value for o in found] == [500]


def test_a_year_before_a_colon_belongs_to_what_follows():
    first, second = read("In 2020, forest area in Kenya was 500 ha (2019: 400 ha).")
    assert (short(first)[2], short(second)[2]) == ("2020", "2019")


def test_the_quote_of_a_long_sentence_has_the_figure():
    text = "In 2020, " + "the report stated that " * 24 + "forest area in Kenya was 500 ha."
    (found,) = read(text)
    assert found.quote.endswith("forest area in Kenya was 500 ha.")
    assert len(found.quote) <= 500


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


def test_an_empty_cell_does_not_move_the_others():
    page = """
Table 1: Forest area (ha)
Country         2010      2020      2021
Kenya            500       600
Uganda                     700       800
"""
    assert [short(o) for o in read(page)] == [
        ("area", "500", "2010", "KE"),
        ("area", "600", "2020", "KE"),
        ("area", "700", "2020", "UG"),
        ("area", "800", "2021", "UG"),
    ]


def test_columns_without_a_header_are_not_certain():
    page = "Table 1: Forest area (ha), 2020\n\nKenya     500    600\nUganda    700    800\n"
    assert not any(o.is_certain for o in read(page))


def test_units_that_differ_are_not_certain():
    content = "Country,Forest area (ha),Year,Unit\nKenya,5,2020,thousand ha\nUganda,7,2020,Mha\n"
    assert not any(o.is_certain for o in read(content, row_start=1, row_end=3))


def test_a_title_can_name_its_source():
    found = read(PAGE.replace("Forest area by country", "Forest area by country (NFI, 2022)"))
    assert all(o.is_certain for o in found)


@pytest.mark.parametrize("title", ["Projected forest area (ha)", "Forest area (ha) in thousands"])
def test_with_a_title_that_is_not_understood_nothing_is_certain(title):
    found = read(
        f"{title},,\nCountry,2010,2020\nKenya,500,600\nUganda,700,800\n", row_start=1, row_end=4
    )
    assert len(found) == 4
    assert not any(o.is_certain for o in found)


def table(first, *rows):
    content = "\n".join([first, *rows]) + "\n"
    return read(content, row_start=1, row_end=1 + len(rows))


@pytest.mark.parametrize(
    ("header", "cell", "doubt"),
    [
        ("Notes", "Projected", "note_not_understood"),
        ("Remarks", "from 2018", "note_not_understood"),
        ("Scenario", "High", "note_not_understood"),
        ("Projected", "x", "note_not_understood"),
        ("Projected", "1", "note_not_understood"),
        ("Scenario", "4.5", "note_not_understood"),
        ("Scenario code", "RCP4.5", "note_not_understood"),
        ("Status code", "P", "note_not_understood"),
        ("Code", "BAU", "note_not_understood"),
        ("Imputed", "1", "note_not_understood"),
        ("Projected", "1.0", "note_not_understood"),
        ("Multiplier", "1000.0", "note_not_understood"),
        ("Scale factor", "0.4047", "note_not_understood"),
        ("Exponent", "0.001", "note_not_understood"),
        ("ISO2", "NA", "several_places"),
        ("Series Code", "AG.LND.FRST.K2", None),
        ("Country code", "UG", "several_places"),
        ("Country code", "KE", None),
        ("Minimum", "400", None),
        ("Projected area 2030 (ha)", "5", None),
        ("Source", "Forecast by the ministry", "note_not_understood"),
        ("Year", "2019", "several_periods"),
        ("Region", "Highlands", "several_places"),
        ("Partner", "Uganda", "several_places"),
        ("Month", "5", "label_not_understood"),
        ("Quarter", "Q1", "label_not_understood"),
        ("Unit", "km2", "label_not_understood"),
        ("Notes", "Revised", None),
        ("Notes", "", None),
        ("Source", "FAO 2020", None),
        ("Population", "53000000", "note_not_understood"),
        ("Plot", "14", "note_not_understood"),
        ("Plot ID", "14", "note_not_understood"),
        ("Percentile", "90", "note_not_understood"),
        ("Canopy threshold", "30", "note_not_understood"),
        ("Projected scenario", "X", "note_not_understood"),
        ("Modelled", "x", "note_not_understood"),
        ("Depth", "5-10", "note_not_understood"),
        ("Code", "P", "note_not_understood"),
        ("Country code", "404", "note_not_understood"),
        ("Site", "63-740", "several_places"),
        ("Refers to 2019", "x", "note_not_understood"),
        ("Unit per capita", "ha", "note_not_understood"),
        ("Item", "Forest area", None),
        ("Projection year", "2030", "note_not_understood"),
        ("Year of projection", "2030", "note_not_understood"),
        ("Target year", "2030", "note_not_understood"),
        ("Station", "63740", "several_places"),
        ("Station code", "63740", "several_places"),
        ("Station ID", "63740", "several_places"),
        ("Station no.", "2020", "several_places"),
        ("County code", "12", "several_places"),
        ("District code", "CO", "several_places"),
        ("Source", '"World Bank, World Development Indicators (2021)"', None),
        ("Source", "https://data.example.org/forest?id=1", None),
        ("Source", '"FAO, values in thousands"', "note_not_understood"),
        ("Rank", "3", None),
    ],
)
def test_the_other_cells_of_a_row_count_too(header, cell, doubt):
    found = table(f"Country,Year,Forest area (ha),{header}", f"Kenya,2020,500,{cell}")
    assert [(o.value, o.period_text) for o in found if o.unit == "ha"] == [(500, "2020")]
    assert doubt in found[0].doubts if doubt else not found[0].doubts
    assert found[0].is_certain == (doubt is None)


@pytest.mark.parametrize("header", ["Fiscal year", "Published", "Year*"])
def test_a_year_of_something_else_is_not_certain(header):
    found = table(f"Country,{header},Forest area (ha)", "Kenya,2020,500", "Uganda,2020,600")
    assert not any(o.is_certain for o in found)


@pytest.mark.parametrize(
    "title",
    [
        "Forest area (100 ha)",
        "Other forest area (ha)",
        "Forest area (ha)*",
        "Forest area (ha per year)",
        "Forest area ± (ha)",
        "Forest area in Uganda (ha)",
        "Thousands Forest area (ha)",
        "Mha Forest area (ha)",
        "Lake Victoria Basin: forest area (ha)",
        "Forest area (ha) (thousand ha)",
        "Forest area 2012-2015 (ha)",
        "Source: Model A Forest area (ha)",
    ],
)
def test_a_title_with_more_to_say_is_not_certain(title):
    found = table(f"{title},,", "Country,2010,2020", "Kenya,500,600", "Nepal,700,800")
    assert len(found) == 4
    assert not any(o.is_certain for o in found)


def test_a_title_can_have_a_number():
    found = table("Table 3.2: Forest area (ha),,", "Country,2010,2020", "Kenya,500,600")
    assert all(o.is_certain for o in found)


def test_a_row_of_words_is_about_what_follows():
    header = "Country,Year,Forest area (ha)"
    first, second = table(header, "Kenya,2020,500", "Kenya,projected,", "Kenya,2021,600")
    assert (first.is_certain, second.is_certain) == (True, False)
    page = "Country    Year    Forest area (ha)\nKenya      2020    500\nKenya      2021    510\n"
    page += "projected\nNepal      2020    700\nNepal      2021    720\n"
    first, *others = read(page)
    assert first.is_certain
    assert not any(o.is_certain for o in others)


def test_a_cell_without_a_header_is_about_its_row():
    found = table(
        "Country,Year,Forest area (ha)",
        "Kenya,2020,500",
        "Kenya,2021,6",
        "Uganda,2020,700,projected",
        "Nepal,2020,6,1",
    )
    assert [o.is_certain for o in found] == [True, True, False, False]


@pytest.mark.parametrize(
    "note",
    ["Source: FAO. Values in thousands.,,", "Values in thousands,,", "Note: planned,2020,"],
)
def test_a_note_before_a_repeated_header(note):
    header = "Country,Year,Forest area (ha)"
    first, _ = table(header, "Kenya,2020,500", note, header, "Uganda,2020,800")
    assert not first.is_certain


def test_rows_that_contradict_each_other_are_not_certain():
    found = table("Country,Year,Forest area (ha)", "Kenya,2020,500", "Kenya,2020,600")
    assert [o.doubts for o in found] == [["several_values"]] * 2


@pytest.mark.parametrize(
    "note",
    [
        ["Note: 2020 is projected,,"],
        ["Note: Values are in thousands of hectares.,,"],
        ["Note: Values are forecasts.,,", ",,"],
        ["Note:,Values are forecasts.,"],
        ["Note:,2020,Projected"],
        ["Unit: thousand ha,,"],
        ["Source: national forecasts,,"],
        [",,", "All values are planned,,"],
        ["Source: forecast by the ministry,,"],
        ["Source: FAO. Values in thousands.,,"],
        ["Source: FAO. 2020 data refer to 2019.,,"],
        ["Source: FAO. Thousands.,,"],
        ["Source: FAO,Values in thousands,"],
        ["Source: FAO,2020 data refer to 2019,"],
        ["Source: FAO,2020,Projected"],
        ["FAO,Values in thousands,"],
        ["SOURCE: FAO EXCLUDING PLANTATIONS,,"],
        ["Source: FAO (in thousands),,"],
        ["Unit,,", "Unit: thousand ha,,"],
    ],
)
def test_a_note_below_a_table_is_about_all_of_it(note):
    rows = ["Forest area (ha),,", "Country,2010,2020", "Kenya,500,600", "Uganda,700,800"]
    found = table(*rows, *note)
    assert len(found) == 4
    assert not any(o.is_certain for o in found)
    assert all(o.is_certain for o in table(*rows, "Source: FAO 2020,,"))


def test_a_note_far_below_a_table_is_about_all_of_it():
    finder = Finder(packs()["environment"], Context(None, "en"))

    def next_section(ordinal, content, first=None, block=None):
        last = first and first + content.count("\n") - 1
        section = ExtractedSection(ordinal, content, first, last, block_start=block)
        return [o.is_certain for o in finder.read(section)]

    head = "Country,Year,Forest area (ha)\n"
    assert next_section(0, "In 2020 Kenya had a forest area of 5 ha.") == [True]
    assert next_section(1, f"{head}Kenya,2020,500\n", 1) == [True]
    assert next_section(2, "Uganda,2020,600\n", 3) == [True]
    assert finder.doubted_since is None
    assert next_section(3, "Nepal,2020,700\nNote: in thousands,,\n", 4) == [False]
    assert finder.doubted_since == 1
    assert next_section(4, "Ghana,2020,800\n", 6) == [False]

    finder.doubted_since = None
    assert next_section(5, f"{head}Kenya,2020,500\n", 1, block=2) == [True]
    next_section(6, "Source: FAO\n\nValues in thousands.\n\nForest area")
    assert finder.doubted_since == 5
    finder.doubted_since = None
    assert next_section(7, f"{head}Kenya,2020,500\n", 1, block=5) == [True]
    next_section(
        8, "Source: FAO\n\nForests in all countries are projected to grow again.\n\nNote: 5."
    )
    assert finder.doubted_since is None


def test_notes_on_a_page_are_about_the_whole_table():
    page = "Table 1: Forest area (ha)\nCountry   2010   2020\nKenya      500    600\n"
    page += "Uganda     700    800\n\n"
    assert len(read(page)) == 4
    for note in [
        "* Values for 2020 are targets.",
        "Source: FAO. Values for 2020 are projected.",
        "Source: FAO. Figures in thousand ha.",
        "Source: FAO\nUnits: thousand ha",
        "Remarks: 2020 is projected.",
        "2020: projections",
        "(in thousands)",
        "x 1000",
        "\n1. Values in thousands",
        "\n1. Projections for 2020",
        "\n1 Projections for 2020",
        "thousand ha",
        "2020 = projection",
        "Kenya excludes the north",
        "Uganda is a country.",
        "\nShaded cells are projections",
        "Source: FAO\n\nUnits: thousand ha",
        "Source: FAO. Values in thousands.",
        "Source: FAO. 2020 data refer to 2019.",
        "Note: the values for 2020\nare projected.",
    ]:
        assert not any(o.is_certain for o in read(f"{page}{note}\n")), note
    below = "Cells with a grey background are projections of the forest service"
    assert not any(o.is_certain for o in read(f"{page[:-1]}{below}\n"))
    for note in [
        "Source: FAO.",
        "Source: Ministry of the Environment, Kenya",
        "Units: ha",
        "Uganda and Kenya are two countries that share a border and a lake.",
        "\nUganda and Kenya are two countries that share a border and a lake.",
        "\n4.2 Water quality",
        "6",
        "Source: FAO\n\nForests in both of these countries are projected to grow again.",
        "Table 2: Projected rainfall",
    ]:
        assert all(o.is_certain for o in read(f"{page}{note}\n")), note


COLUMNS = "Country    Year    Forest area (ha)"


def doubts_about(text, **source):
    """What makes the figure of Kenya uncertain."""
    found = [o for o in read(text, **source) if o.value == 500]
    assert len(found) == 1
    return None if found[0].is_certain else found[0].doubts


@pytest.mark.parametrize("cell", ["X", "2030.0"])
@pytest.mark.parametrize("header", ["Category", "Projection year"])
def test_a_code_that_nobody_explains(header, cell):
    record = f"Country,Year,Forest area (ha),{header}\nKenya,2020,500,{cell}\n"
    assert doubts_about(record, row_start=1, row_end=2)
    page = f"{COLUMNS}     {header}\nKenya      2020    500                  {cell}\n"
    assert doubts_about(f"{page}Uganda     2021    600\n")


@pytest.mark.parametrize("cell", ["12", "X"])
def test_a_number_that_belongs_to_no_column_of_a_page(cell):
    page = f"{COLUMNS}\nKenya      2020    500                  {cell}\nUganda     2021    600\n"
    assert doubts_about(page)
    assert doubts_about(
        f"Country,Year,Forest area (ha),Category\nKenya,2020,500,{cell}\n", row_start=1, row_end=2
    )


@pytest.mark.parametrize(
    "note",
    [
        "Source: FAO. Values in thousands.",
        "Source: FAO  Values in thousands",
        "FAO, values in thousands",
        "1  Values in thousands",
        "Projected",
    ],
)
def test_a_note_before_a_repeated_header_of_a_page(note):
    text = f"{COLUMNS}\nKenya      2020    500\n{note}\n{COLUMNS}\nUganda     2021    600\n"
    assert doubts_about(text)


def test_harmless_lines_between_the_rows_of_a_page():
    text = f"{COLUMNS}\nKenya      2020    500\n%s\nUganda     2021    600\n"
    assert doubts_about(text % "Source: FAO") is None
    assert doubts_about(text % "Projected") is None


@pytest.mark.parametrize(
    ("text", "source"),
    [
        (
            "Country,Year,Forest area (ha)\nKenya,2020,500\nUganda,2021,600\n"
            "1,Values in thousands,\n",
            {"row_start": 1, "row_end": 4},
        ),
        (
            f"{COLUMNS}\nKenya      2020    500\nUganda     2021    600\n1  Values in thousands\n",
            {},
        ),
        (
            "Country,Year,Forest area (ha)\nKenya,2020,500\nFAO,Values in thousands,\n"
            "Country,Year,Forest area (ha)\nUganda,2021,600\n",
            {"row_start": 1, "row_end": 5},
        ),
    ],
)
def test_a_note_with_its_number_in_another_cell(text, source):
    assert doubts_about(text, **source)


@pytest.mark.parametrize("heading", ["Projected values", "Projected:", "4.2 Targets for 2030"])
def test_a_heading_can_say_that_nothing_was_measured(heading):
    sentence = "Forest area in Kenya was 500 ha in 2020."
    assert doubts_about(f"{heading}\n{sentence}") == ["title_not_understood"]
    assert doubts_about(f"{heading}\n\nKenya\n\n{sentence}") == ["title_not_understood"]
    assert doubts_about(f"Forest area\n{sentence}") is None
    # Not what the page says before it, but the tables after it.
    assert doubts_about(f"{sentence}\n{heading}\n") is None
    page = "The forest service looked at all of the plots again in both years.\n\n"
    page += f"Table 1: Forest area (ha)\n{COLUMNS}\n"
    page += "Kenya      2020    500\nUganda     2021    600\n"
    assert doubts_about(page) is None
    assert doubts_about(f"{heading}\n\n{page}") == ["title_not_understood"]


@pytest.mark.parametrize(
    "statement",
    [
        "The following figures are projections.",
        "All values are in thousands.",
        "The figures refer to 2019.",
        "All figures exclude plantations.",
        "All figures are expressed in '000 ha.",
        "This section gives targets for 2020.",
        "If this goes on, the following would be reached.",
    ],
)
def test_a_sentence_can_be_about_all_figures(statement):
    sentence = "Forest area in Kenya was 500 ha in 2020."
    assert doubts_about(f"{statement}\n{sentence}") == ["title_not_understood"]
    assert doubts_about(f"{sentence}\n{statement}") == ["title_not_understood"]
    for harmless in ("The data were collected by the ministry.", "The data are shown in Table 1."):
        assert doubts_about(f"{harmless}\n{sentence}") is None


def test_a_group_holds_until_the_table_ends():
    rows = ["Kenya,2020,500", "Projected values,,", "2021,,", "Uganda,2021,600", "2022,,"]
    found = table("Country,Year,Forest area (ha)", *rows, "Nepal,2022,700")
    assert [o.is_certain for o in found] == [True, False, False]
    page = f"{COLUMNS}\nKenya      2020    500\nProjected values\nAfrica\nUganda     2021    600\n"
    after = "\n\nForest area in Nepal was 600 ha in 2021."
    assert not any(o.is_certain for o in read(page + after))
    first, _, last = read(page.replace("Projected values\n", "") + after)
    assert first.is_certain
    assert last.is_certain


@pytest.mark.parametrize(
    "row",
    [
        "Values in thousands,,",
        "Values in '000 ha,,",
        "Values in 1 000 ha,,",
        '"Values in 1,000.0 ha",,',
        "Values in 10³ ha,,",
        "Values in 10⁴ ha,,",
        "Values in 1000s,,",
        "Values in 10^3 ha,,",
        '"Scale factor,1000",,',
        '"Units,1,000 ha",,',
        '"Table 2,1000 ha",,',
        "Forest area x1000,,",
        "Forest area x1000ha,,",
        "Forest area x10³ ha,,",
        '"Units for 2020–2021,1000 ha",,',
        '"Units for 2020–2021,1,000 ha",,',
    ],
)
def test_a_scale_holds_for_all_groups_below(row):
    rows = [row, "Kenya,2020,500", "2021,,", "Uganda,2021,600"]
    found = table("Country,Year,Forest area (ha)", *rows)
    assert len(found) == 2
    assert not any(o.is_certain for o in found)


@pytest.mark.parametrize("number", ["1,000,5", "1,000.05", "21000", "5,000", "11,000"])
def test_a_long_number_is_no_scale(number):
    assert QUALIFIER.search(number) is None


@pytest.mark.parametrize(
    "said",
    [
        "All values are in thousands.",
        "All figures are expressed in '000 ha.",
        "The following figures are projections.",
    ],
)
def test_a_text_of_a_word_file_is_about_the_tables_below(said):
    finder = Finder(packs()["environment"], Context(None, "en"))
    caption = "\n\nTable 1: Forest area"
    record = "Country,Year,Forest area (ha)\nKenya,2020,500\n"

    def certain(block, headings, text=None):
        rows = {} if text else {"row_start": 1, "row_end": 2}
        section = ExtractedSection(
            block, text or record, block_start=block, block_end=block, headings=headings, **rows
        )
        return [o.is_certain for o in finder.read(section)]

    assert certain(1, ["Forest area"], "Forests are large." + caption) == []
    assert certain(2, ["Forest area"]) == [True]
    assert certain(3, ["Forest area"], said + caption) == []
    assert certain(4, ["Forest area", "Kenya"]) == [False]
    assert certain(5, ["Kenya"]) == [True]
    # What a part says does not replace what the whole said.
    assert certain(6, ["Forest area", "Uganda"], "The following figures are projections.") == []
    assert certain(7, ["Forest area", "Kenya"], "Table 2: Forest area") == []
    assert certain(8, ["Forest area", "Kenya"]) == [False]


@pytest.mark.parametrize("title", ["Projected forest area", "Forest area ('000 ha)"])
def test_a_text_about_a_table_with_projections(title):
    page = f"Table 1: {title}\nCountry    Year    Forest area (ha)\n"
    page += "Kenya      2020    500\nUganda     2021    600\n"
    text = "Forest area in Uganda was 600 ha in 2021 (Table 1)."
    for whole in (f"{page}\n{text}", f"{text}\n\n{page}"):
        found = read(whole)
        assert len(found) == 3
        assert not any(o.is_certain for o in found)


def test_two_notes_cause_a_doubt_once():
    rows = ["Values in thousands,,", "Kenya,2020,500*", "2021,,", "Uganda,2021,600*"]
    for o in table("Country,Year,Forest area (ha)", *rows, "Note: Projections,,"):
        assert o.doubts.count("note_not_understood") == 1


def test_blank_records_between_a_note_and_a_header():
    header = "Country,Year,Forest area (ha)"
    rows = ["Kenya,2020,500", "FAO,Values in thousands,", ",,", ",,", ",,", header]
    first, _ = table(header, *rows, "Uganda,2021,600")
    assert not first.is_certain


def test_a_heading_of_a_word_file_can_say_that_nothing_was_measured():
    section = ExtractedSection(
        0, "Forest area in Kenya was 500 ha in 2020.", block_start=1, block_end=1
    )
    for headings, is_certain in ((["Forests", "Kenya"], True), (["Projections", "Kenya"], False)):
        finder = Finder(packs()["environment"], Context(None, "en"))
        (found,) = finder.read(replace(section, headings=headings))
        assert found.is_certain == is_certain


@pytest.mark.parametrize("header", ["Country   2021   2022", "Country   2021   Target"])
def test_a_header_between_the_rows_of_a_page(header):
    page = "Table 1: Forest area (ha)\nCountry   2019   2020\nKenya      500    600\n"
    page += f"Nepal      501    601\n{header}\nUganda     700    800\nChina      701    801\n"
    found = [o for o in read(page) if o.is_certain]
    assert [short(o)[2:] for o in found] == [
        ("2019", "KE"),
        ("2020", "KE"),
        ("2019", "NP"),
        ("2020", "NP"),
    ]


@pytest.mark.parametrize("beside", ["(projected)", "                 Targets"])
def test_words_beside_the_header_of_a_page(beside):
    page = f"Table 1: Forest area (ha)\nCountry   2019   2020  {beside}\nKenya      500    600\n"
    found = read(page + "Nepal      501    601\n")
    assert len(found) == 4
    assert not any(o.is_certain for o in found)


def test_words_beside_the_numbers_of_a_page():
    page = "Table 1: Forest area (ha)\nCountry   2019   2020\nKenya      500    600   planned\n"
    page += "Nepal      501    601\n"
    found = read(page)
    assert [o.place_code for o in found if o.is_certain] == ["NP", "NP"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Country,2021,Target", [("area", "700", "2021", "UG")]),
        ("Country,2021-22,2022-23", []),
        ("2021,,", []),
    ],
)
def test_a_header_between_the_rows_of_a_file(header, expected):
    rows = ["Country,2019,2020", "Kenya,500,600", header, "Uganda,700,800"]
    found = table("Forest area (ha),,", *rows)
    assert [short(o) for o in found if o.is_certain and o.place_code == "UG"] == expected


def test_values_that_look_like_years():
    found = table("Country,Year,Forest area (ha)", "Kenya,2019,1900", "Kenya,2020,2000")
    assert [(o.value, o.period_text) for o in found] == [(1900, "2019"), (2000, "2020")]
    found = table("Forest area (ha),,", "Country,2019,2020", "Kenya,1900,2000", "Nepal,5,6")
    assert [o.value for o in found if o.is_certain] == [1900, 2000, 5, 6]
    rows = ["Forest area (ha),,", "Country,2019,2020", "Kenya,500,600"]
    found = table(*rows, "Upper Valley,1998,2003", "Nepal,700,800")
    assert [(o.value, o.period_text) for o in found if o.is_certain] == [
        (500, "2019"),
        (600, "2020"),
    ]
    page = "Table 1: Forest area (ha)\nCountry   2019   2020\nKenya     1900   2000\n"
    page += "Nepal        5      6\n"
    assert [o.value for o in read(page) if o.is_certain] == [1900, 2000, 5, 6]


def test_the_quote_of_a_long_row_has_the_figure():
    title = "Forest area " * 50
    header = f"Country,Year,{title}(ha)"
    (found,) = table(f"{title},,", header, "Kenya,2020,583")
    assert found.quote.endswith("| 583")
    assert "Kenya | 2020" in found.quote
    assert len(found.quote) <= 500


def test_a_header_with_two_lines():
    found = read(
        "Forest area (ha),,Forest area target (ha)\n"
        "Country,2010,2020\nKenya,500,600\nUganda,700,800\n",
        row_start=1,
        row_end=4,
    )
    assert [short(o) for o in found if o.is_certain] == [
        ("area", "500", "2010", "KE"),
        ("area", "700", "2010", "UG"),
    ]
    assert not any(o.value in (600, 800) for o in found)


def test_a_line_of_units_belongs_to_the_header():
    found = table("Forest area,,", "Country,2010,2020", "Unit,ha,thousand ha", "Kenya,500,600")
    assert [(*short(o), o.is_certain) for o in found] == [
        ("area", "500", "2010", "KE", True),
        ("area", "600000", "2020", "KE", True),
    ]


def test_a_second_table_below_the_first():
    content = """Country,Year,Forest area (ha)
Kenya,2020,500
Country,Year,Population
Uganda,2020,45000000
Country,Year,Forest area (ha)
Uganda,2020,700
"""
    found = read(content, row_start=1, row_end=6)
    assert [(o.value, o.row) for o in found] == [(500, 2), (700, 6)]
    table = "{},,\nCountry,2010,2020\nKenya,{},{}\n"
    titled = table.format("Forest area (ha)", 500, 600) + table.format("Population", 5, 6)
    assert [o.value for o in read(titled, row_start=1, row_end=6)] == [500, 600]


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


TAIL = "\nCountry,Year,Value\nKenya,2020,500"
WIDE = {
    "columns": ",".join(f"c{i}" for i in range(20_000)) + "\n" + "1\n" * 20_000,
    "labels": "\n".join(
        [
            "Forest area (ha)",
            ",".join(["Country"] * 500 + ["2020"] * 500),
            *[",".join(["Kenya"] * 500 + ["5"] * 500)] * 38,
        ]
    ),
    "years": "Year," * 20_000 + "Value\n" + ("1," * 20_000 + "5\n") * 2,
    "units": "A," * 20_000 + "Value\n" + "Unit\n" * 20_000 + "Kenya,500\n",
    "headers": "Country,2020\n" * 15_000,
    "marks": "Q," * 49_000 + "Value\n" + "X," * 49_000 + "5\n",
    "many units": "Country,"
    + "," * 34_775
    + "Value\nKenya,"
    + ",".join(map(" ".join, itertools.product(["ha", "t", "mm", "kt", "Mt", "Gt"], repeat=5)))
    + ",1" * 27_000
    + "\n",
    "many labels": "Country,"
    + "," * 54_998
    + "Value\nKenya,"
    + ",".join(map("".join, itertools.islice(itertools.product(ascii_lowercase, repeat=3), 17_000)))
    + ",1" * 38_000
    + "\n",
    "long label": "A," + "x" * 90_000 + "," * 90_000 + TAIL,
    "long header": "Source " + "x" * 90_000 + ",Value\n" + "a,1\n" * 25_000,
    "long year": "Year " + "x" * 90_000 + ",Value\n" + "2001,1\n" * 15_000,
    "long scenario": "Scenario " + "x" * 90_000 + ",Value\n" + "a,1\n" * 25_000,
    "long title": "Forest " + "x" * 90_000 + ",\nCountry,Year\n" + "a,1\n" * 25_000,
    "long group": "Country,2020\n" + "x " * 45_000 + ",\n" + "a,1\n" * 25_000,
}


@pytest.mark.parametrize("name", WIDE)
def test_a_wide_table_takes_no_longer_than_its_size(name):
    begin = time.perf_counter()
    read(WIDE[name], "KE", row_start=1, row_end=WIDE[name].count("\n") + 1)
    assert time.perf_counter() - begin < 20


def test_a_wide_page_takes_no_longer_than_its_size():
    begin = time.perf_counter()
    marks = "Country  " + "Q  " * 22_000 + "Value\n"
    read(marks + ("Kenya    " + "X  " * 22_000 + "5\n") * 2)
    years = "        " + "  ".join(["2001"] * 9_999)
    read(f"{years}\n" + ("Kenya     " + "     ".join(["5"] * 9_998) + "\n") * 2, "KE")
    read("pH " + "(" * 60 + "x" * 60, "KE")
    read("Table 1\n\n" + ("9" * 4_500 + "  Kenya  5  6\n") * 2, "KE")
    assert time.perf_counter() - begin < 20


@pytest.mark.parametrize(
    "unit",
    [
        "forest area of ",
        "5 ha ",
        "A. ",
        "A,\n",
        "Note: 5\n",
        "(1",
        "5 5 5\n",
        "Year  2001\nKenya  5\n",
        "excluding ",
        "^1",
        " ",
        "((pH (",
    ],
)
@pytest.mark.parametrize("source", [{"page": 1}, {"row_start": 1, "row_end": 1}])
def test_a_long_section_takes_no_longer_than_its_size(unit, source):
    content = unit * (SECTION_CHARACTERS // len(unit))
    begin = time.perf_counter()
    read(content, "KE", **source)
    assert time.perf_counter() - begin < 20
