import csv
import io
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from nuruiq_engine import docx, worker
from nuruiq_engine.extraction import ExtractionError, extract
from nuruiq_engine.models import ProcessingJob, Section

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NAMESPACES = " ".join(
    f'xmlns:{prefix}="{uri}"'
    for uri, prefix in docx.PREFIXES.items()
    if uri.startswith(("http://schemas", "urn:")) and prefix != "rel"
)
TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
STYLES = f"""<w:styles xmlns:w="{W}">
<w:style w:styleId="berschrift1"><w:name w:val="heading 1"/></w:style>
<w:style w:styleId="berschrift2"><w:name w:val="heading 2"/><w:basedOn w:val="berschrift1"/>
</w:style>
<w:style w:styleId="Custom"><w:name w:val="Custom"/><w:basedOn w:val="berschrift2"/></w:style>
<w:style w:styleId="Loop"><w:basedOn w:val="Loop"/></w:style>
</w:styles>"""


def relationships(**targets: str) -> str:
    links = "".join(
        f'<Relationship Id="{kind}" Type="{TYPE}{kind}" Target="{target}"/>'
        for kind, target in targets.items()
    )
    uri = "http://schemas.openxmlformats.org/package/2006/relationships"
    return f'<Relationships xmlns="{uri}">{links}</Relationships>'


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


def cells(*values: str) -> list[str]:
    return [p(t(value)) if value else p("") for value in values]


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
        (t("CO") + t("2", '<w:vertAlign w:val="subscript"/>'), "CO2"),
        (t("shown", '<w:vanish w:val="0"/>'), "shown"),
        # The result of a field is text, its code is not.
        (r("<w:instrText>PAGE</w:instrText>") + t("7"), "7"),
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
        (t("5 \uf06dg"), "5 �g", "symbols"),
        (t("x = ") + "<m:oMath><m:r><m:t>10</m:t></m:r></m:oMath>", "x = �", "equations"),
        (t("seen") + t("secret", "<w:vanish/>"), "seen", "hidden"),
        (t("45") + r('<w:footnoteReference w:id="2"/>'), "45", "notes"),
        (t("a") + r('<w:drawing><a:graphicData uri="x/chart"/></w:drawing>'), "a", "graphics"),
        (t("a") + r("<w:pict><v:shape><v:imagedata/></v:shape></w:pict>"), "a", "graphics"),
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


def test_former_format_is_not_the_format(tmp_path):
    change = '<w:pPrChange><w:pPr><w:pStyle w:val="berschrift1"/></w:pPr></w:pPrChange>'
    [section], result = run(tmp_path, p(f"<w:pPr>{change}</w:pPr>" + t("x")))
    assert section.headings == []
    assert not result.needs_review


def test_deleted_rows_are_left_out(tmp_path):
    deleted = f"<w:tr><w:trPr><w:del/></w:trPr><w:tc>{p('')}</w:tc></w:tr>"
    body = table(cells("a")).replace("</w:tbl>", deleted + "</w:tbl>")
    [section], result = run(tmp_path, body)
    assert rows(section) == [["a"]]
    assert result.needs_review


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
    uri = 'uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
    both = (
        f"<mc:AlternateContent><mc:Choice><w:drawing><a:graphicData {uri}>{box}"
        f"</a:graphicData></w:drawing></mc:Choice>"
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


def locked() -> bytes:
    content = bytearray(package(p(t("a"))))
    for start in (b"PK\x03\x04", b"PK\x01\x02"):
        offset = -1
        while (offset := content.find(start, offset + 1)) >= 0:
            content[offset + (6 if start[2] == 3 else 8)] |= 1
    return bytes(content)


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
        (package("", **{"word/document.xml": "<workbook/>"}), "content_mismatch"),
        (package("", **{"_rels/.rels": relationships()}), "content_mismatch"),
        (package("", **{"_rels/.rels": relationships(officeDocument="../x")}), "content_mismatch"),
        (package("", **{"word/document.xml": BOMB + "<d>&b;</d>"}), "malformed_file"),
        (package("", **{"word/document.xml": FILE + "<d>&a;</d>"}), "malformed_file"),
        (package("", **{"word/styles.xml": BOMB + "<d>&b;</d>"}), "malformed_file"),
        (package("</w:p>"), "malformed_file"),
        (package("<w:tr/>"), "malformed_file"),
        (package("<w:tc/>"), "malformed_file"),
        (package("<w:txbxContent/>"), "malformed_file"),
        (package("<w:p>" * 300), "too_large"),
        (package(table(['<w:tcPr><w:gridSpan w:val="99999999999"/></w:tcPr>'])), "too_large"),
        (package(table([p(t("a"))] * 1001)), "too_large"),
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
        "<w:tr>" * 3,
        "<w:r><w:rPr><w:vanish/></w:rPr></w:r><w:t>x</w:t>",
        "<w:rPr><w:vanish/></w:rPr><w:pPr><w:pStyle/></w:pPr><w:sym/><w:tab/>",
        "<w:trPr><w:del/><w:gridBefore/></w:trPr>",
        "<w:tcPr><w:gridSpan/><w:vMerge/></w:tcPr>",
        "<mc:Choice/><mc:Fallback/><m:oMath/>",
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
