"""Text extraction. Files are hostile input: refuse what cannot be read exactly."""

import codecs
import contextlib
import csv
import io
import re
from collections import Counter
from collections.abc import Callable, Iterator
from itertools import islice
from pathlib import Path

from nuruiq_engine.docx import extract_docx
from nuruiq_engine.pdf import extract_pdf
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

MAX_ROWS = 1_000_000
MAX_FIELD_CHARACTERS = 100_000
# In order of preference when two fit equally well: text and decimal numbers
# contain commas more often than they contain the others.
DELIMITERS = "\t;|,"

csv.field_size_limit(MAX_FIELD_CHARACTERS)


def extract(path: Path, file_name: str) -> Extraction:
    suffix = Path(file_name).suffix.lower()
    extractor = EXTRACTORS.get(suffix)
    if extractor is None:
        raise ExtractionError("unsupported_format", f"No extractor for '{suffix}' files yet.")
    return extractor(path)


def extract_csv(path: Path) -> Extraction:
    with path.open("rb") as f:
        head = f.read(8)
    if not head:
        raise ExtractionError("empty_document", "The file is empty.")
    if head.startswith((b"%PDF", b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
        raise ExtractionError("content_mismatch", "The content is not CSV.")

    encoding, guessed = _encoding(path, head)
    delimiter, ambiguous = _delimiter(path, encoding)
    columns = next(_records(path, encoding, delimiter), None)
    if columns is None:
        raise ExtractionError("empty_document", "The file has no records.")
    return Extraction(
        _sections(_records(path, encoding, delimiter)),
        # The first record stays in the text too: it might not be a header.
        {"encoding": encoding, "delimiter": delimiter, "columns": columns},
        ["encoding_guessed"] * guessed + ["delimiter_ambiguous"] * ambiguous,
        needs_review=ambiguous,
    )


def _encoding(path: Path, head: bytes) -> tuple[str, bool]:
    """Find an encoding that decodes the whole file. The flag marks a guess."""
    if head.startswith(codecs.BOM_UTF8):
        candidates = [("utf-8-sig", False)]
    elif head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        candidates = [("utf-16", False)]
    else:
        # Any other single-byte encoding would decode as cp1252 too, so a
        # success there is only a guess.
        candidates = [("utf-8", False), ("cp1252", True)]
    for encoding, guessed in candidates:
        try:
            with path.open(encoding=encoding, newline="") as f:
                while f.read(1024 * 1024):
                    pass
        except UnicodeError:
            continue
        return encoding, guessed
    raise ExtractionError("malformed_file", "The text encoding could not be determined.")


def _delimiter(path: Path, encoding: str) -> tuple[str, bool]:
    """Choose the delimiter that gives the most records the same number of fields.

    The flag says that the choice is doubtful. "1,50;2,50" is two decimal
    numbers or three fields, and only a person can tell which.
    """
    with path.open(encoding=encoding, newline="") as f:
        sample = f.read(64 * 1024)
        if f.read(1):
            # Drop the record that the sample cut in half.
            sample = sample[: sample.rfind("\n") + 1] or sample

    first: dict[str, int] = {}
    usual: dict[str, int] = {}
    count: dict[str, int] = {}
    for delimiter in DELIMITERS:
        widths = _widths(sample, delimiter)
        first[delimiter] = widths[0] if widths else 0
        usual[delimiter], count[delimiter] = max(
            Counter(width for width in widths if width > 1).items(),
            key=lambda item: (item[1], item[0]),
            default=(0, 0),
        )

    # max() keeps the first of equals, so DELIMITERS is in order of preference.
    best = max(DELIMITERS, key=lambda delimiter: count[delimiter])
    if count[best] == 0:
        return ",", False  # A single column.

    # A title above the table, or a header that another delimiter would split.
    header_does_not_fit = first[best] < usual[best]
    # One that does not split the first record is only punctuation in the data.
    # Commas are common in text and numbers. So they are no rival unless they fit
    # the data too, and if they win, any other delimiter in the header is one,
    # however few records it splits: empty fields at the end may be left out.
    rival = any(
        first[delimiter] > 1
        and (
            best == ","
            or (first[delimiter] == usual[delimiter] and count[delimiter] * 2 >= count[best])
        )
        for delimiter in DELIMITERS
        if delimiter != best
    )
    # Two columns of whole numbers, or one of decimal numbers.
    only_decimals = best == "," and all(
        re.fullmatch(r"\s*[-+]?\d+,\d+\s*", line) for line in sample.splitlines() if line.strip()
    )
    return best, header_does_not_fit or rival or only_decimals


def _widths(sample: str, delimiter: str) -> list[int]:
    """Count the fields per record, up to the first record that is unreadable.

    Not strict: this only compares delimiters. Reading the file with the chosen
    one is strict, so damage is reported there and cannot influence the choice.
    """
    widths: list[int] = []
    # Reading stops at the error, which keeps what was counted before it.
    with contextlib.suppress(csv.Error):
        for record in islice(csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter), 50):
            if record:
                widths.append(len(record))
    return widths


def _records(path: Path, encoding: str, delimiter: str) -> Iterator[list[str]]:
    with path.open(encoding=encoding, newline="") as f:
        # Strict: an unclosed quote is an error, instead of swallowing the rest
        # of the file into one cell.
        reader = csv.reader(f, delimiter=delimiter, strict=True)
        number = 0
        try:
            for number, record in enumerate(reader, 1):
                if (
                    number > MAX_ROWS
                    or len(record) > MAX_COLUMNS
                    or sum(map(len, record)) > MAX_RECORD_CHARACTERS
                ):
                    raise ExtractionError("too_large", f"Record {number} exceeds the limits.")
                if any("\0" in value for value in record):
                    raise ExtractionError("malformed_file", f"Binary data in record {number}.")
                yield record
        except csv.Error as error:
            raise ExtractionError(
                "malformed_file", f"Record {number + 1}, line {reader.line_num}: {error}."
            ) from error


def _sections(records: Iterator[list[str]]) -> Iterator[ExtractedSection]:
    rows: list[list[str]] = []
    first, ordinal, characters = 1, 0, 0

    def section() -> ExtractedSection:
        return ExtractedSection(ordinal, table_text(rows), first, first + len(rows) - 1)

    for record in records:
        rows.append(record)
        characters += sum(map(len, record))
        if len(rows) == ROWS_PER_SECTION or characters >= SECTION_CHARACTERS:
            yield section()
            first, ordinal, characters = first + len(rows), ordinal + 1, 0
            rows = []
    if rows:
        yield section()


EXTRACTORS: dict[str, Callable[[Path], Extraction]] = {
    ".csv": extract_csv,
    ".docx": extract_docx,
    ".pdf": extract_pdf,
}
