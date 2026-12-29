"""Shapes on a PDF page, and which points lie inside them."""

import math
from collections.abc import Iterator, Sequence
from itertools import batched, pairwise
from typing import NamedTuple

from pdfminer.utils import Matrix, PathSegment, Point, Rect, apply_matrix_pt

NOWHERE = (0.0, 0.0, -1.0, -1.0)
# A curve becomes this many lines.
CURVE_LINES = 6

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
        return winding % 2 == 1 if self.evenodd else winding != 0

    @property
    def is_rectangle(self) -> bool:
        return self.is_level and len(self.edges) == 4


def rectangle(area: Rect) -> list[PathSegment]:
    left, bottom, right, top = area
    return [("m", left, bottom), ("l", right, bottom), ("l", right, top), ("l", left, top), ("h",)]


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


def bar(line: Edge, width: float) -> list[PathSegment]:
    """What a pen of this width leaves along a line."""
    (x0, y0), (x1, y1) = line
    length = math.hypot(x1 - x0, y1 - y0)
    if not length:
        return []
    dx, dy = (y0 - y1) / length * width / 2, (x1 - x0) / length * width / 2
    return [
        ("m", x0 + dx, y0 + dy),
        ("l", x1 + dx, y1 + dy),
        ("l", x1 - dx, y1 - dy),
        ("l", x0 - dx, y0 - dy),
        ("h",),
    ]


def sides(path: Sequence[PathSegment], matrix: Matrix) -> list[float]:
    return [math.dist(*edge) for edge in lines(path, matrix)]


def lines(path: Sequence[PathSegment], matrix: Matrix) -> Iterator[Edge]:
    """What a pen draws along the path."""
    for part, is_closed in _parts(path, matrix):
        yield from _edges(part, is_closed)


def _edges(points: list[Point], is_closed: bool) -> Iterator[Edge]:
    return pairwise([*points, points[0]] if is_closed else points)


def _parts(path: Sequence[PathSegment], matrix: Matrix) -> Iterator[tuple[list[Point], bool]]:
    """The points of each part, and whether it is closed. Curves become short lines."""
    points: list[Point] = []
    for kind, *numbers in path:
        if kind == "h":
            if len(points) > 1:
                yield points, True
                # The next line can go on from here.
                points = points[:1]
            continue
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
    for step in range(1, CURVE_LINES):
        t = step / CURVE_LINES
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
