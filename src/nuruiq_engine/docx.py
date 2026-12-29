"""Text of Word files.

A DOCX file is a ZIP archive of XML files. It is read as a stream of events with
the standard library, so a large document never sits in memory as a tree, and
nothing is left out in silence: whatever cannot be turned into text leaves a
warning, and a mark if it stood between other text.

Word files have no pages. Word makes them while it displays the file, and they
differ between computers. So a section names its headings and its paragraphs.
"""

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
MAX_HEADING_CHARACTERS = 300
# Small enough that a person finds the place.
TEXT_SECTION_CHARACTERS = 4_000

# Stands for something that was there and could not be read.
MARK = "\N{REPLACEMENT CHARACTER}"

_OFFICE = "http://schemas.openxmlformats.org/"
_STRICT = "http://purl.oclc.org/ooxml/"
PREFIXES = {
    _OFFICE + "wordprocessingml/2006/main": "w",
    _STRICT + "wordprocessingml/main": "w",
    _OFFICE + "drawingml/2006/main": "a",
    _STRICT + "drawingml/main": "a",
    _OFFICE + "officeDocument/2006/math": "m",
    _STRICT + "officeDocument/math": "m",
    _OFFICE + "markup-compatibility/2006": "mc",
    _OFFICE + "package/2006/relationships": "rel",
    "urn:schemas-microsoft-com:vml": "v",
}

# What nobody sees in the document: former text and formats, and field codes.
SKIPPED = {
    "w:del", "w:moveFrom", "w:pPrChange", "w:rPrChange", "w:tblPrChange", "w:tblPrExChange",
    "w:trPrChange", "w:tcPrChange", "w:sectPrChange", "w:tblGridChange", "w:instrText",
}  # fmt: skip
TRACKED = {
    "w:ins", "w:del", "w:moveFrom", "w:moveTo", "w:cellIns", "w:cellDel", "w:cellMerge",
}  # fmt: skip
OMITTED = {
    "w:footnoteReference": "notes_omitted",
    "w:endnoteReference": "notes_omitted",
    "w:altChunk": "embedded_file_omitted",
    "w:subDoc": "embedded_file_omitted",
    "v:imagedata": "graphics_omitted",
}
CHARACTERS = {"w:tab": "\t", "w:ptab": "\t", "w:br": "\n", "w:cr": "\n", "w:noBreakHyphen": "-"}
SHAPES = ("wordprocessingShape", "wordprocessingGroup", "wordprocessingCanvas")

# "10" with a raised 3 is not 103.
SUPERSCRIPT = str.maketrans("0123456789+-\u2212=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿ")
# In these fonts "m" looks like "µ", or like a bomb.
SYMBOL_FONTS = {"symbol", "webdings", "wingdings", "wingdings 2", "wingdings 3"}
PRIVATE = re.compile("[\ue000-\uf8ff]")
PRINTABLE = re.compile("[!-~]")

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
        # What the authors have not agreed on is not a fact.
        needs_review="tracked_changes" in survey.warnings,
    )


@dataclass(frozen=True)
class _Block:
    """A paragraph, or one row of a table."""

    number: int
    headings: tuple[str, ...]
    text: str = ""
    is_heading: bool = False
    row: list[str] | None = None


def _has_text(block: _Block) -> bool:
    return any(value.strip() for value in block.row or [block.text])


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
                # Several headings in a row belong to the text that follows.
                ends = characters >= TEXT_SECTION_CHARACTERS or (
                    block.is_heading and not previous.is_heading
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
    hidden: bool = False
    raised: bool = False
    symbols: bool = False


@dataclass
class _Paragraph:
    parts: list[str] = field(default_factory=list)
    level: int | None = None
    # The text of boxes that are anchored here.
    boxes: list[str] = field(default_factory=list)


@dataclass
class _Container:
    """A cell or a text box: whatever collects paragraphs."""

    parts: list[str] = field(default_factory=list)
    columns: int = 1


@dataclass
class _Table:
    # A table inside a cell or a box becomes part of the text there.
    nested: bool
    cells: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    row_deleted: bool = False
    started: bool = False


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
        self.runs: list[_Run] = []
        self.paragraphs: list[_Paragraph] = []
        self.containers: list[_Container] = []
        self.tables: list[_Table] = []
        self.alternatives: list[bool] = []
        self.headings: dict[int, str] = {}
        self.number = 0
        self.characters = 0

    # Events.

    def start(self, name: str, attributes: Attributes) -> None:
        parent = self.path[-1] if self.path else ""
        if not parent and name != "w:document":
            raise ExtractionError("content_mismatch", "This is not a Word document.")
        self.path.append(name)
        if len(self.path) > MAX_DEPTH:
            raise ExtractionError("too_large", "The document is nested too deeply.")
        if name in TRACKED:
            self.warnings.add("tracked_changes")
        if self.skipped_at:
            return
        if self._is_skipped(name, parent):
            self.skipped_at = len(self.path)
            return
        value = attributes.get("w:val", "")
        if warning := OMITTED.get(name):
            self.warnings.add(warning)
        elif parent == "w:r" and name in CHARACTERS:
            self._add(CHARACTERS[name])
        elif parent == "w:rPr":
            self._format_run(name, value, attributes)
        elif parent == "w:pPr":
            self._format_paragraph(name, value)
        elif parent in ("w:trPr", "w:tcPr"):
            self._format_cells(name, attributes)
        else:
            self._open(name, attributes)

    def text(self, data: str) -> None:
        if not self.skipped_at and self.path[-1] == "w:t":
            self._add(data)

    def end(self, name: str) -> None:
        depth = len(self.path)
        self.path.pop()
        if self.skipped_at:
            if self.skipped_at == depth:
                self.skipped_at = 0
            return
        match name:
            case "w:r":
                self.runs.pop()
            case "w:p":
                self._end_paragraph(self.paragraphs.pop())
            case "w:tc":
                self._end_cell(self.containers.pop())
            case "w:tr":
                self._end_row(self.tables[-1])
            case "w:tbl":
                table = self.tables.pop()
                if table.nested:
                    self._deliver("\n".join(table.lines))
            case "w:txbxContent":
                box = self.containers.pop()
                self.paragraphs[-1].boxes.extend(box.parts)
            case "mc:AlternateContent":
                self.alternatives.pop()

    # Beginnings.

    def _is_skipped(self, name: str, parent: str) -> bool:
        if name in SKIPPED:
            if name == "w:del" and parent == "w:trPr" and self.tables:
                self.tables[-1].row_deleted = True
            return True
        if name in ("m:oMath", "m:oMathPara"):
            # Its parts in a row would read "102" for ten squared.
            self.warnings.add("equations_omitted")
            if self.paragraphs:
                self._add(MARK)
            return True
        if parent == "mc:AlternateContent":
            # The same content several times, for programs of different age.
            taken, self.alternatives[-1] = self.alternatives[-1], True
            return taken
        # The format of the paragraph mark, which is no text.
        return name == "w:rPr" and parent == "w:pPr"

    def _open(self, name: str, attributes: Attributes) -> None:
        match name:
            case "w:p":
                self.paragraphs.append(_Paragraph())
            case "w:r":
                self.runs.append(_Run())
            case "w:sym":
                self._add_symbol()
            case "w:tbl":
                nested = bool(self.containers or self.paragraphs)
                if nested:
                    self.warnings.add("nested_table")
                self.tables.append(_Table(nested))
            case "w:tr":
                table = self._table()
                table.cells, table.row_deleted = [], False
            case "w:tc":
                self._table()
                self.containers.append(_Container())
            case "w:txbxContent":
                if not self.paragraphs:
                    raise ExtractionError("malformed_file", "A text box has no place.")
                self.containers.append(_Container())
            case "mc:AlternateContent":
                self.alternatives.append(False)
            case "a:graphicData":
                if not attributes.get("uri", "").endswith(SHAPES):
                    self.warnings.add("graphics_omitted")
            case "a:blip":
                self.warnings.add("graphics_omitted")

    def _table(self) -> _Table:
        if not self.tables:
            raise ExtractionError("malformed_file", "A table row or cell has no table.")
        return self.tables[-1]

    def _format_run(self, name: str, value: str, attributes: Attributes) -> None:
        if not self.runs:
            return
        run = self.runs[-1]
        if name == "w:vanish":
            run.hidden = value not in ("0", "false", "off")
        elif name == "w:vertAlign":
            run.raised = value == "superscript"
        elif name == "w:rFonts":
            fonts = {attributes.get("w:ascii", ""), attributes.get("w:hAnsi", "")}
            run.symbols = any(font.lower() in SYMBOL_FONTS for font in fonts)

    def _format_paragraph(self, name: str, value: str) -> None:
        if not self.paragraphs:
            return
        if name == "w:pStyle":
            self.paragraphs[-1].level = self.levels.get(value)
        elif name == "w:outlineLvl":
            self.paragraphs[-1].level = _level(value)

    def _format_cells(self, name: str, attributes: Attributes) -> None:
        if name == "w:gridBefore":
            self._table().cells.extend([""] * _columns(attributes))
        elif name == "w:gridSpan" and self.containers:
            self.containers[-1].columns = _columns(attributes)
            if self.containers[-1].columns > 1:
                self.warnings.add("merged_cells")
        elif name in ("w:vMerge", "w:hMerge"):
            self.warnings.add("merged_cells")

    # Text.

    def _add(self, data: str) -> None:
        if not self.paragraphs:
            return
        run = self.runs[-1] if self.runs else _Run()
        if run.hidden:
            if data.strip():
                self.warnings.add("hidden_text")
            return
        readable = PRIVATE.sub(MARK, data)
        if run.symbols:
            readable = PRINTABLE.sub(MARK, readable)
        if readable != data:
            self.warnings.add("symbols_unreadable")
        if run.raised:
            readable = readable.translate(SUPERSCRIPT)
        self._count(readable)
        self.paragraphs[-1].parts.append(readable)

    def _add_symbol(self) -> None:
        if not (self.runs and self.runs[-1].hidden):
            self.warnings.add("symbols_unreadable")
        self._add(MARK)

    def _count(self, text: str) -> None:
        self.characters += len(text)
        if self.characters > MAX_RECORD_CHARACTERS:
            raise ExtractionError("too_large", "A paragraph or table row is too long.")

    # Endings.

    def _end_paragraph(self, paragraph: _Paragraph) -> None:
        text = "".join(paragraph.parts)
        self._deliver("\n".join([text, *paragraph.boxes]).strip("\n"), paragraph.level)

    def _deliver(self, text: str, level: int | None = None) -> None:
        if not text.strip():
            return
        if self.containers:
            self.containers[-1].parts.append(text)
            return
        self.number += 1
        if level is not None:
            self.headings = {k: v for k, v in self.headings.items() if k < level}
            self.headings[level] = " ".join(text.split())[:MAX_HEADING_CHARACTERS]
        self._finish(_Block(self.number, self._path_of_headings(), text, level is not None))

    def _end_cell(self, cell: _Container) -> None:
        # Its other columns are empty, so that the ones after it stay in place.
        cells = self.tables[-1].cells
        cells.extend(["\n".join(cell.parts), *[""] * (cell.columns - 1)])
        if len(cells) > MAX_COLUMNS:
            raise ExtractionError("too_large", "A table has too many columns.")

    def _end_row(self, table: _Table) -> None:
        if table.row_deleted:
            return
        if table.nested:
            table.lines.append("\t".join(table.cells))
            return
        if not table.started:
            table.started = True
            self.number += 1
        self._finish(_Block(self.number, self._path_of_headings(), row=table.cells))

    def _path_of_headings(self) -> tuple[str, ...]:
        return tuple(self.headings[level] for level in sorted(self.headings))

    def _finish(self, block: _Block) -> None:
        self.characters = 0
        self.finished.append(block)


def _columns(attributes: Attributes) -> int:
    value = attributes.get("w:val", "")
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
        result = {}
        for style in self.own.keys() | self.parents.keys():
            ancestor, seen = style, set[str]()
            # A style takes over what it does not set itself. Hostile ones go in circles.
            while ancestor not in self.own and ancestor in self.parents and ancestor not in seen:
                seen.add(ancestor)
                ancestor = self.parents[ancestor]
            level = self.own.get(ancestor)
            if level is not None:
                result[style] = level
        return result


class _Relationships:
    def __init__(self) -> None:
        self.targets: dict[str, str] = {}

    def start(self, name: str, attributes: Attributes) -> None:
        if name == "rel:Relationship" and attributes.get("TargetMode") != "External":
            kind = attributes.get("Type", "").rsplit("/", 1)[-1]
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
    main = _related(archive, "", "officeDocument")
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
    except (zipfile.BadZipFile, zlib.error, EOFError, struct.error, NotImplementedError) as error:
        raise ExtractionError("malformed_file", "The archive is damaged.") from error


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

    def start(name: str, attributes: Attributes) -> None:
        handler.start(_short(name), {_short(key): value for key, value in attributes.items()})

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = refuse_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda name: handler.end(_short(name))
    parser.CharacterDataHandler = handler.text
    # Counted here, because an archive can lie about sizes.
    size = 0
    try:
        with archive.open(info) as source:
            while chunk := source.read(CHUNK):
                size += len(chunk)
                if size > limit:
                    raise ExtractionError("too_large", "The document is too large.")
                parser.Parse(chunk, False)
                yield
        parser.Parse(b"", True)
        yield
    except expat.ExpatError as error:
        if error.code == expat.errors.codes[expat.errors.XML_ERROR_NO_MEMORY]:
            raise MemoryError from error
        raise ExtractionError("malformed_file", f"The XML is damaged: {error}.") from error


@lru_cache(maxsize=1000)
def _short(name: str) -> str:
    """Write "w:p" for the namespaces that matter, whichever prefix the file uses."""
    namespace, _, local = name.rpartition(" ")
    if not namespace:
        return local
    return f"{PREFIXES.get(namespace, '?')}:{local}"
