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
LAYER = "/Properties << /Layer 5 0 R >>"
COVER = "50 650 300 100 re f "
STATES = """/ExtGState << /Clear 4 0 R /None 15 0 R /Full 16 0 R /Blend 17 0 R /Mask 18 0 R
/NoLine 19 0 R /Pen 11 0 R /Odd << /ca true >>
/Lighter << /BM /Screen >>
/Difference << /BM /Difference >> >>"""
ROUND = "50 700 m 50 760 350 760 350 700 c 350 640 50 640 50 700 c "
GROUP = "/Group << /S /Transparency >>"


def text(value: str, x: float = 72, y: float = 700, size: float = 10, font: str = "F") -> str:
    return f"BT /{font} {size} Tf 1 0 0 1 {x} {y} Tm ({value}) Tj ET "


def stream(content: str | bytes, entries: str = "", pack: bool = False) -> bytes:
    data = content.encode("latin-1") if isinstance(content, str) else content
    if pack:
        data, entries = zlib.compress(data), entries + " /Filter /FlateDecode"
    return f"<< {entries} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"


def form(content: str, entries: str = "") -> bytes:
    resources = f"/Resources << /Font {FONTS} {STATES} {LAYER} /XObject << /Inner 9 0 R >> >>"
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
        19: b"<< /Type /ExtGState /CA 0 >>",
    }
    for i, one in enumerate(pages):
        content[20 + i] = f"""<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]
            /Contents {1000 + i} 0 R {page} /Resources << /Font {FONTS}
            {STATES} {LAYER}
            /XObject << /Picture 3 0 R /Form 6 0 R /Group 7 0 R
            /Plain 8 0 R /Covered 9 0 R /Alone 10 0 R /White 12 0 R >> >> >>""".encode()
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


def test_centred_lines_are_no_column(tmp_path):
    page = "".join(
        text(f"centred {n} words in a line", 200, 780 - 12 * n)
        + text(f"left column has words {n} and more of them", 72, 700 - 12 * n)
        + text(f"right column has words {n} and more", 320, 703 - 12 * n)
        for n in range(6)
    )
    page += "".join(text(f"a short line {n} of few words", 60, 600 - 12 * n, 8) for n in range(5))
    lines = [line.strip() for line in text_of(tmp_path, page).splitlines() if line]
    assert [line.split()[0] for line in lines[6:18]] == ["left"] * 6 + ["a"] * 5 + ["right"]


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
        text("secret", size=0),
        "0 Tz " + text("secret"),
        # A stroke that nobody sees.
        "/NoLine gs 1 Tr " + text("secret"),
        # A drawing starts with the state of whoever draws it.
        "BT 3 Tr ET /Plain Do ",
        # Within a transparent group, an opaque bar still hides what is below it.
        "/Clear gs /Covered Do ",
        # A frame as a clip, with a hole in the middle.
        "0 0 612 792 re 50 650 300 100 re W* n " + text("secret"),
        # Not only bars hide text: an ellipse, a thick line, a bar at an angle.
        text("secret") + ROUND + "f ",
        text("secret") + "30 w 50 703 m 200 703 l S ",
        text("secret") + "q 0.7 0.7 -0.7 0.7 72 600 cm 0 0 200 200 re f Q ",
        text("secret") + "q 0.7 0.7 -0.7 0.7 72 600 cm 40 w 0 60 m 200 60 l S Q ",
        # Many together: strips, tiles, dots and dashes that touch, and round ends.
        text("secret") + "".join(f"50 {690 + 2 * n} 200 2 re f " for n in range(12)),
        text("secret") + "".join(f"{50 + 3 * n} 690 3 20 re f " for n in range(40)),
        text("secret") + "50 690 200 14 re f " + ROUND + "f ",
        text("secret") + "30 w 1 J [0 5] 0 d 60 703 m 200 703 l S ",
        text("secret") + "30 w [7] 0 d 50 703 m 200 703 l S [7] 7 d 50 703 m 200 703 l S ",
        text("secret") + "30 w [1.8 0.2] 0 d 50 703 m 200 703 l S ",
        text("secret") + "90 w 1 J 85 703 m 85 703 l S ",
        text("secret") + "90 w 2 J 85 703 m 85 703 l S ",
        text("secret") + "/Pen gs 85 703 m 85 703 l S ",
        "BT 7 Tr /F 10 Tf 72 700 Td (secret) Tj ET /NoLine gs 40 w 50 703 m 200 703 l B* ",
        # The corner of a thick frame.
        text("secret") + "60 w 101 684 200 -90 re S ",
        # Black that is mixed with the text, or a group that is not mixed with it at all.
        text("secret") + "/Blend gs 0 0 0 rg " + COVER,
        text("secret") + "/Alone Do ",
        # In the colour of what it stands on.
        "1 g " + text("secret"),
        "0 0 0 0 k " + text("secret"),
        COVER + text("secret"),
        "1 0 0 rg " + COVER + "20 w 1 0 0 RG 50 703 m 100 703 l S " + text("secret"),
        "q 0 g " + COVER + "/DeviceGray cs " + text("secret") + "Q ",
        "0 g " + COVER + "1 g /DeviceRGB cs " + text("secret"),
        # A black letter beside it, or white paint in the letters that are cut out.
        "1 g BT /F 10 Tf 72 700 Td (secret) Tj ET " + COVER,
        "1 g BT 7 Tr /F 10 Tf 72 700 Td (secret) Tj ET " + COVER,
        "BT 7 Tr /F 10 Tf 72 700 Td (secret) Tj ET " + COVER + "1 g " + COVER,
        # Mirrored, so its upper side is below the line.
        "BT /F 10 Tf 1 0 0 -1 72 708 Tm (secret) Tj ET 70 699 60 10 re f ",
        "BT /F 10 Tf -100 Tz 1 0 0 1 172 700 Tm (secret) Tj ET 70 699 110 10 re f ",
        # Only inside of the letters that were cut out before.
        "BT 7 Tr /F 10 Tf 300 700 Td (A) Tj ET 0 Tr " + text("secret"),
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
            8: form(text("secret")),
            9: form("/Full gs " + text("secret") + COVER, GROUP),
            10: form("/Blend gs 1 1 0 rg " + COVER, "/Group << /S /Transparency /I true >>"),
            11: b"<< /LW 90 /LC 1 /LJ 1 /ML 10 /D [[] 0] >>",
        },
    )
    assert (section.content, result.warnings) == ("shown", ["hidden_text"])


@pytest.mark.parametrize(
    "page",
    [
        COVER + "1 g " + text("shown"),
        text("shown") + "q /Clear gs " + COVER + "Q",
        text("shown") + "q /Mask gs " + COVER + "Q",
        text("shown") + "q /Blend gs /Full gs 1 1 0 rg " + COVER + "Q",
        text("shown") + "q /Clear gs /Group Do Q",
        "/None gs /Full gs " + text("shown"),
        # Frames, whose holes follow from either rule.
        text("shown") + "50 650 300 100 re 52 652 296 96 re f*",
        text("shown") + "50 650 300 100 re 52 748 296 -96 re f",
        text("shown") + "50 650 300 100 re 2 w S",
        # The outline of a letter that lies on the letter itself.
        text("shown") + "71 699 m 76 699 l 76 708 l 74 706 l 71 708 l h f",
        text("shown") + ROUND + "S",
        text("shown") + "q /Clear gs 30 w /NoLine gs 50 703 m 200 703 l S Q",
        # Letters that are cut out of a coloured area.
        "q BT 7 Tr /F 10 Tf 72 700 Td (shown) Tj ET 0 1 0 rg " + COVER + "Q",
        "q 1 g BT 7 Tr /F 10 Tf 72 700 Td (shown) Tj ET " + COVER + "0 g " + COVER + "Q",
        "q BT 7 Tr /F 10 Tf 72 700 Td (shown) Tj /F 0 Tf ( ) Tj ET 0 1 0 rg " + COVER + "Q",
        # Only a line is painted there, and not the area inside of it.
        "q BT 7 Tr /F 10 Tf 72 700 Td (shown) Tj ET /None gs 40 w 50 703 m 200 703 l B* Q ",
        # Gaps between dashes, and a line without ends.
        text("shown") + "30 w [10 400] 0 d 50 703 m 400 703 l S",
        text("shown") + "30 w [0 5] 0 d 50 703 m 200 703 l S",
        text("shown") + "30 w 72 703 m 72 703 l S 30 w 200 703 m 105 703 l S",
        # A clip along the line on which the text stands.
        "q 50 699.9 300 20 re W n BT /F 10 Tf 1 0 0 1 72 700 Tm (shown) Tj ET Q",
        # Lines so fine that the text shows between them.
        text("shown") + "30 w [1] 0 d 50 703 m 200 703 l S",
        # Two lines through each letter.
        text("shown") + "".join(f"{74 + 5.6 * n} 690 0.6 20 re f " for n in range(6)),
        # White that is mixed with the page becomes black.
        "/Difference gs 1 g " + text("shown"),
        "/Difference gs /White Do ",
        # In white, but with an outline.
        "2 Tr 3 w " + text("shown") + "0 Tr 1 g " + text("shown"),
        # In a colour that nobody knows, or of something below another thing.
        "1 g /Other cs " + text("shown"),
        "1 g 1 0 0 rg " + COVER + "0 g 60 660 200 80 re f 1 0 0 rg " + text("shown"),
        "1 g " + COVER.replace("f", "/Clear gs f") + "/Full gs 0 g " + text("shown"),
        "0 g " + COVER + "/DeviceCMYK cs 0 0 0 0 sc " + text("shown"),
        "q BT 7 Tr /F 10 Tf 72 700 Td (shown) Tj ET " + COVER + "/Clear gs 1 g " + COVER + "Q",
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
        12: form("1 g " + text("shown"), GROUP),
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


def test_invisible_text_beside_a_scan(tmp_path):
    scan = "q 500 0 0 700 0 92 cm /Picture Do Q "
    page = scan + "3 Tr " + text("recognised") + text("secret", 510)
    [section], result = run(tmp_path, page)
    assert section.content == "recognised"
    assert result.warnings == ["hidden_text", "recognized_text"]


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


@pytest.mark.parametrize(
    ("group", "policy", "is_shown"),
    [
        ("[5 0 R 8 0 R]", "/AllOn", False),
        ("[5 0 R 8 0 R]", "/AnyOn", True),
        ("[5 0 R 8 0 R]", "/AnyOff", True),
        ("[5 0 R 8 0 R]", "/AllOff", False),
        ("8 0 R", "/AllOn", True),
        ("[]", "/AllOn", True),
        ("8 0 R", "/AnyOn /VE [/And 8 0 R [/Not 5 0 R]]", True),
        ("8 0 R", "/AnyOn /VE [/Or 5 0 R [/Not 8 0 R]]", False),
    ],
)
def test_layers_that_depend_on_others(tmp_path, group, policy, is_shown):
    layers = "/OCProperties << /OCGs [5 0 R 8 0 R] /D << /OFF [5 0 R] >> >>"
    objects = {
        6: form(text("maybe"), f"/OC << /Type /OCMD /OCGs {group} /P {policy} >>"),
        8: b"<< /Type /OCG /Name (Other) >>",
    }
    page = "/Form Do " + text("shown", y=500)
    [section], _ = run(tmp_path, page, catalog=layers, objects=objects)
    assert section.content.split() == (["maybe", "shown"] if is_shown else ["shown"])


@pytest.mark.parametrize(
    "line",
    ["83.7 680 0.5 40 re f ", "0.5 w 83.9 680 m 83.9 720 l S ", "0.5 w 60 680 23.9 40 re S "],
)
@pytest.mark.parametrize("turn", ["", "q 0 1 -1 0 800 0 cm "])
def test_a_line_between_two_cells_divides_them(tmp_path, line, turn):
    rows = text("12") + text("34", 84.6) + text("56", y=685) + text("78", 84.6, 685)
    assert text_of(tmp_path, rows).splitlines() == ["1234", "5678"]
    divided = text_of(tmp_path, turn + line + rows)
    assert [row.split() for row in divided.splitlines()] == [["12", "34"], ["56", "78"]]
    # One that crosses a word, or ends above it, does not.
    assert text_of(tmp_path, "0.5 w 77.6 680 m 77.6 720 l S " + rows).split() == ["1234", "5678"]
    assert text_of(tmp_path, "0.5 w 83.9 720 m 83.9 740 l S " + rows).split() == ["1234", "5678"]


def test_an_exponent_between_two_lines(tmp_path):
    # Moved up from the lower line, though it is closer to the upper one.
    page = "BT /F 10 Tf 72 710 Td (20) Tj 0 -10 Td (10) Tj /F 6 Tf 5.5 Ts (3) Tj ET"
    assert text_of(tmp_path, page).splitlines() == ["20", "10³"]
    page = text("20", y=710) + text("10") + text("3", 83.12, 705.5, 6)
    _, result = run(tmp_path, page)
    assert (result.warnings, result.needs_review) == (["shifted_text"], True)


def test_an_exponent_of_the_same_size(tmp_path):
    assert text_of(tmp_path, text("10") + text("-3", 83.12, 704)) == "10⁻³"


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        # Without the font, nobody knows how wide a digit is.
        (text("111", font="Missing"), "111"),
        ("BT /F 10 Tf 72 700 Td (12) Tj (345", "12"),
        ("BT /F 10 Tf 72 700 Td (12) Tj ET [(345) 1", "12"),
        ("BT /F 10 Tf 72 700 Td (12) Tj ET BT 72 680 Td (345) T", "12"),
        ("BT /F 10 Tf 72 700 Td (12) Tj (345) xj ET", "12"),
        ("BT /F 10 Tf 72 700 Td (12) Tj Tj ET", "12"),
    ],
)
def test_content_that_ends_too_early(tmp_path, page, expected):
    [section], result = run(tmp_path, page)
    assert (section.content.replace(" ", ""), result.needs_review) == (expected, True)
    assert result.warnings == ["damaged_content"]


def test_newer_operators_are_no_damage(tmp_path):
    [section], result = run(tmp_path, text("12") + "BX 1 2 later EX")
    assert (section.content, result.warnings) == ("12", [])


def test_half_a_character(tmp_path):
    numbers = stream(
        "1 begincodespacerange <0000> <ffff> endcodespacerange "
        "1 beginbfrange <0030> <0039> <0030> endbfrange"
    )
    fonts = FONTS.replace("/BaseFont /Other /Enc", "/BaseFont /Other /ToUnicode 6 0 R /Enc")
    page = "BT /U 10 Tf 72 700 Td <0031003200> Tj ET"
    # The search for objects repairs the places, which are wrong now.
    file = document(page, objects={6: numbers}).replace(FONTS.encode(), fonts.encode())
    assert text_of(tmp_path, file, raw=True) == "12�"


def test_the_operator_that_starts_a_new_line(tmp_path):
    page = "BT /F 10 Tf 12 TL 72 700 Td (12) Tj 0 0 (34) \" (56) ' ET"
    assert text_of(tmp_path, page).split() == ["12", "34", "56"]


@pytest.mark.parametrize(
    ("note", "look", "expected", "warnings"),
    [
        ("/Subtype /Text /Contents (42)", None, "text", ["annotations_omitted"]),
        ("/Subtype /Link /Contents (42)", None, "text", []),
        ("/Subtype /Text /Contents (42) /F 2", None, "text", []),
        # A bar that was added with a program for notes.
        ("/Subtype /Square /AP << /N 12 0 R >>", "0 0 100 50 re f", "", ["hidden_text"]),
        ("/Subtype /Square /AP << /N 12 0 R >> /F 2", "0 0 100 50 re f", "text", []),
        ("/Subtype /Square /AP << /N 12 0 R >>", "/Clear gs 0 0 100 50 re f", "text", []),
        ("/Subtype /Highlight /AP << /N 12 0 R >>", "0 0 100 50 re f", "text", []),
        # A form that was filled in.
        ("/Subtype /Widget /V (42)", None, "text", ["annotations_omitted"]),
        ("/Subtype /Widget /V (42) /AP << /N 12 0 R >>", text("42", 60, 30), "42 text", []),
        ("/Subtype /Widget /AS /On /AP << /N << /On 12 0 R >> >>", text("X", 60, 30), "X text", []),
        ("/Subtype /Widget /AP << /N 12 0 R >>", "/F BMC 1 rg [", "text", ["damaged_content"]),
        ("/Subtype /Widget /AS /Off /AP << /N << /On 12 0 R >> >>", text("X", 60, 30), "text", []),
    ],
)
def test_notes_on_the_page(tmp_path, note, look, expected, warnings):
    objects = {11: f"<< /Type /Annot {note} /Rect [50 680 250 780] >>".encode()}
    if look:
        # Drawn at twice the size.
        objects[12] = form(look, "/Matrix [1 0 0 1 9 9]").replace(b"0 0 612 792", b"0 0 100 50")
    page = text("text") + text("end", y=500)
    sections, result = run(tmp_path, page, page="/Annots [11 0 R]", objects=objects)
    assert sections[0].content.split() == [*expected.split(), "end"]
    assert result.warnings == warnings


def test_a_rise_says_what_is_raised(tmp_path):
    for rise, size, expected in (
        (3, 6, "20³"), (3, 10, "20³"), (7, 6, "20³"), (10, 10, "20³"), (1, 7, "20³"),
        (-3, 6, "20₃"), (-7, 10, "20₃"),
    ):  # fmt: skip
        page = f"BT /F 10 Tf 72 700 Td (20) Tj /F {size} Tf {rise} Ts (3) Tj ET "
        [section], result = run(tmp_path, page)
        assert (section.content, result.warnings) == (expected, [])
        # Another text on the same height changes nothing.
        assert expected in text_of(tmp_path, page + text("77", 300, 700 + rise))
    # Nor do spaces, or a line above it that is closer.
    for spaces in (0, 1, 2, 5):
        page = f"BT /F 10 Tf 72 700 Td (10{' ' * spaces}) Tj /F 6 Tf 4 Ts (-3) Tj ET "
        [section], result = run(tmp_path, page + text("22", y=710))
        assert "".join(section.content.split()) == "2210⁻³"
        assert result.warnings == []
    # Too far away, so it is a line of its own.
    page = "BT /F 10 Tf 72 700 Td (20) Tj 14 Ts (3) Tj ET"
    [section], result = run(tmp_path, page)
    assert (section.content.split(), result.warnings) == (["3", "20"], ["shifted_text"])


def test_small_marks(tmp_path):
    # A dot at the edge of a clip shows, and one below a small white box does not.
    clip = "q 50 700 300 20 re W n " + text("1.5") + "Q "
    assert text_of(tmp_path, clip) == "1.5"
    [section], result = run(tmp_path, text("1.5") + "1 g 77.4 699 3 3 re f")
    assert (section.content, result.warnings) == ("1 5", ["hidden_text"])
    # A line that strikes a number out leaves its sign.
    [section], result = run(tmp_path, text("-5") + "72 702.4 9 0.6 re f")
    assert (section.content, result.warnings) == ("-5", [])


def test_the_charge_of_an_ion(tmp_path):
    for name, count, charge, expected in (
        ("NH", "4", "+", "NH₄⁺"), ("HCO", "3", "\x96", "HCO₃⁻"), ("SO", "4", "2-", "SO₄²⁻"),
    ):  # fmt: skip
        end = 72 + sum({"N": 7.22, "H": 7.22, "C": 7.22, "O": 7.78, "S": 6.67}[c] for c in name)
        page = text(name) + text(count, end, 698, 6) + text(charge, end + 3.34, 704, 6)
        [section], result = run(tmp_path, page + text("]", end + 3.34 * (1 + len(charge)) + 0.2))
        assert (section.content, result.warnings) == (expected + "]", [])


def test_a_small_line_beside_something_large(tmp_path):
    line = "for 2 children below the age of 14"
    large = text("}", 60, 696, 40) + text(line, 90, 704, 9)
    title = text("Title 7 ", y=600, size=17) + text(line, 122, 608)
    [section], result = run(tmp_path, large + title)
    assert (section.content.count(line), result.warnings) == (2, [])


def test_a_small_exponent_of_a_large_number(tmp_path):
    for size, warnings in ((9, []), (8, []), (6, ["shifted_text"])):
        page = text("10", size=24) + text("-3", 98.7, 713, size)
        [section], result = run(tmp_path, page)
        assert (section.content, result.warnings) == ("10⁻³", warnings)


def test_the_first_number_stands_on_the_line(tmp_path):
    for base, raised, expected in (
        ("10", "-12", "10⁻¹²"), ("1", "23", "1²³"), ("10", "6", "10⁶"), ("7", "12345", "7¹²³⁴⁵"),
    ):  # fmt: skip
        for size in (6, 10):
            page = text(base) + text(raised, 72 + 5.56 * len(base), 704, size)
            [section], result = run(tmp_path, page)
            assert (section.content, result.warnings) == (expected, [])
    # Nobody can tell whether this is a raised 14 or a lowered C.
    _, result = run(tmp_path, text("14", y=704) + text("C", 83.12))
    assert (result.warnings, result.needs_review) == (["shifted_text"], True)
    # Hardly raised at all.
    _, result = run(tmp_path, text("20") + text("3", 83.12, 701, 6))
    assert (result.warnings, result.needs_review) == (["shifted_text"], True)


def test_narrow_cells(tmp_path):
    for gap, expected in ((0, "47"), (0.38, "4  7"), (1, "4  7")):
        x = 72 + 5.56 + gap
        page = text("4") + text("7", x) + f"0.1 w {x - gap / 2} 690 m {x - gap / 2} 715 l S "
        [section], result = run(tmp_path, page)
        assert section.content == expected
        # Either one number that a line crosses, or two.
        assert result.warnings == (["overlapping_text"] if gap < 0.5 else [])


@pytest.mark.parametrize(
    "line",
    [
        "/None gs /NoLine gs 1 w 78.06 690 m 78.06 715 l S 78 690 0.1 20 re f",
        "q 72 700 m 72 710 l 78 700 l h W n 78.06 690 m 78.06 715 l S Q",
        "q 0 0 m 600 0 l 0 600 l h W n 78.06 690 m 78.06 715 l S Q",
        "/OC /Layer BDC 78.06 690 m 78.06 715 l S EMC",
        "/Blend gs 1 G 78.06 690 m 78.06 715 l S",
        "1 G 78.06 690 m 78.06 715 l S 1 g 78 690 0.2 25 re f",
        "[1 50] 5 d 78.06 690 m 78.06 715 l S",
        "0 1 0 rg 50 690 100 30 re f 0 1 0 RG 78.06 690 m 78.06 715 l S 0 g "
        + text("4")
        + text("7", 78.56),
        # Painted over, also by another line.
        "0.4 w 78.06 690 m 78.06 715 l S 1 g 77.5 689 1.2 27 re f 0 g",
        "0.4 w 78.06 690 m 78.06 715 l S 1 g 77.2 689 1.9 27 re f 0 g",
        "0.4 w 78.06 690 m 78.06 715 l S 1 G 0.8 w 78.06 690 m 78.06 715 l S",
        "1.6 w 78.06 690 m 78.06 715 l S 1 g 77.06 689 2 27 re f 0 g",
        # Dots without a length have no ends here.
        "[0 6] 0 d 0.6 w 78.06 690 m 78.06 715 l S",
        "78.06 690 m 78.06 715 l S 1 g 50 690 100 30 re f 0 g " + text("4") + text("7", 78.56),
    ],
)
def test_a_line_that_nobody_sees_divides_nothing(tmp_path, line):
    page = text("4") + text("7", 78.56) + line
    hidden = "/OCProperties << /OCGs [5 0 R] /D << /OFF [5 0 R] >> >>"
    assert text_of(tmp_path, page, catalog=hidden) == "47"


def test_layers_for_the_screen_and_for_paper(tmp_path):
    page = text("a") + "/OC /Layer BDC " + text("b", 90) + "EMC"
    for usage, off, rules, expected in (
        ("/View << /ViewState /OFF >>", "", "/Event /View /Category [/View]", "a"),
        ("/View << /ViewState /ON >>", "5 0 R", "/Event /View /Category [/View]", "a b"),
        ("/Print << /PrintState /OFF >>", "", "/Event /Print /Category [/Print]", "a b"),
        # Browsers hide it whether there is such a rule or not.
        ("/View << /ViewState /OFF >>", "", "/Event /View /Category [/Zoom]", "a"),
        ("/View << /ViewState /ON >>", "5 0 R", "/Event /View /Category [/Zoom]", "a"),
    ):
        catalog = f"""/OCProperties << /OCGs [5 0 R] /D << /OFF [{off}]
            /AS [<< {rules} /OCGs [5 0 R] >>] >> >>"""
        layer = f"<< /Type /OCG /Name (Layer) /Usage << {usage} >> >>".encode()
        found = text_of(tmp_path, page, catalog=catalog, objects={5: layer})
        assert " ".join(found.split()) == expected


@pytest.mark.parametrize(
    "page",
    [
        "BT /F 10 Tf (bad) 0 0 1 72 600 Tm (2) Tj ET",
        "BT /F 10 Tf 72 600 Td 345 Tj ET",
        "BT /F 10 Tf 72 600 Td /Name Tj ET",
        "BT /F (10) Tf 72 600 Td ET",
        "(1) 0 0 1 0 0 cm",
        "/Missing gs",
        "/OC /Missing BDC EMC",
        "BT /F 10 Tf true 600 Td (2) Tj ET",
        "/DeviceGray cs true sc",
        "/Odd gs",
        "[true 2] 0 d",
        "/DeviceGray cs (x) sc",
        "/DeviceRGB cs 1 0 sc",
        "/DeviceGray cs 0 1 sc",
        "/DeviceRGB CS 0 (x) 0 SCN",
        "1 " * 3000 + "g",
        "BT /F 10 Tf 72 600 Td [(2) true] TJ ET",
        "/Form Do",
    ],
)
def test_wrong_operands_need_review(tmp_path, page):
    no_box = form("").replace(b"/BBox [0 0 612 792]", b"")
    [section], result = run(tmp_path, text("1") + page, objects={6: no_box})
    assert (section.content.split()[0], result.needs_review) == ("1", True)
    assert result.warnings == ["damaged_content"]


def test_a_drawing_that_refers_to_its_own_entries(tmp_path):
    drawing = form(text("42"), "/Matrix 12 0 R").replace(b"/Subtype /Form", b"/Subtype 13 0 R")
    drawing = drawing.replace(b"[0 0 612 792]", b"14 0 R")
    objects = {6: drawing, 12: b"[1 0 0 1 0 -50]", 13: b"/Form", 14: b"[0 0 612 792]"}
    [section], result = run(tmp_path, "/Form Do", objects=objects)
    assert (section.content, result.warnings) == ("42", [])


def test_a_field_that_a_reader_draws_anew(tmp_path):
    field = "<< /Subtype /Widget /FT /Tx /V (%s) /Rect [0 0 612 792] /AP << /N 6 0 R >> >>"
    for value, needs, expected in (
        ("42", "true", []), ("43", "true", ["annotations_omitted"]), ("43", "false", []),
    ):  # fmt: skip
        [section], result = run(
            tmp_path,
            "",
            page=f"/Annots [{field % value}]",
            catalog=f"/AcroForm << /Fields [] /NeedAppearances {needs} >>",
            objects={6: form(text("42"))},
        )
        assert (section.content, result.warnings) == ("42", expected)


def dots(one: str) -> str:
    """A border that is made of small marks."""
    return "".join(one % (690 + 3 * n) for n in range(9))


def test_what_divides_two_narrow_cells(tmp_path):
    for first, second, line, expected in (
        # A border can be a line or a narrow shape, whose middle does not have to be in the gap.
        ("4", "7", "77.25 690 1 25 re f ", "4  7"),
        ("4", "7", "76.5 690 1.2 25 re f ", "4  7"),
        ("4", "7", "1.6 w 77.1 690 m 77.1 715 l S ", "4  7"),
        ("4", "7", "57 680 21 30 re 58 709 19 -28 re f ", "4  7"),
        ("4", ".7", "0.1 w 77.75 690 m 77.75 715 l S ", "4  .7"),
        ("4", "-7", "0.1 w 77.75 690 m 77.75 715 l S ", "4  -7"),
        ("4", "7", "0.1 w [3 2] 0 d 77.75 690 m 77.75 715 l S ", "4  7"),
        ("4", "7", "0.1 w [9 12] 1 d 77.75 690 m 77.75 715 l S ", "47"),
        ("4", ".7", "1 J 0.6 w [0 6] 0 d 77.75 691 m 77.75 715 l S ", "4  .7"),
        ("4", ".7", "0.6 w [.5 6] 0 d 77.75 691 m 77.75 715 l S ", "4  .7"),
        ("4", "7", "0.6 w [1 6] 0 d 77.75 691 m 77.75 715 l S ", "4  7"),
        # Only a part of the line is painted over, or something that is not above it.
        ("4", "7", "2 w 77.75 690 m 77.75 715 l S 1 g 77.6 690 0.3 25 re f 0 g ", "4  7"),
        ("4", "7", "1 g 77.5 690 0.5 25 re f 0 g 0.4 w 77.75 690 m 77.75 715 l S ", "4  7"),
        # White between two coloured cells.
        ("4", "7", "0 1 0 rg 50 690 99 30 re f 1 G 77.75 690 m 77.75 715 l S 0 g ", "4  7"),
        ("4", "7", "0 1 0 rg 50 690 27.6 30 re 77.9 690 50 30 re f 1 G 0.3 w 0 g "
         "77.75 690 m 77.75 715 l S ", "4  7"),
        # A white line inside of a black one leaves its sides.
        ("4", "7", "0 G 1.5 w 77.75 690 m 77.75 715 l S 1 G 0.5 w 77.75 690 m 77.75 715 l S ",
         "4  7"),
        # Each dot is a shape or a line of its own.
        ("4", "7", dots("77.45 %s 0.6 0.6 re f "), "4  7"),
        ("4", "7", dots("q 0.6 w 1 0 0 1 77.75 %s cm 0 0 m 0 1 l S Q "), "4  7"),
        ("4", "7", dots("0.6 w 1 J 77.75 %s m h S "), "4  7"),
        ("4", ".7", dots("q 1 0 0 1 77.75 %s cm 0 0 m 0 .4 -.4 .4 -.4 0 c 0 -.4 .4 -.4 0 0 c "
                         "f Q "), "4  .7"),
    ):  # fmt: skip
        page = line + text(first) + text(second, 77.94)
        [section], result = run(tmp_path, page)
        assert section.content == expected, line
        assert result.warnings == (["overlapping_text"] if " " in expected else []), line


def test_white_text_beside_a_number(tmp_path):
    place = "ET BT /F 10 Tf 77.56 700 Td"
    for white in (
        "1 g (234) Tj",
        "1 1 1 rg (234) Tj",
        f"1 g {place} (234) Tj",
        # Spaces are not something that it could stand on.
        f"(      ) Tj 1 g {place} (234) Tj",
        f"(  ) Tj 1 g {place} (234) Tj",
        # White that only darkens, also on black, or as a group.
        f"/Blend gs 1 g {place} (234) Tj",
        f"ET 77 690 40 20 re f BT /Blend gs 1 g {place} (234) Tj",
        "ET /Blend gs /Group Do BT",
        # Any colour that darkens black, or lightens white.
        f"ET 77 690 40 20 re f BT /Blend gs 1 0 0 rg {place} (234) Tj",
        f"ET 1 0 0 rg 77 690 40 20 re f BT /Blend gs {place} (234) Tj",
        f"ET 1 g 77 690 40 20 re f BT /Lighter gs 1 0 0 rg {place} (234) Tj",
        # A fill or an outline that is not there at all has no colour.
        f"1 g /NoLine gs {place} 2 Tr (234) Tj",
        f"1 G /None gs {place} 2 Tr (234) Tj",
    ):
        objects = {7: form("1 g " + text("234", 77.56), GROUP)}
        page = f"BT /F 10 Tf 72 700 Td (1) Tj {white} ET"
        [section], result = run(tmp_path, page, objects=objects)
        assert (section.content, result.warnings) == ("1", ["hidden_text"]), white


def test_white_text_on_black_in_a_group(tmp_path):
    # Together they darken the page around the letters.
    group = form(COVER + "1 g " + text("234"), GROUP)
    [section], result = run(tmp_path, "/Blend gs /Group Do", objects={7: group})
    assert (section.content, result.warnings) == ("234", [])


@pytest.mark.parametrize(
    ("ground", "white", "black"),
    [
        # Which colours a reader sees: that of the text, on what is painted below it.
        ("/Blend gs 0 g " + COVER, True, False),
        ("/Blend gs 1 g " + COVER, False, True),
        ("1 0 0 rg " + COVER + "/Blend gs 0 1 0 rg " + COVER, True, False),
        ("0 g " + COVER + "/Lighter gs 1 g " + COVER, False, True),
        ("0 g " + COVER + "/Blend gs 1 g " + COVER, True, False),
        ("0 g " + COVER + "/Difference gs 1 g " + COVER, False, True),
        ("/Clear gs 0 g " + COVER, True, True),
        ("/Clear gs 1 g " + COVER, False, True),
        ("/None gs 0 g " + COVER, False, True),
        ("0 g " + COVER + "/Clear gs 1 g " + COVER, True, True),
        # Below a group that mixes its parts only with each other.
        ("0 g " + COVER + "/Blend gs /Alone Do ", True, False),
        ("/Blend gs /Alone Do ", False, True),
        ("0 g " + COVER + "/Alone Do ", False, True),
        # Nobody knows the colour, but white that only darkens cannot be seen on any.
        (SCAN + "/Blend gs 1 g " + COVER, True, True),
    ],
)
def test_colours_that_are_mixed(tmp_path, ground, white, black):
    alone = form("/Blend gs 1 g " + COVER, "/Group << /S /Transparency /I true >>")
    for colour, is_seen in (("1 g ", white), ("0 g ", black)):
        page = f"q {ground} Q 0 0 1 rg " + text("1", y=500) + colour + text("42")
        [section], result = run(tmp_path, page, objects={10: alone})
        assert section.content.split() == ["42"] * is_seen + ["1"], colour
        assert result.warnings == ([] if is_seen else ["hidden_text"]), colour


@pytest.mark.parametrize(
    ("above", "shown"),
    [
        # In the colour of the text, or not. Or both become black.
        ("/Blend gs 1 0 0 rg " + COVER, False),
        ("/Blend gs 1 1 0 rg " + COVER, True),
        ("/Blend gs 0 1 1 rg " + COVER, True),
        ("/Lighter gs 0 1 1 rg " + COVER, True),
        ("/Lighter gs 1 0 0 rg " + COVER, True),
        ("/Blend gs 1 0 0 rg 50 650 25 100 re f", True),
        ("/Blend gs /Group Do", False),
        # A highlight, as programs write it.
        ("/Blend gs /Yellow Do", True),
        ("/Blend gs /Yellow Do /Yellow Do", True),
        ("/Clear gs 1 0 0 rg " + COVER, True),
        ("/Full gs /Blend gs 1 0 0 rg " + COVER + "0 g " + COVER, False),
    ],
)
def test_colours_that_are_mixed_later(tmp_path, above, shown):
    page = f"1 0 0 rg {text('42')} 0 0 1 rg {text('1', y=500)} q {above} Q"
    objects = {
        7: form("1 0 0 rg " + COVER, GROUP),
        12: form("1 1 0 rg " + COVER + COVER, GROUP),
    }
    [section], result = run(tmp_path, page.replace("/Yellow", "/White"), objects=objects)
    assert section.content.split() == ["42"] * shown + ["1"]
    assert result.warnings == ([] if shown else ["hidden_text"])


@pytest.mark.parametrize("mode", ["Overlay", "SoftLight", "Hue", "Saturation", "Color"])
def test_modes_that_keep_black_and_white(tmp_path, mode):
    objects = {17: f"<< /Type /ExtGState /BM /{mode} >>".encode()}
    for ground, colour, shown in (
        ("0 g ", "1 g ", False),
        ("0 g ", "1 0 0 rg ", False),
        ("1 g ", "0 g ", False),
        ("0.2 0.4 0.9 rg ", "0.9 0.6 0.1 rg ", True),
        # Nobody knows the colour of this one.
        ("/Pattern cs /P scn ", "1 0 0 rg ", True),
    ):
        page = f"0 0 1 rg {text('1', y=500)} {ground} {COVER} /Blend gs {colour}" + text("42")
        [section], result = run(tmp_path, page, objects=objects)
        assert section.content.split() == ["42"] * shown + ["1"], (ground, colour)
        assert result.warnings == ([] if shown else ["hidden_text"])


@pytest.mark.parametrize(
    ("mode", "ground", "colour", "shown"),
    [
        # Little is left of the difference if the colours are rounded.
        ("ColorDodge", ".04 g ", ".94 g ", True),
        ("ColorBurn", ".96 g ", ".06 g ", True),
        ("Saturation", "1 0 0 rg ", ".509804 .505882 .505882 rg ", True),
        ("Hue", "1 0 0 rg ", ".509804 .505882 .505882 rg ", False),
        # Halves are rounded up.
        ("Hue", "1 0 0 rg ", ".3 .298 .298 rg ", False),
        ("Hue", "1 0 0 rg ", ".302 .3 .3 rg ", True),
        ("Normal", ".97 g ", "1 g ", False),
        ("Normal", ".9 g ", "1 g ", True),
    ],
)
def test_colours_are_exact(tmp_path, mode, ground, colour, shown):
    objects = {17: f"<< /Type /ExtGState /BM /{mode} >>".encode()}
    page = f"0 0 1 rg {text('1', y=500)} {ground} {COVER} /Blend gs {colour}" + text("42")
    [section], result = run(tmp_path, page, objects=objects)
    assert section.content.split() == ["42"] * shown + ["1"]
    assert result.warnings == ([] if shown else ["hidden_text"])


def test_a_highlight_over_letters_that_were_cut_out(tmp_path):
    cut = f"q 7 Tr {text('42')} 0 g {COVER} Q "
    assert text_of(tmp_path, cut + "/Blend gs 1 1 0 rg " + COVER) == "42"
    # Painted more than once: what is black stays black.
    for times in (1, 4, 5):
        cut = f"1 g {COVER} q 7 Tr {text('42')} 0 g {COVER} /Blend gs 1 0 0 rg {COVER * times} Q "
        assert text_of(tmp_path, cut + "/Lighter gs 0 1 1 rg " + COVER) == "42"


def test_letters_that_were_cut_out_and_mixed_away(tmp_path):
    objects = {17: b"<< /Type /ExtGState /BM /HardLight >>"}
    page = f"0 0 1 rg {text('1', y=500)} 1 g {COVER} q 7 Tr {text('42')} 0 g {COVER} "
    page += f"/Blend gs 1 0 0 rg {COVER} Q /Lighter gs 0 1 1 rg {COVER}"
    [section], result = run(tmp_path, page, objects=objects)
    assert section.content.split() == ["1"]
    assert result.warnings == ["hidden_text"]


def test_letters_that_were_cut_out_and_partly_mixed_away(tmp_path):
    objects = {17: b"<< /Type /ExtGState /BM /Difference >>"}
    stripe = "50 709 300 2 re f "
    outline = f"0 g 0 G 2 w q 5 Tr {text('42', size=40)} /Blend gs 1 g {COVER} Q "
    inside = f"q 7 Tr {text('42', size=40)} 0 g {COVER} /Blend gs 1 g {stripe} Q "
    for page in (outline, inside):
        [section], result = run(tmp_path, page, objects=objects)
        assert (section.content, result.warnings) == ("42", [])


def test_white_hides_what_is_unknown(tmp_path):
    cut = f"q 7 Tr {text('42')} q /Mask gs 0 g {COVER} Q /Lighter gs 1 g {COVER} Q "
    assert text_of(tmp_path, cut + text("1", y=500)) == "1"


def test_nearly_black_does_not_hide_black(tmp_path):
    for colour, shown in ((".08 g ", "42"), (".02 g ", "")):
        page = text("42") + "/Blend gs " + colour + COVER + " 0 0 1 rg /Full gs" + text("1", y=500)
        assert text_of(tmp_path, page).split() == [*shown.split(), "1"]


def test_text_that_only_lightens(tmp_path):
    # An empty page is transparent, so that black text on it shows. White paper hides it.
    assert text_of(tmp_path, "/Lighter gs " + text("42")) == "42"
    page = text("1", y=500) + "1 g " + COVER + "0 g /Lighter gs " + text("42")
    [section], result = run(tmp_path, page)
    assert (section.content, result.warnings) == ("1", ["hidden_text"])


def test_faint_text(tmp_path):
    [section], result = run(tmp_path, text("1") + "/Clear gs 0.9 g " + text("42", 90))
    assert (section.content, result.warnings) == ("1", ["hidden_text"])
    assert text_of(tmp_path, "/Clear gs 0.5 g " + text("42")) == "42"


def test_a_signed_exponent_between_two_lines(tmp_path):
    for exponent in ("-12", "+12", "\x9612", "12"):
        for height in (704, 705, 706):
            page = text("22", y=710) + text("10") + text(exponent, 83.12, height, 6)
            _, result = run(tmp_path, page)
            assert (result.warnings, result.needs_review) == (["shifted_text"], True)
            # A space after the number changes nothing.
            page = text("22", y=710) + text("10 ") + text(exponent, 83.3, height, 6)
            assert run(tmp_path, page)[1].warnings == ["shifted_text"]
        # On the same height as the line above.
        page = text("22", y=710) + text("10") + text(exponent, 83.12, 710, 6)
        assert run(tmp_path, page)[1].needs_review
    # Far enough from it.
    page = text("22", y=714) + text("10") + text("-12", 83.12, 703.5, 6)
    [section], result = run(tmp_path, page)
    assert (section.content.split(), result.warnings) == (["22", "10⁻¹²"], [])


def test_mirrored_text(tmp_path):
    # Two lines and an exponent, as a mirror beside or below the page shows them.
    page = text("20") + "BT /F 6 Tf 83.12 704 Td (3) Tj ET " + text("end", y=680)
    for mirror in ("-1 0 0 1 600 0 cm ", "1 0 0 -1 0 780 cm "):
        [section], result = run(tmp_path, mirror + page)
        assert (section.content.split(), result.warnings) == (["20³", "end"], [])


def test_a_clip_with_many_parts(tmp_path):
    def seconds(count):
        parts = "".join(f"70 {690 + n * 0.01:.2f} 20 .005 re " for n in range(count))
        page = f"q {parts} W n .1 w 78 689 m 78 720 l S Q "
        start = time.process_time()
        run(tmp_path, page + text("47"))
        return time.process_time() - start

    seconds(100)
    assert seconds(2400) < 12 * seconds(400) + 0.2


def test_many_operands_without_an_operator(tmp_path):
    def seconds(count):
        start = time.process_time()
        _, result = run(tmp_path, text("47") + "1 " * 5000 + "1 g 1 " * count)
        assert result.warnings == ["damaged_content"]
        return time.process_time() - start

    seconds(100)
    assert seconds(40_000) < 12 * seconds(10_000) + 0.2


def test_many_lines_beside_many_numbers(tmp_path):
    def seconds(count):
        # All of the lines stand on the left of all numbers.
        lines = ".1 w " + "".join(f"{n / count * 60:.3f} 0 m {n / count * 60:.3f} 790 l S "
                                  for n in range(count))  # fmt: skip
        page = lines + "".join(text("47" * 20, y=780 - n % 700) for n in range(count // 20))
        start = time.process_time()
        run(tmp_path, page)
        return time.process_time() - start

    seconds(100)
    assert seconds(8000) < 12 * seconds(2000) + 0.2
