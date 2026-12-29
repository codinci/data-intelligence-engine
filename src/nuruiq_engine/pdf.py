"""Text of PDF files.

The text is what a reader sees: text that is invisible, outside of the page or below a
black bar is left out with a warning, because somebody may have meant to remove it.

Text of a scanned page comes from a program that recognised it, so it needs review.
"""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from billiard.exceptions import SoftTimeLimitExceeded
from pdfminer.pdfdocument import (
    PDFDocument,
    PDFEncryptionError,
    PDFPasswordIncorrect,
    PDFXRefFallback,
)
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pdfminer.pdftypes import PDFObjRef, PDFStream, resolve1
from pdfminer.psparser import PSKeyword, PSKeywordTable, PSLiteralTable, PSSymbolTable
from pdfminer.utils import decode_text

from nuruiq_engine.layout import page_text
from nuruiq_engine.pdf_page import Drawing, Interpreter, Resources
from nuruiq_engine.sections import (
    MARK,
    SECTION_CHARACTERS,
    ExtractedSection,
    Extraction,
    ExtractionError,
)

MAX_PAGES = 2_000
MAX_CHARACTERS = 10_000_000

DOUBTFUL = {
    "recognized_text",
    "characters_guessed",
    "overlapping_text",
    "right_to_left",
    "shifted_text",
    "damaged_content",
}

ENDSTREAM = b"endstream"
# Flags of notes that are hidden, or not shown on a screen.
NOT_SHOWN = 2 | 32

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
    warnings: set[str] = set()
    sections: list[ExtractedSection] = []
    without_text: list[int] = []
    pages = characters = 0
    for pages, drawing in enumerate(_drawings(path, warnings), 1):
        text = page_text(drawing.seen(warnings), warnings, drawing.walls.values(), drawing.is_seen)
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


@contextmanager
def _own_names() -> Iterator[None]:
    def forget() -> None:
        for table, names in NAMES:
            table.dict = dict(names)

    forget()
    try:
        yield
    finally:
        forget()


def _drawings(path: Path, warnings: set[str]) -> Iterator["Drawing"]:
    with path.open("rb") as file, _own_names():
        if b"%PDF-" not in file.read(1024):
            raise ExtractionError("content_mismatch", "This is not a PDF file.")
        with _hostile():
            document = PDFDocument(_Parser(file))
            if any(isinstance(table, PDFXRefFallback) for table in document.xrefs):
                # The list of objects is broken. The search for them can find an old edition.
                warnings.add("damaged_content")
            hidden = _hidden_layers(document)
            fields = resolve1(document.catalog.get("AcroForm")) or {}
            # Then a reader draws the fields anew, whatever the file says.
            is_stale = resolve1(fields.get("NeedAppearances")) is True
            announced = resolve1((resolve1(document.catalog.get("Pages")) or {}).get("Count"))
        resources = Resources()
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
                drawing = Drawing(resources, page, hidden, warnings)
                Interpreter(resources, drawing).process_page(page)
                _draw_notes(page, drawing, is_stale, warnings)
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

    layers = numbers(properties.get("OCGs"))
    hidden = numbers(usual.get("OFF"))
    if getattr(resolve1(usual.get("BaseState")), "name", "") == "OFF":
        hidden |= layers - numbers(usual.get("ON"))
    # Some layers say themselves whether they are for the screen, for paper or for a file.
    asked: dict[int, tuple[PDFObjRef, set[str]]] = {}
    for rule in map(resolve1, resolve1(usual.get("AS")) or []):
        if getattr(resolve1(rule.get("Event")), "name", "") == "View":
            names = {
                getattr(resolve1(one), "name", "") for one in resolve1(rule.get("Category")) or []
            }
            for one in resolve1(rule.get("OCGs")) or []:
                if isinstance(one, PDFObjRef):
                    asked.setdefault(one.objid, (one, set()))[1].update(names)
    for number, (layer, names) in asked.items():
        usage = resolve1((resolve1(layer) or {}).get("Usage")) or {}
        states = {(resolve1(usage.get(name)) or {}).get(f"{name}State") for name in names}
        answers = {getattr(resolve1(state), "name", "") for state in states - {None}}
        if answers:
            hidden.discard(number)
            hidden |= {number} if "OFF" in answers else set()
    # Not every reader follows this one, but the most common browsers do.
    for layer in resolve1(properties.get("OCGs")) or []:
        usage = resolve1((resolve1(layer) or {}).get("Usage")) or {}
        state = resolve1((resolve1(usage.get("View")) or {}).get("ViewState"))
        if isinstance(layer, PDFObjRef) and getattr(state, "name", "") == "OFF":
            hidden.add(layer.objid)
    return hidden


def _draw_notes(page: PDFPage, drawing: "Drawing", is_stale: bool, warnings: set[str]) -> None:
    """Notes and form fields, which lie on top of the page."""
    for note in resolve1(page.annots) or []:
        entries = resolve1(note)
        if not isinstance(entries, dict):
            continue
        flags = resolve1(entries.get("F"))
        if isinstance(flags, int) and flags & NOT_SHOWN:
            continue
        kind = getattr(resolve1(entries.get("Subtype")), "name", "")
        before = len(drawing.canvas.glyphs)
        # What marks a text lets it show, whether the file says so or not.
        if kind not in ("Highlight", "Popup"):
            try:
                with _hostile():
                    Interpreter(drawing.rsrcmgr, drawing).draw_note(page, entries)
            except ExtractionError as error:
                if error.code != "malformed_file":
                    raise
                # The page itself is fine.
                warnings.add("damaged_content")
        if kind == "Widget":
            parent = resolve1(entries.get("Parent"))
            inherited = parent.get("V") if isinstance(parent, dict) else None
            text = resolve1(entries.get("V", inherited))
        else:
            # The text of a link or a window belongs to something else.
            text = kind not in ("Link", "Popup") and resolve1(entries.get("Contents"))
        drawn = "".join(glyph.text for glyph in drawing.canvas.glyphs[before:])
        if text and (not drawn or (is_stale and _differs(text, drawn))):
            warnings.add("annotations_omitted")


def _differs(value: object, drawn: str) -> bool:
    return isinstance(value, bytes) and _letters(decode_text(value)) != _letters(drawn)


def _letters(text: str) -> str:
    return "".join(text.split())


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
