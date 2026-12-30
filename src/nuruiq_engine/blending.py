"""Which colour a place on a page has, once several things are painted there."""

import math
from collections.abc import Callable, Iterator, Sequence
from itertools import product
from typing import NamedTuple

# Fainter than this is as good as nothing, for the text and for what lies on top of it.
FAINT = 0.05
# With these ways of mixing colours, black hides everything, and with these white does.
NORMAL = {"Normal", "Compatible"}
DARKENING = {"Multiply", "Darken", "ColorBurn"}
LIGHTENING = {"Screen", "Lighten", "ColorDodge"}
# With these, black and white below stay as they are.
KEEPING = {"Overlay", "SoftLight", "Hue", "Saturation", "Color"}

# Red, green and blue. None if it is unknown, or changes from place to place.
Colour = tuple[float, float, float] | None
# The same in tenths, to find similar ones quickly.
Coarse = tuple[int, ...] | None
WHITE = (1.0, 1.0, 1.0)
BLACK = (0.0, 0.0, 0.0)
# These hide what is below, even if nobody knows its colour.
CERTAIN = {("Multiply", BLACK), ("Darken", BLACK), ("Screen", WHITE), ("Lighten", WHITE)}
_Rgb = tuple[float, ...]


def _hard_light(one: float, other: float) -> float:
    return 2 * one * other if one <= 0.5 else 1 - 2 * (1 - one) * (1 - other)


def _soft_light(one: float, other: float) -> float:
    if one <= 0.5:
        return other - (1 - 2 * one) * other * (1 - other)
    lighter = ((16 * other - 12) * other + 4) * other if other <= 0.25 else math.sqrt(other)
    return other + (2 * one - 1) * (lighter - other)


# How the standard mixes red, green and blue one by one: of the new colour and the one below.
MIXES: dict[str, Callable[[float, float], float]] = {
    "Multiply": lambda one, other: one * other,
    "Screen": lambda one, other: one + other - one * other,
    "Darken": min,
    "Lighten": max,
    "Difference": lambda one, other: abs(one - other),
    "Exclusion": lambda one, other: one + other - 2 * one * other,
    "ColorDodge": lambda one, other: min(1, other / (1 - one)) if one < 1 else 1,
    "ColorBurn": lambda one, other: 1 - min(1, (1 - other) / one) if one else 0,
    "HardLight": _hard_light,
    "Overlay": lambda one, other: _hard_light(other, one),
    "SoftLight": _soft_light,
}


def _brightness(colour: _Rgb) -> float:
    return sum(part * much for part, much in zip(colour, (0.3, 0.59, 0.11), strict=True))


def _with_brightness(colour: _Rgb, much: float) -> _Rgb:
    more = much - _brightness(colour)
    colour = tuple(part + more for part in colour)
    low, high = min(colour), max(colour)
    if low < 0:
        colour = tuple(much + (part - much) * much / (much - low) for part in colour)
    if high > 1:
        colour = tuple(much + (part - much) * (1 - much) / (high - much) for part in colour)
    return colour


def _with_strength(colour: _Rgb, other: _Rgb) -> _Rgb:
    """As far from grey as another colour."""
    low, high = min(colour), max(colour)
    much = max(other) - min(other)
    return tuple((part - low) * much / (high - low) if high > low else 0 for part in colour)


# And how it mixes whole colours.
WHOLE_MIXES: dict[str, Callable[[_Rgb, _Rgb], _Rgb]] = {
    "Hue": lambda one, other: _with_brightness(_with_strength(one, other), _brightness(other)),
    "Saturation": lambda one, other: _with_brightness(
        _with_strength(other, one), _brightness(other)
    ),
    "Color": lambda one, other: _with_brightness(one, _brightness(other)),
    "Luminosity": lambda one, other: _with_brightness(other, _brightness(one)),
}


class Group(NamedTuple):
    """Drawings that are painted together first, and then as one onto the page."""

    # Its first character.
    first: int
    mode: str
    opacity: float
    # Whether only a part of it shows.
    is_masked: bool
    # Whether its parts are not mixed with what is below.
    is_isolated: bool

    @property
    def is_solid(self) -> bool:
        """Whether what is below does not show through, apart from the mixing of colours."""
        return self.opacity >= 1 - FAINT and not self.is_masked


class Layer(NamedTuple):
    """Something that is painted, and how."""

    colour: Colour
    opacity: float = 1
    mode: str = "Normal"
    is_masked: bool = False
    groups: tuple[Group, ...] = ()

    @property
    def modes(self) -> tuple[str, ...]:
        return self.mode, *(group.mode for group in self.groups)

    @property
    def is_plain(self) -> bool:
        """Whether its colour appears on the page as it is."""
        return (
            self.opacity >= 1 - FAINT
            and not self.is_masked
            and NORMAL.issuperset(self.modes)
            and all(group.is_solid for group in self.groups)
        )


# A colour, or an object of its own for each one that is unknown. It equals only itself.
_Shade = object
# And how much it hides of what is below.
_Paint = tuple[_Shade, float]
_NOTHING: _Paint = WHITE, 0.0
_PAPER: _Paint = WHITE, 1.0


class _Level(NamedTuple):
    """What is painted so far in a group, or on the page itself."""

    group: Group | None
    paint: _Paint


def hides(mode: str, colour: Colour) -> bool:
    """Whether nothing of what is below can be seen through a colour."""
    # Nearly black is not enough to burn everything, nor nearly white to dodge it.
    limit = 0 if mode in ("ColorBurn", "ColorDodge") else FAINT
    if colour and max(colour) <= limit and mode in DARKENING:
        return True
    if colour and min(colour) >= 1 - limit and mode in LIGHTENING:
        return True
    return mode in NORMAL


def stands_out(
    layers: Sequence[Layer], below: Sequence[Layer], above: Sequence[Layer] = ()
) -> bool:
    """Whether they change what a reader sees, one on top of the other. If unknown, they do."""
    last = layers[-1]
    if last.is_plain and below and below[-1].is_plain and not above:
        return not _is_close(last.colour, below[-1].colour)
    if len(layers) == 1:
        # What nobody would see as a whole does not show in part either.
        layers = [last._replace(is_masked=False)]
    # Where nothing is painted, a page is transparent. But some programs start with white.
    return any(_stands_out(layers, below, above, start) for start in (_NOTHING, _PAPER))


def _stands_out(
    layers: Sequence[Layer], below: Sequence[Layer], above: Sequence[Layer], start: _Paint
) -> bool:
    levels = [_Level(None, start)]
    for one in below:
        _enter(levels, one.groups)
        _add(levels, one)
    _enter(levels, layers[0].groups)
    without = levels[:]
    for one in layers:
        _enter(levels, one.groups)
        _enter(without, one.groups)
        _add(levels, one)
    for one in above:
        for some in (levels, without):
            _enter(some, one.groups)
            _add(some, one)
    # The difference can also be below a group that began later.
    while not all(map(_is_same, levels, without)):
        if len(levels) == 1:
            return True
        # It can still disappear together with its group.
        _close(levels)
        _close(without)
    return False


def _enter(levels: list[_Level], groups: tuple[Group, ...]) -> None:
    """Finish the groups that ended before this, and start the others."""
    same = 0
    for level, group in zip(levels[1:], groups, strict=False):
        if level.group is not group:
            break
        same += 1
    while len(levels) > same + 1:
        _close(levels)
    levels += [_Level(group, _NOTHING) for group in groups[same:]]


def _close(levels: list[_Level]) -> None:
    group, (shade, opacity) = levels.pop()
    if group:
        _paint(levels, shade, opacity * group.opacity, group.mode, group.is_masked)


def _add(levels: list[_Level], layer: Layer) -> None:
    shade = object() if layer.colour is None else layer.colour
    _paint(levels, shade, layer.opacity, layer.mode, layer.is_masked)


def _paint(levels: list[_Level], shade: _Shade, opacity: float, mode: str, is_masked: bool) -> None:
    if not opacity:
        return
    below = _below(levels)
    shade = _mixed(mode, shade, below)
    if is_masked:
        if shade == below[0] and below[1] >= 1 - FAINT:
            return
        # Nobody knows how much of it shows.
        shade, opacity = object(), 1
    level = levels[-1]
    levels[-1] = level._replace(paint=_over((shade, opacity), level.paint))


def _below(levels: list[_Level]) -> _Paint:
    """What the next thing is mixed with."""
    result = _NOTHING
    for group, paint in levels:
        result = paint if group and group.is_isolated else _over(paint, result)
    return result


def _over(above: _Paint, below: _Paint) -> _Paint:
    (one, opacity), (other, before) = above, below
    if not opacity:
        return below
    together = opacity + before - opacity * before
    if not before or opacity >= 1 - FAINT or one == other:
        return one, together
    return _between(other, one, opacity / together), together


def _between(one: _Shade, other: _Shade, part: float) -> _Shade:
    if not isinstance(one, tuple) or not isinstance(other, tuple):
        return object()
    return tuple(a + (b - a) * part for a, b in zip(one, other, strict=True))


def _mixed(mode: str, shade: _Shade, below: _Paint) -> _Shade:
    other, before = below
    if mode in NORMAL or not before or (mode, shade) in CERTAIN:
        return shade
    mixed: _Shade
    if (
        (shade == WHITE and mode in DARKENING)
        or (shade == BLACK and mode in LIGHTENING)
        or (other == BLACK and mode in DARKENING)
        or (other == WHITE and mode in LIGHTENING)
        or (other in (BLACK, WHITE) and mode in KEEPING)
    ):
        mixed = other
    elif mode in MIXES and isinstance(shade, tuple) and isinstance(other, tuple):
        mixed = tuple(MIXES[mode](*pair) for pair in zip(shade, other, strict=True))
    elif mode in WHOLE_MIXES and isinstance(shade, tuple) and isinstance(other, tuple):
        mixed = WHOLE_MIXES[mode](shade, other)
    else:
        mixed = object()
    return mixed if before >= 1 - FAINT else _between(shade, mixed, before)


def _is_same(level: _Level, without: _Level) -> bool:
    one, other = level.paint, without.paint
    if not level.group:
        one, other = _over(one, _PAPER), _over(other, _PAPER)
    if abs(one[1] - other[1]) >= FAINT:
        return False
    return one[0] is other[0] or _is_close(one[0], other[0])


def _is_close(one: _Shade, other: _Shade) -> bool:
    """Whether nobody sees the difference between two colours."""
    if not isinstance(one, tuple) or not isinstance(other, tuple):
        return False
    # A little less, because sums of such numbers are not exact.
    return all(abs(a - b) < 0.99 * FAINT for a, b in zip(one, other, strict=True))


def coarse(colour: Colour) -> Coarse:
    return tuple(map(_tenth, colour)) if colour else None


def coarse_around(colour: Colour) -> Iterator[Coarse]:
    """The coarse colours of everything that looks the same."""
    if colour is None:
        yield None
        return
    yield from product(*({_tenth(part - FAINT), _tenth(part + FAINT)} for part in colour))


def _tenth(part: float) -> int:
    return math.floor(part * 10)
