import pytest

from nuruiq_engine.places import find_places, from_code, from_name


def found(text, country=None):
    return [(place.text, place.code) for place in find_places(text, country)]


@pytest.mark.parametrize(
    ("text", "places"),
    [
        ("Forest in Kenya and the United Kingdom", [("Kenya", "KE"), ("United Kingdom", "GB")]),
        ("Papua New Guinea", [("Papua New Guinea", "PG")]),
        ("sub-Saharan Africa", [("sub-Saharan Africa", "202")]),
        ("the European\nUnion", [("European Union", "EU")]),
        # Two countries have this name.
        ("Rivers of Congo", [("Congo", None)]),
        # Names with a region in them.
        ("a report by the World Bank", []),
        # Places that are not in the list are not the country around them.
        ("rain at Lodwar station in Kenya", [("Lodwar", None), ("Kenya", "KE")]),
        ("Lake Turkana", [("Lake Turkana", None)]),
        ("the Halda river", [("Halda river", None)]),
        ("rain in the study area", [("study area", None)]),
        # Capitals that are no places.
        ("in January, as in Table 3 and for PM10", []),
        ("adapted from Kaplan et al.", []),
        ("the National Forest Inventory", []),
        ("within County", []),
        ("about 5 Mt CO2e", []),
    ],
)
def test_places_in_a_text(text, places):
    assert found(text) == places


def test_parts_of_a_country_are_known_only_in_documents_about_it():
    assert found("in Leitrim", "IE") == [("Leitrim", "IE-LM")]
    assert found("in Leitrim") == [("Leitrim", None)]
    assert found("in Georgia", "US") == [("Georgia", "US-GA")]
    assert found("in Georgia") == [("Georgia", "GE")]
    assert found("in Hebei Province", "CN") == [("Hebei", "CN-HE")]


def test_a_cell_with_a_name_or_a_code():
    assert from_name("  United   Kingdom ") == "GB"
    assert from_name("Nakuru County") == "KE-31"
    assert from_name("Kenya and Uganda") is None
    assert (from_code("ken"), from_code("KE"), from_code("GB-SCT")) == ("KE", "KE", "GB-SCT")
    assert from_code("XX") is None
