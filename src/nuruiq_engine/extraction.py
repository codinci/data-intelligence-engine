"""Text extraction. Files are hostile input: refuse what cannot be read exactly."""

import codecs
import csv
import io
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any

ROWS_PER_SECTION = 200
MAX_ROWS = 1_000_000
MAX_COLUMNS = 1_000
MAX_FIELD_CHARACTERS = 100_000
MAX_RECORD_CHARACTERS = 1_000_000
# A section also ends here, so that wide rows do not fill the memory.
SECTION_CHARACTERS = 200_000
# In order of preference when two fit equally well: text and decimal numbers
# contain commas more often than they contain the others.
DELIMITERS = "\t;|,"

csv.field_size_limit(MAX_FIELD_CHARACTERS)


class ExtractionError(Exception):
    """The file itself is the problem, so trying again cannot help."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class ExtractedSection:
    ordinal: int
    row_start: int
    row_end: int
    content: str


@dataclass
class Extraction:
    """Sections are produced lazily: a large table never sits in memory."""

    sections: Iterator[ExtractedSection]
    # How the file was read, so that a person can check and repeat it.
    source_format: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    # The text may be wrong. Do not use it until a person has looked.
    needs_review: bool = False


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

    The flag says that another reading is plausible. "1,50;2,50" is two decimal
    numbers or three fields, and only a person can tell which.
    """
    with path.open(encoding=encoding, newline="") as f:
        sample = f.read(64 * 1024)
        if f.read(1):
            # Drop the record that the sample cut in half.
            sample = sample[: sample.rfind("\n") + 1] or sample

    scores: dict[str, int] = {}
    splits_first_record = set()
    never_closed = set()
    for delimiter in DELIMITERS:
        widths: list[int] = []
        reader = csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter, strict=True)
        try:
            widths.extend(len(record) for record in islice(reader, 50) if record)
        except csv.Error as error:
            if "unexpected end of data" in str(error):
                never_closed.add(delimiter)
        usual, scores[delimiter] = max(
            Counter(width for width in widths if width > 1).items(),
            key=lambda item: (item[1], item[0]),
            default=(0, 0),
        )
        if usual and widths[0] == usual:
            splits_first_record.add(delimiter)

    # max() keeps the first of equals, so DELIMITERS is in order of preference.
    best = max(DELIMITERS, key=lambda delimiter: scores[delimiter])
    if scores[best] == 0:
        best = ","
    quote_conflict = bool(never_closed) and best not in never_closed
    if quote_conflict and scores[best] == 0:
        raise ExtractionError("malformed_file", "A quoted value is never closed.")
    # A rival that does not split the header is only punctuation in the data.
    rival = any(
        delimiter != best
        and delimiter in splits_first_record
        and scores[delimiter] * 2 >= scores[best]
        for delimiter in DELIMITERS
    )
    return best, quote_conflict or rival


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
        out = io.StringIO(newline="")
        csv.writer(out, lineterminator="\n").writerows(rows)
        return ExtractedSection(ordinal, first, first + len(rows) - 1, out.getvalue())

    for record in records:
        rows.append(record)
        characters += sum(map(len, record))
        if len(rows) == ROWS_PER_SECTION or characters >= SECTION_CHARACTERS:
            yield section()
            first, ordinal, characters = first + len(rows), ordinal + 1, 0
            rows = []
    if rows:
        yield section()


EXTRACTORS: dict[str, Callable[[Path], Extraction]] = {".csv": extract_csv}
