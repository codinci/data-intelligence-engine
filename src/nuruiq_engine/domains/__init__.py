"""Domain packs: data files that say what to look for. The core knows no indicator.

A pack is checked completely when it is read, because a mistake in one would not fail
later: it would find wrong figures, or none.
"""

import re
import tomllib
from collections import Counter
from collections.abc import Iterable
from decimal import Decimal
from functools import cached_property, lru_cache
from importlib.resources import files
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from nuruiq_engine.folding import fold
from nuruiq_engine.places import is_country

Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,62}$")]


def _is_visible(name: str) -> str:
    if not fold(name).strip():
        raise ValueError("a name needs a sign that can be seen")
    return name


Name = Annotated[
    str, StringConstraints(max_length=200, strip_whitespace=True), AfterValidator(_is_visible)
]


def _no_fraction(value: object) -> object:
    if isinstance(value, float):
        raise ValueError("write a number with a fraction as text, or it is not exact")
    return value


def _is_country(code: str) -> str:
    if not is_country(code):
        raise ValueError(f"'{code}' is the code of no country")
    return code


def _is_int(value: object) -> object:
    if type(value) is not int:
        raise ValueError("the format is a whole number")
    return value


# A TOML number with a fraction is a binary one, so it is written as text.
Exact = Annotated[Decimal, BeforeValidator(_no_fraction), Field(allow_inf_nan=False, max_digits=40)]


class Part(BaseModel):
    # A field that is not known is a typing error, such as "minimun".
    model_config = ConfigDict(extra="forbid", frozen=True)


class Conversion(Part):
    factor: Annotated[Exact, Field(gt=0)]
    unit: Name


class Unit(Part):
    symbol: Name
    spellings: list[Name]
    # Words that mean this unit only in documents about one country: a ton is not the same
    # everywhere. The key is the code of the country.
    local: dict[Annotated[str, AfterValidator(_is_country)], list[Name]] = {}
    # Without it, this is a unit that others are converted to.
    equals: Conversion | None = None

    def written(self, country: str | None) -> list[str]:
        """How it is written in a document about this country."""
        return [*self.spellings, *(self.local.get(country, []) if country else [])]


class Measure(Part):
    """What exactly is counted, in one unit. Only values of one measure are comparable."""

    key: Key
    name: Name
    unit: Name
    # Units that mean the same amount here, because the name says the rest: "CO2 emissions (kt)".
    also: list[Name] = []
    names: Annotated[list[Name], Field(min_length=1)]
    # The number counts only a part, or something else, if one of these stands with it.
    not_: Annotated[list[Name], Field(alias="not")] = []
    # What a share may be a share of.
    of: list[Name] = []
    # Whether a number without a unit can be a value.
    bare: bool = False
    # Outside of these a value is not refused, but a person has to look.
    minimum: Exact
    maximum: Exact

    @model_validator(mode="after")
    def _has_a_range(self) -> Self:
        if self.minimum >= self.maximum:
            raise ValueError(f"{self.key}: the minimum is not below the maximum")
        return self


class Indicator(Part):
    key: Key
    name: Name
    not_: Annotated[list[Name], Field(alias="not")] = []
    measures: Annotated[list[Measure], Field(min_length=1)]


class Pack(Part):
    format: Annotated[Literal[1], BeforeValidator(_is_int)]
    key: Key
    version: Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+$")]
    name: Name
    units: list[Unit]
    indicators: Annotated[list[Indicator], Field(min_length=1)]
    # The measures that a dashboard shows, in this order: "forest_cover.share".
    # One question of the portal can be about 50 measures.
    dashboard: Annotated[list[str], Field(max_length=50)] = []

    @model_validator(mode="after")
    def _is_consistent(self) -> Self:
        units = {unit.symbol: unit for unit in self.units}
        _unique("unit", (unit.symbol for unit in self.units))
        for country in {None, *(country for unit in self.units for country in unit.local)}:
            _no_overlap({unit.symbol: unit.written(country) for unit in self.units})
        _unique("indicator", (indicator.key for indicator in self.indicators))
        for unit in self.units:
            if unit.equals:
                base = units.get(unit.equals.unit)
                if base is None or base.equals:
                    raise ValueError(f"{unit.symbol}: '{unit.equals.unit}' is not a base unit")
        for indicator in self.indicators:
            _unique(f"measure of {indicator.key}", (m.key for m in indicator.measures))
            for measure in indicator.measures:
                for symbol in (measure.unit, *measure.also):
                    if symbol not in units or units[symbol].equals:
                        raise ValueError(f"{measure.key}: '{symbol}' is not a base unit")
                if not units[measure.unit].spellings and not measure.bare:
                    raise ValueError(f"{measure.key}: its unit is never written, so set bare")
        _unique("measure of the dashboard", self.dashboard)
        for key in self.dashboard:
            if key not in self.measures:
                raise ValueError(f"the dashboard has '{key}', which is no measure")
        return self

    @cached_property
    def measures(self) -> dict[str, tuple[Indicator, Measure]]:
        """By "forest_cover.share"."""
        return {f"{i.key}.{m.key}": (i, m) for i in self.indicators for m in i.measures}

    @cached_property
    def conversions(self) -> dict[str, tuple[str, Decimal]]:
        """For each unit the base unit, and how many of them it is."""
        return {
            unit.symbol: (unit.equals.unit, unit.equals.factor)
            if unit.equals
            else (unit.symbol, Decimal(1))
            for unit in self.units
        }


def is_exact(spelling: str) -> bool:
    """A symbol, whose capitals matter: "Mt" is a million tonnes, and "mg/l" is no "Mg/l"."""
    is_words = all(letter.isalpha() or letter in " .'-" for letter in spelling)
    return len(spelling) <= 3 or spelling != spelling.lower() or not is_words


def _no_overlap(units: dict[str, list[str]]) -> None:
    """No text may be a spelling of two units. Words match with any capitals, symbols do not."""
    seen: dict[str, list[tuple[str, str, bool]]] = {}
    for symbol, spellings in units.items():
        for spelling in spellings:
            # Between words, a document can have nothing, "-" or "of".
            text = re.sub(r"[\s-]+(?:of[\s-]+)?", "", fold(spelling))
            exact = is_exact(fold(spelling))
            for other, unit, other_exact in seen.setdefault(text.lower(), []):
                if unit != symbol and (text == other or not (exact and other_exact)):
                    raise ValueError(f"'{spelling}' is a spelling of {unit} and of {symbol}")
            seen[text.lower()].append((text, symbol, exact))


def _unique(what: str, values: Iterable[str]) -> None:
    twice = [value for value, count in Counter(values).items() if count > 1]
    if twice:
        raise ValueError(f"{what} is defined twice: {', '.join(twice)}")


def read_pack(source: str) -> Pack:
    return Pack.model_validate(tomllib.loads(source))


@lru_cache
def packs() -> dict[str, Pack]:
    """All packs of this engine, by key. The file name is the key.

    Read when the engine starts, so that a mistake in one stops it.
    """
    found = {}
    for file in files(__name__).iterdir():
        if file.name.endswith(".toml"):
            try:
                pack = read_pack(file.read_text(encoding="utf-8"))
            except ValueError as error:
                raise ValueError(f"{file.name}: {error}") from error
            if file.name != f"{pack.key}.toml":
                raise ValueError(f"{file.name} contains the pack '{pack.key}'")
            found[pack.key] = pack
    return dict(sorted(found.items()))
