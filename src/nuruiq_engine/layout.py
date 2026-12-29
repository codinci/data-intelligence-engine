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
from collections.abc import Callable, Collection, Iterable, Iterator
from itertools import accumulate, groupby, product
from operator import attrgetter, itemgetter
from statistics import median
from typing import NamedTuple

from nuruiq_engine.sections import SUBSCRIPT, SUPERSCRIPT, ExtractionError

# Distances, as parts of the font size.
WORD_GAP = 0.18
COLUMN_GAP = 1.0
WALL_GAP = 0.05
NUMBER_GAP = 0.1
# In points.
SAME_PLACE = 0.05
# No small mark is longer than this, and the dots of a line are closer to each other.
MARK_CELL = 12.0
SAME_LINE = 0.15
# Lines are further apart than this, and raised characters closer.
RAISED = 0.7
# A raised character this far from a line can still belong to it.
FAR_RAISED = 1.05
TOUCHING = 0.3
# How high a digit is.
DIGIT_HEIGHT = 0.65
# If a second line is not further away than so many times the distance of the first, a number
# can belong to both. Beside words that is common, and seldom in doubt.
UNCLEAR = 2.5
UNCLEAR_WORD = 1.5
SMALLER = 0.85
# Longer text of the same size, or far away, is a line of its own.
MAX_RAISED = 5
# So is smaller text that is longer than this.
LONGEST_RAISED = 20
# Beside something this much larger, such as a bracket, it can also be a line of its own.
SMALLEST = 0.3
MAX_STEPS = 3
# Nobody looks for a number behind more spaces than this.
MAX_SPACES = 50
MARKS = frozenset(chr(mark) for table in (SUPERSCRIPT, SUBSCRIPT) for mark in table.values())
# Nothing is raised from these.
NO_BASE = frozenset("([{<>=+/|\N{MULTIPLICATION SIGN}\N{DIVISION SIGN}\N{PLUS-MINUS SIGN}")
PARAGRAPH_GAP = 2.0

# For one page: how often a gap is compared with a line on the page.
MAX_EFFORT = 5_000_000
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
    # -1 if it is mirrored, so that its upper side is on the right of its direction.
    up: int = 1


_Point = tuple[float, float]


class Wall(NamedTuple):
    """A line on the page that can stand between two cells of a table."""

    start: _Point
    end: _Point
    # Half of its thickness.
    half: float = 0
    # When it was painted, and how.
    number: int = 0
    look: object = None
    # Whether it hides a line below it, and whether it is only a dash of one.
    hides: bool = False
    is_dash: bool = False
    # Or something small, which can be a dot of one.
    is_mark: bool = False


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
# Where a line stands, from which height to which, and the line itself.
_Upright = tuple[float, float, float, Wall]
_IsSeen = Callable[[Wall, _Point], bool]
DIGITS = frozenset("0123456789")
SIGNS = frozenset("+-\N{MINUS SIGN}\N{EN DASH}\N{HYPHEN}\N{NON-BREAKING HYPHEN}")
NUMERIC = DIGITS | SIGNS | frozenset(".,")


def page_text(
    glyphs: Iterable[Glyph],
    warnings: set[str],
    walls: Collection[Wall] = (),
    is_seen: _IsSeen = lambda _wall, _point: True,
) -> str:
    """The text of one page, in the order in which a person reads it.

    Whether a line shows at some point is only asked where it can divide something.
    """
    directions: dict[tuple[int, int], list[Glyph]] = defaultdict(list)
    for glyph in glyphs:
        angle = round(math.degrees(math.atan2(glyph.dy, glyph.dx))) % 360
        directions[angle, glyph.up].append(glyph)
    # A table on its side, or a note along the margin, is a text of its own.
    texts = []
    for (_, up), group in sorted(directions.items(), key=lambda one: len(one[1]), reverse=True):
        turn = _Turn(_angle(group), up)
        texts.append(_text(_turned(group, turn), _Walls(walls, turn, is_seen), warnings))
    return "\n\n".join(text for text in texts if text)


def _angle(glyphs: list[Glyph]) -> float:
    # Not the rounded angle: over a whole line, half a degree is a line height.
    angle = median(math.atan2(glyph.dy, glyph.dx) for glyph in glyphs)
    return math.pi if abs(abs(angle) - math.pi) < 0.01 else angle


class _Turn:
    """Turns the page until a text is level, and not mirrored."""

    def __init__(self, angle: float, up: int) -> None:
        self.cos, self.sin, self.up = math.cos(angle), math.sin(angle), up

    def __call__(self, point: _Point) -> _Point:
        x, y = point
        return x * self.cos + y * self.sin, (y * self.cos - x * self.sin) * self.up

    def back(self, along: float, height: float) -> _Point:
        height *= self.up
        return along * self.cos - height * self.sin, along * self.sin + height * self.cos


def _turned(glyphs: list[Glyph], turn: _Turn) -> list[_Char]:
    chars = []
    for x, y, dx, dy, size, text, rise, _ in glyphs:
        start, baseline = turn((x, y))
        chars.append(_Char(start, start + math.hypot(dx, dy), baseline, size, text, rise))
    return chars


class _Walls:
    """The lines that stand upright beside a text."""

    def __init__(self, walls: Collection[Wall], turn: _Turn, is_seen: _IsSeen) -> None:
        self.turn, self.is_seen = turn, is_seen
        found: dict[float, list[tuple[float, float, Wall]]] = defaultdict(list)
        self.widest = 0.0
        # The small ones, by the places on a grid.
        self.marks: dict[tuple[int, int], list[_Upright]] = defaultdict(list)
        for wall in walls:
            (first, low), (second, high) = turn(wall.start), turn(wall.end)
            low, high = min(low, high), max(low, high)
            if abs(first - second) >= high - low:
                continue
            if wall.is_mark:
                cell = int(first // MARK_CELL), int(low // MARK_CELL)
                self.marks[cell].append((round((first + second) / 2, 2), low, high, wall))
            else:
                found[round((first + second) / 2, 2)].append((low, high, wall))
                self.widest = max(self.widest, wall.half)
        self.places = sorted(found)
        self.effort = 0
        # From which height to which each of them stands, and how high it or one before it
        # reaches.
        self.reaches: dict[float, tuple[list[tuple[float, float, Wall]], list[float]]] = {}
        for place, reaches in found.items():
            reaches.sort(key=itemgetter(0))
            self.reaches[place] = reaches, list(accumulate((one[1] for one in reaches), max))

    def divide(self, one: _Char, other: _Char, warnings: set[str]) -> bool:
        """Whether one stands between two characters."""
        gap, slack = other.start - one.end, 0.03 * other.size
        is_number = {one.text, other.text} <= NUMERIC and (_is_digit(one) or _is_digit(other))
        if gap < WALL_GAP * other.size and not is_number:
            return False  # The line crosses a word.
        middle = one.baseline + 0.3 * one.size
        found = list(self._near(one, other, slack))
        if is_number:
            found += self._marks_near(one, other, slack)
        for place, low, high, wall in found:
            if not (wall.is_dash or wall.is_mark) and not low <= middle <= high:
                continue
            height = min(max(middle, low), high)
            if not self.is_seen(wall, self.turn.back(place, height)):
                continue
            self._spend(len(found))
            if any(
                later.hides
                and later.number > wall.number
                and later.half >= wall.half + abs(there - place) - SAME_PLACE
                and bottom <= height <= top
                for there, bottom, top, later in found
            ):
                continue
            if gap < WALL_GAP * other.size or wall.is_mark:
                # One number that is crossed by a line, or two in narrow cells. And a mark
                # can be a part of a line, or not.
                warnings.add("overlapping_text")
            return gap > 0.01 * other.size
        return False

    def _near(self, one: _Char, other: _Char, slack: float) -> Iterator[_Upright]:
        """The lines that reach the gap between two characters, at any height of a digit."""
        bottom, top = one.baseline, one.baseline + DIGIT_HEIGHT * one.size
        left, right = one.end - slack, other.start + slack
        for index in range(bisect_left(self.places, left - self.widest), len(self.places)):
            place = self.places[index]
            if place > right + self.widest:
                break
            self._spend()
            reaches, highest = self.reaches[place]
            for number in range(bisect_right(reaches, top, key=itemgetter(0)) - 1, -1, -1):
                if highest[number] < bottom:
                    break
                self._spend()
                low, high, wall = reaches[number]
                # Only a thick line reaches the gap from further away.
                if high >= bottom and wall.half >= max(left - place, place - right):
                    yield place, low, high, wall

    def _marks_near(self, one: _Char, other: _Char, slack: float) -> Iterator[_Upright]:
        if not self.marks:
            return
        bottom, top = one.baseline, one.baseline + DIGIT_HEIGHT * one.size
        left, right = one.end - slack, other.start + slack
        columns = range(int(left // MARK_CELL) - 1, int(right // MARK_CELL) + 2)
        rows = range(int(bottom // MARK_CELL) - 2, int(top // MARK_CELL) + 2)
        self._spend(len(columns) * len(rows))
        found = []
        for cell in product(columns, rows):
            marks = self.marks.get(cell, ())
            self._spend(len(marks))
            found += [
                (place, low, high, wall)
                for place, low, high, wall in marks
                if wall.half >= max(left - place, place - right)
            ]
        found.sort(key=itemgetter(0, 1))
        for number, mark in enumerate(found):
            place, low, high, _ = mark
            # One alone can be anything. It takes another one above or below it.
            beside = found[max(0, number - 1) : number] + found[number + 1 : number + 2]
            if (
                low <= top
                and high >= bottom
                and any(
                    abs(there - place) < SAME_PLACE and (above >= high or below <= low)
                    for there, above, below, _ in beside
                )
            ):
                yield mark

    def _spend(self, effort: int = 1) -> None:
        self.effort += effort
        if self.effort > MAX_EFFORT:
            raise ExtractionError("too_large", "A page has too many lines.")


def _is_digit(char: _Char) -> bool:
    return char.text in DIGITS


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
    plain = [char for char in chars if not char.rise]
    if 0 < len(plain) < len(chars):
        plain += _with_marked([char for char in chars if char.rise], _by_baseline(plain), warnings)
        chars = plain
    rows = _by_baseline(chars)
    for _ in range(MAX_STEPS):
        # What touches a raised digit, such as the charge of an ion, comes after it.
        rows, has_moved = _with_raised(rows, warnings)
        if not has_moved:
            break
    return rows


def _by_baseline(chars: list[_Char]) -> list[list[_Char]]:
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
    return rows


def _with_marked(chars: list[_Char], rows: list[list[_Char]], warnings: set[str]) -> list[_Char]:
    """Characters that the file itself moves up or down, back in their line where they have one."""
    result: list[_Char] = []
    order = sorted(chars, key=lambda char: (char.rise, char.rise - char.baseline, char.start))
    lines = [([char.start for char in row], row) for row in reversed(rows)]
    heights = [row[0].baseline for _, row in lines]
    for _, same in groupby(order, lambda char: (char.rise, round(char.baseline, 1))):
        for group in _groups(list(same)):
            first = group[0]
            origin = first.baseline - first.rise
            slack = SAME_LINE * first.size
            low, high = bisect_left(heights, origin - slack), bisect_right(heights, origin + slack)
            near = (
                neighbour
                for starts, row in lines[low:high]
                for neighbour, distance in _neighbours(group, row, starts)
                if abs(distance) < TOUCHING * neighbour.size
            )
            neighbour = next(near, None)
            most = FAR_RAISED if len(group) <= MAX_RAISED else RAISED
            if neighbour is None:
                # Not close to anything, but nothing except spaces stands between them.
                before = (_before(first, row, starts) for starts, row in lines[low:high])
                neighbour = next((one for one in before if one), None)
            if neighbour is None or abs(first.rise) > most * neighbour.size:
                if low < high and any(map(_is_digit, group)):
                    warnings.add("shifted_text")
                result += group
                continue
            is_smaller = first.size < SMALLER * neighbour.size
            if abs(first.rise) > (0.05 if is_smaller else SAME_LINE) * neighbour.size:
                group = _shifted(group, neighbour.baseline)
            result += group
    return result


def _before(char: _Char, row: list[_Char], starts: list[float]) -> _Char | None:
    """What stands in another row before a smaller character, if only spaces follow it."""
    after = char.start
    last = bisect_left(starts, after)
    for found in reversed(row[max(0, last - MAX_SPACES) : last]):
        if abs(after - found.end) >= TOUCHING * char.size:
            break
        if not found.text.isspace():
            return found if char.size < SMALLER * found.size and found.text not in NO_BASE else None
        after = found.start
    return None


def _shifted(group: list[_Char], baseline: float) -> list[_Char]:
    table = SUPERSCRIPT if group[0].baseline > baseline else SUBSCRIPT
    # A dash before or after a number is a minus.
    table = {**table, ord("\N{EN DASH}"): table[ord("-")]}
    if not all(ord(letter) in table for char in group for letter in char.text):
        # Only the numbers of a longer text, because a word would become unreadable.
        table = {letter: table[letter] for letter in map(ord, "0123456789+-\N{MINUS SIGN}")}
    return [
        char._replace(baseline=baseline, text=char.text.translate(table), rise=0) for char in group
    ]


def _with_raised(rows: list[list[_Char]], warnings: set[str]) -> tuple[list[list[_Char]], bool]:
    """Put raised and lowered characters into the line that they belong to."""
    kept: list[list[_Char]] = [[] for _ in rows]
    moved: list[tuple[int, list[_Char]]] = []
    starts = [[char.start for char in row] for row in rows]
    # Where the group of each character starts.
    firsts = [[group[0] for group in _groups(row) for _ in group] for row in rows]
    for number, row in enumerate(rows):
        for group in _groups(row):
            places = []
            for other in range(max(0, number - 6), min(len(rows), number + 7)):
                if other == number:
                    continue
                height = abs(rows[other][0].baseline - row[0].baseline)
                for neighbour, distance in _neighbours(group, rows[other], starts[other]):
                    if (
                        abs(distance) < TOUCHING * neighbour.size
                        and height < FAR_RAISED * neighbour.size
                    ):
                        places.append((height, other, neighbour))
            smaller = [
                one
                for one in places
                if group[0].size < SMALLER * one[2].size and len(group) <= LONGEST_RAISED
            ]
            place = min(smaller, default=None, key=itemgetter(0))
            if place is None:
                # Raised without being made smaller.
                same = [one for one in places if one not in smaller]
                place = _follows(group, same, number, rows, starts, firsts)
                if place and _is_digit(place[2]) and group[0].text.isalpha():
                    # Or the digits are raised before it, as in the name of an isotope.
                    warnings.add("shifted_text")
            if place is None or place[0] >= RAISED * place[2].size:
                kept[number].extend(group)
                continue
            if place[0] < SAME_PLACE:
                moved.append((place[1], group))
                continue
            has_digits = any(map(_is_digit, group))
            if has_digits and place[0] <= SAME_LINE * place[2].size:
                # Hardly raised at all.
                warnings.add("shifted_text")
            if has_digits and group[0].size < SMALLEST * place[2].size:
                warnings.add("shifted_text")
            origin, line = group[0].baseline - group[0].rise, rows[place[1]][0].baseline
            if has_digits and group[0].rise and abs(origin - line) > SAME_LINE * place[2].size:
                # The file itself says that it belongs to another line.
                warnings.add("shifted_text")
            if has_digits and any(
                other != place[1]
                and height < place[0] * (UNCLEAR if _is_digit(neighbour) else UNCLEAR_WORD)
                for height, other, neighbour in places
            ):
                # Between two lines, it could be an exponent of the one or an index of the other.
                warnings.add("shifted_text")
            moved.append((place[1], _shifted(group, rows[place[1]][0].baseline)))
    for number, group in moved:
        kept[number].extend(group)
    return [sorted(row, key=attrgetter("start")) for row in kept if row], bool(moved)


_Place = tuple[float, int, _Char]


def _follows(
    group: list[_Char],
    places: list[_Place],
    number: int,
    rows: list[list[_Char]],
    starts: list[list[float]],
    firsts: list[list[_Char]],
) -> _Place | None:
    """What a character of the same size is raised from: whatever stands before it.

    In `10` and a raised `-12`, neither the size nor the length says which one is raised. But
    the first one of such a chain stands on the line.
    """
    for place in sorted(places, key=itemgetter(0)):
        height, other, neighbour = place
        if (
            len(group) > MAX_RAISED
            or height >= RAISED * neighbour.size
            or not SMALLER * neighbour.size <= group[0].size < 1.05 * neighbour.size
            or neighbour.start >= group[0].start
        ):
            continue
        # Go back from one to the other until nothing stands before it.
        current = other
        index = bisect_left(starts[other], group[0].start) - 1
        for _ in range(MAX_RAISED):
            first = firsts[current][index]
            opposite = number if current == other else other
            index = bisect_left(starts[opposite], first.start) - 1
            if index < 0 or rows[opposite][index].text.isspace():
                break
            if abs(first.start - rows[opposite][index].end) > TOUCHING * first.size:
                break
            current = opposite
        if current == other:
            return place
    return None


def _neighbours(
    group: list[_Char], row: list[_Char], starts: list[float]
) -> Iterator[tuple[_Char, float]]:
    """The characters before and after a group in another row, and how far away they are."""
    place = after = bisect_left(starts, group[0].start)
    first, last = max(0, place - MAX_SPACES), min(len(row), place + MAX_SPACES)

    # Whether there is a space in between makes no difference to a reader.
    def is_narrow(space: _Char, width: float) -> bool:
        # The space can be as large as the number that something is raised from.
        reach = TOUCHING * min(max(group[0].size, space.size), 2 * group[0].size) / SMALLER
        return space.text.isspace() and width < reach

    while place > first and is_narrow(row[place - 1], group[0].start - starts[place - 1]):
        place -= 1
    while after < last and is_narrow(row[after], starts[after] - group[-1].end):
        after += 1
    if place and not row[place - 1].text.isspace() and row[place - 1].text not in NO_BASE:
        base = place - 1
        while base and row[base].text in MARKS and place - base <= MAX_RAISED:
            base -= 1
        yield row[base], group[0].start - row[place - 1].end
    if after < len(row) and row[after].text.isalnum():
        yield row[after], row[after].start - group[-1].end


def _groups(row: list[_Char]) -> Iterator[list[_Char]]:
    group: list[_Char] = []
    for char in row:
        if group and char.start - group[-1].end > WORD_GAP * char.size:
            yield group
            group = []
        group.append(char)
    if group:
        yield group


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
            if (
                (_is_digit(char) or char.text in SIGNS)
                and _is_digit(previous)
                and gap < WORD_GAP * size
                and min(char.size, previous.size) < SMALLER * size
            ):
                # Hardly raised, or on the height of another line by chance.
                warnings.add("shifted_text")
            # Inside of a number, a space has to be wide enough to be seen.
            is_number = _is_digit(previous) and char.text in NUMERIC
            narrow = NUMBER_GAP if is_number else WALL_GAP
            if gap > COLUMN_GAP * size or walls.divide(previous, char, warnings):
                segments.append(_segment(first, previous, parts))
                first, parts = char, []
            elif gap > WORD_GAP * size or (space and gap > narrow * size):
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
