import csv
import io
import itertools
import struct
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from nuruiq_engine import docx, worker
from nuruiq_engine.extraction import ExtractionError, extract
from nuruiq_engine.models import DocumentVersion, ProcessingJob, Section

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NAMESPACES = " ".join(
    f'xmlns:{prefix}="{uri}"'
    for uri, prefix in docx.PREFIXES.items()
    if uri.startswith(("http://schemas", "urn:")) and prefix != "rel"
)
SHAPE = 'xmlns:s="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
STYLES = f"""<w:styles xmlns:w="{W}">
<w:style w:styleId="berschrift1"><w:name w:val="heading 1"/></w:style>
<w:style w:styleId="berschrift2"><w:name w:val="heading 2"/><w:basedOn w:val="berschrift1"/>
</w:style>
<w:style w:styleId="Custom"><w:name w:val="Custom"/><w:basedOn w:val="berschrift2"/></w:style>
<w:style w:styleId="Loop"><w:basedOn w:val="Loop"/></w:style>
</w:styles>"""


def relationships(type_: str = TYPE, **targets: str) -> str:
    links = "".join(
        f'<Relationship Id="{kind}" Type="{type_}{kind}" Target="{target}"/>'
        for kind, target in targets.items()
    )
    uri = "http://schemas.openxmlformats.org/package/2006/relationships"
    return f'<Relationships xmlns="{uri}">{links}</Relationships>'


SHAPE_DATA = 'uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'


def package(body: str, compression=zipfile.ZIP_DEFLATED, **changes: str) -> bytes:
    parts = {
        "_rels/.rels": relationships(officeDocument="word/document.xml"),
        "word/_rels/document.xml.rels": relationships(styles="styles.xml"),
        "word/styles.xml": STYLES,
        "word/document.xml": f"<w:document {NAMESPACES}><w:body>{body}</w:body></w:document>",
    } | changes
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return out.getvalue()


def main_part(xml: str) -> bytes:
    return package("", **{"word/document.xml": xml})


def root(links: str) -> bytes:
    return package("", **{"_rels/.rels": links})


def r(content: str, properties: str = "") -> str:
    return f"<w:r><w:rPr>{properties}</w:rPr>{content}</w:r>"


def t(text: str, properties: str = "") -> str:
    return r(f'<w:t xml:space="preserve">{text}</w:t>', properties)


def p(content: str, style: str = "") -> str:
    properties = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{properties}{content}</w:p>"


def table(*rows: list[str]) -> str:
    body = "".join(
        "<w:tr>" + "".join(f"<w:tc>{cell}</w:tc>" for cell in row) + "</w:tr>" for row in rows
    )
    return f"<w:tbl>{body}</w:tbl>"


def field(code: str, result: str | None = None) -> str:
    def edge(kind: str) -> str:
        return r(f'<w:fldChar w:fldCharType="{kind}"/>')

    shown = "" if result is None else edge("separate") + result
    return edge("begin") + r(f"<w:instrText>{code}</w:instrText>") + shown + edge("end")


def cells(*values: str) -> list[str]:
    return [p(t(value)) if value else p("") for value in values]


def box(paragraph: str) -> str:
    text = f"<w:txbxContent>{paragraph}</w:txbxContent>"
    return f"<a:graphic><a:graphicData {SHAPE_DATA}>{text}</a:graphicData></a:graphic>"


BOX = box(p(t(".")))
SUM = box(p(t("1") + "<m:oMath><m:r><m:t>+</m:t></m:r></m:oMath>" + t("2")))


def run(tmp_path: Path, content: bytes | str):
    path = tmp_path / "content"
    path.write_bytes(package(content) if isinstance(content, str) else content)
    result = extract(path, "Report.DOCX")
    return list(result.sections), result


def text_of(tmp_path, content: str) -> str:
    [section], _ = run(tmp_path, content)
    return section.content


def rows(section) -> list[list[str]]:
    return list(csv.reader(io.StringIO(section.content)))


def test_names_the_headings_and_blocks_of_every_section(tmp_path):
    sections, result = run(
        tmp_path,
        p(t("A report"))
        + p(t("Water"), "berschrift1")
        + p("")
        + p(t("Rivers"), "Custom")
        + p(t("They flow."))
        + table(cells("Year", "Level"), cells("2020", "1.50"), cells("2021", ""))
        + p(t("As shown."))
        + p(t("Air"), "berschrift1")
        + p(t("It is clear.")),
    )
    assert [
        (s.ordinal, s.headings, s.block_start, s.block_end, s.row_start, s.row_end)
        for s in sections
    ] == [
        (0, [], 1, 1, None, None),
        (1, ["Water", "Rivers"], 2, 4, None, None),
        (2, ["Water", "Rivers"], 5, 5, 1, 3),
        (3, ["Water", "Rivers"], 6, 6, None, None),
        (4, ["Air"], 7, 8, None, None),
    ]
    assert sections[1].content == "Water\n\nRivers\n\nThey flow."
    # The missing value stays missing.
    assert rows(sections[2]) == [["Year", "Level"], ["2020", "1.50"], ["2021", ""]]
    assert (result.source_format, result.warnings) == ({"type": "docx"}, [])
    assert not result.needs_review


def test_outline_level_of_the_paragraph_wins(tmp_path):
    level = '<w:p><w:pPr><w:pStyle w:val="berschrift1"/><w:outlineLvl w:val="{}"/></w:pPr>{}</w:p>'
    sections, _ = run(
        tmp_path, level.format(9, t("Not one")) + level.format(1, t("One")) + p(t("x"))
    )
    assert [s.headings for s in sections] == [[], ["One"]]


def test_splits_long_text_and_long_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(docx, "TEXT_SECTION_CHARACTERS", 10)
    monkeypatch.setattr(docx, "ROWS_PER_SECTION", 2)
    body = "".join(p(t("12345")) for _ in range(3)) + 2 * table(*[cells("a")] * 3)
    sections, _ = run(tmp_path, body)
    assert [(s.block_start, s.block_end, s.row_start, s.row_end) for s in sections] == [
        (1, 2, None, None),
        (3, 3, None, None),
        (4, 4, 1, 2),
        (4, 4, 3, 3),
        (5, 5, 1, 2),
        (5, 5, 3, 3),
    ]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # Word splits text into runs at will.
        (t("1") + t(".5") + r("<w:tab/>") + t("a &amp; b"), "1.5\ta & b"),
        (t("a") + r("<w:br/>") + t("b") + r("<w:softHyphen/>") + t("c"), "a\nbc"),
        (r("<w:noBreakHyphen/><w:t>5</w:t>"), "-5"),
        (t("5 x 10") + t("-3", '<w:vertAlign w:val="superscript"/>'), "5 x 10⁻³"),
        (t("CO") + t("2", '<w:vertAlign w:val="subscript"/>'), "CO₂"),
        (t("log") + t("10", '<w:vertAlign w:val="subscript"/>') + t("5"), "log₁₀5"),
        (t("shown", '<w:vanish w:val="0"/>'), "shown"),
        # The result of a field is text, its code is not.
        (field("PAGE", t("7")), "7"),
        ('<w:fldSimple w:instr="PAGE">' + t("7") + "</w:fldSimple>", "7"),
        # An entry for the index shows nothing.
        (t("1") + field(' XE "water" ') + t("2"), "12"),
        # Not text, but the position of a tab stop and the format of the mark.
        ("<w:pPr><w:tabs><w:tab/></w:tabs><w:rPr><w:vanish/></w:rPr></w:pPr>" + t("x"), "x"),
        ("<w:hyperlink>" + t("link") + "</w:hyperlink>", "link"),
    ],
)
def test_reads_text_as_it_looks(tmp_path, content, expected):
    [section], result = run(tmp_path, p(content))
    assert section.content == expected
    assert result.warnings == []


@pytest.mark.parametrize(
    ("content", "expected", "warning"),
    [
        (t("5 ") + r('<w:sym w:font="Symbol" w:char="F06D"/>') + t("g"), "5 �g", "symbols"),
        (t("5 ") + t("m", '<w:rFonts w:ascii="Symbol"/>') + t("g"), "5 �g", "symbols"),
        (t("5 ") + t("µ°±", '<w:rFonts w:hAnsi="Symbol"/>'), "5 ���", "symbols"),
        (t("5 \uf06dg"), "5 �g", "symbols"),
        (t("1") + "<m:oMath><m:r><m:t>10</m:t></m:r></m:oMath>" + t("2"), "1�2", "equations"),
        (t("page ") + r("<w:pgNum/>"), "page �", "symbols"),
        (t("1") + field("PAGE") + t("2"), "1�2", "fields"),
        (t("1") + field("PAGE", "") + t("2"), "1�2", "fields"),
        (t("1") + '<w:fldSimple w:instr=" PAGE "/>' + t("2"), "1�2", "fields"),
        (t("1") + r("<w:pict><v:rect/></w:pict>") + t("2"), "1�2", "graphics"),
        (t("1") + f'<z:x xmlns:z="urn:new">{t("99")}</z:x>' + t("2"), "1�2", "extension"),
        (
            t("1") + r(f"<w:drawing><wp:inline>{BOX}</wp:inline></w:drawing>") + t("2"),
            "1�2\n.",
            "text",
        ),
        # Beside the text, but with text of its own.
        (r(f"<w:drawing><wp:anchor>{SUM}</wp:anchor></w:drawing>"), "1�2", "equations"),
        (t("seen") + t("secret", "<w:vanish/>"), "seen", "hidden"),
        (t("4") + r('<w:footnoteReference w:id="2"/>') + t("5"), "4�5", "notes"),
        (
            t("1") + r('<w:drawing><a:graphicData uri="x/chart"/></w:drawing>') + t("2"),
            "1�2",
            "graphics",
        ),
        (
            t("1") + r("<w:pict><v:shape><v:imagedata/></v:shape></w:pict>") + t("2"),
            "1�2",
            "graphics",
        ),
    ],
)
def test_says_what_it_leaves_out(tmp_path, content, expected, warning):
    [section], result = run(tmp_path, p(content))
    assert section.content == expected
    assert [w.split("_")[0] for w in result.warnings] == [warning]
    assert not result.needs_review


def test_tracked_changes_need_a_person(tmp_path):
    old = "<w:del><w:r><w:delText>10</w:delText></w:r></w:del>"
    moved = f"<w:moveFrom>{t('gone')}</w:moveFrom>"
    [section], result = run(tmp_path, p(t("It is ") + old + f"<w:ins>{t('12')}</w:ins>" + moved))
    assert section.content == "It is 12"
    assert (result.warnings, result.needs_review) == (["tracked_changes"], True)


JOINED = f"<w:p><w:pPr><w:rPr><w:del/></w:rPr></w:pPr>{t('1')}</w:p>"


def test_former_format_is_not_the_format(tmp_path):
    change = '<w:pPrChange><w:pPr><w:pStyle w:val="berschrift1"/></w:pPr></w:pPrChange>'
    [section], result = run(tmp_path, p(f"<w:pPr>{change}</w:pPr>" + t("x")))
    assert section.headings == []
    assert result.warnings == ["tracked_changes"]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        # Accepting the changes joins a paragraph whose end was deleted to the next.
        (JOINED + p(t("2")) + p(t("3")), ["12\n\n3"]),
        (JOINED + table(cells("2")), ["1", "2\n"]),
        (JOINED, ["1"]),
        (table(["<w:tcPr><w:cellDel/></w:tcPr>" + p(t("99")), p(t("42"))]), ["42\n"]),
        (p(t("10") + t("3", '<w:vertAlign w:val="superscript"/><w:rPrChange/>')), ["10³"]),
    ],
)  # fmt: skip
def test_reads_changes_as_if_they_were_accepted(tmp_path, change, expected):
    sections, result = run(tmp_path, change)
    assert [s.content for s in sections] == expected
    assert (result.warnings, result.needs_review) == (["tracked_changes"], True)


@pytest.mark.parametrize(
    ("text", "properties", "warning"),
    [
        ("3", '<w:position w:val="8"/>', "shifted_text"),
        ("3", '<w:position w:val="-8"/>', "shifted_text"),
        # A digit that has no raised form in Unicode, but that Python reads as 3.
        ("\u0663", '<w:vertAlign w:val="superscript"/>', "shifted_text"),
        ("3", "<w:strike/>", "struck_text"),
    ],
)
def test_digits_that_do_not_look_like_the_others_need_a_person(tmp_path, text, properties, warning):
    [section], result = run(tmp_path, p(t("10") + t(text, properties)))
    assert section.content == "10" + text
    assert (result.warnings, result.needs_review) == ([warning], True)


def test_reversed_text_needs_a_person(tmp_path):
    assert run(tmp_path, p(f'<w:bdo w:val="rtl">{t("12")}</w:bdo>'))[1].needs_review


def test_harmless_formats_need_nobody(tmp_path):
    for harmless in (
        t("3", '<w:position w:val="0"/>'),
        t("a", '<w:position w:val="8"/>'),
        t("3", '<w:strike w:val="0"/>'),
    ):
        assert not run(tmp_path, p(harmless))[1].needs_review


@pytest.mark.parametrize(
    "box", ["<w:pict><v:shape>{}</v:shape></w:pict>", "<w:drawing>{}</w:drawing>"]
)
def test_boxes_on_hidden_text_are_hidden(tmp_path, box):
    shown = t("secret", '<w:vanish w:val="0"/>')
    secret = box.format(f"<w:txbxContent>{p(shown)}{table([p(shown)])}</w:txbxContent>")
    [section], result = run(tmp_path, p(t("1") + r(secret, "<w:vanish/>")))
    assert section.content == "1"
    assert result.warnings == ["hidden_text", "nested_table"]


@pytest.mark.parametrize(
    ("alternatives", "expected", "warnings"),
    [
        ('<mc:Choice xmlns:z="urn:new" Requires="z"><z:x/></mc:Choice>'
         "<mc:Fallback><w:t>.</w:t></mc:Fallback>", "1.2", []),
        (f'<mc:Choice {SHAPE} Requires="s"><w:t>.</w:t></mc:Choice>'
         "<mc:Fallback><w:t>x</w:t></mc:Fallback>", "1.2", []),
        ('<mc:Choice xmlns:z="urn:new" Requires="z"><z:x/></mc:Choice>',
         "1�2", ["extension_omitted"]),
        ('<mc:Choice Requires="undeclared"><w:t>x</w:t></mc:Choice>', "1�2", ["extension_omitted"]),
    ],
)  # fmt: skip
def test_takes_the_alternative_it_understands(tmp_path, alternatives, expected, warnings):
    both = r(f"<mc:AlternateContent>{alternatives}</mc:AlternateContent>")
    [section], result = run(tmp_path, p(t("1") + both + t("2")))
    assert (section.content, result.warnings) == (expected, warnings)


def test_instructions_of_fields_are_not_text(tmp_path):
    """Not even the results of other fields that they contain."""
    page = "</w:instrText></w:r>" + field("PAGE", t("9")) + "<w:r><w:instrText>"
    for result, expected in ((t("A"), "1A2"), (None, "1�2")):
        [section], extraction = run(tmp_path, p(t("1") + field(f"IF {page} = 9", result) + t("2")))
        assert section.content == expected
        assert extraction.warnings == (["fields_omitted"] if result is None else [])
    # A field in the result of another one is text.
    nested = field("TOC", t("x") + field("PAGEREF", t("7")))
    assert text_of(tmp_path, p(t("1") + nested + t("2"))) == "1x72"


def test_instructions_in_an_unused_alternative_do_not_matter(tmp_path):
    code = (
        '<mc:AlternateContent><mc:Choice xmlns:z="urn:new" Requires="z">'
        "<w:instrText>XE foo </w:instrText></mc:Choice>"
        "<mc:Fallback><w:instrText>PAGE</w:instrText></mc:Fallback></mc:AlternateContent>"
    )
    edges = [r(f'<w:fldChar w:fldCharType="{kind}"/>') for kind in ("begin", "end")]
    assert text_of(tmp_path, p(t("1") + edges[0] + r(code) + edges[1] + t("2"))) == "1�2"


def test_fields_that_span_paragraphs_and_stray_ends(tmp_path):
    edge = {k: r(f'<w:fldChar w:fldCharType="{k}"/>') for k in ("begin", "separate", "end")}
    toc = p(edge["begin"] + edge["separate"] + t("a")) + p(t("b") + edge["end"] + t("c"))
    assert text_of(tmp_path, toc) == "a\n\nbc"
    assert text_of(tmp_path, p(t("1") + edge["separate"] + edge["end"] + t("2"))) == "12"
    # A field in a text box ends there, and not in the text around it.
    inner = box(p(t("Box") + edge["begin"]))
    anchor = r(f"<w:drawing><wp:anchor>{inner}</wp:anchor></w:drawing>")
    rest = t("9") + edge["separate"] + t("A") + edge["end"] + t("2")
    assert text_of(tmp_path, p(t("1") + anchor + rest)) == "19A2\nBox"
    # Nothing is lost if a field without an end is the last thing.
    assert text_of(tmp_path, p(t("1") + edge["begin"])) == "1"


def test_a_floating_box_does_not_change_the_text_around_it(tmp_path):
    """Whatever parts of fields are in the box, and wherever it stands."""
    begin, separate, end = (
        r(f'<w:fldChar w:fldCharType="{kind}"/>') for kind in ("begin", "separate", "end")
    )
    around = [t("1"), begin, separate, end, t("2")]
    for inner in itertools.product((t("Box"), begin, separate, end), repeat=2):
        anchor = f"<w:drawing><wp:anchor>{box(p(''.join(inner)))}</wp:anchor></w:drawing>"
        for place in range(len(around) + 1):
            if inner == (begin, t("Box")) and place != 2:
                continue  # Refused, because the field in the box has no end.
            [section], result = run(
                tmp_path, p("".join([*around[:place], r(anchor), *around[place:]]))
            )
            assert section.content.split("\n")[0] == "1�2"
            assert result.warnings == ["fields_omitted"]


def test_as_many_nested_fields_as_allowed(tmp_path):
    nested = t("x")
    for _ in range(100):
        nested = field("QUOTE", nested)
    assert text_of(tmp_path, p(nested)) == "x"


def test_alternatives_inside_a_format(tmp_path):
    new = '<mc:Choice xmlns:z="urn:new" Requires="z"><z:x/></mc:Choice>'
    hide = f"<mc:AlternateContent>{new}<mc:Fallback><w:vanish/></mc:Fallback></mc:AlternateContent>"
    [section], result = run(tmp_path, p(t("1") + t("2", hide)))
    assert (section.content, result.warnings) == ("1", ["hidden_text"])
    [section], _ = run(tmp_path, p(t("1", f"<mc:AlternateContent>{new}</mc:AlternateContent>")))
    assert section.content == "1"


def test_changes_in_an_unused_alternative_do_not_matter(tmp_path):
    used = f'<mc:Choice {SHAPE} Requires="s"><w:t>42</w:t></mc:Choice>'
    unused = "<mc:Fallback><w:del/></mc:Fallback>"
    [section], result = run(
        tmp_path, p(r(f"<mc:AlternateContent>{used}{unused}</mc:AlternateContent>"))
    )
    assert (section.content, result.warnings) == ("42", [])


def test_ruby_text_is_not_mixed_into_the_text(tmp_path):
    ruby = f"<w:ruby><w:rt>{t('ab')}</w:rt><w:rubyBase>{t('A')}</w:rubyBase></w:ruby>"
    [section], result = run(tmp_path, p(t("x") + r(ruby)))
    assert (section.content, result.warnings) == ("xA", ["reading_aids_omitted"])


def test_floating_pictures_leave_no_mark(tmp_path):
    content = '<a:graphicData uri="x/picture"><a:blip/></a:graphicData>'
    for place, expected in (("anchor", "12"), ("inline", "1�2")):
        [section], result = run(
            tmp_path,
            p(t("1") + r(f"<w:drawing><wp:{place}>{content}</wp:{place}></w:drawing>") + t("2")),
        )
        assert (section.content, result.warnings) == (expected, ["graphics_omitted"])


def test_a_heading_covers_only_what_is_below_it(tmp_path):
    names = {"berschrift1": "AB", "berschrift2": "c"}
    heading = {name: p(t(name), style) for style, all_ in names.items() for name in all_}
    body = heading["A"] + heading["B"] + heading["c"] + p(t("x")) + heading["A"]
    sections, _ = run(tmp_path, body)
    assert [(s.headings, s.block_start, s.block_end) for s in sections] == [
        (["A"], 1, 1),
        (["B", "c"], 2, 4),
        (["A"], 5, 5),
    ]


def test_empty_tables_are_no_blocks_but_empty_rows_count(tmp_path):
    body = table(cells("", "")) + p(t("x")) + table(cells("", ""), cells("1", ""), cells("", ""))
    sections, _ = run(tmp_path, body)
    assert [(s.block_start, s.row_start, s.row_end) for s in sections] == [
        (1, None, None),
        (2, 1, 3),
    ]
    assert rows(sections[1]) == [["", ""], ["1", ""], ["", ""]]


def test_many_blank_rows_before_the_first_text(tmp_path, monkeypatch):
    monkeypatch.setattr(docx, "MAX_BLANK_CELLS", 6)
    run(tmp_path, table(*[cells("")] * 3, cells("a")))
    with pytest.raises(ExtractionError):
        run(tmp_path, table(*[cells("")] * 4, cells("a")))


def styles_package(links: dict[str, str], *headings: str) -> bytes:
    styles = "".join(
        f'<w:style w:styleId="{name}">'
        + ('<w:name w:val="heading 1"/>' if name in headings else "")
        + f'<w:basedOn w:val="{parent}"/></w:style>'
        for name, parent in links.items()
    )
    parts = {"word/styles.xml": f'<w:styles xmlns:w="{W}">{styles}</w:styles>'}
    return package(p(t("x"), "s0") + p(t("y")), **parts)


def test_long_and_circular_chains_of_styles(tmp_path):
    chain = {f"s{i}": f"s{i + 1}" for i in range(50_000)}
    started = time.monotonic()
    sections, _ = run(tmp_path, styles_package(chain | {"s50000": ""}, "s50000"))
    assert sections[0].headings == ["x"]
    sections, _ = run(tmp_path, styles_package(chain | {"s50000": "s0"}))
    assert sections[0].headings == []
    # Going through the chain again for every style would take hours.
    assert time.monotonic() - started < 30


def test_deleted_rows_are_left_out(tmp_path):
    deleted = f"<w:tr><w:trPr><w:del/></w:trPr><w:tc>{p('')}</w:tc></w:tr>"
    body = table(cells("a")).replace("</w:tbl>", deleted + "</w:tbl>")
    [section], result = run(tmp_path, body)
    assert rows(section) == [["a"]]
    assert result.needs_review


def test_hidden_rows_are_left_out(tmp_path):
    hidden = f"<w:tr><w:trPr><w:hidden/></w:trPr><w:tc>{p(t('9'))}</w:tc></w:tr>"
    [section], result = run(tmp_path, table(cells("a")).replace("</w:tbl>", hidden + "</w:tbl>"))
    assert (rows(section), result.warnings) == ([["a"]], ["hidden_text"])


def test_a_cell_without_columns_keeps_its_value(tmp_path):
    none = '<w:tcPr><w:gridSpan w:val="0"/></w:tcPr>' + p(t("99"))
    [section], _ = run(tmp_path, table([none, p(t("42"))]))
    assert rows(section) == [["99", "42"]]


def test_merged_cells_keep_the_columns_in_place(tmp_path):
    wide = '<w:tcPr><w:gridSpan w:val="2"/></w:tcPr>' + p(t("wide"))
    below = "<w:tcPr><w:vMerge/></w:tcPr>" + p("")
    body = table([wide, p(t("c"))], [below, *cells("1", "2")])
    late = f'<w:tr><w:trPr><w:gridBefore w:val="2"/></w:trPr><w:tc>{p(t("3"))}</w:tc></w:tr>'
    [section], result = run(tmp_path, body.replace("</w:tbl>", late + "</w:tbl>"))
    assert rows(section) == [["wide", "", "c"], ["", "1", "2"], ["", "", "3"]]
    assert result.warnings == ["merged_cells"]


def test_cells_with_several_paragraphs_and_tables(tmp_path):
    inner = table(cells("x", "y"), cells("1", "2"))
    [section], result = run(tmp_path, table([p(t("a")) + p(t("b")), inner + p(t("end"))]))
    assert rows(section) == [["a\nb", "x\ty\n1\t2\nend"]]
    assert result.warnings == ["nested_table"]


def test_text_boxes_are_read_once(tmp_path):
    box = f"<w:txbxContent>{p(t('box'))}{table(cells('1', '2'))}</w:txbxContent>"
    both = (
        f'<mc:AlternateContent><mc:Choice {SHAPE} Requires="s">'
        f"<w:drawing><wp:anchor><a:graphicData {SHAPE_DATA}>{box}</a:graphicData></wp:anchor>"
        "</w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback></mc:AlternateContent>"
    )
    [section], result = run(tmp_path, p(t("be") + r(both) + t("fore")))
    assert section.content == "before\nbox\n1\t2"
    assert result.warnings == ["nested_table"]


def test_content_controls_are_transparent(tmp_path):
    body = "<w:sdt><w:sdtContent>" + p(t("a")) + table(cells("b")) + "</w:sdtContent></w:sdt>"
    sections, _ = run(tmp_path, body)
    assert [s.content for s in sections] == ["a", "b\n"]


def test_reads_the_strict_format_and_other_part_names(tmp_path):
    body = f'<x:document xmlns:x="{W}"><x:body><x:p><x:r><x:t>ok</x:t></x:r></x:p></x:body>'
    strict = (body + "</x:document>").replace(W, "http://purl.oclc.org/ooxml/wordprocessingml/main")
    content = package(
        "", **{"_rels/.rels": relationships(officeDocument="/word/two.xml"), "word/two.xml": strict}
    )
    [section], _ = run(tmp_path, content)
    assert section.content == "ok"


def damaged() -> bytes:
    content = bytearray(package(p(t("x" * 1000)), zipfile.ZIP_STORED))
    content[content.index(b"xxxx")] = 0x79
    return bytes(content)


def twice() -> bytes:
    out = io.BytesIO(package(p(t("a"))))
    with zipfile.ZipFile(out, "a") as archive, pytest.warns(UserWarning):
        archive.writestr("word/document.xml", "<other/>")
    return out.getvalue()


def bad_name() -> bytes:
    content = package(p(t("a")), **{"zzzé": "x"})
    return content.replace("zzzé".encode(), b"zzz\xff\xff")


def far_away() -> bytes:
    """The first entry claims to begin beyond any possible file."""
    content = bytearray(package(p(t("a"))))
    entry = content.index(b"PK\x01\x02")
    content[entry + 42 : entry + 46] = b"\xff" * 4
    extra = struct.pack("<HHQ", 1, 8, 2**63 + 5)
    content[entry + 30 : entry + 32] = struct.pack("<H", len(extra))
    name_end = entry + 46 + struct.unpack_from("<H", content, entry + 28)[0]
    content[name_end:name_end] = extra
    size = content.rindex(b"PK\x05\x06") + 12
    struct.pack_into("<L", content, size, struct.unpack_from("<L", content, size)[0] + len(extra))
    return bytes(content)


def locked() -> bytes:
    content = bytearray(package(p(t("a"))))
    for start in (b"PK\x03\x04", b"PK\x01\x02"):
        offset = -1
        while (offset := content.find(start, offset + 1)) >= 0:
            content[offset + (6 if start[2] == 3 else 8)] |= 1
    return bytes(content)


BEGIN, END = (r(f'<w:fldChar w:fldCharType="{kind}"/>') for kind in ("begin", "end"))
BEFORE = '<w:gridBefore w:val="600"/>'
WIDE = '<w:tcPr><w:gridSpan w:val="1000"/></w:tcPr>'
XML = '<?xml version="1.0" encoding="{}"?><d/>'
BOMB = '<!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]>'
FILE = '<!DOCTYPE d [<!ENTITY a SYSTEM "file:///etc/passwd">]>'
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(100)


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", "empty_document"),
        (b"%PDF-1.7\n", "content_mismatch"),
        (b"PK\x03\x04 and nothing else", "malformed_file"),
        (OLE, "content_mismatch"),
        (OLE + "EncryptedPackage".encode("utf-16-le"), "encrypted_file"),
        (package("")[:-30], "malformed_file"),
        (damaged, "malformed_file"),
        (twice, "malformed_file"),
        (locked, "encrypted_file"),
        (package(p(t("a")), zipfile.ZIP_LZMA), "malformed_file"),
        # A spreadsheet, or any other archive.
        (main_part("<workbook/>"), "content_mismatch"),
        (root(relationships()), "content_mismatch"),
        (root(relationships(officeDocument="../x")), "content_mismatch"),
        (main_part(BOMB + "<d>&b;</d>"), "malformed_file"),
        (main_part(FILE + "<d>&a;</d>"), "malformed_file"),
        (package("", **{"word/styles.xml": BOMB + "<d>&b;</d>"}), "malformed_file"),
        (package("</w:p>"), "malformed_file"),
        (package("<w:tr/>"), "malformed_file"),
        (package("<w:tc/>"), "malformed_file"),
        (package("<w:txbxContent/>"), "malformed_file"),
        # Next to text that could be read.
        (package(p(t("1") + BEGIN + t("2"))), "malformed_file"),
        (package(p(t("1") + f"<w:fldSimple>{END}</w:fldSimple>")), "malformed_file"),
        (package(p(t("1") + "<w:fldSimple>" + BEGIN + "</w:fldSimple>")), "malformed_file"),
        (package(table(*[[WIDE + p("")]] * 1001, cells("a"))), "too_large"),
        (package(p(t("a")) + "<w:t>99</w:t>"), "malformed_file"),
        (package(p(t("a") + "<w:t>99</w:t>")), "malformed_file"),
        (package(p(t("a")) + "</w:body><w:body>" + p(t("b"))), "malformed_file"),
        (package("</w:body>" + p(t("b")) + "<w:body>"), "malformed_file"),
        (root(relationships("urn:bogus/", officeDocument="word/document.xml")), "content_mismatch"),
        (main_part(XML.format("xyz")), "malformed_file"),
        (main_part(XML.format("shift_jis")), "malformed_file"),
        (bad_name, "malformed_file"),
        (far_away, "malformed_file"),
        (package("<w:sdt>" * 300), "too_large"),
        (package(p(BEGIN * 101)), "too_large"),
        (package(p(t("1") + r(f"<w:pict>{box(p(BEGIN + t('2')))}</w:pict>"))), "malformed_file"),
        (package(table(['<w:tcPr><w:gridSpan w:val="99999999999"/></w:tcPr>'])), "too_large"),
        (package(table([p(t("a"))] * 1001)), "too_large"),
        (package(f"<w:tbl><w:tr><w:trPr>{BEFORE * 2}</w:trPr></w:tr></w:tbl>"), "too_large"),
        (package(table([table(*[[WIDE + p(t("1"))]] * 1002)])), "too_large"),
        (package(p(t("a" * 1_000_001))), "too_large"),
        # Only a picture, as in a scanned document.
        (package(p(r("<w:pict><v:imagedata/></w:pict>"))), "no_text"),
        (package(table(cells("", ""))), "no_text"),
    ],
)  # fmt: skip
def test_refuses_what_it_cannot_read(tmp_path, content, code):
    with pytest.raises(ExtractionError) as error:
        run(tmp_path, content() if callable(content) else content)
    assert error.value.code == code


def test_counts_what_it_unpacks(tmp_path, monkeypatch):
    monkeypatch.setattr(docx, "MAX_XML_BYTES", 100_000)
    content = package(p(t("a")) + " " * 1_000_000)
    assert len(content) < 10_000
    with pytest.raises(ExtractionError) as error:
        run(tmp_path, content)
    assert error.value.code == "too_large"


@pytest.mark.parametrize(
    "body",
    [
        "<w:p/>",
        "</w:body><w:fldSimple/><w:fldChar/><w:drawing/><w:sym/><w:body>",
        '</w:body><w:fldSimple/><w:fldChar w:fldCharType="begin"/><w:body>',
        "<w:pPr><w:r/></w:pPr>",
        "<w:p><w:pPr><w:p/></w:pPr></w:p>",
        "<w:tr></w:tr>" * 3,
        "<w:r><w:rPr><w:vanish/></w:rPr></w:r><w:t>x</w:t>",
        "<w:rPr><w:vanish/></w:rPr><w:pPr><w:pStyle/></w:pPr><w:sym/><w:tab/>",
        "<w:trPr><w:del/><w:gridBefore/></w:trPr>",
        "<w:tcPr><w:gridSpan/><w:vMerge/></w:tcPr>",
        "<mc:Choice/><mc:Fallback/><m:oMath/>",
        # Found by damaging files at random.
        "<w:p><w:r><w:rPr><w:t>1</w:t></w:rPr></w:r></w:p>",
        "<w:p><w:r><w:rPr><mc:AlternateContent/></w:rPr></w:r></w:p>",
        "<w:p><w:r><w:rPr><mc:AlternateContent><mc:Choice/></mc:AlternateContent></w:rPr></w:r></w:p>",
        "<w:p><w:p><w:tbl><w:p/><w:tr/></w:tbl></w:p></w:p>",
        "<w:tbl><w:tr><w:tbl/><w:tc><w:tr/></w:tc></w:tr></w:tbl>",
    ],
)
def test_elements_in_wrong_places_are_no_crash(tmp_path, body):
    with pytest.raises(ExtractionError):
        run(tmp_path, body)


def test_stores_where_the_text_came_from(cms, session):
    content = package(p(t("Water"), "berschrift1") + p(t("It flows.")))
    name = {"name": "Report.docx"}
    metadata = cms.metadata(content)
    metadata["file"] |= name
    worker.process(cms.send(content, metadata).json()["job_id"])
    assert cms.status().json()["status"] == "completed"
    section = session.query(Section).one()
    assert (section.headings, section.block_start, section.block_end) == (["Water"], 1, 2)
    assert session.query(ProcessingJob).one().source_format == {"type": "docx"}


def test_unknown_formats_can_be_sent_again(cms):
    """Because a later version of the engine may know them."""
    metadata = cms.metadata()
    metadata["file"] |= {"name": "a.odt"}
    first = cms.send(metadata=metadata).json()["job_id"]
    worker.process(first)
    status = cms.status().json()
    assert (status["error_code"], status["retryable"]) == ("unsupported_format", True)
    assert cms.send(metadata=metadata).json()["job_id"] != first


@pytest.mark.parametrize(
    ("page", "rows_", "blocks"),
    [
        (None, (None, None), (None, None)),
        (None, (None, None), (1, None)),
        (None, (None, None), (None, 1)),
        (None, (1, None), (1, 1)),
        (None, (None, None), (2, 1)),
        (None, (0, 1), (None, None)),
        (0, (None, None), (None, None)),
    ],
)
def test_database_refuses_a_section_without_a_complete_source(cms, session, page, rows_, blocks):
    cms.send()
    version = session.query(DocumentVersion).one()
    session.add(
        Section(
            version_id=version.id, ordinal=0, content="x", page=page,
            row_start=rows_[0], row_end=rows_[1], block_start=blocks[0], block_end=blocks[1],
        )
    )  # fmt: skip
    with pytest.raises(IntegrityError):
        session.flush()


def test_too_much_memory_is_a_visible_failure(cms, monkeypatch):
    def greedy(*_):
        raise MemoryError

    monkeypatch.setattr(worker, "extract", greedy)
    worker.process(cms.send().json()["job_id"])
    status = cms.status().json()
    assert (status["error_code"], status["retryable"]) == ("too_large", False)


def test_worker_processes_have_a_memory_limit(tmp_path):
    """In a process of its own, because the limit stays."""
    path = tmp_path / "content"
    path.write_bytes(package(""))
    with (
        zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as archive,
        archive.open("word/huge.xml", "w") as part,
    ):
        # One tag, which the parser has to keep as a whole.
        part.write(b'<x a="')
        for _ in range(60):
            part.write(b"x" * 1024 * 1024)
        part.write(b'"/>')
    code = (
        "import sys, pathlib\n"
        "from nuruiq_engine import docx, worker\n"
        "worker.settings.memory_limit_bytes = 110 * 1024 * 1024\n"
        "worker.limit_memory()\n"
        "docx._main_part = lambda _: 'word/huge.xml'\n"
        "try:\n    worker.extract(pathlib.Path(sys.argv[1]), 'a.docx')\n"
        "except MemoryError:\n    print('refused')\n"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(path)], capture_output=True, text=True, check=False
    )
    assert done.stdout == "refused\n", done.stderr
