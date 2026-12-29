import io
import logging
import re
import subprocess
import sys
import time
import zlib

import pytest

from nuruiq_engine import layout, pdf
from nuruiq_engine.extraction import ExtractionError, extract

FONTS = """<< /F << /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>
/S << /Type /Font /Subtype /Type1 /BaseFont /Symbol >>
/B << /Type /Font /Subtype /TrueType /BaseFont /ABCDEF+Own /FirstChar 32 /LastChar 34
/Widths [500 500 500] /FontDescriptor << /Type /FontDescriptor /Flags 4 >> >>
/U << /Type /Font /Subtype /Type0 /BaseFont /Other /Encoding /Identity-H /DescendantFonts [
<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Other /CIDSystemInfo
<< /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>] >> >>"""
SCAN = "q 612 0 0 792 0 0 cm /Picture Do Q "
COVER = "50 650 300 100 re f "
STATES = "/ExtGState << /Clear 4 0 R /None 15 0 R /Full 16 0 R /Blend 17 0 R /Mask 18 0 R >>"
GROUP = "/Group << /S /Transparency >>"


def text(value: str, x: float = 72, y: float = 700, size: float = 10, font: str = "F") -> str:
    return f"BT /{font} {size} Tf 1 0 0 1 {x} {y} Tm ({value}) Tj ET "


def stream(content: str | bytes, entries: str = "", pack: bool = False) -> bytes:
    data = content.encode("latin-1") if isinstance(content, str) else content
    if pack:
        data, entries = zlib.compress(data), entries + " /Filter /FlateDecode"
    return f"<< {entries} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"


def form(content: str, entries: str = "") -> bytes:
    resources = f"/Resources << /Font {FONTS} {STATES} /XObject << /Inner 9 0 R >> >>"
    return stream(
        content, f"/Type /XObject /Subtype /Form /BBox [0 0 612 792] {resources} {entries}"
    )


def document(
    *pages: str | bytes,
    page: str = "",
    catalog: str = "",
    trailer: str = "",
    objects: dict[int, bytes] | None = None,
) -> bytes:
    """A PDF file. Objects 6 to 19 are free; pages start at 20 and their contents at 1000."""
    content = {
        1: f"<< /Type /Catalog /Pages 2 0 R {catalog} >>".encode(),
        2: f"<< /Type /Pages /Count {len(pages)} /Kids [".encode()
        + b" ".join(b"%d 0 R" % (20 + i) for i in range(len(pages)))
        + b"] >>",
        3: stream(
            b"\0" * 8, "/Type /XObject /Subtype /Image /Width 8 /Height 8 /BitsPerComponent 1"
        ),
        4: b"<< /Type /ExtGState /ca 0.3 >>",
        5: b"<< /Type /OCG /Name (Layer) >>",
        15: b"<< /Type /ExtGState /ca 0 >>",
        16: b"<< /Type /ExtGState /ca 1 /SMask /None >>",
        17: b"<< /Type /ExtGState /BM /Multiply >>",
        18: b"<< /Type /ExtGState /SMask << /S /Alpha /G 6 0 R >> >>",
    }
    for i, one in enumerate(pages):
        content[20 + i] = f"""<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]
            /Contents {1000 + i} 0 R {page} /Resources << /Font {FONTS}
            {STATES} /Properties << /Layer 5 0 R >>
            /XObject << /Picture 3 0 R /Form 6 0 R /Group 7 0 R >> >> >>""".encode()
        content[1000 + i] = one if isinstance(one, bytes) else stream(one)
    content |= objects or {}
    out, places = bytearray(b"%PDF-1.7\n"), {}
    for number, value in content.items():
        places[number] = len(out)
        out += b"%d 0 obj\n" % number + value + b"\nendobj\n"
    start = len(out)
    out += b"xref\n"
    for number, place in places.items():
        out += b"%d 1\n%010d 00000 n \n" % (number, place)
    size = max(places) + 1
    out += f"trailer << /Root 1 0 R /Size {size} {trailer} >>\n".encode()
    return bytes(out + b"startxref\n%d\n%%%%EOF" % start)


def run(tmp_path, *pages, **parts):
    path = tmp_path / "file"
    path.write_bytes(pages[0] if parts.get("raw") else document(*pages, **parts))
    extraction = extract(path, "a.pdf")
    return list(extraction.sections), extraction


def text_of(tmp_path, *pages, **parts):
    [section], _ = run(tmp_path, *pages, **parts)
    return section.content


def test_a_section_names_its_page(tmp_path):
    sections, result = run(tmp_path, text("One"), "", text("Three") + text("and more", y=680))
    assert [(s.ordinal, s.page, s.content) for s in sections] == [
        (0, 1, "One"),
        (1, 3, "Three\nand more"),
    ]
    assert result.source_format == {"type": "pdf", "pages": 3, "pages_without_text": []}
    assert (result.warnings, result.needs_review) == ([], False)


def test_words_follow_from_the_distance(tmp_path):
    # Without any space in the file. A digit of Helvetica is 0.556 wide.
    page = text("20") + text("16", 72 + 11.12) + text("7", 72 + 22.24 + 3)
    assert text_of(tmp_path, page) == "2016 7"
    kerned = "BT /F 10 Tf 72 700 Td [(1) -20 (2) 40 (3) -400 (4)] TJ ET"
    assert text_of(tmp_path, kerned) == "123 4"
    spread = "BT /F 10 Tf 1.5 Tc 72 700 Td (12) Tj (3 4) Tj ET"
    assert text_of(tmp_path, spread) == "123 4"


def test_an_empty_cell_does_not_move_the_next_value(tmp_path):
    rows = [("Nairobi", "42", "17"), ("Mombasa", "", "9"), ("", "5", "")]
    page = "".join(
        text(value, 72 + 100 * column, 700 - 15 * row)
        for row, values in enumerate(rows)
        for column, value in enumerate(values)
    )
    first, second, third = text_of(tmp_path, page).splitlines()
    assert first.split() == ["Nairobi", "42", "17"]
    assert second.index("9") == first.index("17")
    assert third.index("5") == first.index("42")


def test_columns_of_text_are_read_one_after_the_other(tmp_path):
    left = [f"left column has words {n}" for n in range(6)]
    right = [f"right column has words {n}" for n in range(6)]
    page = text("A title that stands across both of the columns", 72, 740, 14)
    for n in range(6):
        # Not always on the same line.
        page += text(left[n], 72, 700 - 12 * n) + text(right[n], 320, 703 - 12 * n)
    [section], result = run(tmp_path, page)
    lines = [line.strip() for line in section.content.splitlines() if line]
    assert lines == ["A title that stands across both of the columns", *left, *right]
    assert result.warnings == ["columns_separated"]


def test_a_table_with_long_cells_stays_together(tmp_path):
    page = "".join(
        text(value, 40 + 110 * column, 700 - 12 * row)
        for row in range(8)
        for column, value in enumerate(("1", "a cell with some words", "", str(row), "b", "2"))
    )
    [section], result = run(tmp_path, page)
    assert section.content.splitlines()[3].split() == [
        "1",
        "a",
        "cell",
        "with",
        "some",
        "words",
        "3",
        "b",
        "2",
    ]
    assert result.warnings == []


def test_raised_and_lowered_digits_stay_apart(tmp_path):
    power = text("10") + text("3", 72 + 11.12, 704, 6) + text("m", 72 + 15, 700)
    assert text_of(tmp_path, power) == "10³m"
    carbon = "BT /F 10 Tf 72 700 Td (CO) Tj /F 6 Tf -2 Ts (2) Tj /F 10 Tf 0 Ts ( 5) Tj ET"
    assert text_of(tmp_path, carbon) == "CO₂ 5"
    # The next line is no exponent, however close.
    assert text_of(tmp_path, text("10") + text("3", 72, 690)) == "10\n3"


@pytest.mark.parametrize(
    "hidden",
    [
        "3 Tr " + text("secret"),
        text("secret") + "1 g " + COVER,
        text("secret") + "q 300 0 0 100 50 650 cm /Picture Do Q ",
        text("secret", x=-200),
        "q 0 0 50 50 re W n " + text("secret") + "Q ",
        "/OC /Layer BDC " + text("secret") + "EMC ",
        "/OC /Layer BDC /Span BMC " + text("secret") + "EMC EMC ",
        "/Form Do ",
        text("secret", x=1e9),
        "/None gs " + text("secret"),
        "/None gs /Group Do ",
        text("secret") + "/Clear gs /Full gs " + COVER,
    ],
)
def test_text_that_a_reader_does_not_see(tmp_path, hidden):
    layers = "/OCProperties << /OCGs [5 0 R] /D << /OFF [5 0 R] >> >>"
    [section], result = run(
        tmp_path,
        f"q {hidden} Q " + text("shown", y=500),
        catalog=layers,
        objects={
            6: form(text("secret"), "/OC << /Type /OCMD /OCGs 5 0 R >>"),
            7: form("/Full gs " + text("secret"), GROUP),
        },
    )
    assert (section.content, result.warnings) == ("shown", ["hidden_text"])


@pytest.mark.parametrize(
    "page",
    [
        COVER + "1 g " + text("shown"),
        text("shown") + "q /Clear gs " + COVER + "Q",
        text("shown") + "q /Mask gs " + COVER + "Q",
        text("shown") + "q /Blend gs /Full gs " + COVER + "Q",
        text("shown") + "q /Clear gs /Group Do Q",
        "/None gs /Full gs " + text("shown"),
        # A line that strikes it out.
        text("shown") + "50 702 300 1 re f",
        text("shown") + "q 0 0 50 50 re W n " + COVER + "Q",
        # A clip without a path limits nothing.
        "W " + COVER + text("shown", y=300),
        # Turned by 45 degrees, only the area around it covers the text.
        text("shown") + "q 0.7 0.7 -0.7 0.7 190 550 cm 0 0 100 100 re f Q",
        "q /Form Do Q " + text("shown"),
        "/OC /Layer BDC " + text("shown") + "EMC",
        "/Span << /MCID 0 >> BDC " + text("shown") + "EMC EMC",
    ],
)
def test_text_that_a_reader_sees(tmp_path, page):
    objects = {
        6: form("0 0 1 1 re W n 5 0 0 5 0 0 cm"),
        7: form("/Full gs " + COVER, GROUP),
    }
    [section], result = run(tmp_path, page, objects=objects)
    assert (section.content, result.warnings) == ("shown", [])


def test_a_drawing_may_contain_text(tmp_path):
    drawing = form(text("in the drawing"), "/Matrix [1 0 0 1 0 -50]")
    page = "/Form Do " + text("above")
    assert text_of(tmp_path, page, objects={6: drawing}) == "above\n\nin the drawing"


def test_scanned_pages(tmp_path):
    with pytest.raises(ExtractionError) as error:
        run(tmp_path, SCAN)
    assert error.value.code == "no_text"

    sections, result = run(tmp_path, text("Title"), SCAN)
    assert [s.page for s in sections] == [1]
    assert result.warnings == ["pages_without_text"]
    assert result.source_format["pages_without_text"] == [2]
    assert not result.needs_review

    # Text that a program recognised lies behind the picture, or is invisible.
    for page in (text("recognised") + SCAN, SCAN + "3 Tr " + text("recognised")):
        [section], result = run(tmp_path, page)
        assert section.content == "recognised"
        assert (result.warnings, result.needs_review) == (["recognized_text"], True)


def test_a_wrong_length_loses_nothing(tmp_path):
    content = stream(text("all") + text("of it", y=600))
    length = re.search(rb"/Length \d+", content)[0]
    for wrong in (b"", b"/Length 0", b"/Length 20", b"/Length 99999"):
        [section], result = run(tmp_path, content.replace(length, wrong))
        assert section.content.split() == ["all", "of", "it"]
        assert result.warnings == []


def test_a_broken_list_of_objects_needs_review(tmp_path):
    content = re.sub(rb"startxref\n\d+", b"startxref\n5", document(text("a")))
    [section], result = run(tmp_path, content, raw=True)
    assert (section.content, result.needs_review) == ("a", True)
    assert result.warnings == ["damaged_content"]


def test_text_that_is_printed_twice(tmp_path):
    [section], result = run(tmp_path, text("1100") + text("1100", 72.4, 700.2))
    assert (section.content, result.warnings) == ("1100", [])
    _, result = run(tmp_path, text("1100") + text("2345", 73))
    assert (result.warnings, result.needs_review) == (["overlapping_text"], True)


def test_turned_pages_and_text(tmp_path):
    level = text("first 1") + text("second 2", y=680)
    for angle in (90, 180, 270):
        assert text_of(tmp_path, level, page=f"/Rotate {angle}") == "first 1\nsecond 2"
    sideways = "BT /F 10 Tf 0 1 -1 0 300 100 Tm (on its) Tj 0 1 -1 0 312 100 Tm (side) Tj ET"
    assert text_of(tmp_path, text("a longer text") + sideways) == "a longer text\n\non its\nside"
    # Scanned a little askew, a line drops by more than its height.
    askew = "BT /F 5 Tf 0.9998 -0.0175 0.0175 0.9998 72 700 Tm (1" + " " * 300 + "2) Tj ET"
    assert text_of(tmp_path, askew).split() == ["1", "2"]
    assert "\n" not in text_of(tmp_path, askew)


def test_characters_that_cannot_be_read(tmp_path):
    [section], result = run(tmp_path, text("5 ") + text("m", 80, font="S") + text("g", 86))
    assert (section.content, result.warnings) == ("5 �g", ["symbols_unreadable"])
    [section], result = run(
        tmp_path, text("1") + text("\\000A", 77.56, font="U") + text("2", 87.56)
    )
    assert (section.content, result.warnings) == ("1�2", ["symbols_unreadable"])
    [section], result = run(tmp_path, text('!"', font="B"))
    assert (result.warnings, result.needs_review) == (["characters_guessed"], True)


def test_what_is_not_part_of_the_text(tmp_path):
    entries = "/Type /Annot /Rect [0 0 9 9]"
    for kind, expected in (
        ("/Subtype /Widget /FT /Tx /V (42)", ["annotations_omitted"]),
        ("/Subtype /FreeText /Contents (42)", ["annotations_omitted"]),
        ("/Subtype /Widget /FT /Tx", []),
        ("/Subtype /Link", []),
    ):
        _, result = run(tmp_path, text("a"), page=f"/Annots [<< {entries} {kind} >> null 7 0 R]")
        assert result.warnings == expected


def test_missing_parts_need_review(tmp_path):
    count = {2: b"<< /Type /Pages /Count 2 /Kids [20 0 R] >>"}
    resources = f"/Resources << /Font {FONTS} >>"
    page = f"<< /Type /Page /Parent 2 0 R /Contents [1000 0 R 7 0 R] {resources} >>"
    for objects in (count, {20: page.encode()}):
        [section], result = run(tmp_path, text("a"), objects=objects)
        assert section.content == "a"
        assert (result.warnings, result.needs_review) == (["damaged_content"], True)


def test_damaged_streams_need_review(tmp_path):
    packed = zlib.compress("".join(text(f"line {n}", y=2 * n, size=2) for n in range(300)).encode())
    middle = len(packed) // 2
    for data in (packed[:middle], packed[:middle] + b"\xff" * 20 + packed[middle + 20 :]):
        _, result = run(tmp_path, text("a"), stream(data, "/Filter /FlateDecode"))
        assert (result.warnings, result.needs_review) == (["damaged_content"], True)
    # A wrong checksum loses nothing.
    [section], result = run(tmp_path, stream(packed[:-4] + b"1234", "/Filter /FlateDecode"))
    assert (len(section.content.split()), result.warnings) == (600, [])
    _, result = run(tmp_path, text("a") + "/Missing Do (1) Tj")
    assert (result.warnings, result.needs_review) == (["damaged_content"], True)


KEYS = f"/O <{'0' * 64}> /U <{'0' * 64}>"
ENCRYPT = f"/ID [(a) (b)] /Encrypt << /Filter /Standard /V 1 /R 2 /P -1 {KEYS} >>"
LOOP = {2: b"<< /Type /Pages /Count 1 /Kids [2 0 R] >>"}
BOMB = {6: form("/Inner Do " * 100), 9: form("/Inner Do " * 100)}
NESTED = {
    6: form("/A Do " * 60).replace(b"/Inner 9", b"/A 7"),
    7: form("/A Do " * 60).replace(b"/Inner 9", b"/A 8"),
    8: form("/A Do " * 60).replace(b"/Inner 9", b"/A 9"),
    9: form(" "),
}


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", "content_mismatch"),
        (b"PK\x03\x04 a.docx", "content_mismatch"),
        (b"%PDF-1.7\n", "malformed_file"),
        (document(text("a"))[:300], "malformed_file"),
        (document(text("a"), trailer=ENCRYPT), "encrypted_file"),
        (document("", objects=LOOP), "no_text"),
        (document("/Form Do", objects=BOMB), "no_text"),
        (document("/Form Do", objects=NESTED), "too_large"),
        (document(text("a" * 200_001)), "too_large"),
        (document(*[""] * 2001), "too_large"),
        (document((text("a") + COVER) * 1), "no_text"),
    ],
)
def test_files_that_cannot_be_used(tmp_path, content, code):
    with pytest.raises(ExtractionError) as error:
        run(tmp_path, content, raw=True)
    assert error.value.code == code


def test_much_content_takes_time_in_proportion(tmp_path):
    def cost(page: str) -> float:
        path = tmp_path / "file"
        path.write_bytes(document(page))
        start = time.perf_counter()
        extract(path, "a.pdf")
        return time.perf_counter() - start

    raised = "".join(text("1", 72 + n % 90 * 5, 700 - n * 0.01, 6 + n % 5) for n in range(2000))
    lines = "".join(
        text("a word or two of prose", 72 + n % 2 * 250, 5 + n * 0.3) for n in range(500)
    )
    covers = "".join(text("a", n % 500, n % 700) + "0 0 9 9 re f " for n in range(2000))
    for page in (raised, lines, covers):
        assert cost(page * 4) < 8 * cost(page) + 0.5


def test_a_file_that_unpacks_to_more_than_the_memory(tmp_path):
    path = tmp_path / "bomb.pdf"
    path.write_bytes(document(stream(b" " * 400_000_000, pack=True)))
    code = (
        "import pathlib, sys\nfrom nuruiq_engine import worker\nworker.limit_memory()\n"
        "try:\n    worker.extract(pathlib.Path(sys.argv[1]), 'a.pdf')\n"
        "except MemoryError:\n    print('refused')\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(path)], capture_output=True, text=True, check=False
    )
    assert done.stdout == "refused\n", done.stderr


def test_a_file_leaves_nothing_behind(tmp_path):
    names = " ".join(f"/Name{n} gs word{n}" for n in range(1000))
    run(tmp_path, names + text("a"))
    run(tmp_path, text("a"))
    assert not {"Name1", b"word1"} & {*pdf.PSLiteralTable.dict, *pdf.PSKeywordTable.dict}


def test_a_huge_page_makes_no_huge_text(tmp_path):
    page = document(text("1", 0, 0) + text("2", 900_000, 0)).replace(b"612 792", b"999999 792")
    [section], _ = run(tmp_path, page, raw=True)
    assert section.content.split() == ["1", "2"]
    assert len(section.content) == layout.MAX_LINE_COLUMNS + 1


def test_a_page_with_very_much_text_has_several_sections(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf, "SECTION_CHARACTERS", 50)
    page = "".join(text(f"line {n:03}", y=700 - 12 * n) for n in range(20))
    sections, _ = run(tmp_path, page)
    assert {s.page for s in sections} == {1}
    assert len(sections) > 1
    assert "".join(s.content for s in sections) == "\n".join(f"line {n:03}" for n in range(20))


def test_contents_do_not_reach_the_log(tmp_path, monkeypatch):
    messages = io.StringIO()
    monkeypatch.setattr(logging.getLogger(), "handlers", [logging.StreamHandler(messages)])
    run(tmp_path, text("a") + "(secret) " * 6 + "Tm")
    assert messages.getvalue() == ""
