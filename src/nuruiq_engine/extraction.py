"""Text extraction. Files are hostile input: refuse what cannot be read exactly."""

import codecs
import csv
import io
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

ROWS_PER_SECTION = 200
MAX_ROWS = 1_000_000
MAX_COLUMNS = 1_000
MAX_FIELD_CHARACTERS = 100_000
DELIMITERS = ",;\t|"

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
    columns: list[str]
    content: str


@dataclass
class Extraction:
    """Sections are produced lazily: a large table never sits in memory."""

    sections: Iterator[ExtractedSection]
    warnings: list[str] = field(default_factory=list)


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
    delimiter = _delimiter(path, encoding)
    warnings = ["encoding_guessed"] if guessed else []
    return Extraction(_csv_sections(path, encoding, delimiter), warnings)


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


def _delimiter(path: Path, encoding: str) -> str:
    """Choose the delimiter that gives the most records the same number of fields."""
    with path.open(encoding=encoding, newline="") as f:
        sample = f.read(64 * 1024)
        if f.read(1):
            # Drop the record that the sample cut in half.
            sample = sample[: sample.rfind("\n") + 1] or sample
    best, best_score = ",", (0, 0)
    for delimiter in DELIMITERS:
        try:
            reader = csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter, strict=True)
            widths = Counter(len(record) for record in islice(reader, 50) if len(record) > 1)
        except csv.Error:
            continue
        score = max(((count, width) for width, count in widths.items()), default=(0, 0))
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _csv_sections(path: Path, encoding: str, delimiter: str) -> Iterator[ExtractedSection]:
    columns: list[str] = []
    rows: list[list[str]] = []
    first, number, ordinal = 1, 0, 0

    def section() -> ExtractedSection:
        out = io.StringIO(newline="")
        csv.writer(out, lineterminator="\n").writerows(rows)
        return ExtractedSection(ordinal, first, number, columns, out.getvalue())

    with path.open(encoding=encoding, newline="") as f:
        # Strict: an unclosed quote is an error, instead of swallowing the rest
        # of the file into one cell.
        reader = csv.reader(f, delimiter=delimiter, strict=True)
        try:
            for record in reader:
                number += 1
                if number > MAX_ROWS or len(record) > MAX_COLUMNS:
                    raise ExtractionError(
                        "too_large", f"Limits: {MAX_ROWS} rows, {MAX_COLUMNS} columns."
                    )
                if any("\0" in value for value in record):
                    raise ExtractionError("malformed_file", f"Binary data in record {number}.")
                if number == 1:
                    # Kept in the content as well: it might not be a header.
                    columns = record
                rows.append(record)
                if len(rows) == ROWS_PER_SECTION:
                    yield section()
                    rows, first, ordinal = [], number + 1, ordinal + 1
        except csv.Error as error:
            raise ExtractionError(
                "malformed_file", f"Record {number + 1}, line {reader.line_num}: {error}."
            ) from error
    if rows:
        yield section()
    elif number == 0:
        raise ExtractionError("empty_document", "The file has no records.")


EXTRACTORS: dict[str, Callable[[Path], Extraction]] = {".csv": extract_csv}
