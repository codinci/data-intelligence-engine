import csv
import io

import pytest

from nuruiq_engine import extraction
from nuruiq_engine.extraction import ExtractionError, extract


def run(tmp_path, content: bytes, name: str = "data.csv"):
    path = tmp_path / "content"
    path.write_bytes(content)
    result = extract(path, name)
    return list(result.sections), result


def rows(section) -> list[list[str]]:
    return list(csv.reader(io.StringIO(section.content)))


def test_keeps_values_exactly_as_written(tmp_path):
    source = b'name,value,note\r\nX,1.50,"a, b"\r\nY,,"line 1\nline 2"\r\n'
    [section], result = run(tmp_path, source)
    assert rows(section) == [
        ["name", "value", "note"],
        ["X", "1.50", "a, b"],
        # The missing value stays missing: it does not become a zero.
        ["Y", "", "line 1\nline 2"],
    ]
    assert (section.row_start, section.row_end) == (1, 3)
    assert result.source_format["columns"] == ["name", "value", "note"]
    assert result.warnings == []


def test_splits_long_tables_and_keeps_track_of_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "ROWS_PER_SECTION", 2)
    sections, _ = run(tmp_path, b"a,b\n1,2\n3,4\n5,6\n7,8\n")
    assert [(s.ordinal, s.row_start, s.row_end) for s in sections] == [
        (0, 1, 2),
        (1, 3, 4),
        (2, 5, 5),
    ]
    assert rows(sections[1]) == [["3", "4"], ["5", "6"]]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"a;b\n1,5;2,3\n", [["a", "b"], ["1,5", "2,3"]]),
        (b"Area, km2;Share\n1,5;2,3\n", [["Area, km2", "Share"], ["1,5", "2,3"]]),
        (b"a\tb\n1\t2\n", [["a", "b"], ["1", "2"]]),
        (b"a|b\n1|2\n", [["a", "b"], ["1", "2"]]),
        # Rows of unequal length are kept, not padded or dropped.
        (b"a;b;c\n1;2\n3;4;5\n", [["a", "b", "c"], ["1", "2"], ["3", "4", "5"]]),
        (b"only\none\n", [["only"], ["one"]]),
    ],
)
def test_finds_the_delimiter(tmp_path, content, expected):
    [section], result = run(tmp_path, content)
    assert rows(section) == expected
    assert not result.needs_review


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # Decimal commas without a header: also three fields split at commas.
        (b"1,50;2,50\n3,50;4,50\n", [["1,50", "2,50"], ["3,50", "4,50"]]),
        # One uneven row must not hide the doubt.
        (b"1,5;2,5\n3,5;4,5\n5,5\n", None),
        # As semicolons, a quote is never closed. As commas, it is just text.
        (b'1,5;"x\n2,5;3\n', None),
        # One uneven row makes the commas fit better, but not the header.
        (b"site;amount;note\nA;1,50\nB;2,50\nC;3,50\nD;4,50\nE;5,50;ok\n", None),
        (b"site, name;amount;note\nA;1,50\nB;2,50\nC;3,50;ok\n", None),
        # Empty fields at the end are left out.
        (b"site, name;amount;note;code\nA;1,50\nB;2,50;ok\nC;3,50;ok;1\nD;4,50\nE;5,50;ok\n", None),
        (b"1,50;2\n3,50;4;5\n6,50\n", None),
        (b"amount, EUR;note\n1,50\n2,50;ok\n3,50\n4,50\n", None),
        # A title above the table is not its header.
        (b"Table 1\n1,5;2,3\n4,5;5,3\n", [["Table 1"], ["1,5", "2,3"], ["4,5", "5,3"]]),
        # One column of decimal numbers, or two columns.
        (b"value\n1,50\n2,50\n", None),
        (b"1,5\n2,5\n", None),
    ],
)
def test_says_when_two_readings_are_possible(tmp_path, content, expected):
    sections, result = run(tmp_path, content)
    assert result.needs_review
    assert result.warnings == ["delimiter_ambiguous"]
    if expected:
        assert rows(sections[0]) == expected


@pytest.mark.parametrize(
    ("source", "second_row"),
    [
        (b'"country","note"\n"A","x; y"\n"B","z; w"\n', ["A", "x; y"]),
        (b"name;tags\nA;x, y\nB;z, w\n", ["A", "x, y"]),
        # Read with semicolons, the quote would never be closed.
        (b'id,notes\n1,see;"draft\n2,ok\n', ["1", 'see;"draft']),
        (b"a,b\n1,2\n3,4\n", ["1", "2"]),
    ],
)
def test_punctuation_in_text_is_not_a_delimiter(tmp_path, source, second_row):
    [section], result = run(tmp_path, source)
    assert rows(section)[1] == second_row
    assert not result.needs_review


def test_wide_rows_make_short_sections(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "SECTION_CHARACTERS", 10)
    sections, _ = run(tmp_path, b"long header,b\n1,2\n12345678,90\n3,4\n")
    assert [(s.row_start, s.row_end) for s in sections] == [(1, 1), (2, 3), (4, 4)]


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
    [section], result = run(tmp_path, "pays,valeur\nCôte d'Ivoire,1\n".encode(encoding))
    assert rows(section)[1] == ["Côte d'Ivoire", "1"]
    assert result.source_format["columns"] == ["pays", "valeur"]
    assert result.warnings == warnings


@pytest.mark.parametrize(
    ("content", "name", "code"),
    [
        (b"", "a.csv", "empty_document"),
        (b"%PDF-1.7\n", "a.csv", "content_mismatch"),
        (b"PK\x03\x04zip", "a.csv", "content_mismatch"),
        (b"a,b\n\x00\x01,2\n", "a.csv", "malformed_file"),
        (b'a,b\n1,"never closed\n2,3\n', "a.csv", "malformed_file"),
        (b"a,b\n\x81,1\n", "a.csv", "malformed_file"),
        (b'a;b\n1;"never closed\n2;3\n', "a.csv", "malformed_file"),
        (b'a;"never closed\n1;2\n', "a.csv", "malformed_file"),
        # Damage does not make another delimiter look better.
        (b'a;b\n1,0;"x"oops\n2,0;3\n', "a.csv", "malformed_file"),
        (b"%PDF-1.7\n", "a.pdf", "malformed_file"),
        (b"a", "a.odt", "unsupported_format"),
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
    monkeypatch.setattr(extraction, "MAX_RECORD_CHARACTERS", 20)
    for content in (b"a\nb\nc\n", b"a,b,c,d\n", b"a" * 21):
        with pytest.raises(ExtractionError) as error:
            run(tmp_path, content)
        assert error.value.code == "too_large"
