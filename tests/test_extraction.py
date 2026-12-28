import csv
import io

import pytest

from nuruiq_engine import extraction
from nuruiq_engine.extraction import ExtractionError, extract


def run(tmp_path, content: bytes, name: str = "data.csv"):
    path = tmp_path / "content"
    path.write_bytes(content)
    result = extract(path, name)
    return list(result.sections), result.warnings


def rows(section) -> list[list[str]]:
    return list(csv.reader(io.StringIO(section.content)))


def test_keeps_values_exactly_as_written(tmp_path):
    source = b'name,value,note\r\nX,1.50,"a, b"\r\nY,,"line 1\nline 2"\r\n'
    [section], warnings = run(tmp_path, source)
    assert rows(section) == [
        ["name", "value", "note"],
        ["X", "1.50", "a, b"],
        # The missing value stays missing: it does not become a zero.
        ["Y", "", "line 1\nline 2"],
    ]
    assert (section.row_start, section.row_end) == (1, 3)
    assert section.columns == ["name", "value", "note"]
    assert warnings == []


def test_splits_long_tables_and_keeps_track_of_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "ROWS_PER_SECTION", 2)
    sections, _ = run(tmp_path, b"a,b\n1,2\n3,4\n5,6\n7,8\n")
    assert [(s.ordinal, s.row_start, s.row_end) for s in sections] == [
        (0, 1, 2),
        (1, 3, 4),
        (2, 5, 5),
    ]
    assert all(s.columns == ["a", "b"] for s in sections)
    assert rows(sections[1]) == [["3", "4"], ["5", "6"]]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"a;b\n1,5;2,3\n", [["a", "b"], ["1,5", "2,3"]]),
        (b"a\tb\n1\t2\n", [["a", "b"], ["1", "2"]]),
        (b"a|b\n1|2\n", [["a", "b"], ["1", "2"]]),
        # Rows of unequal length are kept, not padded or dropped.
        (b"a;b;c\n1;2\n3;4;5\n", [["a", "b", "c"], ["1", "2"], ["3", "4", "5"]]),
        (b"only\none\n", [["only"], ["one"]]),
    ],
)
def test_finds_the_delimiter(tmp_path, content, expected):
    [section], _ = run(tmp_path, content)
    assert rows(section) == expected


@pytest.mark.parametrize(
    ("encoding", "warnings"),
    [
        ("utf-8", []),
        ("utf-8-sig", []),
        ("utf-16", []),
        ("cp1252", ["encoding_guessed"]),
    ],
)
def test_reads_encodings_and_says_when_it_guessed(tmp_path, encoding, warnings):
    [section], found = run(tmp_path, "pays,valeur\nCôte d'Ivoire,1\n".encode(encoding))
    assert rows(section)[1] == ["Côte d'Ivoire", "1"]
    assert section.columns == ["pays", "valeur"]
    assert found == warnings


@pytest.mark.parametrize(
    ("content", "name", "code"),
    [
        (b"", "a.csv", "empty_document"),
        (b"%PDF-1.7\n", "a.csv", "content_mismatch"),
        (b"PK\x03\x04zip", "a.csv", "content_mismatch"),
        (b"a,b\n\x00\x01,2\n", "a.csv", "malformed_file"),
        (b'a,b\n1,"never closed\n2,3\n', "a.csv", "malformed_file"),
        (b"a,b\n\x81,1\n", "a.csv", "malformed_file"),
        (b"%PDF-1.7\n", "a.pdf", "unsupported_format"),
        (b"a,b\n", "no-extension", "unsupported_format"),
    ],
)
def test_refuses_what_it_cannot_read(tmp_path, content, name, code):
    with pytest.raises(ExtractionError) as error:
        run(tmp_path, content, name)
    assert error.value.code == code


def test_refuses_tables_beyond_the_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "MAX_ROWS", 2)
    monkeypatch.setattr(extraction, "MAX_COLUMNS", 3)
    for content in (b"a\nb\nc\n", b"a,b,c,d\n"):
        with pytest.raises(ExtractionError) as error:
            run(tmp_path, content)
        assert error.value.code == "too_large"
