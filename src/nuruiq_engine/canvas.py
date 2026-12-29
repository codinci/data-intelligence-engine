"""Which characters on a PDF page a reader sees, once everything is painted."""

import math
import sys
from collections.abc import Callable, Sequence
from functools import cached_property
from itertools import batched
from typing import NamedTuple

from pdfminer.utils import (
    MATRIX_IDENTITY,
    Matrix,
    PathSegment,
    Point,
    Rect,
    apply_matrix_rect,
)

from nuruiq_engine import shapes
from nuruiq_engine.layout import Glyph
from nuruiq_engine.sections import ExtractionError

MAX_GLYPHS = 200_000
# How often characters, shapes and places are compared.
MAX_EFFORT = 20_000_000
CELLS = 50

VISIBLE, UNSEEN, COVERED = range(3)
FILL, STROKE = "fill", "stroke"

# Places in a character, as parts of its width and of the font size. If a bar or a cell hides
# those at the sides, nobody can read it. They lie beside a narrow letter such as `l`, because
# a bar can also be that letter itself. Other shapes have to hide the middle as well.
HEIGHTS = 0.1, 0.25, 0.4
PLACES = tuple((along, up) for up in HEIGHTS for along in (0.15, 0.85))
MIDDLE = tuple((0.5, up) for up in HEIGHTS)
CORNERS = tuple((along, up) for up in (0.1, 0.4) for along in (0.15, 0.85))
# Some are small. What hides them has to be larger, but not as large as a letter.
SMALL_PLACES = {
    character: ((0.2, low), (0.8, low), (0.2, high), (0.8, high))
    for characters, low, high in (
        (".,\N{HORIZONTAL ELLIPSIS}", -0.02, 0.14),
        ("-\N{HYPHEN}\N{NON-BREAKING HYPHEN}\N{EN DASH}\N{EM DASH}\N{MINUS SIGN}", 0.18, 0.36),
        ("'\"\N{DEGREE SIGN}*^", 0.42, 0.7),
    )
    for character in characters
}
# For each place: hidden by a bar or a cell, by any shape, and both of these without pictures.
BY_BAR, BY_ANY, WITHOUT_PICTURES = 1, 1 << 16, 1 << 32
# A smaller shape is never what a character stands on.
SMALLEST_GROUND = 1.5
# And a larger one is not a line.
THICKEST_LINE = 3.0
MAX_GROUND_POINTS = 100_000
MAX_GROUNDS = 40

# Fainter than this is as good as nothing, for the text and for what lies on top of it.
FAINT = 0.05
# With these ways of mixing colours, black hides everything, and with these white does.
NORMAL = {"Normal", "Compatible"}
DARKENING = {"Multiply", "Darken", "ColorBurn"}
LIGHTENING = {"Screen", "Lighten", "ColorDodge"}
MIXES: dict[str, Callable[[float, float], float]] = {
    "Multiply": lambda one, other: one * other,
    "Screen": lambda one, other: one + other - one * other,
    "Darken": min,
    "Lighten": max,
}

# Red, green and blue. None if it is unknown, or changes from place to place.
Colour = tuple[float, float, float] | None
WHITE = (1.0, 1.0, 1.0)
BLACK = (0.0, 0.0, 0.0)


class Group(NamedTuple):
    """Drawings that are painted together first, and then as one onto the page."""

    # Its first character, and what was painted before it.
    first: int
    painted: int
    mode: str
    # Whether what is below does not show through, apart from the mixing of colours.
    is_solid: bool
    # Whether its parts are not mixed with what is below.
    is_isolated: bool


class State(NamedTuple):
    """The part of the graphics state that decides what a reader sees."""

    # Where things show: inside this area, and inside all of these shapes.
    clip: Rect
    clips: tuple[shapes.Shape, ...] = ()
    # Or only inside these characters, which appear if something is painted there.
    letters: tuple[int, ...] = ()
    fill: float = 1
    stroke: float = 1
    # How it is mixed with what is below, and whether only a part of it shows.
    mode: str = "Normal"
    is_masked: bool = False
    groups: tuple[Group, ...] = ()

    def is_solid(self, paint: str) -> bool:
        opacity = self.fill if paint == FILL else self.stroke
        return opacity >= 1 - FAINT and not self.is_masked

    @property
    def modes(self) -> tuple[str, ...]:
        return self.mode, *(group.mode for group in self.groups)

    @property
    def keeps_colours(self) -> bool:
        return NORMAL.issuperset(self.modes)

    def stands_out(self, colour: Colour, below: Colour, number: int) -> bool:
        """Whether a colour can be seen on another one, which was painted at that time."""
        groups = list(reversed(self.groups))
        modes = [self.mode, *(group.mode for group in groups)]
        # What is below can be part of the same group, or of the page.
        starts = [*(group.painted for group in groups), -1]
        for mode, start in zip(modes, starts, strict=True):
            if _vanishes(mode, colour):
                return False
            if number > start:
                mixed = _mixed(mode, colour, below)
                return mixed is None or mixed != below
            if not _hides(mode, colour):
                break
        return True

    def is_plain(self, paint: str) -> bool:
        """Whether a colour appears on the page as it is."""
        return (
            self.is_solid(paint)
            and self.keeps_colours
            and all(group.is_solid for group in self.groups)
        )

    def reach(self, paint: str, colour: Colour) -> range:
        """Which characters a shape hides if it lies on top of them, by their numbers."""
        nothing = range(0)
        if not self.is_solid(paint):
            return nothing
        hides = _hides(self.mode, colour)
        first = self.groups[-1].first if self.groups else 0
        reach = range(first, MAX_GLYPHS) if hides else nothing
        for depth, group in reversed(list(enumerate(self.groups))):
            if not hides and not group.is_isolated:
                break
            if not group.is_solid or not _hides(group.mode, colour):
                break
            first = self.groups[depth - 1].first if depth else 0
            reach = range(first, reach.stop if reach else group.first)
            hides = True
        return reach

    def shows(self, point: Point) -> bool:
        return shapes.contains(self.clip, point) and all(one.contains(point) for one in self.clips)


def _hides(mode: str, colour: Colour) -> bool:
    if colour and max(colour) <= 2 * FAINT and mode in DARKENING:
        return True
    if colour and min(colour) >= 1 - 2 * FAINT and mode in LIGHTENING:
        return True
    return mode in NORMAL


def _vanishes(mode: str, colour: Colour) -> bool:
    return (colour == WHITE and mode in DARKENING) or (colour == BLACK and mode in LIGHTENING)


def _mixed(mode: str, colour: Colour, below: Colour) -> Colour:
    """The colour of the page afterwards, or None if it is not certain."""
    if mode in NORMAL:
        return colour
    if (below == BLACK and mode in DARKENING) or (below == WHITE and mode in LIGHTENING):
        return below
    mix = MIXES.get(mode)
    if not mix or colour is None or below is None:
        return None
    red, green, blue = (round(mix(*pair), 1) for pair in zip(colour, below, strict=True))
    return red, green, blue


class _Ground:
    """Something that is painted, on which characters can stand."""

    def __init__(
        self,
        path: Sequence[PathSegment],
        matrix: Matrix,
        area: Rect,
        clips: tuple[shapes.Shape, ...] = (),
        colour: Colour = None,
        evenodd: bool = False,
        number: int = 0,
        hides: bool = False,
    ) -> None:
        self.path, self.matrix, self.evenodd = path, matrix, evenodd
        # When it was painted, and whether it hides everything below it.
        self.number, self.hides = number, hides
        self.area, self.clips, self.colour = area, clips, colour

    @cached_property
    def shape(self) -> shapes.Shape | None:
        """Most of them are never needed."""
        return shapes.shape(self.path, self.matrix, self.evenodd)

    def holds(self, point: Point) -> bool:
        return (
            shapes.contains(self.area, point)
            and self.shape is not None
            and self.shape.contains(point)
            and all(one.contains(point) for one in self.clips)
        )


_Cell = tuple[int, int]


class Canvas:
    def __init__(self, area: Rect) -> None:
        self.area = area
        self.glyphs: list[Glyph] = []
        self.states: list[int] = []
        self.effort = 0
        self.cell = max(area[2] - area[0], area[3] - area[1], 1.0) / CELLS
        # Characters that are not covered so far, by the places on a grid that they touch,
        # and which of their own places are.
        self.uncovered: dict[_Cell, list[int]] = {}
        self.covered: dict[int, int] = {}
        # The places of those that something touched. Often it is touched again.
        self.places: dict[int, list[Point]] = {}
        # What is painted at each place on the grid, one on top of the other.
        self.grounds: dict[_Cell, list[_Ground]] = {}
        self.ground_points = 0
        self.anything = _Ground(shapes.rectangle(area), MATRIX_IDENTITY, area)
        self.colours: set[Colour] = {WHITE}
        # Counts what is painted.
        self.painted = 0

    def spend(self, effort: int) -> None:
        self.effort += effort
        if self.effort > MAX_EFFORT:
            raise ExtractionError("too_large", "A page has too many drawings.")

    def _cell(self, x: float, y: float) -> _Cell:
        left, bottom, _, _ = self.area
        return int((x - left) / self.cell), int((y - bottom) / self.cell)

    def _cells(self, area: Rect) -> set[_Cell]:
        inside = shapes.common(area, self.area)
        if inside is None:
            return set()
        first, last = self._cell(inside[0], inside[1]), self._cell(inside[2], inside[3])
        if first == last:
            return {first}
        self.spend(4 * (last[0] - first[0] + 1) * (last[1] - first[1] + 1))
        return {
            (column, row)
            for column in range(first[0], last[0] + 1)
            for row in range(first[1], last[1] + 1)
        }

    def add(self, glyph: Glyph, visible: int, state: State, colours: Sequence[Colour]) -> int:
        """A character in these colours, and how visible it is by itself."""
        number = len(self.glyphs)
        if number == MAX_GLYPHS:
            raise ExtractionError("too_large", "A page has too much text.")
        self.glyphs.append(glyph)
        enough, hidden = 0, 0
        corners: list[Point] = []
        cells: set[_Cell] = set()
        if visible != COVERED:
            corners = _corners(glyph)
            around = shapes.bounds(corners)
            cells = self._cells(around)
            enough = len(SMALL_PLACES.get(glyph.text, PLACES))
            if state.clips or shapes.common(around, state.clip) != around:
                self.spend(sum(len(one.edges) for one in state.clips))
                for place, point in enumerate(_places(glyph)):
                    if not state.shows(point):
                        hidden |= 1 << place
        if glyph.text in SMALL_PLACES:
            # These places lie beside the mark.
            is_outside = bool(hidden) and not state.shows(_centre(corners))
        else:
            is_outside = (hidden & (1 << enough) - 1).bit_count() > enough / 2
        if is_outside:
            visible = COVERED
        elif visible == VISIBLE and (
            not state.keeps_colours or (None not in colours and self.colours.issuperset(colours))
        ):
            visible = self._on_ground(_places(glyph)[:enough], state, colours)
        self.states.append(visible)
        if visible != COVERED:
            if hidden:
                self.covered[number] = hidden * (BY_BAR | BY_ANY) * (1 | WITHOUT_PICTURES)
            for cell in cells:
                self.uncovered.setdefault(cell, []).append(number)
        return number

    def lies_in(self, index: int, areas: Sequence[Rect]) -> bool:
        middle = _inside(self.glyphs[index], 0.5, 0.25)
        return any(shapes.contains(area, middle) for area in areas)

    def _on_ground(self, points: list[Point], state: State, colours: Sequence[Colour]) -> int:
        """Nobody sees text in the colour of what it stands on."""
        if 2 * sum(map(self._is_on_text, points)) >= len(points):
            return VISIBLE
        found = [self._ground(point) for point in points]
        for ground in found:
            below, number = (ground.colour, ground.number) if ground else (WHITE, 0)
            if any(state.stands_out(colour, below, number) for colour in colours):
                return VISIBLE
        # On the page itself it is like the text that a scanner adds.
        return COVERED if any(found) else UNSEEN

    def _is_on_text(self, point: Point) -> bool:
        """Such as its own outline or shadow. To stand beside it is not enough."""
        for index in self.uncovered.get(self._cell(*point), ()):
            self.spend(1)
            glyph = self.glyphs[index]
            if (
                self.states[index] == VISIBLE
                and not glyph.text.isspace()
                and _is_within(glyph, point)
            ):
                return True
        return False

    def is_covered(self, number: int, point: Point) -> bool:
        """Whether something that was painted at that time disappeared later."""
        ground = self._ground(point, range(number + 1, sys.maxsize), hides=True)
        return ground is not None

    def stands_out(self, state: State, colour: Colour, number: int, point: Point) -> bool:
        """Whether it could be seen on what was below it."""
        ground = self._ground(point, range(number))
        below, before = (ground.colour, ground.number) if ground else (WHITE, 0)
        return state.stands_out(colour, below, before)

    def _ground(
        self, point: Point, numbers: range = range(sys.maxsize), *, hides: bool = False
    ) -> _Ground | None:
        """The last thing that was painted there, or the last one of these."""
        for ground in reversed(self.grounds.get(self._cell(*point), ())):
            self.spend(1)
            if ground.number not in numbers or (hides and not ground.hides):
                continue
            if shapes.contains(ground.area, point):
                self.spend(len(ground.path) + sum(len(one.edges) for one in ground.clips))
                if ground.holds(point):
                    return ground
        return None

    def paint(
        self,
        path: Sequence[PathSegment],
        matrix: Matrix,
        state: State,
        paint: str,
        colour: Colour,
        *,
        evenodd: bool = False,
        is_picture: bool = False,
        has_holes: bool = False,
    ) -> None:
        """Note what a shape hides, and what text can stand on it from now on."""
        points = [point for _, *numbers in path for point in batched(numbers, 2, strict=True)]
        if not points:
            return
        self.spend(1 + len(points) // 10)
        area = shapes.common(apply_matrix_rect(matrix, shapes.bounds(points)), state.clip)
        if area is None:
            return
        reach = range(0) if has_holes else state.reach(paint, colour)
        is_ground = min(area[2] - area[0], area[3] - area[1]) >= SMALLEST_GROUND
        if not reach and not is_ground:
            return
        if has_holes or not state.is_plain(paint):
            colour = None
        self.ground_points += len(points)
        top = ground = _Ground(
            path, matrix, area, state.clips, colour, evenodd, self.painted, bool(reach)
        )
        if self.ground_points > MAX_GROUND_POINTS:
            # Too much to remember. Then text there counts as visible.
            ground = _Ground(shapes.rectangle(area), MATRIX_IDENTITY, area, number=self.painted)
        self.colours.add(ground.colour)
        is_simple = len(points) == 4 and not state.clips and bool(reach)
        # Whoever asks about a line wants to know what is below it.
        is_simple &= min(area[2] - area[0], area[3] - area[1]) > THICKEST_LINE
        hides_all = is_simple and top.shape is not None and top.shape.is_rectangle
        first, last = self._cell(area[0], area[1]), self._cell(area[2], area[3])
        for column in range(first[0], last[0] + 1):
            for row in range(first[1], last[1] + 1):
                self.spend(1)
                cell = column, row
                if is_ground:
                    is_inside = first[0] < column < last[0] and first[1] < row < last[1]
                    below = self.grounds.setdefault(cell, [])
                    if hides_all and is_inside:
                        below.clear()
                    elif len(below) == MAX_GROUNDS:
                        below[: MAX_GROUNDS // 2] = [self.anything]
                    below.append(ground)
                if not reach or not (found := self.uncovered.get(cell)) or found[-1] < reach.start:
                    continue
                self.spend(4 * len(found))
                for index in found:
                    if top.shape and index in reach and self.states[index] != COVERED:
                        self._cover(index, top.shape, area, state, is_picture)
                self.uncovered[cell] = [one for one in found if self.states[one] != COVERED]

    def _cover(
        self, index: int, shape: shapes.Shape, area: Rect, state: State, is_picture: bool
    ) -> None:
        """Note which places of a character disappear. Several shapes can hide it together."""
        places = self.places.get(index)
        if places is None:
            places = self.places[index] = _places(self.glyphs[index])
        before = covered = self.covered.get(index, 0)
        kinds = BY_ANY | BY_BAR if shape.is_level else BY_ANY
        if not is_picture:
            kinds *= 1 | WITHOUT_PICTURES
        left, bottom, right, top = area
        for number, point in enumerate(places):
            if not (left <= point[0] <= right and bottom <= point[1] <= top):
                continue
            if covered & (kinds << number) != kinds << number:
                self.spend(sum(len(one.edges) for one in (shape, *state.clips)))
                if shape.contains(point) and state.shows(point):
                    covered |= kinds << number
        if covered == before:
            return
        self.covered[index] = covered
        every = (1 << len(places)) - 1
        enough = (1 << min(len(places), len(PLACES))) - 1
        for result, bits in ((COVERED, covered // WITHOUT_PICTURES), (UNSEEN, covered)):
            if bits & enough == enough or bits // BY_ANY & every == every:
                self.states[index] = max(result, self.states[index])
        if self.states[index] == COVERED:
            del self.places[index]

    def show_letters(
        self,
        path: Sequence[PathSegment],
        matrix: Matrix,
        state: State,
        paint: str,
        colour: Colour,
        *,
        evenodd: bool = False,
        has_holes: bool = False,
    ) -> None:
        """Something is painted, and it shows where the letters are cut out."""
        shape = shapes.shape(path, matrix, evenodd)
        if not shape:
            return
        colour = None if has_holes else colour
        for index in state.letters:
            self.spend(1 + len(shape.edges))
            middle = _inside(self.glyphs[index], 0.5, 0.25)
            if self.states[index] != COVERED and shape.contains(middle) and state.shows(middle):
                if self.stands_out(state, colour, self.painted, middle):
                    self.states[index] = VISIBLE
                elif state.is_solid(paint):
                    # Now it looks like what is around it.
                    self.states[index] = UNSEEN


def _places(glyph: Glyph, places: Sequence[Point] | None = None) -> list[Point]:
    """The points that something has to hide before the character is gone."""
    x, y, dx, dy, size, text, _, side = glyph
    scale = side * size / math.hypot(dx, dy)
    return [
        (x + dx * along - dy * up * scale, y + dy * along + dx * up * scale)
        for along, up in places or SMALL_PLACES.get(text) or (*PLACES, *MIDDLE)
    ]


def _corners(glyph: Glyph) -> list[Point]:
    return _places(glyph, SMALL_PLACES.get(glyph.text, CORNERS))


def _centre(corners: list[Point]) -> Point:
    return sum(x for x, _ in corners) / len(corners), sum(y for _, y in corners) / len(corners)


def _inside(glyph: Glyph, along: float, up: float) -> Point:
    """A point in a character, as parts of its width and of the font size."""
    return _places(glyph, [(along, up)])[0]


def _is_within(glyph: Glyph, point: Point) -> bool:
    x, y = point[0] - glyph.x, point[1] - glyph.y
    width = math.hypot(glyph.dx, glyph.dy)
    along = (x * glyph.dx + y * glyph.dy) / width
    up = (y * glyph.dx - x * glyph.dy) / width * glyph.up
    return 0 < along < width and 0 < up < 0.8 * glyph.size
