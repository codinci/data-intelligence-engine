"""What a reader sees on a page of a PDF file.

A page is a program that draws. pdfminer.six runs it; this module notes every character
that is drawn, and what is drawn on top of it. pdfminer also leaves out much without a
word: here, whatever is missing or damaged leaves a warning.
"""

import math
import unicodedata
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from itertools import batched, pairwise
from typing import Any, NamedTuple, cast

from pdfminer.cmapdb import CMap, IdentityCMap, IdentityCMapByte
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
from pdfminer.psparser import LIT, PSEOF, PSKeyword, keyword_name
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
from nuruiq_engine.layout import Glyph
from nuruiq_engine.sections import MARK, SYMBOL_FONTS, ExtractionError

CHUNK = 1024 * 1024
MAX_PAGE_GLYPHS = 200_000
# For one page: how often a character is compared with what is drawn on top of it.
MAX_EFFORT = 20_000_000
# A drawing can contain drawings, which can contain drawings. Each one costs this much.
DRAWING_EFFORT = 1_000
# Coordinates beyond this are nonsense, and could overflow.
FAR_AWAY = 1e6
# Thinner lines than this do not hide a character, and thicker ones do not divide a table.
THICK = 1.5
WALL = 3.0
MAX_WALLS = 100_000
SQUARE = shapes.rectangle((0, 0, 1, 1))

# How each mode paints the characters. Four more modes also cut out what is drawn later.
FILL, STROKE = "fill", "stroke"
PAINTS = ((FILL,), (STROKE,), (FILL, STROKE), ())
CUTTING = range(4, 8)
VISIBLE, UNSEEN, COVERED = range(3)
EVEN_ODD, NONZERO = "even-odd", "nonzero"
# Places in a character, as parts of its width and of the font size.
MIDDLE = ((0.5, 0.1), (0.5, 0.4))
ALL_OVER = (*MIDDLE, (0.1, 0.05), (0.9, 0.05), (0.1, 0.6), (0.9, 0.6))
FORM, NOTE = LIT("Form"), LIT("Note")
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


class State(NamedTuple):
    """The part of the graphics state that decides what a reader sees."""

    # Where things show: inside this area, and inside all of these shapes.
    clip: Rect
    clips: tuple[shapes.Shape, ...] = ()
    # Or only inside these characters, which appear if something is painted there.
    letters: tuple[int, ...] = ()
    fill: float = 1
    stroke: float = 1
    # Mixed with what is below, or partly masked.
    is_mixed: bool = False
    is_masked: bool = False
    # What is drawn in a group lies on top of the group, not of the page: from this character on.
    first: int = 0

    def shows_below(self, paint: str) -> bool:
        opacity = self.fill if paint == FILL else self.stroke
        return opacity < 1 or self.is_mixed or self.is_masked

    def shows(self, point: Point) -> bool:
        return shapes.contains(self.clip, point) and all(one.contains(point) for one in self.clips)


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
        self.glyphs: list[Glyph] = []
        self.states: list[int] = []
        self.has_graphics = False
        # Whether a picture fills the page, as in a scanned document.
        self.is_scan = False
        # Whether each open mark, or drawing with a layer, is hidden by itself or by others.
        self.marks: list[bool] = []
        self.area: Rect = page.mediabox
        self.state = State(self.area)
        self.base = MATRIX_IDENTITY
        # The rule of the clip that the next path sets, and the characters of the next one.
        self.clips_next: str | None = None
        self.cutting: list[int] = []
        # Lines along the sides of the page, which divide the cells of tables.
        self.walls: set[shapes.Edge] = set()
        # Characters that nothing covers so far, by their place on a grid.
        self.uncovered: dict[tuple[int, int], list[int]] = {}
        self.cell = 1.0
        self.effort = 0

    def begin_page(self, page: PDFPage, ctm: Matrix) -> None:
        crop, media = page.cropbox, page.mediabox
        area = (
            max(crop[0], media[0]), max(crop[1], media[1]),
            min(crop[2], media[2]), min(crop[3], media[3]),
        )  # fmt: skip
        self.area = apply_matrix_rect(ctm, area)
        self.state = State(self.area)
        self.base = ctm
        self.cell = max(self.area[2] - self.area[0], self.area[3] - self.area[1], 1.0) / 50

    def seen(self, warnings: set[str]) -> list[Glyph]:
        """The characters that a reader sees."""
        allowed = {VISIBLE}
        if self.is_scan and UNSEEN in self.states:
            # The picture shows what this text says, if it was recognised well.
            warnings.add("recognized_text")
            allowed.add(UNSEEN)
        seen = []
        for glyph, state in zip(self.glyphs, self.states, strict=True):
            if state in allowed:
                seen.append(glyph)
            elif not glyph.text.isspace():
                warnings.add("hidden_text")
        return seen

    # Text.

    def add_text(self, parts: Sequence[object], state: PDFTextState) -> None:
        font, size = cast(PDFFont, state.font), state.fontsize
        matrix = mult_matrix(state.matrix, cast(Matrix, self.ctm))
        a, b, c, d, _, _ = matrix
        vertical = font.is_vertical()
        scaling = 1.0 if vertical else state.scaling * 0.01
        word_space = 0 if font.is_multibyte() else state.wordspace
        height = abs(size) * (math.hypot(a, b) if vertical else math.hypot(c, d))
        opacities = {FILL: self.state.fill, STROKE: self.state.stroke}
        paints = PAINTS[state.render % 4]
        visible = VISIBLE if any(opacities[paint] > 0 for paint in paints) else UNSEEN
        if self.is_hidden or self.state.letters or not scaling:
            # Letters cut out of other letters cannot be read.
            visible = COVERED
        x, y = state.linematrix
        for part in parts:
            if isinstance(part, int | float):
                shift = -part * 0.001 * size * scaling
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
                number = len(self.glyphs)
                self._add(origin, along, advance, height, text, visible, rise)
                if state.render in CUTTING and len(self.glyphs) > number:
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

    def _add(
        self,
        origin: tuple[float, float],
        along: tuple[float, float],
        advance: float,
        height: float,
        text: str,
        state: int,
        rise: float,
    ) -> None:
        length = math.hypot(*along)
        if not text:
            return
        if not height or not length:
            if not text.isspace():
                self.warnings.add("hidden_text")
            return
        x, y = origin
        # An accent has no width. For others it is unknown, so take the usual one.
        width = advance * length or (0.01 if unicodedata.combining(text[0]) else 0.5) * height
        dx, dy = along[0] / length * width, along[1] / length * width
        if not all(abs(value) < FAR_AWAY for value in (x, y, dx, dy, height, rise)):
            state, x, y, dx, dy, height, rise = COVERED, 0, 0, 1, 0, 1, 0
        if len(self.glyphs) == MAX_PAGE_GLYPHS:
            raise ExtractionError("too_large", "A page has too much text.")
        glyph = Glyph(x, y, dx, dy, height, text, rise)
        middle = _inside(glyph, 0.5, 0.25)
        self.spend(sum(len(one.edges) for one in self.state.clips))
        if not self.state.shows(middle):
            state = COVERED
        elif state != COVERED:
            self.uncovered.setdefault(self._cell(*middle), []).append(len(self.glyphs))
        self.glyphs.append(glyph)
        self.states.append(state)

    def _cell(self, x: float, y: float) -> tuple[int, int]:
        left, bottom, _, _ = self.area
        return int((x - left) / self.cell), int((y - bottom) / self.cell)

    @property
    def is_hidden(self) -> bool:
        return bool(self.marks) and self.marks[-1]

    def mark(self, hidden: bool) -> None:
        self.marks.append(hidden or self.is_hidden)

    def spend(self, effort: int) -> None:
        self.effort += effort
        if self.effort > MAX_EFFORT:
            raise ExtractionError("too_large", "A page has too many drawings.")

    # What lies on top of the text.

    def cover(self, path: Sequence[PathSegment], state: int, evenodd: bool = False) -> None:
        """Note which characters disappear below a shape."""
        points = [point for _, *numbers in path for point in batched(numbers, 2, strict=True)]
        if not points or self.is_hidden or self.state.letters:
            return
        matrix = cast(Matrix, self.ctm)
        self.spend(len(points) // 10)
        area = shapes.common(apply_matrix_rect(matrix, shapes.bounds(points)), self.state.clip)
        if area is None:
            return
        left, bottom, right, top = area
        columns, rows = zip(self._cell(left, bottom), self._cell(right, top), strict=True)
        shape = None
        for column in range(columns[0], columns[1] + 1):
            for row in range(rows[0], rows[1] + 1):
                self.spend(1)
                found = self.uncovered.get((column, row))
                if not found or found[-1] < self.state.first:
                    continue
                shape = shape or shapes.shape(path, matrix, evenodd)
                if shape is None:
                    return
                self.spend(len(found))
                rest = []
                for index in found:
                    if index >= self.state.first and self._hides(shape, self.glyphs[index]):
                        self.states[index] = max(state, self.states[index])
                    else:
                        rest.append(index)
                self.uncovered[column, row] = rest

    def _hides(self, shape: shapes.Shape, glyph: Glyph) -> bool:
        # More than a line that strikes it out. Another shape than a bar or a cell has to
        # cover it from side to side, because it may be the outline of the same letter.
        places = MIDDLE if shape.is_level else ALL_OVER
        for along, up in places:
            point = _inside(glyph, along, up)
            if not shapes.contains(shape.around, point):
                return False
        self.spend(len(places) * sum(len(one.edges) for one in (shape, *self.state.clips)))
        return all(
            shape.contains(point) and self.state.shows(point)
            for point in (_inside(glyph, along, up) for along, up in places)
        )

    def paint_path(
        self,
        graphicstate: PDFGraphicState,
        stroke: bool,
        fill: bool,
        evenodd: bool,
        path: Sequence[PathSegment],
    ) -> None:
        self.has_graphics = True
        matrix = cast(Matrix, self.ctm)
        if self.state.letters and (fill or stroke):
            self.show_letters(shapes.shape(path, matrix, evenodd))
        if fill:
            if graphicstate.ncs.name != "Pattern" and not self.state.shows_below(FILL):
                self.cover(path, COVERED, evenodd)
            self.spend(len(path))
            before = None
            for left, bottom, right, top in shapes.rectangles(path, matrix):
                corners = (left, bottom), (left, top), (right, top), (right, bottom)
                if right - left < WALL:
                    self._divide(corners[:2])
                elif top - bottom < WALL:
                    self._divide(corners[1:3])
                elif before and 0 < shapes.margin(before, (left, bottom, right, top)) < WALL:
                    # One inside of the other is a frame.
                    for line in pairwise((*corners, corners[0])):
                        self._divide(line)
                before = left, bottom, right, top
        if stroke:
            self.spend(len(path))
            covers = graphicstate.scs.name != "Pattern" and not self.state.shows_below(STROKE)
            for line in shapes.lines(path, matrix):
                self._divide(line)
            for line in shapes.lines(path, MATRIX_IDENTITY) if covers else ():
                bar = shapes.bar(line, graphicstate.linewidth)
                if bar and min(shapes.sides(bar, matrix)) >= THICK:
                    self.cover(bar, COVERED)
        self.end_path(path)

    def _divide(self, line: shapes.Edge) -> None:
        """Note a line that can stand between two cells."""
        (x0, y0), (x1, y1) = line
        width, height = abs(x1 - x0), abs(y1 - y0)
        if self.is_hidden or min(width, height) > 0.1 or max(width, height) < 2 * WALL:
            return
        left, bottom, right, top = shapes.bounds(line)
        slightly_wider = left - 0.1, bottom - 0.1, right + 0.1, top + 0.1
        area = shapes.common(self.state.clip, slightly_wider)
        if area is None:
            return
        left, bottom, right, top = (round(side, 1) for side in area)
        self.walls.add(((left, bottom), (right, top)))
        if len(self.walls) > MAX_WALLS:
            raise ExtractionError("too_large", "A page has too many drawings.")

    # Where things show.

    def end_path(self, path: Sequence[PathSegment]) -> None:
        """A path can limit where everything after it shows."""
        if self.clips_next:
            self.limit(path, self.clips_next == EVEN_ODD)
        self.clips_next = None

    def limit(self, path: Sequence[PathSegment], evenodd: bool = False) -> None:
        if not path:
            return
        self.spend(len(path) + len(self.state.clips))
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

    def show_letters(self, shape: shapes.Shape | None) -> None:
        """Something is painted, and it shows where the letters are cut out."""
        if not shape or not self.state.fill or self.is_hidden:
            return
        for index in self.state.letters:
            self.spend(1 + len(shape.edges))
            middle = _inside(self.glyphs[index], 0.5, 0.25)
            if self.states[index] == UNSEEN and shape.contains(middle) and self.state.shows(middle):
                self.states[index] = VISIBLE

    def picture(self, stream: PDFStream) -> None:
        self.has_graphics = True
        self.show_letters(shapes.shape(SQUARE, cast(Matrix, self.ctm)))
        square = apply_matrix_rect(cast(Matrix, self.ctm), (0, 0, 1, 1))
        area = shapes.common(square, self.state.clip)
        if area and not self.is_hidden and shapes.size(area) > 0.5 * shapes.size(self.area):
            self.is_scan = True
        has_mask = any(resolve1(stream.get(name)) for name in ("SMask", "Mask", "ImageMask", "IM"))
        if not has_mask and not self.state.shows_below(FILL):
            self.cover(SQUARE, UNSEEN)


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
        self.device.state = State(self.device.area)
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
        if self.is_in_text or not all(isinstance(one, int | float) for one in self.argstack):
            self._note_damage()

    def _run(self, item: object) -> None:
        """What pdfminer does, but it passes over all that it does not understand."""
        if not isinstance(item, PSKeyword):
            self.push(cast(Any, item))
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
        if len(values) == count:
            method(*values)
        else:
            self._note_damage()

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
            return
        # What it does not name stays as it was.
        changes: dict[str, Any] = {}
        for key, field in (("ca", "fill"), ("CA", "stroke")):
            if isinstance(opacity := resolve1(entries.get(key)), int | float):
                changes[field] = opacity
        if (mode := resolve1(entries.get("BM"))) is not None:
            first = next(iter(mode), None) if isinstance(mode, list) else mode
            changes["is_mixed"] = getattr(first, "name", "Normal") not in ("Normal", "Compatible")
        if (mask := resolve1(entries.get("SMask"))) is not None:
            changes["is_masked"] = isinstance(mask, dict)
        self.device.state = self.device.state._replace(**changes)
        if (width := resolve1(entries.get("LW"))) is not None:
            self.do_w(width)
        if "Font" in entries:
            # Hardly ever used. The text after it is read with the wrong font.
            self._note_damage()

    def do_w(self, linewidth: object) -> None:
        # pdfminer scales it here. But what counts is the scale when the line is drawn.
        if isinstance(linewidth, int | float):
            self.graphicstate.linewidth = linewidth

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
            hidden = self._is_hidden(self._resource("Properties", props))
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
        self.device.spend(DRAWING_EFFORT)
        marks = len(self.device.marks)
        before = self.device.state
        self.device.mark(self._is_hidden(drawing.get("OC")))
        if getattr(resolve1(drawing.get("Subtype")), "name", "") == "Image":
            self.device.picture(drawing)
        elif "BBox" in drawing:
            matrix = resolve1(drawing.get("Matrix")) or MATRIX_IDENTITY
            self.device.set_ctm(mult_matrix(tuple(map(resolve1, matrix)), self.ctm))
            left, bottom, right, top = map(resolve1, resolve1(drawing["BBox"]))
            self.device.limit(shapes.rectangle((left, bottom, right, top)))
            state = self.device.state
            if resolve1(drawing.get("Group")) and state.shows_below(FILL):
                # The state applies to the group as a whole. Inside, all starts anew.
                if state.fill <= 0:
                    self.device.marks[-1] = True
                self.device.state = State(
                    state.clip, state.clips, state.letters, first=len(self.device.glyphs)
                )
            super().do_Do(xobjid_arg)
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
        self.device.add_text(seq, self.textstate)

    # Drawing.

    def do_F(self) -> None:
        self.do_f()

    def do_sh(self, name: object) -> None:
        self.device.has_graphics = True
        area = shapes.rectangle(self.device.state.clip)
        self.device.show_letters(shapes.shape(area, MATRIX_IDENTITY))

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


def _clean(character: str) -> str:
    """What is drawn, as one character that can be stored."""
    if character == "\N{SOFT HYPHEN}":
        return "-"  # It is only drawn where a word was divided, or for a minus.
    if character.isspace():
        return " "
    if character < " " or "\x7f" <= character < "\xa0" or "\ud800" <= character <= "\uf8ff":
        return MARK
    return character


def _inside(glyph: Glyph, along: float, up: float) -> Point:
    """A point in a character, as parts of its width and of the font size."""
    rise = up * glyph.size / math.hypot(glyph.dx, glyph.dy)
    return (
        glyph.x + glyph.dx * along - glyph.dy * rise,
        glyph.y + glyph.dy * along + glyph.dx * rise,
    )
