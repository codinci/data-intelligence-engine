"""Shapes on a PDF page, and which points lie inside them."""

import math
from collections.abc import Iterator, Sequence
from itertools import batched, pairwise
from typing import NamedTuple

from pdfminer.utils import MATRIX_IDENTITY, Matrix, PathSegment, Point, Rect, apply_matrix_pt

NOWHERE = (0.0, 0.0, -1.0, -1.0)
# A curve becomes this many lines, depending on its length.
CURVE_LINES = 6, 16
# And the round end of a pen has this many corners.
ROUND_LINES = 12

SHORTEST_DASH = 0.01

# The values that PDF files use.
SHARP, ROUND, SQUARE = 0, 1, 2

Edge = tuple[Point, Point]


class Shape(NamedTuple):
    around: Rect
    edges: tuple[Edge, ...]
    evenodd: bool
    # Only made of lines along the sides of the page, such as a bar, a cell or a frame.
    is_level: bool

    def contains(self, point: Point) -> bool:
        if not contains(self.around, point):
            return False
        x, y = point
        winding = 0
        for (x0, y0), (x1, y1) in self.edges:
            if (y0 <= y) != (y1 <= y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
                winding += 1 if y1 > y0 else -1
        return self.is_inside(winding)

    def is_inside(self, winding: int) -> bool:
        return winding % 2 == 1 if self.evenodd else winding != 0

    @property
    def is_rectangle(self) -> bool:
        return self.is_level and len(self.edges) == 4


class Pen(NamedTuple):
    """How a line is drawn: how thick, with which ends and corners, and with which gaps."""

    width: float
    ends: int = 0
    corners: int = SHARP
    # A corner that reaches further than this, in widths, is cut off.
    furthest: float = 10
    dashes: tuple[float, ...] = ()
    phase: float = 0


def rectangle(area: Rect) -> list[PathSegment]:
    left, bottom, right, top = area
    return polygon((left, bottom), (right, bottom), (right, top), (left, top))


def polygon(*points: Point) -> list[PathSegment]:
    path: list[PathSegment] = [("m", *points[0])]
    path += [("l", *point) for point in points[1:]]
    return [*path, ("h",)]


def shape(path: Sequence[PathSegment], matrix: Matrix, evenodd: bool = False) -> Shape | None:
    """What a path encloses, on the page. Nothing without an area."""
    # A part that is left open is closed when it is filled.
    edges = [
        edge
        for part, _ in _parts(path, matrix)
        for edge in _edges(part, True)
        if edge[0] != edge[1]
    ]
    if not edges:
        return None
    around = bounds([point for edge in edges for point in edge])
    slack = 1e-6 * max(1.0, around[2] - around[0], around[3] - around[1])
    is_level = all(min(abs(x1 - x0), abs(y1 - y0)) <= slack for (x0, y0), (x1, y1) in edges)
    return Shape(around, tuple(edges), evenodd, is_level)


def small_parts(path: Sequence[PathSegment], matrix: Matrix, most: float) -> Iterator[Rect]:
    """The areas around the parts of a path that are smaller than this, whatever their shape."""
    for points, _ in _parts(path, matrix):
        left, bottom, right, top = bounds(points)
        if max(right - left, top - bottom) < most:
            yield left, bottom, right, top


def rectangles(path: Sequence[PathSegment], matrix: Matrix) -> Iterator[Rect]:
    """The parts of a path that are rectangles along the sides of the page."""
    for points, _ in _parts(path, matrix):
        if len(set(points)) == 4:
            around = bounds(points)
            slack = 1e-6 * max(1.0, *map(abs, around))
            if all(
                min(abs(x - around[0]), abs(x - around[2])) <= slack
                and min(abs(y - around[1]), abs(y - around[3])) <= slack
                for x, y in points
            ):
                yield around


def margin(one: Rect, other: Rect) -> float:
    """How far the sides of two rectangles are apart, at most."""
    return max(abs(a - b) for a, b in zip(one, other, strict=True))


def strokes(path: Sequence[PathSegment], pen: Pen) -> Iterator[list[PathSegment]]:
    """What a pen leaves along a path, in pieces that touch or overlap."""
    has_gaps = sum(pen.dashes) > 0
    for points, is_closed in _parts(path, MATRIX_IDENTITY):
        if has_gaps:
            for dash in _dashes(points, is_closed, pen):
                yield from _stroke(dash, False, pen)
        else:
            yield from _stroke(points, is_closed, pen)


def longest_gap(pen: Pen) -> float:
    lengths = pen.dashes if len(pen.dashes) % 2 == 0 else 2 * pen.dashes
    return max(lengths[1::2], default=0)


def density(pen: Pen) -> float:
    """Which part of a line its dashes fill."""
    lengths = 2 * pen.dashes
    ends = pen.width * len(pen.dashes) if pen.ends in (ROUND, SQUARE) else 0
    return (sum(lengths[::2]) + ends) / sum(lengths)


def _dashes(points: list[Point], is_closed: bool, pen: Pen) -> Iterator[list[Point]]:
    # Every other one is a gap.
    lengths = pen.dashes if len(pen.dashes) % 2 == 0 else 2 * pen.dashes
    number, rest = 0, pen.phase % sum(lengths)
    while rest > lengths[number]:
        rest -= lengths[number]
        number = (number + 1) % len(lengths)
    rest = lengths[number] - rest
    dash = points[:1]
    for start, end in _edges(points, is_closed):
        length, place = math.dist(start, end), 0.0
        while length - place > rest:
            place += rest
            point = _between(start, end, place / length)
            if number % 2 == 0:
                # A dash without a length can still have ends, and they need a direction.
                is_dot = dash == [point]
                step = SHORTEST_DASH / 2 / length
                yield [*dash, _between(point, end, step) if is_dot else point]
            dash = [point]
            number = (number + 1) % len(lengths)
            rest = lengths[number]
        rest -= length - place
        dash.append(end)
    if number % 2 == 0:
        yield dash


def _between(start: Point, end: Point, part: float) -> Point:
    return start[0] + (end[0] - start[0]) * part, start[1] + (end[1] - start[1]) * part


def _stroke(points: list[Point], is_closed: bool, pen: Pen) -> Iterator[list[PathSegment]]:
    half = pen.width / 2
    edges = [edge for edge in _edges(points, is_closed) if edge[0] != edge[1]]
    if not edges:
        if pen.ends == SQUARE:
            x, y = points[0]
            yield rectangle((x - half, y - half, x + half, y + half))
        elif pen.ends == ROUND:
            yield _dot(points[0], half)
        return
    if is_closed and len(edges) == 2:
        # One line there and back is drawn like an open one.
        edges, is_closed = edges[:1], False
    steps = []
    for (x0, y0), (x1, y1) in edges:
        length = math.hypot(x1 - x0, y1 - y0) or 1.0
        steps.append(((x1 - x0) / length, (y1 - y0) / length))
    last = len(edges) - 1
    for number, (((x0, y0), (x1, y1)), (dx, dy)) in enumerate(zip(edges, steps, strict=True)):
        # A square end reaches beyond the line.
        reach = half if pen.ends == SQUARE and not is_closed else 0
        before, after = reach * (number == 0), reach * (number == last)
        x0, y0, x1, y1 = x0 - dx * before, y0 - dy * before, x1 + dx * after, y1 + dy * after
        dx, dy = dx * half, dy * half
        yield polygon(
            (x0 - dy, y0 + dx), (x1 - dy, y1 + dx), (x1 + dy, y1 - dx), (x0 + dy, y0 - dx)
        )
        if number < last or (is_closed):
            following = steps[(number + 1) % len(steps)]
            yield from _corner(edges[number][1], steps[number], following, pen)
    if pen.ends == ROUND and not is_closed:
        yield _dot(edges[0][0], half)
        yield _dot(edges[-1][1], half)


def _corner(at: Point, one: Point, other: Point, pen: Pen) -> Iterator[list[PathSegment]]:
    """What fills the outer side of a corner between two directions."""
    turn = one[0] * other[1] - one[1] * other[0]
    straight = one[0] * other[0] + one[1] * other[1]
    half = pen.width / 2
    if pen.corners == ROUND and straight < 0.99:
        yield _dot(at, half)
    elif abs(turn) > 1e-6:
        outer = -half if turn > 0 else half
        x, y = at
        points = [
            at,
            (x - one[1] * outer, y + one[0] * outer),
            (x - other[1] * outer, y + other[0] * outer),
        ]
        if pen.corners == SHARP and 2 / (1 + straight) <= pen.furthest**2:
            reach = outer / (1 + straight)
            points.insert(2, (x - (one[1] + other[1]) * reach, y + (one[0] + other[0]) * reach))
        yield polygon(*points)


def _dot(at: Point, radius: float) -> list[PathSegment]:
    angles = [2 * math.pi * number / ROUND_LINES for number in range(ROUND_LINES)]
    return polygon(
        *((at[0] + radius * math.cos(angle), at[1] + radius * math.sin(angle)) for angle in angles)
    )


def shown(line: Edge, clips: Sequence[Shape]) -> Iterator[Edge]:
    """The parts of a line that lie inside of all shapes."""
    (x0, y0), (x1, y1) = line
    dx, dy = x1 - x0, y1 - y0
    # Where the line crosses an edge of a shape, which shape, and in which direction.
    steps: list[tuple[float, int, int]] = []
    for number, clip in enumerate(clips):
        for (a0, b0), (a1, b1) in clip.edges:
            before, after = dx * (b0 - y0) - dy * (a0 - x0), dx * (b1 - y0) - dy * (a1 - x0)
            if (before > 0) != (after > 0):
                x, y = _between((a0, b0), (a1, b1), before / (before - after))
                place = ((x - x0) * dx + (y - y0) * dy) / (dx * dx + dy * dy)
                steps.append((place, number, 1 if after > 0 else -1))
    windings = [0] * len(clips)
    outside, last = len(clips), 0.0
    for place, number, change in [*sorted(steps), (1.0, -1, 0)]:
        end = min(max(place, last), 1.0)
        if not outside and end > last:
            yield _between(*line, last), _between(*line, end)
        last = end
        if number >= 0:
            was_inside = clips[number].is_inside(windings[number])
            windings[number] += change
            outside += was_inside - clips[number].is_inside(windings[number])


def dashes(path: Sequence[PathSegment], matrix: Matrix, pen: Pen) -> Iterator[Edge]:
    """The dashes of a line, with their ends."""
    reach = pen.width / 2 if pen.ends in (ROUND, SQUARE) else 0
    for points, is_closed in _parts(path, MATRIX_IDENTITY):
        for dash in _dashes(points, is_closed, pen):
            for start, end in pairwise(dash):
                length = math.dist(start, end)
                if length and (reach or length > SHORTEST_DASH):
                    part = reach / length
                    yield (
                        apply_matrix_pt(matrix, _between(start, end, -part)),
                        apply_matrix_pt(matrix, _between(start, end, 1 + part)),
                    )


def lines(path: Sequence[PathSegment], matrix: Matrix) -> Iterator[Edge]:
    """What a pen draws along the path."""
    for part, is_closed in _parts(path, matrix):
        yield from _edges(part, is_closed)


def _edges(points: list[Point], is_closed: bool) -> Iterator[Edge]:
    return pairwise([*points, points[0]] if is_closed else points)


def _parts(path: Sequence[PathSegment], matrix: Matrix) -> Iterator[tuple[list[Point], bool]]:
    """The points of each part, and whether it is closed. Curves become short lines."""
    points: list[Point] = []
    is_closed = False
    for kind, *numbers in path:
        if kind == "h":
            if points and not is_closed:
                yield points, True
                # The next line can go on from here.
                points = points[:1]
            is_closed = True
            continue
        is_closed = False
        step = [apply_matrix_pt(matrix, point) for point in batched(numbers, 2, strict=True)]
        if kind == "m":
            if len(points) > 1:
                yield points, False
            points = step
        elif kind == "l" or not points:
            points.extend(step)
        else:
            start, end = points[-1], step[-1]
            if kind == "c":
                first, second = step[0], step[1]
            else:
                first, second = (start, step[0]) if kind == "v" else (step[0], end)
            points.extend(_curve(start, first, second, end))
    if len(points) > 1:
        yield points, False


def _curve(start: Point, first: Point, second: Point, end: Point) -> Iterator[Point]:
    fewest, most = CURVE_LINES
    length = math.dist(start, first) + math.dist(first, second) + math.dist(second, end)
    count = int(max(fewest, min(most, math.sqrt(length))))
    for step in range(1, count):
        t = step / count
        a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t**3
        yield (
            a * start[0] + b * first[0] + c * second[0] + d * end[0],
            a * start[1] + b * first[1] + c * second[1] + d * end[1],
        )
    yield end


def bounds(points: Sequence[Point]) -> Rect:
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    return min(xs), min(ys), max(xs), max(ys)


def contains(area: Rect, point: Point) -> bool:
    return area[0] <= point[0] <= area[2] and area[1] <= point[1] <= area[3]


def common(one: Rect, other: Rect) -> Rect | None:
    left, bottom = max(one[0], other[0]), max(one[1], other[1])
    right, top = min(one[2], other[2]), min(one[3], other[3])
    return (left, bottom, right, top) if left < right and bottom < top else None


def size(area: Rect) -> float:
    return (area[2] - area[0]) * (area[3] - area[1])
