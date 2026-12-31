import pytest
from pydantic import ValidationError

from nuruiq_engine import domains
from nuruiq_engine.domains import packs, read_pack

PACK = """
format = 1
key = "health"
version = "1.0.0"
name = "Health"

[[units]]
symbol = "person"
spellings = ["person", "people"]

[[units]]
symbol = "thousand people"
spellings = ["k people"]
equals = { factor = "1000", unit = "person" }

[[indicators]]
key = "cases"
name = "Cases"
  [[indicators.measures]]
  key = "total"
  name = "All cases"
  unit = "person"
  names = ["cases"]
  minimum = "0"
  maximum = "1000000"
"""


def test_the_environment_pack_has_the_eight_indicators():
    pack = packs()["environment"]
    assert [indicator.key for indicator in pack.indicators] == [
        "forest_cover",
        "carbon_emissions",
        "renewable_energy_generation",
        "waste_generation",
        "water_quality",
        "air_pollution",
        "rainfall",
        "biodiversity",
    ]


def test_a_pack_of_another_domain_needs_no_code():
    pack = read_pack(PACK)
    assert pack.indicators[0].measures[0].unit == "person"
    assert pack.conversions["thousand people"] == ("person", 1000)


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ('minimum = "0"', 'minimun = "0"', "minimun"),
        ('minimum = "0"', 'minimum = "2000000"', "not below the maximum"),
        ('minimum = "0"', 'minimum = "NaN"', "finite"),
        ('factor = "1000"', 'factor = "0"', "greater than 0"),
        ('unit = "person" }', 'unit = "human" }', "not a base unit"),
        ('  unit = "person"', '  unit = "thousand people"', "not a base unit"),
        ('spellings = ["k people"]', 'spellings = ["people"]', "a spelling of person and of"),
        ('spellings = ["k people"]', 'spellings = ["People"]', "a spelling of person and of"),
        ('spellings = ["k people"]', 'spellings = ["\uff50eople"]', "a spelling of person and of"),
        ('spellings = ["k people"]', 'spellings = ["\\u200b"]', "can be seen"),
        ('factor = "1000"', "factor = 0.1234567890123456789", "as text"),
        ('spellings = ["person", "people"]', "spellings = []", "set bare"),
        ('names = ["cases"]', "names = []", "at least 1"),
        ("format = 1", "format = 2", "format"),
        ("format = 1", "format = true", "whole number"),
        ('spellings = ["k people"]', 'spellings = ["k"]\nlocal = { KEN = ["K"] }', "no country"),
        ('spellings = ["k people"]', 'spellings = ["per of son"]', "a spelling of person and of"),
        ('spellings = ["k people"]', 'spellings = ["per-of-son"]', "a spelling of person and of"),
        ('version = "1.0.0"', 'version = "1"', "version"),
        ('key = "cases"', 'key = "New Cases"', "key"),
        ('name = "Health"', 'name = "Health"\ndashboard = ["cases.new"]', "is no measure"),
        ('name = "Health"', 'name = "Health"\ndashboard = ["cases.total", "cases.total"]', "twice"),
        ('name = "Health"', f'name = "Health"\ndashboard = {["cases.total"] * 51}', "at most 50"),
    ],
)
def test_a_mistake_in_a_pack_is_found_when_it_is_read(old, new, problem):
    assert old in PACK
    source = PACK.replace(old, new, 1)
    with pytest.raises(ValidationError, match=problem):
        read_pack(source)


def test_a_unit_can_have_another_name_in_one_country():
    pack = packs()["environment"]
    ton = next(unit for unit in pack.units if unit.symbol == "short ton")
    assert "tons" in ton.written("US")
    assert "tons" not in ton.written("GB")
    assert "tons" not in ton.written(None)


def test_symbols_may_differ_only_in_capitals():
    source = PACK.replace('["person", "people"]', '["person", "Mp"]').replace("k people", "mp")
    assert len(read_pack(source).units) == 2


def test_the_file_with_the_mistake_is_named(monkeypatch, tmp_path):
    (tmp_path / "wrong.toml").write_text(PACK.replace("format = 1", "format = 2"))
    monkeypatch.setattr(domains, "files", lambda _: tmp_path)
    with pytest.raises(ValueError, match=r"^wrong\.toml: "):
        domains.packs.__wrapped__()


def test_a_country_cannot_use_a_name_for_two_units():
    twice = PACK.replace(
        'spellings = ["k people"]', 'spellings = ["k people"]\nlocal = { KE = ["people"] }'
    )
    with pytest.raises(ValidationError, match="'people' is a spelling of person and of"):
        read_pack(twice)
