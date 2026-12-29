"""Turns the characters of a page into lines of text.

A PDF page says which character stands where, and hardly ever where a word, a line or
a table ends. That follows here from the distances. Columns of a table keep their
distance as spaces, because an empty cell must not move a value into the next column.
"""

import math
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from itertools import groupby
from operator import attrgetter
from statistics import median
from typing import NamedTuple

from nuruiq_engine.sections import SUBSCRIPT, SUPERSCRIPT

# Distances, as parts of the font size.
WORD_GAP = 0.18
COLUMN_GAP = 1.0
WALL_GAP = 0.05
SAME_LINE = 0.15
# Lines are further apart than this, and raised characters closer.
RAISED = 0.7
PARAGRAPH_GAP = 2.0

# A character at the far end of a huge page must not make a line of a million spaces.
MAX_LINE_COLUMNS = 400
# Text of this length that continues on the next line makes a column, not a table.
PROSE_CHARACTERS = 20
MIN_PROSE_LINES = 4
MAX_TEXT_COLUMNS = 6


class Glyph(NamedTuple):
    """A character, where it starts, and in which direction and how far it leads."""

    x: float
    y: float
    dx: float
    dy: float
    size: float
    text: str
    # How far it was moved up or down on purpose.
    rise: float = 0


class _Char(NamedTuple):
    # Along the line of text, whatever its direction on the page.
    start: float
    end: float
    baseline: float
    size: float
    text: str
    rise: float


class _Segment(NamedTuple):
    """Characters with no wide gap between them."""

    start: float
    end: float
    baseline: float
    size: float
    text: str


_Line = list[_Segment]


_Point = tuple[float, float]


def page_text(
    glyphs: Iterable[Glyph], warnings: set[str], walls: Iterable[tuple[_Point, _Point]] = ()
) -> str:
    """The text of one page, in the order in which a person reads it.

    Walls are lines on the page that can stand between two cells of a table.
    """
    directions: dict[int, list[Glyph]] = defaultdict(list)
    for glyph in glyphs:
        directions[round(math.degrees(math.atan2(glyph.dy, glyph.dx))) % 360].append(glyph)
    # A table on its side, or a note along the margin, is a text of its own.
    texts = []
    for group in sorted(directions.values(), key=len, reverse=True):
        angle = _angle(group)
        texts.append(_text(_turned(group, angle), _Walls(walls, angle), warnings))
    return "\n\n".join(text for text in texts if text)


def _angle(glyphs: list[Glyph]) -> float:
    # Not the rounded angle: over a whole line, half a degree is a line height.
    angle = median(math.atan2(glyph.dy, glyph.dx) for glyph in glyphs)
    return math.pi if abs(abs(angle) - math.pi) < 0.01 else angle


def _turned(glyphs: list[Glyph], angle: float) -> list[_Char]:
    """Turn the page until the text is level."""
    cos, sin = math.cos(angle), math.sin(angle)
    chars = []
    for x, y, dx, dy, size, text, rise in glyphs:
        start, baseline = x * cos + y * sin, y * cos - x * sin
        chars.append(_Char(start, start + math.hypot(dx, dy), baseline, size, text, rise))
    return chars


class _Walls:
    """The lines that stand upright beside a text."""

    def __init__(self, walls: Iterable[tuple[_Point, _Point]], angle: float) -> None:
        cos, sin = math.cos(angle), math.sin(angle)
        found: dict[float, list[tuple[float, float]]] = defaultdict(list)
        for (x0, y0), (x1, y1) in walls:
            first, second = x0 * cos + y0 * sin, x1 * cos + y1 * sin
            low, high = sorted((y0 * cos - x0 * sin, y1 * cos - x1 * sin))
            if abs(first - second) < high - low:
                found[round((first + second) / 2, 1)].append((low, high))
        self.places = sorted(found)
        # From which height to which, without overlaps.
        self.reaches: dict[float, tuple[list[float], list[float]]] = {}
        for place, reaches in found.items():
            lows: list[float] = []
            highs: list[float] = []
            for low, high in sorted(reaches):
                if highs and low <= highs[-1]:
                    highs[-1] = max(high, highs[-1])
                else:
                    lows.append(low)
                    highs.append(high)
            self.reaches[place] = lows, highs

    def divide(self, one: _Char, other: _Char) -> bool:
        """Whether one stands between two characters."""
        if other.start - one.end < WALL_GAP * other.size:
            return False  # The line crosses a word.
        height = one.baseline + 0.3 * one.size
        first, last = bisect_left(self.places, one.end), bisect_right(self.places, other.start)
        for place in self.places[first:last]:
            lows, highs = self.reaches[place]
            number = bisect_right(lows, height) - 1
            if number >= 0 and height <= highs[number]:
                return True
        return False


def _text(chars: list[_Char], walls: _Walls, warnings: set[str]) -> str:
    rows = _rows(chars, warnings)
    lines = [line for row in rows if (line := _line(row, walls, warnings))]
    widths = [char.end - char.start for char in chars if not char.text.isspace()]
    if not lines or not widths:
        return ""
    if any(unicodedata.bidirectional(char.text[0]) in ("R", "AL") for char in chars if char.text):
        # Stands in the order of the page, so words and numbers can be the wrong way round.
        warnings.add("right_to_left")
    unit = max(median(widths), 0.01)
    return "\n\n".join(_print(block, unit) for block in _blocks(lines, warnings))


# Lines.


def _rows(chars: list[_Char], warnings: set[str]) -> list[list[_Char]]:
    """Characters on the same baseline, from top to bottom, each row from left to right."""
    rows: list[list[_Char]] = []
    for char in sorted(chars, key=lambda char: (-char.baseline, char.start)):
        if rows:
            first = rows[-1][0]
            if first.baseline - char.baseline <= SAME_LINE * min(first.size, char.size):
                rows[-1].append(char)
                continue
        rows.append([char])
    for row in rows:
        row.sort(key=attrgetter("start"))
    return _with_raised(rows, warnings)


def _with_raised(rows: list[list[_Char]], warnings: set[str]) -> list[list[_Char]]:
    """Put raised and lowered characters into the line that they belong to."""
    kept: list[list[_Char]] = [[] for _ in rows]
    moved: list[tuple[int, list[_Char]]] = []
    starts = [[char.start for char in row] for row in rows]
    for number, row in enumerate(rows):
        for group in _groups(row):
            # Where it stands if it was moved on purpose.
            origin = group[0].baseline - group[0].rise
            places = []
            for other in range(max(0, number - 6), min(len(rows), number + 7)):
                if other != number and _belongs(group, row, rows[other], starts[other]):
                    baseline = rows[other][0].baseline
                    is_origin = bool(group[0].rise) and (
                        abs(baseline - origin) <= SAME_LINE * group[0].size
                    )
                    places.append((not is_origin, abs(baseline - row[0].baseline), other))
            place = min(places, default=None)
            if len(places) > 1 and all(is_other for is_other, *_ in places):
                # Between two lines, it could be an exponent of the one or an index of the other.
                warnings.add("shifted_text")
            if place is None:
                kept[number].extend(group)
                continue
            baseline = rows[place[2]][0].baseline
            table = SUPERSCRIPT if row[0].baseline > baseline else SUBSCRIPT
            changed = [
                char._replace(baseline=baseline, text=char.text.translate(table)) for char in group
            ]
            moved.append((place[2], changed))
    for number, group in moved:
        kept[number].extend(group)
    return [sorted(row, key=attrgetter("start")) for row in kept if row]


def _groups(row: list[_Char]) -> Iterator[list[_Char]]:
    group: list[_Char] = []
    for char in row:
        if group and char.start - group[-1].end > WORD_GAP * char.size:
            yield group
            group = []
        group.append(char)
    if group:
        yield group


def _belongs(group: list[_Char], row: list[_Char], other: list[_Char], starts: list[float]) -> bool:
    """Whether the group is raised or lowered next to a larger character of the other row."""
    place = bisect_left(starts, group[0].start)
    for index, touches in ((place - 1, "end"), (place, "start")):
        if not 0 <= index < len(other):
            continue
        neighbour = other[index]
        height = abs(neighbour.baseline - group[0].baseline)
        if touches == "end":
            distance = group[0].start - neighbour.end
        else:
            distance = neighbour.start - group[-1].end
        smaller = group[0].size < 0.85 * neighbour.size or (
            # Raised without being made smaller.
            group[0].size < 1.05 * neighbour.size
            and len(group) <= 3
            # What is raised follows the rest.
            and (len(row) < len(other) or (touches == "end" and len(row) == len(other)))
        )
        if (
            smaller
            and SAME_LINE * neighbour.size < height < RAISED * neighbour.size
            and abs(distance) < 0.3 * neighbour.size
            and not neighbour.text.isspace()
        ):
            return True
    return False


def _line(row: list[_Char], walls: _Walls, warnings: set[str]) -> _Line:
    segments: _Line = []
    parts: list[str] = []
    first = previous = None
    space = False
    for char in row:
        if char.text.isspace():
            space = True
            continue
        if first is None or previous is None:
            first = char
        else:
            width = min(char.end - char.start, previous.end - previous.start)
            if char.text == previous.text and char.start - previous.start < 0.3 * width:
                continue  # Printed twice to look bold, or as a shadow.
            gap = char.start - previous.end
            if gap < -0.6 * width and char.text.isalnum() and previous.text.isalnum():
                # One text on top of another. Their characters are mixed now.
                warnings.add("overlapping_text")
            size = max(char.size, previous.size)
            if gap > COLUMN_GAP * size or walls.divide(previous, char):
                segments.append(_segment(first, previous, parts))
                first, parts = char, []
            elif gap > WORD_GAP * size or (space and gap > 0.05 * size):
                parts.append(" ")
        parts.append(char.text)
        previous, space = char, False
    if first and previous:
        segments.append(_segment(first, previous, parts))
    return segments


def _segment(first: _Char, last: _Char, parts: list[str]) -> _Segment:
    return _Segment(first.start, last.end, first.baseline, first.size, "".join(parts))


# Columns.


def _is_prose(segment: _Segment) -> bool:
    words = re.findall(r"[^\W\d]{2,}", segment.text)
    return len(segment.text) >= PROSE_CHARACTERS and len(words) > 2


def _blocks(lines: list[_Line], warnings: set[str], depth: int = 1) -> list[list[_Line]]:
    """Separate columns of running text, or a sentence would continue in the wrong one."""
    border = _border(lines) if depth < MAX_TEXT_COLUMNS else None
    if border is None:
        return [lines]
    blocks: list[list[_Line]] = []
    # A title or a table across the columns ends them.
    for across, group in groupby(
        lines, lambda line: any(segment.start < border < segment.end for segment in line)
    ):
        together = list(group)
        left = [part for line in together if (part := [s for s in line if s.start < border])]
        right = [part for line in together if (part := [s for s in line if s.start >= border])]
        if not across and _has_prose(left) and _has_prose(right):
            warnings.add("columns_separated")
            blocks += [left, *_blocks(right, warnings, depth + 1)]
        else:
            blocks.append(together)
    return blocks


def _has_prose(lines: list[_Line]) -> bool:
    """Mostly running text. The row of a table has some long cells among short ones."""
    prose = [_is_prose(segment) for line in lines for segment in line]
    return sum(prose) >= max(MIN_PROSE_LINES, len(prose) / 2)


def _border(lines: list[_Line]) -> float | None:
    """Where a second column of text starts, if there is one."""
    prose = [segment for line in lines for segment in line if _is_prose(segment)]
    if len(prose) < 2 * MIN_PROSE_LINES:
        return None
    unit = max(median(segment.size for segment in prose), 0.01)
    starts = Counter(round(segment.start / unit) for segment in prose)
    borders = []
    for place, _ in starts.most_common(6):
        near = [s for s in prose if abs(round(s.start / unit) - place) <= 1]
        border = min(segment.start for segment in near) - 0.01 * unit
        before = sum(segment.end <= border for segment in prose)
        across = sum(segment.start < border < segment.end for segment in prose)
        # A few centred lines also start at the same place, but others run across it.
        if min(len(near), before) >= max(MIN_PROSE_LINES, across):
            borders.append(border)
    return min(borders, default=None)


# Output.


def _print(lines: list[_Line], unit: float) -> str:
    left = min(segment.start for line in lines for segment in line)
    printed: list[str] = []
    baseline = lines[0][0].baseline
    for line in lines:
        if baseline - line[0].baseline > PARAGRAPH_GAP * line[0].size:
            printed.append("")
        baseline = line[0].baseline
        text = ""
        for segment in line:
            column = min(MAX_LINE_COLUMNS, round((segment.start - left) / unit))
            # At least two, so that a column differs from a word.
            text = text.ljust(max(column, len(text) + 2) if text else column) + segment.text
        printed.append(text)
    return "\n".join(printed)
