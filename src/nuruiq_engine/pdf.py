"""Text of PDF files.

A PDF file is a program that draws pages. pdfminer.six runs it; this module notes
every character that is drawn, and what is drawn on top of it. The text is what a
reader sees: text that is invisible, outside of the page or below a black bar is left
out with a warning, because somebody may have meant to remove it.

Text of a scanned page comes from a program that recognised it, so it needs review.
"""

import logging
import math
import re
import unicodedata
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from itertools import batched, pairwise
from pathlib import Path
from typing import Any, cast

from billiard.exceptions import SoftTimeLimitExceeded
from pdfminer.pdfdevice import PDFDevice
from pdfminer.pdfdocument import (
    PDFDocument,
    PDFEncryptionError,
    PDFPasswordIncorrect,
    PDFXRefFallback,
)
from pdfminer.pdffont import PDFFont, PDFTrueTypeFont, PDFUnicodeNotDefined
from pdfminer.pdfinterp import PDFGraphicState, PDFPageInterpreter, PDFResourceManager, PDFTextState
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import LITERALS_FLATE_DECODE, PDFObjRef, PDFStream, resolve1
from pdfminer.psparser import PSKeyword, PSKeywordTable, PSLiteralTable, PSSymbolTable
from pdfminer.utils import (
    MATRIX_IDENTITY,
    Matrix,
    PathSegment,
    Rect,
    apply_matrix_pt,
    apply_matrix_rect,
    mult_matrix,
)

from nuruiq_engine.layout import Glyph, page_text
from nuruiq_engine.sections import (
    MARK,
    SECTION_CHARACTERS,
    SYMBOL_FONTS,
    ExtractedSection,
    Extraction,
    ExtractionError,
)

CHUNK = 1024 * 1024
MAX_PAGES = 2_000
MAX_PAGE_GLYPHS = 200_000
MAX_CHARACTERS = 10_000_000
# For one page: how often a character is compared with what is drawn on top of it.
MAX_EFFORT = 20_000_000
# A drawing can contain drawings, which can contain drawings. Each one costs this much.
DRAWING_EFFORT = 1_000
# Coordinates beyond this are nonsense, and could overflow.
FAR_AWAY = 1e6
NOWHERE = (0.0, 0.0, -1.0, -1.0)

DOUBTFUL = {
    "recognized_text",
    "characters_guessed",
    "overlapping_text",
    "right_to_left",
    "damaged_content",
}

# Text that is not painted, or only used to cut out what is behind it.
INVISIBLE = (3, 7)
# Modes that only fill the shapes, so the opacity of fills decides.
FILLED = (0, 4)
VISIBLE, UNSEEN, COVERED = range(3)
ENDSTREAM = b"endstream"
# A flag of fonts whose characters are not the usual letters.
SYMBOLIC = 4

# It reports ordinary defects with parts of the content. Those stay out of our log.
logging.getLogger("pdfminer").propagate = False
logging.getLogger("pdfminer").addHandler(logging.NullHandler())

# It also keeps every name that it ever read. A file with a million names would leave no
# memory for the files after it, so each one starts with the names that pdfminer needs.
NAMES: list[tuple[PSSymbolTable[Any], dict[str | bytes, Any]]] = [
    (PSLiteralTable, dict(PSLiteralTable.dict)),
    (PSKeywordTable, dict(PSKeywordTable.dict)),
]


def extract_pdf(path: Path) -> Extraction:
    for table, names in NAMES:
        table.dict = dict(names)
    warnings: set[str] = set()
    sections: list[ExtractedSection] = []
    without_text: list[int] = []
    pages = characters = 0
    for pages, drawing in enumerate(_drawings(path, warnings), 1):
        text = page_text(drawing.seen(warnings), warnings)
        if not text.replace(MARK, "").strip():
            if text or drawing.has_graphics:
                without_text.append(pages)
            continue
        characters += len(text)
        if characters > MAX_CHARACTERS:
            raise ExtractionError("too_large", "The file has too much text.")
        for part in _parts(text):
            sections.append(ExtractedSection(len(sections), part, page=pages))
    if not sections:
        if not pages or "damaged_content" in warnings:
            raise ExtractionError("malformed_file", "The PDF file is damaged, and no text is left.")
        if "symbols_unreadable" in warnings:
            detail = "The fonts of the document do not say which characters they show."
        else:
            detail = "The document has no text. Text in pictures is not read."
        raise ExtractionError("no_text", detail)
    if without_text:
        warnings.add("pages_without_text")
    return Extraction(
        iter(sections),
        {"type": "pdf", "pages": pages, "pages_without_text": without_text},
        sorted(warnings),
        needs_review=bool(warnings & DOUBTFUL),
    )


def _parts(text: str) -> Iterator[str]:
    """One for each page, unless a page is enormous."""
    start = 0
    while len(text) - start > SECTION_CHARACTERS:
        end = text.rfind("\n", start, start + SECTION_CHARACTERS) + 1
        end = end or start + SECTION_CHARACTERS
        yield text[start:end]
        start = end
    yield text[start:]


def _drawings(path: Path, warnings: set[str]) -> Iterator["_Drawing"]:
    with path.open("rb") as file:
        if b"%PDF-" not in file.read(1024):
            raise ExtractionError("content_mismatch", "This is not a PDF file.")
        with _hostile():
            document = PDFDocument(_Parser(file))
            if any(isinstance(table, PDFXRefFallback) for table in document.xrefs):
                # The list of objects is broken. The search for them can find an old edition.
                warnings.add("damaged_content")
            hidden = _hidden_layers(document)
            announced = resolve1((resolve1(document.catalog.get("Pages")) or {}).get("Count"))
        resources = _Resources()
        pages = PDFPage.create_pages(document)
        number = 0
        while True:
            with _hostile():
                page = next(pages, None)
                if page is None:
                    break
                number += 1
                if number > MAX_PAGES:
                    raise ExtractionError("too_large", f"More than {MAX_PAGES} pages.")
                drawing = _Drawing(resources, page, hidden, warnings)
                _Interpreter(resources, drawing).process_page(page)
                _look_at_annotations(page, warnings)
            yield drawing
        if number != announced:
            warnings.add("damaged_content")


@contextmanager
def _hostile() -> Iterator[None]:
    """Whatever pdfminer stumbles on is a defect of the file."""
    try:
        yield
    except (ExtractionError, MemoryError, SoftTimeLimitExceeded):
        raise
    except (PDFPasswordIncorrect, PDFEncryptionError) as error:
        raise ExtractionError("encrypted_file", "The file is encrypted.") from error
    except Exception as error:
        detail = f"The PDF file is damaged ({type(error).__name__})."
        raise ExtractionError("malformed_file", detail) from error


def _hidden_layers(document: PDFDocument) -> set[int]:
    """Object numbers of the layers that a reader does not see."""
    properties = resolve1(document.catalog.get("OCProperties")) or {}
    usual = resolve1(properties.get("D")) or {}

    def numbers(value: object) -> set[int]:
        return {one.objid for one in resolve1(value) or [] if isinstance(one, PDFObjRef)}

    hidden = numbers(usual.get("OFF"))
    if getattr(resolve1(usual.get("BaseState")), "name", "") == "OFF":
        hidden |= numbers(properties.get("OCGs")) - numbers(usual.get("ON"))
    return hidden


def _look_at_annotations(page: PDFPage, warnings: set[str]) -> None:
    """Filled forms and notes stand on the page, but are not part of its text."""
    for annotation in resolve1(page.annots) or []:
        entries = resolve1(annotation)
        if not isinstance(entries, dict):
            continue
        kind = getattr(resolve1(entries.get("Subtype")), "name", "")
        parent = resolve1(entries.get("Parent")) or {}
        filled = resolve1(entries.get("V", parent.get("V") if isinstance(parent, dict) else None))
        if kind in ("FreeText", "Stamp") or (kind == "Widget" and filled):
            warnings.add("annotations_omitted")


class _Parser(PDFParser):
    def do_keyword(self, pos: int, token: PSKeyword) -> None:
        super().do_keyword(pos, token)
        if token is not self.KEYWORD_STREAM or not self.curstack:
            return
        stream = self.curstack[-1][1]
        if not isinstance(stream, PDFStream) or stream.rawdata is None:
            return
        # pdfminer believes the length in the file, and drops the rest if it is too small.
        end = self.bufpos + self.charpos
        self.fp.seek(pos)
        start = pos + len(re.match(rb"stream\r?\n?", self.fp.read(8))[0])  # type: ignore[index]
        self.fp.seek(start + len(stream.rawdata))
        if not self.fp.read(len(ENDSTREAM) + 4).lstrip().startswith(ENDSTREAM):
            self.fp.seek(start)
            stream.rawdata = self.fp.read(max(0, end - start)).partition(ENDSTREAM)[0]
            end = start + len(stream.rawdata)
        # This also empties the stack.
        self.seek(end)
        self.push((pos, stream))


class _Resources(PDFResourceManager):
    def get_font(self, objid: object, spec: Mapping[str, object]) -> PDFFont:
        font = super().get_font(objid, spec)
        # Its codes are private to the font. pdfminer takes them for ordinary letters.
        font.is_guess = (  # type: ignore[attr-defined]
            isinstance(font, PDFTrueTypeFont)
            and bool(font.flags & SYMBOLIC)
            and not {"Encoding", "ToUnicode"} & spec.keys()
        )
        return font


class _Drawing(PDFDevice):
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
        # Why things below what is drawn now show through it, and where it shows.
        self.veils: frozenset[str] = frozenset()
        self.clip: Rect = page.mediabox
        self.clips_next = False
        self.area: Rect = page.mediabox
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
        self.area = self.clip = apply_matrix_rect(ctm, area)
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
        visible = VISIBLE if state.render not in INVISIBLE else UNSEEN
        if "nothing" in self.veils and state.render in FILLED:
            visible = UNSEEN
        if self.is_hidden:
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
            cids = list(font.decode(part))
            if part and not cids:
                # An encoding that pdfminer does not know.
                cids = [-1]
            for cid in cids:
                text = self._character(font, cid)
                advance = font.char_width(cid) * size * scaling
                origin = apply_matrix_pt(matrix, (x, y + (0 if vertical else state.rise)))
                along = (c, d) if vertical else (a, b)
                self._add(origin, along, advance, height, text, visible)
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
    ) -> None:
        length = math.hypot(*along)
        if not text or not height or not length:
            return
        x, y = origin
        # An accent has no width. For others it is unknown, so take the usual one.
        width = advance * length or (0.01 if unicodedata.combining(text[0]) else 0.5) * height
        dx, dy = along[0] / length * width, along[1] / length * width
        if not all(abs(value) < FAR_AWAY for value in (x, y, dx, dy, height)):
            state, x, y, dx, dy, height = COVERED, 0, 0, 1, 0, 1
        if len(self.glyphs) == MAX_PAGE_GLYPHS:
            raise ExtractionError("too_large", "A page has too much text.")
        glyph = Glyph(x, y, dx, dy, height, text)
        middle = _above(glyph, 0.25)
        if not _contains(self.clip, middle):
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

    def cover(self, shape: Rect, state: int) -> None:
        a, b, c, d, _, _ = matrix = cast(Matrix, self.ctm)
        # A shape at an angle covers less than the area around it.
        level = (abs(b) + abs(c) < 1e-6 * (abs(a) + abs(d))) or (
            abs(a) + abs(d) < 1e-6 * (abs(b) + abs(c))
        )
        area = _common(apply_matrix_rect(matrix, shape), self.clip)
        if self.veils or self.is_hidden or not level or area is None:
            return
        left, bottom, right, top = area
        columns, rows = zip(self._cell(left, bottom), self._cell(right, top), strict=True)
        for column in range(columns[0], columns[1] + 1):
            for row in range(rows[0], rows[1] + 1):
                self.spend(1)
                found = self.uncovered.get((column, row))
                if not found:
                    continue
                self.spend(len(found))
                rest = []
                for index in found:
                    # More than a line that strikes the text out.
                    glyph = self.glyphs[index]
                    if _contains(area, _above(glyph, 0.1)) and _contains(area, _above(glyph, 0.4)):
                        self.states[index] = max(state, self.states[index])
                    else:
                        rest.append(index)
                self.uncovered[column, row] = rest

    def paint_path(
        self,
        graphicstate: PDFGraphicState,
        stroke: bool,
        fill: bool,
        evenodd: bool,
        path: Sequence[PathSegment],
    ) -> None:
        self.has_graphics = True
        if fill and graphicstate.ncs.name != "Pattern":
            for shape in _rectangles(path):
                self.cover(shape, COVERED)
        self.end_path(path)

    def end_path(self, path: Sequence[PathSegment]) -> None:
        """A path can limit where everything after it shows."""
        points = [point for _, *points in path for point in batched(points, 2, strict=True)]
        if self.clips_next and points:
            xs, ys = zip(*points, strict=True)
            self.limit((min(xs), min(ys), max(xs), max(ys)))
        self.clips_next = False

    def limit(self, shape: Rect) -> None:
        area = apply_matrix_rect(cast(Matrix, self.ctm), shape)
        self.clip = _common(area, self.clip) or NOWHERE

    def picture(self, stream: PDFStream) -> None:
        self.has_graphics = True
        square = (0, 0, 1, 1)
        area = _common(apply_matrix_rect(cast(Matrix, self.ctm), square), self.clip)
        if area and not self.is_hidden and _size(area) > 0.5 * _size(self.area):
            self.is_scan = True
        if not any(resolve1(stream.get(name)) for name in ("SMask", "Mask", "ImageMask", "IM")):
            self.cover(square, UNSEEN)


class _Interpreter(PDFPageInterpreter):
    """Adds what pdfminer leaves out: transparency, layers, clipping, and signs of damage."""

    device: _Drawing

    def __init__(self, resources: PDFResourceManager, drawing: _Drawing) -> None:
        super().__init__(resources, drawing)
        self.saved: list[tuple[frozenset[str], Rect]] = []

    def execute(self, streams: Sequence[object]) -> None:
        usable = [one for one in streams if isinstance(resolve1(one), PDFStream)]
        if len(usable) < len(streams) or not all(_is_complete(resolve1(one)) for one in usable):
            self.device.warnings.add("damaged_content")
        super().execute(usable)

    def do_q(self) -> None:
        super().do_q()
        self.saved.append((self.device.veils, self.device.clip))

    def do_Q(self) -> None:
        super().do_Q()
        if self.saved:
            self.device.veils, self.device.clip = self.saved.pop()

    def do_gs(self, name: object) -> None:
        state = resolve1(self._resource("ExtGState", name))
        if not isinstance(state, dict):
            return
        # What a state does not name stays as it was.
        opacity, mode, mask = (resolve1(state.get(name)) for name in ("ca", "BM", "SMask"))
        if isinstance(opacity, int | float):
            self._veil("opacity", opacity < 1)
            self._veil("nothing", opacity <= 0)
        if mode is not None:
            modes = mode if isinstance(mode, list) else [mode]
            normal = getattr(modes[0] if modes else None, "name", "Normal")
            self._veil("mode", normal not in ("Normal", "Compatible"))
        if mask is not None:
            self._veil("mask", isinstance(mask, dict))

    def _veil(self, reason: str, there: bool) -> None:
        self.device.veils = self.device.veils - {reason} | ({reason} if there else set())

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
        if not isinstance(group, dict) or "OCGs" not in group:
            return False
        members = group["OCGs"]
        several = resolve1(members)
        references = several if isinstance(several, list) else [members]
        numbers = [one.objid for one in references if isinstance(one, PDFObjRef)]
        return bool(numbers) and all(one in self.device.hidden_layers for one in numbers)

    def do_Do(self, xobjid_arg: Any) -> None:  # noqa: ANN401
        name = getattr(xobjid_arg, "name", None)
        drawing = resolve1(self.xobjmap.get(name))
        if not isinstance(drawing, PDFStream):
            self.device.warnings.add("damaged_content")
            return
        self.device.spend(DRAWING_EFFORT)
        marks = len(self.device.marks)
        before = self.device.veils, self.device.clip
        self.device.mark(self._is_hidden(drawing.get("OC")))
        if getattr(resolve1(drawing.get("Subtype")), "name", "") == "Image":
            self.device.picture(drawing)
        elif "BBox" in drawing:
            matrix = resolve1(drawing.get("Matrix")) or MATRIX_IDENTITY
            self.device.set_ctm(mult_matrix(tuple(map(resolve1, matrix)), self.ctm))
            self.device.limit(tuple(map(resolve1, resolve1(drawing["BBox"]))))
            if self.device.veils and resolve1(drawing.get("Group")):
                # Applies to the group as a whole, whatever is set inside.
                self.device.veils |= {"group"}
                if "nothing" in self.device.veils:
                    self.device.marks[-1] = True
            super().do_Do(xobjid_arg)
        # Whatever the drawing changed ends with it.
        del self.device.marks[marks:]
        self.device.veils, self.device.clip = before
        self.device.set_ctm(self.ctm)

    def do_EI(self, obj: object) -> None:
        if isinstance(obj, PDFStream):
            self.device.picture(obj)

    # Drawing.

    def do_TJ(self, seq: object) -> None:
        if self.textstate.font is None or not isinstance(seq, list):
            self.device.warnings.add("damaged_content")
            return
        self.device.add_text(seq, self.textstate)

    def do_F(self) -> None:
        self.do_f()

    def do_W(self) -> None:
        self.device.clips_next = bool(self.curpath)

    def do_W_a(self) -> None:
        self.device.clips_next = bool(self.curpath)

    def do_n(self) -> None:
        self.device.end_path(self.curpath)
        super().do_n()


def _is_complete(stream: PDFStream) -> bool:
    """Whether all of it can be unpacked. pdfminer uses the rest without a word."""
    data = stream.rawdata
    filters = stream.get_filters()
    if data is None or not filters or filters[0][0] not in LITERALS_FLATE_DECODE:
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


def _clean(character: str) -> str:
    """What is drawn, as one character that can be stored."""
    if character == "\N{SOFT HYPHEN}":
        return "-"  # It is only drawn where a word was divided, or for a minus.
    if character.isspace():
        return " "
    if character < " " or "\x7f" <= character < "\xa0" or "\ud800" <= character <= "\uf8ff":
        return MARK
    return character


def _above(glyph: Glyph, part: float) -> tuple[float, float]:
    """A point in the middle of a character, as high as this part of the font size."""
    up = part * glyph.size / math.hypot(glyph.dx, glyph.dy)
    return glyph.x + glyph.dx / 2 - glyph.dy * up, glyph.y + glyph.dy / 2 + glyph.dx * up


def _contains(area: Rect, point: tuple[float, float]) -> bool:
    return area[0] <= point[0] <= area[2] and area[1] <= point[1] <= area[3]


def _common(one: Rect, other: Rect) -> Rect | None:
    left, bottom = max(one[0], other[0]), max(one[1], other[1])
    right, top = min(one[2], other[2]), min(one[3], other[3])
    return (left, bottom, right, top) if left < right and bottom < top else None


def _size(area: Rect) -> float:
    return (area[2] - area[0]) * (area[3] - area[1])


def _rectangles(path: Sequence[PathSegment]) -> Iterator[Rect]:
    """Only these: other shapes hardly ever hide text, and it is hard to tell where."""
    for start, end in pairwise([*(i for i, step in enumerate(path) if step[0] == "m"), len(path)]):
        steps = [step for step in path[start:end] if step[0] != "h"]
        corners = list(dict.fromkeys(tuple(step[1:]) for step in steps))
        xs, ys = {corner[0] for corner in corners}, {corner[1] for corner in corners}
        if (
            all(step[0] in "ml" for step in steps)
            and len(steps) in (4, 5)
            and (len(corners), len(xs), len(ys)) == (4, 2, 2)
        ):
            yield min(xs), min(ys), max(xs), max(ys)
