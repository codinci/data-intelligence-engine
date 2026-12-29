"""Text of Word files.

A DOCX file is a ZIP archive of XML files. It is read as a stream of events with
the standard library, so a large document never sits in memory as a tree, and
nothing is left out in silence: whatever cannot be turned into text leaves a
warning, and a mark if it stood between other text. A mark is safe: "1�2" is not a
number, while "12" would be a wrong one.

Files that break the rules of the format are refused, as Word does.

Word files have no pages. Word makes them while it displays the file, and they
differ between computers. So a section names its headings and its paragraphs.
"""

import errno
import posixpath
import re
import struct
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Protocol
from xml.parsers import expat

from nuruiq_engine.sections import (
    MAX_COLUMNS,
    MAX_RECORD_CHARACTERS,
    ROWS_PER_SECTION,
    SECTION_CHARACTERS,
    ExtractedSection,
    Extraction,
    ExtractionError,
    table_text,
)

CHUNK = 64 * 1024
MAX_XML_BYTES = 100 * 1024 * 1024
MAX_PART_BYTES = 10 * 1024 * 1024
MAX_DEPTH = 256
MAX_FIELD_DEPTH = 100
MAX_HEADING_CHARACTERS = 300
# Small enough that a person finds the place.
TEXT_SECTION_CHARACTERS = 4_000
MAX_BLANK_CELLS = 1_000_000

# What the authors have not agreed on is not a fact, and "103" might be 10³.
DOUBTFUL = {"tracked_changes", "shifted_text", "struck_text"}

# Stands for something that was there and could not be read.
MARK = "\N{REPLACEMENT CHARACTER}"

_OFFICE = "http://schemas.openxmlformats.org/"
_STRICT = "http://purl.oclc.org/ooxml/"
PREFIXES = {
    _OFFICE + "wordprocessingml/2006/main": "w",
    _STRICT + "wordprocessingml/main": "w",
    _OFFICE + "drawingml/2006/main": "a",
    _OFFICE + "drawingml/2006/wordprocessingDrawing": "wp",
    _STRICT + "drawingml/wordprocessingDrawing": "wp",
    _STRICT + "drawingml/main": "a",
    _OFFICE + "officeDocument/2006/math": "m",
    _STRICT + "officeDocument/math": "m",
    _OFFICE + "markup-compatibility/2006": "mc",
    _OFFICE + "package/2006/relationships": "rel",
    "urn:schemas-microsoft-com:vml": "v",
}

MAIN_PART = "officeDocument"
RELATIONSHIPS = {
    prefix + kind: kind
    for prefix in (
        _OFFICE + "officeDocument/2006/relationships/",
        _STRICT + "officeDocument/relationships/",
    )
    for kind in (MAIN_PART, "styles")
}
_MICROSOFT = "http://schemas.microsoft.com/office/"
# Extensions whose text this module finds. For others the file has a fallback.
UNDERSTOOD = {
    *PREFIXES,
    *(
        f"{_MICROSOFT}word/2010/{name}"
        for name in (
            "wordml",
            "wordprocessingCanvas",
            "wordprocessingDrawing",
            "wordprocessingGroup",
            "wordprocessingShape",
        )
    ),
    _MICROSOFT + "drawing/2010/main",
}

FORMAT_CHANGES = {
    "w:pPrChange", "w:rPrChange", "w:tblPrChange", "w:tblPrExChange", "w:trPrChange",
    "w:tcPrChange", "w:sectPrChange", "w:tblGridChange", "w:numberingChange",
}  # fmt: skip
# What is not part of the text: former text and formats, and readings above it.
SKIPPED = {"w:del", "w:moveFrom", "w:rt"} | FORMAT_CHANGES
TRACKED = {
    "w:ins", "w:del", "w:moveFrom", "w:moveTo", "w:cellIns", "w:cellDel", "w:cellMerge",
}  | FORMAT_CHANGES  # fmt: skip
OMITTED = {
    "w:footnoteReference": "notes_omitted",
    "w:endnoteReference": "notes_omitted",
    "w:altChunk": "embedded_file_omitted",
    "w:subDoc": "embedded_file_omitted",
    "w:contentPart": "graphics_omitted",
    # Computed by Word: page numbers and dates.
    "w:pgNum": "symbols_unreadable",
    **{
        f"w:{unit}{length}": "symbols_unreadable"
        for unit in ("day", "month", "year")
        for length in ("Short", "Long")
    },
}
CHARACTERS = {"w:tab": "\t", "w:ptab": "\t", "w:br": "\n", "w:cr": "\n", "w:noBreakHyphen": "-"}
# Whatever is drawn. It may contain text boxes.
OBJECTS = {"w:drawing", "w:pict", "w:object"}
SHAPES = ("wordprocessingShape", "wordprocessingGroup", "wordprocessingCanvas")

# What may directly contain what, apart from elements that are transparent.
PLACES = {
    "w:p": ("w:body", "w:tc", "w:txbxContent"),
    "w:tbl": ("w:body", "w:tc", "w:txbxContent"),
    "w:tr": ("w:tbl",),
    "w:tc": ("w:tr",),
    "w:r": ("w:p",),
    "w:txbxContent": ("w:r",),
}

# Fields that show nothing: entries of an index, and calculations.
SILENT_FIELDS = {"XE", "TC", "TA", "RD", "SET", "ASK", "PRIVATE", "ADVANCE"}

# Where the format of an element stands.
OWNERS = {"w:rPr": "w:r", "w:pPr": "w:p", "w:trPr": "w:tr", "w:tcPr": "w:tc"}

# "10" with a raised 3 is not 103, and log with a lowered 10 before a 5 is not log105.
SUPERSCRIPT = str.maketrans("0123456789+-\u2212=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿ")
SUBSCRIPT = str.maketrans("0123456789+-\u2212=()", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎")
# In these fonts "m" looks like "µ", or like a bomb.
SYMBOL_FONTS = {"symbol", "webdings", "wingdings", "wingdings 2", "wingdings 3"}
PRIVATE = re.compile("[\ue000-\uf8ff]")
VISIBLE = re.compile(r"\S")

_DELETED_END = ["w:pPr", "w:rPr", "w:del"]
_MOVED_END = ["w:pPr", "w:rPr", "w:moveFrom"]

OFF = ("0", "false", "off")

Attributes = dict[str, str]


def extract_docx(path: Path) -> Extraction:
    _check_type(path)
    with _open(path) as archive:
        main = _main_part(archive)
        levels = _heading_levels(archive, main)
    # Once to find every problem before anything is stored, and once to store.
    survey = _Document(levels)
    has_text = False
    for block in _blocks(path, main, survey):
        has_text = has_text or _has_text(block)
    if not has_text:
        detail = "The document has no text. Text in pictures is not read."
        raise ExtractionError("no_text", detail)
    return Extraction(
        _sections(_blocks(path, main, _Document(levels))),
        {"type": "docx"},
        sorted(survey.warnings),
        needs_review=bool(survey.warnings & DOUBTFUL),
    )


@dataclass(frozen=True)
class _Block:
    """A paragraph, or one row of a table."""

    number: int
    headings: tuple[str, ...]
    text: str = ""
    # Of a heading: 0 is the outermost.
    level: int | None = None
    row: list[str] | None = None


def _has_text(block: _Block) -> bool:
    return any(_is_text(value) for value in block.row or [block.text])


def _is_text(value: str) -> bool:
    return bool(value.replace(MARK, "").strip())


def _sections(blocks: Iterator[_Block]) -> Iterator[ExtractedSection]:
    """Join paragraphs under the same headings, and rows of the same table."""
    pending: list[_Block] = []
    ordinal, characters, rows_before = 0, 0, 0

    def section() -> ExtractedSection:
        first, last = pending[0], pending[-1]
        rows = [block.row for block in pending if block.row is not None]
        return ExtractedSection(
            ordinal=ordinal,
            content=table_text(rows) if rows else "\n\n".join(block.text for block in pending),
            row_start=rows_before + 1 if rows else None,
            row_end=rows_before + len(rows) if rows else None,
            block_start=first.number,
            block_end=last.number,
            headings=list(last.headings),
        )

    for block in blocks:
        if pending:
            previous = pending[-1]
            same_table = block.row is not None and block.number == previous.number
            if block.row is not None or previous.row is not None:
                ends = (
                    not same_table
                    or len(pending) == ROWS_PER_SECTION
                    or characters >= SECTION_CHARACTERS
                )
            else:
                # A chapter and its first part belong to the text that follows.
                deeper = previous.level is not None and (
                    block.level is None or block.level > previous.level
                )
                ends = characters >= TEXT_SECTION_CHARACTERS or (
                    block.level is not None and not deeper
                )
            if ends:
                yield section()
                rows_before = rows_before + len(pending) if same_table else 0
                ordinal, characters, pending = ordinal + 1, 0, []
        pending.append(block)
        characters += len(block.text) + sum(map(len, block.row or []))
    if pending:
        yield section()


@dataclass
class _Run:
    # The box that contains it hangs on hidden text.
    concealed: bool = False
    hidden: bool = False
    raised: bool = False
    lowered: bool = False
    # Moved by some points, which may be a power or only a matter of taste.
    moved: bool = False
    struck: bool = False
    symbols: bool = False


@dataclass
class _Paragraph:
    parts: list[str] = field(default_factory=list)
    level: int | None = None
    # The text of boxes that are anchored here.
    boxes: list[str] = field(default_factory=list)
    # Its end was deleted, so it continues in the next one.
    continues: bool = False


@dataclass
class _Container:
    """The body, a cell or a text box: whatever collects paragraphs."""

    parts: list[str] = field(default_factory=list)
    unfinished: _Paragraph | None = None
    columns: int = 1
    deleted: bool = False


@dataclass
class _Object:
    floating: bool = False
    has_picture: bool = False
    has_text: bool = False


@dataclass
class _Field:
    """An instruction, and the result that Word showed last, if there is one."""

    # How much text there was before the result.
    seen: int
    code: str = ""
    simple: bool = False
    in_code: bool = True
    # Whether the instruction contained text, for example the result of another field.
    swallowed: bool = False


@dataclass
class _Story:
    """The body or a text box. Neither fields nor their results reach into another."""

    # The instruction that contains the whole story, if any.
    around: _Field | None = None
    fields: list[_Field] = field(default_factory=list)
    # How much a reader has seen so far, only here.
    seen: int = 0

    def instruction(self) -> _Field | None:
        """The instruction that is being read, such as the condition of an IF."""
        return self.around or next((one for one in self.fields if one.in_code), None)


@dataclass
class _Table:
    # A table inside a cell or a box becomes part of the text there.
    nested: bool
    cells: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    row_deleted: bool = False
    # Widths of the rows before the first one with text. An empty table is no block.
    blank: list[int] | None = field(default_factory=list)
    blank_cells: int = 0


class _Handler(Protocol):
    def start(self, name: str, attributes: Attributes) -> None: ...
    def end(self, name: str) -> None: ...
    def text(self, data: str) -> None: ...


class _Document:
    """Turns the events of the main part into blocks."""

    def __init__(self, levels: dict[str, int]) -> None:
        self.levels = levels
        self.finished: list[_Block] = []
        self.warnings: set[str] = set()
        self.path: list[str] = []
        self.skipped_at = 0
        # Whether an unknown element is skipped, and whether it has text.
        self.foreign = False
        self.foreign_text = False
        # The open elements that PLACES knows, and what they collect.
        self.frames: list[str] = []
        # For each element of the path, whether its end has something to do.
        self.opened: list[bool] = []
        self.runs: list[_Run] = []
        self.paragraphs: list[_Paragraph] = []
        self.containers: list[_Container] = []
        self.tables: list[_Table] = []
        self.alternatives: list[bool] = []
        self.objects: list[_Object] = []
        # The body and the open boxes in it.
        self.stories = [_Story()]
        self.headings: dict[int, str] = {}
        self.number = 0
        self.characters = 0

    # Events.

    def start(self, name: str, attributes: Attributes) -> None:
        if not self.path and name != "w:document":
            raise ExtractionError("content_mismatch", "This is not a Word document.")
        self.path.append(name)
        self.opened.append(False)
        if len(self.path) > MAX_DEPTH:
            raise ExtractionError("too_large", "The document is nested too deeply.")
        if self.skipped_at:
            self.foreign_text = self.foreign_text or name == "w:t"
            return
        if name in TRACKED:
            self.warnings.add("tracked_changes")
        parent, grandparent = self._ancestors()
        if self._is_skipped(name, parent, attributes):
            self.skipped_at = len(self.path)
        elif name == "mc:AlternateContent":
            self.alternatives.append(False)
            self.opened[-1] = True
        elif parent in OWNERS:
            # Only the properties of the element that is open, not of a control.
            if self.frames and self.frames[-1] == grandparent == OWNERS[parent]:
                self._format(parent, name, attributes)
        elif warning := OMITTED.get(name):
            self._omit(warning)
        elif (name in CHARACTERS or name == "w:sym") and parent != "w:tabs":
            self._require_run(parent)
            if name == "w:sym":
                self._add(MARK, readable=False)
            else:
                self._add(CHARACTERS[name])
        elif name in OBJECTS:
            self._require_run(parent)
            self.objects.append(_Object())
            self.opened[-1] = True
        elif self.objects and name.startswith(("a:", "v:", "wp:")):
            self._look_at_object(name, attributes)
        elif name in ("w:fldSimple", "w:fldChar"):
            self._start_field(name, attributes)
        elif name == "w:bdo":
            if attributes.get("w:val") == "rtl":
                # Shown from right to left, so 12 looks like 21.
                self.warnings.add("shifted_text")
        elif name == "w:body" or name in PLACES:
            self._open(name, parent)

    def text(self, data: str) -> None:
        if self.skipped_at:
            return
        if self.path[-1] == "w:t":
            self._require_run(self._ancestors()[0])
            self._add(data)
        elif self.path[-1] == "w:instrText":
            for innermost in self.stories[-1].fields[-1:]:
                if len(innermost.code) < 100:
                    innermost.code += data[:100]

    def end(self, name: str) -> None:
        depth = len(self.path)
        self.path.pop()
        opened = self.opened.pop()
        if self.skipped_at:
            if self.skipped_at == depth:
                self.skipped_at = 0
                if self.foreign and self.foreign_text:
                    self._omit("extension_omitted")
                self.foreign = False
        elif opened and name == "mc:AlternateContent":
            if not self.alternatives.pop():
                self._omit("extension_omitted")
        elif opened and name in OBJECTS:
            self._end_object(self.objects.pop())
        elif opened and name == "w:fldSimple":
            fields = self.stories[-1].fields
            if not fields[-1].simple:
                raise ExtractionError("malformed_file", "Two fields overlap.")
            self._end_field(fields.pop())
        elif opened:
            self.frames.pop()
            self._close(name)

    def _ancestors(self) -> tuple[str, str]:
        """The two elements around this one. Alternatives are transparent."""
        around = self.path[-3:-1]
        if len(around) < 2 or around[0].startswith("mc:") or around[1].startswith("mc:"):
            around = ["", "", *(name for name in self.path[:-1] if not name.startswith("mc:"))][-2:]
        return around[1], around[0]

    def _is_skipped(self, name: str, parent: str, attributes: Attributes) -> bool:
        if name in SKIPPED:
            around = self.frames[-1] if self.frames else ""
            if name == "w:del" and parent == "w:trPr" and around == "w:tr":
                self.tables[-1].row_deleted = True
            elif self.path[-3:] in (_DELETED_END, _MOVED_END) and around == "w:p":
                self.paragraphs[-1].continues = True
            elif name == "w:rt":
                self.warnings.add("reading_aids_omitted")
            return True
        if name in ("m:oMath", "m:oMathPara"):
            # Its parts in a row would read "102" for ten squared.
            self._omit("equations_omitted")
            return True
        if name in ("mc:Choice", "mc:Fallback"):
            # The same content several times, for programs of different age.
            if self.path[-2:-1] != ["mc:AlternateContent"] or not self.opened[-2]:
                raise ExtractionError("malformed_file", "An alternative is out of place.")
            understood = name == "mc:Fallback" or all(
                uri in UNDERSTOOD for uri in attributes.get("Requires", "?").split()
            )
            if self.alternatives[-1] or not understood:
                return True
            self.alternatives[-1] = True
        elif name.startswith("?:") or ":" not in name:
            # Programs that do not know a namespace pass over its elements.
            self.foreign, self.foreign_text = True, False
            return True
        return False

    def _look_at_object(self, name: str, attributes: Attributes) -> None:
        found = self.objects[-1]
        if name == "wp:anchor" or "position:absolute" in attributes.get("style", "").replace(
            " ", ""
        ):
            found.floating = True
        elif name in ("a:blip", "v:imagedata") or (
            name == "a:graphicData" and not attributes.get("uri", "").endswith(SHAPES)
        ):
            found.has_picture = True

    def _end_object(self, found: _Object) -> None:
        if found.has_picture or not found.has_text:
            self._omit("graphics_omitted", in_line=not found.floating)
        elif not found.floating:
            # Its text follows after the paragraph.
            self._omit("text_box_moved")

    def _start_field(self, name: str, attributes: Attributes) -> None:
        story = self.stories[-1]
        kind = attributes.get("w:fldCharType")
        if name == "w:fldSimple" or kind == "begin":
            if len(story.fields) == MAX_FIELD_DEPTH:
                raise ExtractionError("too_large", "Fields are nested too deeply.")
            simple = name == "w:fldSimple"
            code = attributes.get("w:instr", "") if simple else ""
            story.fields.append(_Field(story.seen, code, simple=simple, in_code=not simple))
            self.opened[-1] = simple
        elif story.fields and kind in ("separate", "end"):
            if story.fields[-1].simple:
                raise ExtractionError("malformed_file", "Two fields overlap.")
            if kind == "separate":
                story.fields[-1].in_code = False
                story.fields[-1].seen = story.seen
            else:
                self._end_field(story.fields.pop())

    def _end_field(self, ended: _Field) -> None:
        kind = (ended.code.split() or [""])[0].upper()
        if self.stories[-1].seen == ended.seen and kind not in SILENT_FIELDS:
            self._omit("fields_omitted")

    def _in_code(self) -> bool:
        """Whether content that comes now belongs to an instruction. That one is then marked."""
        instruction = self.stories[-1].instruction()
        if instruction:
            instruction.swallowed = True
        return instruction is not None

    def _end_story(self) -> None:
        if any(unfinished.swallowed for unfinished in self.stories[-1].fields):
            # What followed would seem to be an instruction.
            raise ExtractionError("malformed_file", "A field has no end.")

    # Structure.

    def _open(self, name: str, parent: str) -> None:
        if name == "w:body":
            if parent != "w:document" or self.containers:
                raise ExtractionError("malformed_file", "The document has two bodies.")
            self.containers.append(_Container())
        else:
            around = self.frames[-1] if self.frames else ""
            # In East Asian text a run can carry another one with its reading.
            in_ruby = name == around == "w:r" and "w:rubyBase" in self.path
            if around not in PLACES[name] and not in_ruby:
                raise ExtractionError("malformed_file", f"An element {name} is out of place.")
        match name:
            case "w:p":
                container = self.containers[-1]
                before, container.unfinished = container.unfinished, None
                self.paragraphs.append(
                    _Paragraph(before.parts, boxes=before.boxes) if before else _Paragraph()
                )
            case "w:r":
                outer = self.runs[-1] if self.runs else _Run()
                self.runs.append(_Run(concealed=outer.concealed or outer.hidden))
            case "w:tbl":
                self._finish_paragraph(self.containers[-1])
                nested = len(self.containers) > 1
                if nested:
                    self.warnings.add("nested_table")
                self.tables.append(_Table(nested))
            case "w:tr":
                self.tables[-1].cells = []
                self.tables[-1].row_deleted = False
            case "w:tc" | "w:txbxContent":
                self.containers.append(_Container())
                if name == "w:txbxContent":
                    self.stories.append(_Story(self.stories[-1].instruction()))
                    if self.objects:
                        self.objects[-1].has_text = True
        self.frames.append(name)
        self.opened[-1] = True

    def _close(self, name: str) -> None:
        match name:
            case "w:r":
                self.runs.pop()
            case "w:p":
                paragraph = self.paragraphs.pop()
                self.containers[-1].unfinished = paragraph
                if not paragraph.continues:
                    self._finish_paragraph(self.containers[-1])
            case "w:tc":
                self._finish_paragraph(self.containers[-1])
                cell = self.containers.pop()
                if not cell.deleted:
                    self._add_cells("\n".join(cell.parts), cell.columns)
            case "w:tr":
                self._end_row(self.tables[-1])
            case "w:tbl":
                table = self.tables.pop()
                if table.nested:
                    self._deliver("\n".join(table.lines))
            case "w:txbxContent":
                self._finish_paragraph(self.containers[-1])
                self.paragraphs[-1].boxes.extend(self.containers.pop().parts)
                self._end_story()
                self.stories.pop()
            case "w:body":
                # Stays, so that a second one is noticed.
                self._finish_paragraph(self.containers[-1])
                self._end_story()

    # Formats.

    def _format(self, kind: str, name: str, attributes: Attributes) -> None:
        value = attributes.get("w:val", "")
        match kind:
            case "w:rPr":
                self._format_run(self.runs[-1], name, value, attributes)
            case "w:pPr" if name == "w:pStyle":
                self.paragraphs[-1].level = self.levels.get(value)
            case "w:pPr" if name == "w:outlineLvl":
                self.paragraphs[-1].level = _level(value)
            case "w:trPr" if name == "w:hidden" and value not in OFF:
                self.warnings.add("hidden_text")
                self.tables[-1].row_deleted = True
            case "w:trPr" if name == "w:gridBefore":
                self._add_cells("", _columns(value))
            case "w:tcPr" if name == "w:gridSpan":
                # A cell that covers no column still has a value.
                self.containers[-1].columns = max(1, _columns(value))
                if self.containers[-1].columns > 1:
                    self.warnings.add("merged_cells")
            case "w:tcPr" if name in ("w:vMerge", "w:hMerge"):
                self.warnings.add("merged_cells")
            case "w:tcPr" if name == "w:cellDel":
                self.containers[-1].deleted = True

    def _format_run(self, run: _Run, name: str, value: str, attributes: Attributes) -> None:
        match name:
            case "w:vanish":
                run.hidden = value not in OFF
            case "w:strike" | "w:dstrike":
                run.struck = run.struck or value not in OFF
            case "w:vertAlign":
                run.raised = value == "superscript"
                run.lowered = value == "subscript"
            case "w:position":
                run.moved = value.lstrip("+-0") != ""
            case "w:rFonts":
                fonts = {attributes.get("w:ascii", ""), attributes.get("w:hAnsi", "")}
                run.symbols = any(font.lower() in SYMBOL_FONTS for font in fonts)

    # Text.

    def _require_run(self, parent: str) -> None:
        if parent != "w:r" or not self.frames or self.frames[-1] != "w:r":
            raise ExtractionError("malformed_file", "There is text outside of a run.")

    def _add(self, data: str, *, readable: bool = True) -> None:
        """Add text that a reader sees in the way a reader sees it."""
        run = self.runs[-1]
        if self._in_code():
            return
        self.stories[-1].seen += len(data)
        if run.hidden or run.concealed:
            if data.strip():
                self.warnings.add("hidden_text")
            return
        shown = PRIVATE.sub(MARK, data)
        if run.symbols:
            shown = VISIBLE.sub(MARK, shown)
        if shown != data or not readable:
            self.warnings.add("symbols_unreadable")
        if run.raised:
            shown = shown.translate(SUPERSCRIPT)
        elif run.lowered:
            shown = shown.translate(SUBSCRIPT)
        if (run.raised or run.lowered or run.moved) and re.search(r"\d", shown):
            # Still digits, though not in line with the others.
            self.warnings.add("shifted_text")
        if run.struck and shown.strip():
            self.warnings.add("struck_text")
        self._count(len(shown))
        self.paragraphs[-1].parts.append(shown)

    def _omit(self, warning: str, *, in_line: bool = True) -> None:
        """Leave a warning, and a mark if the content stood in a line of text."""
        if self._in_code():
            return
        hidden = self.runs and (self.runs[-1].hidden or self.runs[-1].concealed)
        self.warnings.add("hidden_text" if hidden else warning)
        in_text = self.frames and self.frames[-1] in ("w:p", "w:r")
        in_format = not OWNERS.keys().isdisjoint(self.path[-4:])
        if in_line and in_text and not in_format and not hidden:
            self.stories[-1].seen += 1
            self._count(1)
            self.paragraphs[-1].parts.append(MARK)

    def _count(self, characters: int) -> None:
        self.characters += characters
        if self.characters > MAX_RECORD_CHARACTERS:
            raise ExtractionError("too_large", "A paragraph or table row is too long.")

    def _finish_paragraph(self, container: _Container) -> None:
        paragraph, container.unfinished = container.unfinished, None
        if paragraph is not None:
            text = "\n".join(["".join(paragraph.parts), *paragraph.boxes]).strip("\n")
            self._deliver(text, paragraph.level)

    def _deliver(self, text: str, level: int | None = None) -> None:
        if len(self.containers) > 1:
            # In a cell, a mark alone says that the value is not missing.
            if text.strip():
                self._count(1)
                self.containers[-1].parts.append(text)
        elif _is_text(text):
            self.number += 1
            if level is not None:
                self.headings = {k: v for k, v in self.headings.items() if k < level}
                self.headings[level] = " ".join(text.split())[:MAX_HEADING_CHARACTERS]
            self._finish(_Block(self.number, self._path_of_headings(), text, level))

    # Tables.

    def _add_cells(self, text: str, columns: int) -> None:
        # The other columns are empty, so that the ones after them stay in place.
        cells = self.tables[-1].cells
        if len(cells) + columns > MAX_COLUMNS:
            raise ExtractionError("too_large", "A table has too many columns.")
        self._count(columns)
        cells.extend([text, *[""] * (columns - 1)][:columns])

    def _end_row(self, table: _Table) -> None:
        if table.row_deleted:
            return
        if table.nested:
            table.lines.append("\t".join(table.cells))
            return
        if table.blank is not None:
            if not any(cell.strip() for cell in table.cells):
                table.blank.append(len(table.cells))
                table.blank_cells += len(table.cells) + 1
                if table.blank_cells > MAX_BLANK_CELLS:
                    raise ExtractionError("too_large", "A table has too many empty rows.")
                self.characters = 0
                return
            self.number += 1
            for width in table.blank:
                self._finish(_Block(self.number, self._path_of_headings(), row=[""] * width))
            table.blank = None
        self._finish(_Block(self.number, self._path_of_headings(), row=table.cells))

    def _path_of_headings(self) -> tuple[str, ...]:
        return tuple(self.headings[level] for level in sorted(self.headings))

    def _finish(self, block: _Block) -> None:
        self.characters = 0
        self.finished.append(block)


def _columns(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,4}", value) or int(value) > MAX_COLUMNS:
        raise ExtractionError("too_large", "A table has too many columns.")
    return int(value)


def _level(value: str) -> int | None:
    # 9 is the value for text that is not a heading.
    return int(value) if re.fullmatch("[0-8]", value) else None


class _Styles:
    """Finds out which styles are headings. Their names are the same in every language."""

    def __init__(self) -> None:
        self.own: dict[str, int | None] = {}
        self.parents: dict[str, str] = {}
        self.style = ""

    def start(self, name: str, attributes: Attributes) -> None:
        value = attributes.get("w:val", "")
        match name:
            case "w:style":
                self.style = attributes.get("w:styleId", "")
            case "w:basedOn":
                self.parents[self.style] = value
            case "w:outlineLvl":
                self.own[self.style] = _level(value)
            case "w:name":
                if found := re.fullmatch(r"heading ([1-9])", value, re.IGNORECASE):
                    self.own.setdefault(self.style, int(found[1]) - 1)

    def end(self, name: str) -> None: ...

    def text(self, data: str) -> None: ...

    def levels(self) -> dict[str, int]:
        """A style takes over what it does not set itself. One that is based on
        itself, in one step or many, takes over nothing."""
        known = dict(self.own)
        for style in self.parents:
            chain: dict[str, None] = {}
            while style in self.parents and style not in known and style not in chain:
                chain[style] = None
                style = self.parents[style]
            # Remember the answer for the whole chain, or long ones take for ever.
            known.update(dict.fromkeys(chain, known.get(style)))
        return {style: level for style, level in known.items() if level is not None}


class _Relationships:
    def __init__(self) -> None:
        self.targets: dict[str, str] = {}

    def start(self, name: str, attributes: Attributes) -> None:
        if name == "rel:Relationship" and attributes.get("TargetMode") != "External":
            kind = RELATIONSHIPS.get(attributes.get("Type", ""))
            if kind:
                self.targets.setdefault(kind, attributes.get("Target", ""))

    def end(self, name: str) -> None: ...

    def text(self, data: str) -> None: ...


def _related(archive: zipfile.ZipFile, source: str, kind: str) -> str | None:
    """The part that another one refers to. Names in the archive, never paths on disk."""
    folder, name = posixpath.split(source)
    relationships = _Relationships()
    part = posixpath.join(folder, "_rels", name + ".rels")
    if part not in archive.namelist():
        return None
    for _ in _parse(archive, part, relationships, MAX_PART_BYTES):
        pass
    target = relationships.targets.get(kind)
    if target is None:
        return None
    found = posixpath.normpath(posixpath.join("/", folder, target)).lstrip("/")
    return found if found in archive.namelist() else None


def _main_part(archive: zipfile.ZipFile) -> str:
    main = _related(archive, "", MAIN_PART)
    if main is None:
        raise ExtractionError("content_mismatch", "This is not a Word document.")
    return main


def _heading_levels(archive: zipfile.ZipFile, main: str) -> dict[str, int]:
    part = _related(archive, main, "styles")
    styles = _Styles()
    if part is not None:
        for _ in _parse(archive, part, styles, MAX_PART_BYTES):
            pass
    return styles.levels()


def _blocks(path: Path, main: str, document: _Document) -> Iterator[_Block]:
    with _open(path) as archive:
        for _ in _parse(archive, main, document, MAX_XML_BYTES):
            yield from document.finished
            document.finished.clear()


def _check_type(path: Path) -> None:
    with path.open("rb") as f:
        head = f.read(8)
        if not head:
            raise ExtractionError("empty_document", "The file is empty.")
        if head.startswith(b"\xd0\xcf\x11\xe0"):
            # Word puts an encrypted document into the container of its old format.
            if "EncryptedPackage".encode("utf-16-le") in f.read():
                raise ExtractionError("encrypted_file", "The document needs a password.")
            raise ExtractionError("content_mismatch", "This is an old Word file (.doc).")
    if not head.startswith(b"PK"):
        raise ExtractionError("content_mismatch", "The content is not DOCX.")


@contextmanager
def _open(path: Path) -> Iterator[zipfile.ZipFile]:
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                # Programs would disagree on which one counts.
                raise ExtractionError("malformed_file", "The archive has a name twice.")
            yield archive
    except (
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        struct.error,
        NotImplementedError,
        UnicodeDecodeError,
    ) as error:
        raise ExtractionError("malformed_file", "The archive is damaged.") from error
    except OSError as error:
        if error.errno != errno.EINVAL:
            raise  # The disk, not the file.
        raise ExtractionError("malformed_file", "The archive points outside itself.") from error


def _parse(archive: zipfile.ZipFile, part: str, handler: _Handler, limit: int) -> Iterator[None]:
    """Send the events of a part to a handler, and pause now and then."""
    info = archive.getinfo(part)
    if info.flag_bits & 1:
        raise ExtractionError("encrypted_file", "The document needs a password.")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ExtractionError("malformed_file", "The archive uses an unusual compression.")

    def refuse_doctype(*_: object) -> None:
        # Word never writes one. It could define entities that grow without end.
        raise ExtractionError("malformed_file", "The XML has a document type.")

    def check_encoding(_: str, encoding: str | None, __: int) -> None:
        if encoding and encoding.lower() not in ("utf-8", "utf-16"):
            raise ExtractionError("malformed_file", "The XML has an encoding that Word forbids.")

    # Alternatives name what they need by prefix, so the prefixes matter there.
    namespaces: dict[str | None, list[str]] = {}

    def start(name: str, attributes: Attributes) -> None:
        short = {_short(key): value for key, value in attributes.items()}
        if "Requires" in short:
            short["Requires"] = " ".join(
                (namespaces.get(prefix) or ["?"])[-1] for prefix in short["Requires"].split()
            )
        handler.start(_short(name), short)

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = refuse_doctype
    parser.XmlDeclHandler = check_encoding
    parser.StartNamespaceDeclHandler = lambda prefix, uri: namespaces.setdefault(prefix, []).append(
        uri or ""
    )
    parser.EndNamespaceDeclHandler = lambda prefix: namespaces[prefix].pop()
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda name: handler.end(_short(name))
    parser.CharacterDataHandler = handler.text
    try:
        for chunk in _unpack(archive, info, limit):
            parser.Parse(chunk, False)
            yield
        parser.Parse(b"", True)
        yield
    except expat.ExpatError as error:
        if error.code == expat.errors.codes[expat.errors.XML_ERROR_NO_MEMORY]:
            raise MemoryError from error
        raise ExtractionError("malformed_file", f"The XML is damaged: {error}.") from error


def _unpack(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> Iterator[bytes]:
    # Counted here, because an archive can lie about sizes.
    size = 0
    try:
        with archive.open(info) as source:
            while chunk := source.read(CHUNK):
                size += len(chunk)
                if size > limit:
                    raise ExtractionError("too_large", "The document is too large.")
                yield chunk
    except (ValueError, OverflowError) as error:
        # A position that no file can have.
        raise ExtractionError("malformed_file", "The archive points outside itself.") from error


@lru_cache(maxsize=1000)
def _short(name: str) -> str:
    """Write "w:p" for the namespaces that matter, whichever prefix the file uses."""
    namespace, _, local = name.rpartition(" ")
    if not namespace:
        return local
    return f"{PREFIXES.get(namespace, '+' if namespace in UNDERSTOOD else '?')}:{local}"
