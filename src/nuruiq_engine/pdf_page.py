"""What a reader sees on a page of a PDF file.

A page is a program that draws. pdfminer.six runs it; this module notes every character
that is drawn, and what is drawn on top of it. pdfminer also leaves out much without a
word: here, whatever is missing or damaged leaves a warning.
"""

import math
import unicodedata
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from itertools import pairwise
from typing import Any, cast

from pdfminer.cmapdb import CMap, IdentityCMap, IdentityCMapByte
from pdfminer.pdfcolor import PDFColorSpace
from pdfminer.pdfdevice import PDFDevice
from pdfminer.pdffont import PDFFont, PDFTrueTypeFont, PDFUnicodeNotDefined
from pdfminer.pdfinterp import (
    PDFContentParser,
    PDFGraphicState,
    PDFPageInterpreter,
    PDFResourceManager,
    PDFTextState,
)
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import LITERALS_FLATE_DECODE, PDFObjRef, PDFStream, resolve1
from pdfminer.psparser import LIT, PSEOF, PSKeyword, PSLiteral, keyword_name
from pdfminer.utils import (
    MATRIX_IDENTITY,
    Matrix,
    PathSegment,
    Point,
    Rect,
    apply_matrix_pt,
    apply_matrix_rect,
    mult_matrix,
)

from nuruiq_engine import shapes
from nuruiq_engine.blending import FAINT, WHITE, Colour, Group, Layer
from nuruiq_engine.canvas import (
    COVERED,
    FILL,
    SMALLEST_GROUND,
    STROKE,
    THICKEST_LINE,
    UNSEEN,
    VISIBLE,
    Canvas,
    State,
)
from nuruiq_engine.layout import Glyph, Wall
from nuruiq_engine.sections import MARK, SYMBOL_FONTS, ExtractionError

CHUNK = 1024 * 1024
# A drawing can contain drawings, which can contain drawings. Each one costs this much.
DRAWING_EFFORT = 1_000
# Coordinates beyond this are nonsense, and could overflow.
FAR_AWAY = 1e6
# A dash or a corner of a line also costs something.
STROKE_EFFORT = 50
# No operator takes more than a few. Whatever is longer than this is no list of them.
MAX_OPERANDS = 1_000
# Dashes and gaps that together are shorter than this look like a line, or like a screen that
# hides nothing. It depends on how much of it they fill.
SHORT_DASHES = 3.0
DENSE = 0.75
MAX_DASHES = 100
# Where dashes are further apart than this, they divide nothing.
LONG_GAP = 5.0
# Thinner lines than this never hide a character, and those that are thicker
# than THICKEST_LINE do not divide a table.
THICK = 0.5
MAX_WALLS = 100_000
# What is shorter is only a mark, or a part of a dotted line.
SHORTEST_WALL = 2 * THICKEST_LINE
SQUARE = shapes.rectangle((0, 0, 1, 1))

# How each mode paints the characters. Four more modes also cut out what is drawn later.
PAINTS = ((FILL,), (STROKE,), (FILL, STROKE), ())
CUTTING = range(4, 8)
# A colour space that the file does not describe.
UNKNOWN = "unknown"
EVEN_ODD, NONZERO = "even-odd", "nonzero"
FORM, NOTE = LIT("Form"), LIT("Note")
# What the operators need in front of them, where pdfminer accepts anything.
NUMBER, TEXT, NAME, LIST = (int, float), bytes, PSLiteral, list
OPERANDS: dict[str, tuple[Any, ...]] = {
    "Tj": (TEXT,), "_q": (TEXT,), "_w": (NUMBER, NUMBER, TEXT), "TJ": (LIST,),
    "Tf": (NAME, NUMBER), "d": (LIST, NUMBER), "gs": (NAME,), "Do": (NAME,), "sh": (NAME,),
}  # fmt: skip
NUMBERS = {
    "w", "J", "j", "M", "Tc", "Tw", "Tz", "TL", "Tr", "Ts", "Td", "TD", "Tm", "cm",
    "m", "l", "c", "v", "y", "re", "g", "G", "rg", "RG", "k", "K",
}  # fmt: skip
# A flag of fonts whose characters are not the usual letters.
SYMBOLIC = 4


class Resources(PDFResourceManager):
    def get_font(self, objid: object, spec: Mapping[str, object]) -> PDFFont:
        font = super().get_font(objid, spec)
        # Its codes are private to the font. pdfminer takes them for ordinary letters.
        font.is_guess = (  # type: ignore[attr-defined]
            isinstance(font, PDFTrueTypeFont)
            and bool(font.flags & SYMBOLIC)
            and not {"Encoding", "ToUnicode"} & spec.keys()
        )
        # Without widths in the file, pdfminer takes zero for all.
        font.has_widths = any(font.widths.values())  # type: ignore[attr-defined]
        return font


def _is_measured(font: PDFFont, cid: int, text: str) -> bool:
    """Whether the file itself says that a character has no width."""
    return getattr(font, "has_widths", False) and (cid in font.widths or text in font.widths)


class Drawing(PDFDevice):
    """What is drawn on one page."""

    def __init__(
        self,
        resources: PDFResourceManager,
        page: PDFPage,
        hidden_layers: set[int],
        warnings: set[str],
    ) -> None:
        super().__init__(resources)
        self.page = page
        self.hidden_layers = hidden_layers
        self.warnings = warnings
        self.has_graphics = False
        # Pictures that fill most of the page, as in a scanned document.
        self.scans: list[Rect] = []
        # Whether each open mark, or drawing with a layer, is hidden by itself or by others.
        self.marks: list[bool] = []
        self.canvas = Canvas(page.mediabox)
        self.state = State(page.mediabox)
        self.base = MATRIX_IDENTITY
        # The rule of the clip that the next path sets, and the characters of the next one.
        self.clips_next: str | None = None
        self.cutting: list[int] = []
        # Lines along the sides of the page, which divide the cells of tables.
        self.walls: dict[tuple[shapes.Edge, float, int], Wall] = {}
        # And marks that are too small for that, by where they stand and how thick they are.
        self.dots: dict[tuple[shapes.Edge, float], Wall] = {}

    def begin_page(self, page: PDFPage, ctm: Matrix) -> None:
        crop, media = page.cropbox, page.mediabox
        area = (
            max(crop[0], media[0]), max(crop[1], media[1]),
            min(crop[2], media[2]), min(crop[3], media[3]),
        )  # fmt: skip
        self.canvas = Canvas(apply_matrix_rect(ctm, area))
        self.state = State(self.canvas.area)
        self.base = ctm

    def seen(self, warnings: set[str]) -> list[Glyph]:
        """The characters that a reader sees."""
        self.canvas.finish()
        seen = []
        for index, (glyph, state) in enumerate(
            zip(self.canvas.glyphs, self.canvas.states, strict=True)
        ):
            if state == UNSEEN and self.canvas.lies_in(index, self.scans):
                # The picture shows what this text says, if it was recognised well.
                warnings.add("recognized_text")
                seen.append(glyph)
            elif state == VISIBLE:
                seen.append(glyph)
            elif not glyph.text.isspace():
                warnings.add("hidden_text")
        return seen

    # Text.

    def add_text(self, parts: Sequence[object], state: PDFTextState, look: PDFGraphicState) -> None:
        font, size = cast(PDFFont, state.font), state.fontsize
        matrix = mult_matrix(state.matrix, cast(Matrix, self.ctm))
        a, b, c, d, _, _ = matrix
        vertical = font.is_vertical()
        scaling = 1.0 if vertical else state.scaling * 0.01
        word_space = 0 if font.is_multibyte() else state.wordspace
        height = abs(size) * (math.hypot(a, b) if vertical else math.hypot(c, d))
        looks = {
            FILL: (self.state.fill, _colour(look.ncs, look.ncolor)),
            STROKE: (self.state.stroke, _colour(look.scs, look.scolor)),
        }
        layers = [
            self.state.layer(paint, colour)
            for paint in PAINTS[state.render % 4]
            for opacity, colour in (looks[paint],)
            if opacity > FAINT
        ]
        visible = VISIBLE if layers else UNSEEN
        if self.is_hidden or self.state.letters or not scaling:
            # Letters cut out of other letters cannot be read.
            visible = COVERED
        side = -1 if (a * d - b * c) * scaling < 0 and not vertical else 1
        x, y = state.linematrix
        for part in parts:
            if _is_number(part):
                shift = -cast(float, part) * 0.001 * size * scaling
                x, y = (x, y + shift) if vertical else (x + shift, y)
                continue
            if not isinstance(part, bytes):
                self.warnings.add("damaged_content")
                continue
            for cid in _codes(font, part):
                text = self._character(font, cid)
                width = font.char_width(cid)
                if not width and text.isalnum() and not _is_measured(font, cid, text):
                    # Nobody can tell where the next one stands.
                    self.warnings.add("damaged_content")
                    width = 0.5
                advance = width * size * scaling
                origin = apply_matrix_pt(matrix, (x, y + (0 if vertical else state.rise)))
                along = (c, d) if vertical else (a, b)
                rise = 0 if vertical else state.rise * math.hypot(c, d)
                glyph = self._glyph(origin, along, advance, height, text, rise, side)
                if glyph:
                    far = not all(abs(value) < FAR_AWAY for value in (*glyph[:5], rise))
                    if far:
                        glyph = Glyph(0, 0, 1, 0, 1, text)
                    number = self.canvas.add(glyph, COVERED if far else visible, self.state, layers)
                    if state.render in CUTTING:
                        self.cutting.append(number)
                advance += (state.charspace + (word_space if cid == 32 else 0)) * scaling
                x, y = (x, y + advance) if vertical else (x + advance, y)
        state.linematrix = (x, y)

    def _character(self, font: PDFFont, cid: int) -> str:
        try:
            text = font.to_unichr(cid) or MARK
        except (PDFUnicodeNotDefined, ValueError, OverflowError):
            text = MARK
        name = str(getattr(font, "basefont", "")).rpartition("+")[2].partition(",")[0].lower()
        if name in SYMBOL_FONTS and not getattr(font, "unicode_map", None):
            # Looks like something else than what the letters say.
            text = MARK if text.strip() else text
        if getattr(font, "is_guess", False):
            self.warnings.add("characters_guessed")
        clean = "".join(map(_clean, text))
        if MARK in clean:
            self.warnings.add("symbols_unreadable")
        return clean

    def _glyph(
        self,
        origin: tuple[float, float],
        along: tuple[float, float],
        advance: float,
        height: float,
        text: str,
        rise: float,
        side: int,
    ) -> Glyph | None:
        length = math.hypot(*along)
        if not text:
            return None
        if not height or not length:
            if not text.isspace():
                self.warnings.add("hidden_text")
            return None
        # An accent has no width. For others it is unknown, so take the usual one.
        width = advance * length or (0.01 if unicodedata.combining(text[0]) else 0.5) * height
        dx, dy = along[0] / length * width, along[1] / length * width
        return Glyph(*origin, dx, dy, height, text, rise, side)

    @property
    def is_hidden(self) -> bool:
        return bool(self.marks) and self.marks[-1]

    def mark(self, hidden: bool) -> None:
        self.marks.append(hidden or self.is_hidden)

    # What lies on top of the text.

    def paint(
        self,
        path: Sequence[PathSegment],
        paint: str,
        colour: Colour,
        *,
        evenodd: bool = False,
        has_holes: bool = False,
        is_picture: bool = False,
    ) -> None:
        """Paint a shape. It can hide a text, or show where letters are cut out."""
        opacity = self.state.fill if paint == FILL else self.state.stroke
        if self.is_hidden or opacity <= FAINT:
            return
        matrix = cast(Matrix, self.ctm)
        if self.state.letters:
            self.canvas.show_letters(
                path, matrix, self.state, paint, colour, evenodd=evenodd, has_holes=has_holes
            )
        else:
            self.canvas.paint(
                path, matrix, self.state, paint, colour,
                evenodd=evenodd, has_holes=has_holes, is_picture=is_picture,
            )  # fmt: skip

    def paint_path(
        self,
        graphicstate: PDFGraphicState,
        stroke: bool,
        fill: bool,
        evenodd: bool,
        path: Sequence[PathSegment],
    ) -> None:
        self.has_graphics = True
        if fill and self.state.fill > FAINT:
            colour = _colour(graphicstate.ncs, graphicstate.ncolor)
            has_holes = graphicstate.ncs.name == "Pattern"
            self.canvas.painted += 1
            self.canvas.spend(len(path))
            self.paint(path, FILL, colour, evenodd=evenodd, has_holes=has_holes)
            layer = self.state.layer(FILL, None if has_holes else colour)
            self._note_walls(self._narrow_parts(path), layer, hides=not has_holes)
            self._note_marks(path, layer)
        if stroke and self.state.stroke > FAINT:
            colour = _colour(graphicstate.scs, graphicstate.scolor)
            has_holes = graphicstate.scs.name == "Pattern"
            self.canvas.painted += 1
            self.canvas.spend(len(path))
            self._stroke(path, _pen(graphicstate), colour, has_holes)
        self.end_path(path)

    def _stroke(
        self, path: Sequence[PathSegment], pen: shapes.Pen, colour: Colour, has_holes: bool
    ) -> None:
        matrix = cast(Matrix, self.ctm)
        scale = max(math.hypot(*matrix[:2]), math.hypot(*matrix[2:4]))
        widest = pen.width * scale
        is_dashed = shapes.longest_gap(pen) * scale > LONG_GAP
        lines = shapes.dashes(path, matrix, pen) if is_dashed else shapes.lines(path, matrix)
        layer = self.state.layer(STROKE, None if has_holes else colour)
        self._note_walls(
            ((line, widest) for line in lines),
            layer,
            hides=not has_holes and not pen.dashes,
            is_dashed=is_dashed,
        )
        if not is_dashed:
            has_ends = pen.ends in (shapes.ROUND, shapes.SQUARE)
            self._note_marks(path, layer, widest / 2, has_ends=has_ends)
        if 0 < sum(pen.dashes) * scale < SHORT_DASHES:
            has_holes |= shapes.density(pen) < DENSE
            pen = pen._replace(dashes=())
        thick = THICK if self.canvas.uncovered else SMALLEST_GROUND
        if self.state.letters or widest >= thick:
            for piece in shapes.strokes(path, pen):
                self.canvas.spend(STROKE_EFFORT)
                self.paint(piece, STROKE, colour, has_holes=has_holes)

    # Lines between the cells of tables.

    def _narrow_parts(self, path: Sequence[PathSegment]) -> Iterator[tuple[shapes.Edge, float]]:
        """The parts of a filled shape that look like lines, and how thick they are."""
        before = None
        for area in shapes.rectangles(path, cast(Matrix, self.ctm)):
            left, bottom, right, top = area
            thickness = shapes.margin(before, area) if before else 0
            if right - left < THICKEST_LINE:
                middle = (left + right) / 2
                yield ((middle, bottom), (middle, top)), right - left
            elif top - bottom < THICKEST_LINE:
                middle = (bottom + top) / 2
                yield ((left, middle), (right, middle)), top - bottom
            elif before and 0 < thickness < THICKEST_LINE:
                # One inside of the other is a frame.
                left, bottom, right, top = (
                    (one + other) / 2 for one, other in zip(before, area, strict=True)
                )
                corners = (left, bottom), (left, top), (right, top), (right, bottom)
                for line in pairwise((*corners, corners[0])):
                    yield line, thickness
            before = area

    def _note_walls(
        self,
        lines: Iterable[tuple[shapes.Edge, float]],
        layer: Layer,
        *,
        hides: bool,
        is_dashed: bool = False,
    ) -> None:
        if self.is_hidden:
            return
        hides &= layer.is_plain
        look = Wall((0, 0), (0, 0), 0, self.canvas.painted, (layer, None), hides, is_dashed)
        for line, thickness in lines:
            self.canvas.spend(STROKE_EFFORT if is_dashed else 1)
            self._note_wall(line, look._replace(half=min(thickness, THICKEST_LINE) / 2))

    def _note_marks(
        self,
        path: Sequence[PathSegment],
        layer: Layer,
        around: float = 0,
        *,
        has_ends: bool = True,
    ) -> None:
        """Small things that stand alone. Several of them can make a dotted line."""
        if self.is_hidden:
            return
        look = Wall((0, 0), (0, 0), 0, self.canvas.painted, (layer, self.state), is_mark=True)
        for area in shapes.small_parts(path, cast(Matrix, self.ctm), SHORTEST_WALL):
            left, bottom, right, top = area
            wide, high = right - left, top - bottom
            if around and not has_ends and not (wide and high):
                # A line is only thicker than its path, not longer.
                wide, high = (wide, 2 * around) if wide else (2 * around * bool(high), high)
            else:
                wide, high = wide + 2 * around, high + 2 * around
            x, y = (left + right) / 2, (bottom + top) / 2
            self.canvas.spend(1)
            if not (wide and high) or len(self.dots) >= MAX_WALLS:
                continue
            for edge, thick in (
                (((x, y - high / 2), (x, y + high / 2)), wide),
                (((x - wide / 2, y), (x + wide / 2, y)), high),
            ):
                if thick < THICKEST_LINE and math.dist(*edge) < 2 * SHORTEST_WALL:
                    mark = look._replace(start=edge[0], end=edge[1], half=thick / 2)
                    self.dots[edge, thick] = mark

    def _note_wall(self, line: shapes.Edge, look: Wall) -> None:
        (x0, y0), (x1, y1) = line
        width, height = abs(x1 - x0), abs(y1 - y0)
        shortest = 0 if look.is_dash else SHORTEST_WALL
        if min(width, height) > 0.1 or max(width, height) < shortest:
            return
        left, bottom, right, top = shapes.bounds(line)
        slightly_wider = left - 0.1, bottom - 0.1, right + 0.1, top + 0.1
        area = shapes.common(self.state.clip, slightly_wider)
        if area is None:
            return
        left, bottom, right, top = (round(side, 2) for side in area)
        self.canvas.spend(sum(len(one.edges) for one in self.state.clips))
        for part in shapes.shown(((left, bottom), (right, top)), self.state.clips):
            self.canvas.spend(1)
            # One line can be painted on top of another. Then a part of both can show.
            time = 0 if look.hides else look.number
            self.walls[part, look.half, time] = look._replace(start=part[0], end=part[1])
        if len(self.walls) > MAX_WALLS:
            raise ExtractionError("too_large", "A page has too many drawings.")

    @property
    def all_walls(self) -> list[Wall]:
        return [*self.walls.values(), *self.dots.values()]

    def is_seen(self, wall: Wall, point: Point) -> bool:
        """A line in the colour of the page still shows if what is beside it has another one."""
        x, y = point
        is_upright = abs(wall.end[1] - wall.start[1]) > abs(wall.end[0] - wall.start[0])

        def across(far: float) -> list[Point]:
            return [(x + n, y) if is_upright else (x, y + n) for n in (0, -far, far)]

        layer, state = cast(tuple[Layer, State | None], wall.look)
        number = wall.number
        if state:
            # For small marks nobody has looked yet where they show.
            self.canvas.spend(sum(len(one.edges) for one in state.clips))
            if not state.shows(point):
                return False
        if all(self.canvas.is_covered(layer, number, one) for one in across(0.8 * wall.half)):
            return False
        beside = across(wall.half + 0.3)[1:]
        return any(self.canvas.stands_out(layer, number, one) for one in beside)

    # Where things show.

    def end_path(self, path: Sequence[PathSegment]) -> None:
        """A path can limit where everything after it shows."""
        if self.clips_next:
            self.limit(path, self.clips_next == EVEN_ODD)
        self.clips_next = None

    def limit(self, path: Sequence[PathSegment], evenodd: bool = False) -> None:
        if not path:
            return
        self.canvas.spend(len(path) + len(self.state.clips))
        shape = shapes.shape(path, cast(Matrix, self.ctm), evenodd)
        area = shapes.common(shape.around, self.state.clip) if shape else None
        self.state = self.state._replace(clip=area or shapes.NOWHERE)
        if shape and not shape.is_rectangle:
            self.state = self.state._replace(clips=(*self.state.clips, shape))

    def limit_to_letters(self) -> None:
        """At the end of a text that cuts out what is drawn after it."""
        if self.cutting:
            self.state = self.state._replace(letters=tuple(self.cutting))
            self.cutting = []

    def picture(self, stream: PDFStream) -> None:
        self.has_graphics = True
        square = apply_matrix_rect(cast(Matrix, self.ctm), (0, 0, 1, 1))
        area = shapes.common(square, self.state.clip)
        if area and not self.is_hidden and shapes.size(area) > 0.5 * shapes.size(self.canvas.area):
            self.scans = [*self.scans[-9:], area]
        has_mask = any(resolve1(stream.get(name)) for name in ("SMask", "Mask", "ImageMask", "IM"))
        self.canvas.painted += 1
        self.paint(SQUARE, FILL, None, has_holes=has_mask, is_picture=True)


class Interpreter(PDFPageInterpreter):
    """Adds what pdfminer leaves out: transparency, layers, clipping, and signs of damage."""

    device: Drawing

    def __init__(self, resources: PDFResourceManager, drawing: Drawing) -> None:
        super().__init__(resources, drawing)
        self.saved: list[State] = []
        self.inherited: tuple[PDFTextState, PDFGraphicState] | None = None
        self.is_in_text = False
        self.compatible = 0

    def subinterp(self) -> "Interpreter":
        inner = cast(Interpreter, super().subinterp())
        inner.inherited = self.textstate.copy(), self.graphicstate.copy()
        return inner

    def init_state(self, ctm: Matrix) -> None:
        super().init_state(ctm)
        self.graphicstate.linewidth = 1
        if self.inherited:
            self.textstate, self.graphicstate = self.inherited
            self.textstate.reset()

    def draw_note(self, page: PDFPage, entries: Mapping[str, object]) -> None:
        """Draw a note or a form field where it stands, if the file says how."""
        look = resolve1((resolve1(entries.get("AP")) or {}).get("N"))
        if isinstance(look, dict):
            # One for each state, such as that of a check box.
            look = resolve1(look.get(getattr(resolve1(entries.get("AS")), "name", None)))
        if not isinstance(look, PDFStream) or "BBox" not in look or "Rect" not in entries:
            return
        self.init_resources({} if look.get("Resources") else page.resources)
        self.init_state(self.device.base)
        self.device.state = State(self.device.canvas.area)
        matrix = tuple(map(resolve1, resolve1(look.get("Matrix")) or MATRIX_IDENTITY))
        box = apply_matrix_rect(matrix, tuple(map(resolve1, resolve1(look["BBox"]))))
        x0, y0, x1, y1 = map(resolve1, resolve1(entries["Rect"]))
        place = min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
        if box[2] <= box[0] or box[3] <= box[1]:
            return
        # Its box fills the place.
        wide = (place[2] - place[0]) / (box[2] - box[0])
        high = (place[3] - place[1]) / (box[3] - box[1])
        fit = (wide, 0, 0, high, place[0] - box[0] * wide, place[1] - box[1] * high)
        self.ctm = mult_matrix(fit, self.device.base)
        look.attrs["Subtype"] = FORM
        self.xobjmap = {NOTE.name: look}
        self.device.mark(self._is_hidden(entries.get("OC")))
        self.do_Do(NOTE)
        self.device.marks.pop()

    def execute(self, streams: Sequence[object]) -> None:
        usable = []
        for stream in map(resolve1, streams):
            if not isinstance(stream, PDFStream) or not _is_complete(stream):
                self._note_damage()
            if not isinstance(stream, PDFStream) or stream.objid in self.parent_stream_ids:
                continue
            usable.append(stream)
            if stream.objid is not None:
                self.stream_ids.add(stream.objid)
        with suppress(PSEOF):
            parser = PDFContentParser(usable)
            with suppress(PSEOF):
                while True:
                    self._run(parser.nextobject()[1])
            # Something that was begun is not finished, so the end is missing.
            if parser.context or parser._parse1 != parser._parse_main:
                self._note_damage()
        # Numbers that belong to nothing are common, and harmless.
        if self.is_in_text or not all(map(_is_number, self.argstack)):
            self._note_damage()

    def _run(self, item: object) -> None:
        """What pdfminer does, but it passes over all that it does not understand."""
        if not isinstance(item, PSKeyword):
            self.push(cast(Any, item))
            if len(self.argstack) > MAX_OPERANDS:
                self._note_damage()
                del self.argstack[: MAX_OPERANDS // 2]
            return
        name = str(keyword_name(item))
        for sign, word in (("*", "_a"), ('"', "_w"), ("'", "_q")):
            name = name.replace(sign, word)
        method = getattr(self, f"do_{name}", None)
        if method is None:
            if not self.compatible:
                self._note_damage()
            self.argstack = []
            return
        count = method.__func__.__code__.co_argcount - 1
        values = self.pop(count)
        kinds = (NUMBER,) * count if name in NUMBERS else OPERANDS.get(name)
        if len(values) == count and (not kinds or all(map(_fits, values, kinds))):
            method(*values)
        else:
            self._note_damage()
        # Whatever is left belongs to nothing.
        self.argstack = []

    def _note_damage(self) -> None:
        self.device.warnings.add("damaged_content")

    def do_BX(self) -> None:
        self.compatible += 1

    def do_EX(self) -> None:
        self.compatible -= 1

    # Graphics state.

    def do_q(self) -> None:
        super().do_q()
        self.saved.append(self.device.state)

    def do_Q(self) -> None:
        super().do_Q()
        if self.saved:
            self.device.state = self.saved.pop()

    def do_gs(self, name: object) -> None:
        entries = resolve1(self._resource("ExtGState", name))
        if not isinstance(entries, dict):
            self._note_damage()
            return
        # What it does not name stays as it was.
        changes: dict[str, Any] = {}
        for key, field in (("ca", "fill"), ("CA", "stroke")):
            if (opacity := self._number(entries, key)) is not None:
                changes[field] = opacity
        if (mode := resolve1(entries.get("BM"))) is not None:
            first = next(iter(mode), None) if isinstance(mode, list) else mode
            changes["mode"] = getattr(first, "name", "Normal")
        if (mask := resolve1(entries.get("SMask"))) is not None:
            changes["is_masked"] = isinstance(mask, dict)
        self.device.state = self.device.state._replace(**changes)
        for key, field in (
            ("LW", "linewidth"),
            ("LC", "linecap"),
            ("LJ", "linejoin"),
            ("ML", "miterlimit"),
        ):
            if (value := self._number(entries, key)) is not None:
                setattr(self.graphicstate, field, value)
        if isinstance(value := resolve1(entries.get("D")), list) and len(value) == 2:
            self.do_d(resolve1(value[0]), resolve1(value[1]))
        if "Font" in entries:
            # Hardly ever used. The text after it is read with the wrong font.
            self._note_damage()

    def _number(self, entries: Mapping[str, object], key: str) -> Any:  # noqa: ANN401
        value = resolve1(entries.get(key))
        if value is None or _is_number(value):
            return value
        self._note_damage()
        return None

    def do_d(self, dash: Any, phase: Any) -> None:  # noqa: ANN401
        if not isinstance(dash, list) or not all(map(_is_number, (*dash, phase))):
            self._note_damage()
        super().do_d(dash, phase)

    def do_cs(self, name: object) -> None:
        self._change_space("ncs", "ncolor", name)

    def do_CS(self, name: object) -> None:
        self._change_space("scs", "scolor", name)

    def _change_space(self, space: str, colour: str, name: object) -> None:
        # pdfminer keeps the old one if it does not know the new one, and the colour as well.
        found = self.csmap.get(getattr(name, "name", ""))
        setattr(self.graphicstate, space, found or PDFColorSpace(UNKNOWN, 1))
        # Each kind starts with black. With inks that the file describes, it is not certain.
        first = None
        if found and found.name.startswith(("DeviceG", "DeviceR", "Cal", "ICC")):
            first = [0] * found.ncomponents if found.ncomponents < 4 else None
        elif found and found.name == "DeviceCMYK":
            first = [0, 0, 0, 1]
        setattr(self.graphicstate, colour, first)

    def do_scn(self) -> None:
        self._check_colour(self.graphicstate.ncs)
        self.graphicstate.ncolor = cast(Any, None)
        super().do_scn()

    def do_SCN(self) -> None:
        self._check_colour(self.graphicstate.scs)
        self.graphicstate.scolor = cast(Any, None)
        super().do_SCN()

    def _check_colour(self, space: PDFColorSpace) -> None:
        values = self.argstack
        if space.name not in ("Pattern", UNKNOWN) and (
            len(values) != space.ncomponents or not all(map(_is_number, values))
        ):
            self._note_damage()

    def do_w(self, linewidth: object) -> None:
        # pdfminer scales it here. But what counts is the scale when the line is drawn.
        self.graphicstate.linewidth = cast(float, linewidth)

    def _resource(self, kind: str, name: object) -> object:
        found = resolve1(self.resources.get(kind)) if self.resources else None
        key = getattr(name, "name", None)
        return found.get(key) if isinstance(found, dict) else None

    # Layers.

    def do_BMC(self, tag: object) -> None:
        self.device.mark(False)

    def do_BDC(self, tag: object, props: object) -> None:
        hidden = False
        if getattr(tag, "name", "") == "OC":
            layer = self._resource("Properties", props)
            if layer is None:
                self._note_damage()
            hidden = self._is_hidden(layer)
        self.device.mark(hidden)

    def do_EMC(self) -> None:
        if self.device.marks:
            self.device.marks.pop()

    def _is_hidden(self, layer: object) -> bool:
        if isinstance(layer, PDFObjRef) and layer.objid in self.device.hidden_layers:
            return True
        group = resolve1(layer)
        if not isinstance(group, dict):
            return False
        if rule := resolve1(group.get("VE")):
            return not self._applies(rule)
        members = group.get("OCGs")
        several = resolve1(members)
        layers = several if isinstance(several, list) else [members]
        off = [
            one.objid in self.device.hidden_layers for one in layers if isinstance(one, PDFObjRef)
        ]
        policy = getattr(resolve1(group.get("P")), "name", "AnyOn")
        if not off:
            return False
        if policy == "AllOn":
            return any(off)
        if policy == "AnyOff":
            return not any(off)
        return not all(off) if policy == "AllOff" else all(off)

    def _applies(self, rule: object) -> bool:
        """A rule such as [/And layer [/Not layer]]."""
        parts = resolve1(rule)
        if not isinstance(parts, list):
            return not self._is_hidden(rule)
        name, *rest = (getattr(resolve1(parts[0]), "name", ""), *parts[1:])
        results = [self._applies(one) for one in rest]
        if name == "Not":
            return not any(results)
        return any(results) if name == "Or" else all(results)

    def do_Do(self, xobjid_arg: Any) -> None:  # noqa: ANN401
        name = getattr(xobjid_arg, "name", None)
        drawing = resolve1(self.xobjmap.get(name))
        if not isinstance(drawing, PDFStream):
            self.device.warnings.add("damaged_content")
            return
        self.device.canvas.spend(DRAWING_EFFORT)
        marks = len(self.device.marks)
        before = self.device.state
        self.device.mark(self._is_hidden(drawing.get("OC")))
        kind = getattr(resolve1(drawing.get("Subtype")), "name", "Form")
        if kind == "Image":
            self.device.picture(drawing)
        elif kind == "Form" and "BBox" in drawing:
            matrix = tuple(map(resolve1, resolve1(drawing.get("Matrix")) or MATRIX_IDENTITY))
            left, bottom, right, top = map(resolve1, resolve1(drawing["BBox"]))
            # pdfminer does not follow references here.
            drawing.attrs |= {
                "Subtype": FORM, "Matrix": list(matrix), "BBox": [left, bottom, right, top]
            }  # fmt: skip
            self.device.set_ctm(mult_matrix(matrix, self.ctm))
            self.device.limit(shapes.rectangle((left, bottom, right, top)))
            state = self.device.state
            if isinstance(together := resolve1(drawing.get("Group")), dict):
                # The state applies to the group as a whole. Inside, all starts anew.
                if state.fill <= FAINT:
                    self.device.marks[-1] = True
                group = Group(
                    len(self.device.canvas.glyphs),
                    state.mode,
                    min(1, state.fill),
                    state.is_masked,
                    bool(resolve1(together.get("I"))),
                )
                self.device.state = State(
                    state.clip, state.clips, state.letters, groups=(*state.groups, group)
                )
            super().do_Do(xobjid_arg)
        else:
            self._note_damage()
        # Whatever the drawing changed ends with it.
        del self.device.marks[marks:]
        self.device.state = before
        self.device.set_ctm(self.ctm)

    def do_EI(self, obj: object) -> None:
        if isinstance(obj, PDFStream):
            self.device.picture(obj)

    # Text.

    def do_BT(self) -> None:
        super().do_BT()
        self.is_in_text = True

    def do_ET(self) -> None:
        super().do_ET()
        self.is_in_text = False
        self.device.limit_to_letters()

    def do_Tf(self, fontid: Any, fontsize: Any) -> None:  # noqa: ANN401
        if getattr(fontid, "name", None) not in self.fontmap:
            self._note_damage()
        super().do_Tf(fontid, fontsize)

    def do__w(self, aw: Any, ac: Any, s: Any) -> None:  # noqa: ANN401
        # pdfminer forgets the new line.
        self.do_T_a()
        super().do__w(aw, ac, s)

    def do_TJ(self, seq: object) -> None:
        if self.textstate.font is None or not isinstance(seq, list):
            self.device.warnings.add("damaged_content")
            return
        self.device.add_text(seq, self.textstate, self.graphicstate)

    # Drawing.

    def do_F(self) -> None:
        self.do_f()

    def do_sh(self, name: object) -> None:
        self.device.has_graphics = True
        # It may have holes, but usually fills the whole area.
        self.device.canvas.painted += 1
        self.device.set_ctm(MATRIX_IDENTITY)
        self.device.paint(shapes.rectangle(self.device.state.clip), FILL, None, has_holes=True)
        self.device.set_ctm(self.ctm)

    def do_W(self) -> None:
        self.device.clips_next = NONZERO if self.curpath else None

    def do_W_a(self) -> None:
        self.device.clips_next = EVEN_ODD if self.curpath else None

    def do_n(self) -> None:
        self.device.end_path(self.curpath)
        super().do_n()


def _is_complete(stream: PDFStream) -> bool:
    """Whether all of it can be unpacked. pdfminer uses the rest without a word."""
    data = stream.rawdata
    filters = stream.get_filters()
    if not data or not filters or filters[0][0] not in LITERALS_FLATE_DECODE:
        return True
    if stream.decipher and stream.objid is not None and stream.genno is not None:
        data = stream.decipher(stream.objid, stream.genno, data, stream.attrs)
    # Without the header and the checksum: a wrong one of these loses nothing.
    unpacker = zlib.decompressobj(-zlib.MAX_WBITS)
    data = data.lstrip(b"\r\n")[2:]
    try:
        while data and not unpacker.eof:
            unpacker.decompress(data, CHUNK)
            data = unpacker.unconsumed_tail
    except zlib.error:
        return False
    return unpacker.eof


def _codes(font: PDFFont, part: bytes) -> Iterator[int]:
    """The characters of a string, and -1 for a part that stands for none.

    pdfminer passes over such parts, and the rest looks complete.
    """
    cmap = getattr(font, "cmap", None)
    if isinstance(cmap, IdentityCMap):
        yield from font.decode(part)
        if len(part) % 2 and not isinstance(cmap, IdentityCMapByte):
            yield -1
        return
    if not isinstance(cmap, CMap):
        yield from font.decode(part)
        return
    level: Any = cmap.code2cid
    for byte in part:
        level = level.get(byte, -1)
        if isinstance(level, int):
            yield level
            level = cmap.code2cid
    if level is not cmap.code2cid:
        yield -1


def _is_number(value: object) -> bool:
    """For Python, true and false are numbers as well."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _fits(value: object, kind: Any) -> bool:  # noqa: ANN401
    return _is_number(value) if kind is NUMBER else isinstance(value, kind)


def _clean(character: str) -> str:
    """What is drawn, as one character that can be stored."""
    if character == "\N{SOFT HYPHEN}":
        return "-"  # It is only drawn where a word was divided, or for a minus.
    if character.isspace():
        return " "
    if character < " " or "\x7f" <= character < "\xa0" or "\ud800" <= character <= "\uf8ff":
        return MARK
    return character


def _colour(space: PDFColorSpace, value: object) -> Colour:
    values = value if isinstance(value, list | tuple) else [value]
    parts = [float(cast(float, one)) for one in values if _is_number(one)]
    if not parts or len(parts) != len(values):
        return None
    if space.name in ("Separation", "DeviceN"):
        # Nobody knows the ink, but without any there is only the paper.
        return None if any(parts) else WHITE
    if not space.name.startswith(("Device", "Cal", "ICC")):
        return None
    if len(parts) == 4:
        *inks, black = parts
        parts = [1 - min(1, ink + black) for ink in inks]
    elif len(parts) == 1:
        parts *= 3
    # As exact as a screen. Halves go up, unlike with round().
    red, green, blue = (math.floor(255 * min(1, max(0, part)) + 0.5) / 255 for part in parts)
    return red, green, blue


def _pen(state: PDFGraphicState) -> shapes.Pen:
    dashes, phase = state.dash or ((), 0)
    if (
        not isinstance(dashes, list)
        or len(dashes) > MAX_DASHES
        or not all(isinstance(one, int | float) and 0 <= one < FAR_AWAY for one in dashes)
    ):
        dashes = []
    return shapes.Pen(
        max(0.0, state.linewidth),
        cast(int, state.linecap or 0),
        cast(int, state.linejoin or 0),
        cast(float, state.miterlimit or 10),
        tuple(dashes),
        phase if isinstance(phase, int | float) else 0,
    )
