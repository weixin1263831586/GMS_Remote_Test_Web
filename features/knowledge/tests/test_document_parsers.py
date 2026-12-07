"""Structure-preserving upload parsing for retrieval."""

import sys
from zipfile import ZipFile

import pytest

from features.knowledge.parsers import parse_file
from features.retrieval import split_document


@pytest.fixture(autouse=True)
def local_parser_fixtures(monkeypatch):
    """Keep converter mocks in this process even on hosts with an installed decoder."""
    monkeypatch.setenv("GMS_PDF_PYTHON", sys.executable)


def test_html_heading_table_inline_text_and_active_content(tmp_path):
    path = tmp_path / "source.htm"
    path.write_text(
        "<html><body><h2>RAM requirement</h2><p>At least <b>4 GB</b> RAM.</p>"
        "<script>not evidence</script><table><tr><th>Version</th><th>RAM</th></tr>"
        "<tr><td>Android 16</td><td>4 GB</td></tr></table></body></html>",
        encoding="utf-8")
    result = parse_file(str(path))
    assert result["source"] == "html"
    assert "## RAM requirement" in result["text"]
    assert "At least 4 GB RAM." in result["text"]
    assert "| Android 16 | 4 GB |" in result["text"]
    assert "not evidence" not in result["text"]
    assert split_document(result["text"])[0].heading == "RAM requirement"
    structure = result["structure"]
    assert structure["format"] == "html"
    section = next(span for span in structure["spans"] if span["heading"] == "RAM requirement")
    assert "At least 4 GB RAM." in result["text"][section["start"]:section["end"]]


def test_docx_heading_and_table_preserved_in_document_order(tmp_path):
    path = tmp_path / "source.docx"
    with ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", """<w:document
            xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:body>
            <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Policy</w:t></w:r></w:p>
            <w:p><w:r><w:t>Before</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>RAM</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>4 GB</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
            <w:p><w:r><w:t>After</w:t></w:r></w:p>
          </w:body></w:document>""")
    text = parse_file(str(path))["text"]
    assert text == "## Policy\n\nBefore\n\n| RAM | 4 GB |\n\nAfter"


def test_pdf_preserves_original_page_numbers_and_ignores_empty_pages(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from foundation import document_parser

    pages = {1: "First", 2: "", 3: "Third"}

    def convert(path, *, full_page=False, page_range=None, timeout=None):
        selected = {page_range[0]: ""} if full_page else pages
        return SimpleNamespace(pages=selected, export_to_dict=lambda: {},
                               export_to_markdown=lambda page_no, **kwargs: selected[page_no])

    monkeypatch.setattr(document_parser, "_page_count", lambda _: 3)
    monkeypatch.setattr(document_parser, "_convert", convert)
    text = parse_file(str(tmp_path / "source.pdf"))["text"]
    assert text == "## PDF 第 1 页\n\nFirst\n\n## PDF 第 3 页\n\nThird"
    assert [p.heading for p in split_document(text)] == ["PDF 第 1 页", "PDF 第 3 页"]


def test_pdf_recovers_corrupted_configuration_and_keeps_good_pages(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from foundation import document_parser

    calls = []
    def convert(path, *, full_page=False, page_range=None, timeout=None):
        calls.append((full_page, page_range))
        pages = {2: "PRODUCT_SHIPPING_API_LEVEL := 33"} if full_page else {
            1: "Android GMS", 2: "PRODUCT_SHIPPING_API_LEVEL := �"}
        return SimpleNamespace(pages=pages, export_to_dict=lambda: {},
                               export_to_markdown=lambda page_no, **kwargs: pages[page_no])

    monkeypatch.setattr(document_parser, "_page_count", lambda _: 2)
    monkeypatch.setattr(document_parser, "_convert", convert)
    result = parse_file(str(tmp_path / "source.pdf"))
    assert "PRODUCT_SHIPPING_API_LEVEL := 33" in result["text"]
    assert "�" not in result["text"]
    assert calls == [(False, None), (True, (2, 2))]
    structure = result["structure"]
    assert structure["pages"][1]["selected"] == "ocr"
    assert "2" in structure["ocr_overrides"]
    page = structure["pages"][1]
    assert result["text"][page["start"]:page["end"]].endswith(":= 33")


def test_pdf_rejects_unrecovered_garbage_and_missing_pages(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from foundation import document_parser

    monkeypatch.setattr(document_parser, "_page_count", lambda _: 1)
    monkeypatch.setattr(document_parser, "_convert", lambda *args, **kwargs:
                        SimpleNamespace(pages={1: None}, export_to_dict=lambda: {},
                                        export_to_markdown=lambda **kw: "rk�"))
    with pytest.raises(document_parser.PdfParseError, match="乱码"):
        parse_file(str(tmp_path / "source.pdf"))
    monkeypatch.setattr(document_parser, "_convert", lambda *args, **kwargs:
                        SimpleNamespace(pages={}))
    with pytest.raises(document_parser.PdfParseError, match="页码"):
        parse_file(str(tmp_path / "source.pdf"))


def test_invalid_docx_is_not_indexed(tmp_path):
    from foundation.document_parser import CorruptDocumentError

    path = tmp_path / "invalid.docx"
    path.write_text("not an archive", encoding="utf-8")
    with pytest.raises(CorruptDocumentError):
        parse_file(str(path))


def test_parse_failures_carry_their_api_category(tmp_path):
    """Unsupported or damaged uploads are 4xx; Controller-side faults are 5xx."""
    from foundation.document_parser import (
        DocumentDependencyError,
        DocumentParseError,
        DocumentStorageError,
        DocumentTooLargeError,
        EmptyDocumentError,
        UnsupportedDocumentError,
        document_api_error,
    )

    for exc, status, code in (
        (UnsupportedDocumentError("格式"), 400, "MALFORMED_REQUEST"),
        (DocumentParseError("损坏"), 400, "MALFORMED_REQUEST"),
        (EmptyDocumentError("空"), 400, "MALFORMED_REQUEST"),
        (DocumentTooLargeError("大"), 413, "PAYLOAD_TOO_LARGE"),
        (DocumentStorageError("盘"), 503, "DEPENDENCY_UNAVAILABLE"),
        (DocumentDependencyError("依赖"), 503, "DEPENDENCY_UNAVAILABLE"),
    ):
        assert exc.status_code == status
        api = document_api_error(exc)
        assert (api.status_code, api.code, api.details["category"]) == (status, code, exc.category)

    (tmp_path / "notes.exe").write_bytes(b"MZ\x00\x00")
    with pytest.raises(UnsupportedDocumentError):
        parse_file(str(tmp_path / "notes.exe"))
    (tmp_path / "empty.md").write_text("   \n", encoding="utf-8")
    with pytest.raises(EmptyDocumentError):
        parse_file(str(tmp_path / "empty.md"))
    with pytest.raises(DocumentStorageError):
        parse_file(str(tmp_path / "missing.html"))


def test_docx_footnotes_and_endnotes_stay_with_body_and_table(tmp_path):
    path = tmp_path / "notes.docx"
    namespace = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    with ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", f"""<w:document {namespace}><w:body>
          <w:p><w:r><w:t>Required</w:t><w:footnoteReference w:id="1"/></w:r></w:p>
          <w:tbl><w:tr><w:tc><w:p><w:r><w:t>4 GB</w:t>
            <w:endnoteReference w:id="1"/></w:r></w:p></w:tc></w:tr></w:tbl>
          <w:p><w:r><w:footnoteReference w:id="9"/></w:r></w:p>
        </w:body></w:document>""")
        archive.writestr("word/footnotes.xml", f"""<w:footnotes {namespace}>
          <w:footnote w:id="1"><w:p><w:r><w:t>Except low RAM devices.</w:t></w:r></w:p></w:footnote>
          <w:footnote w:id="-1" w:type="separator"><w:p><w:r><w:t>Not evidence</w:t></w:r></w:p></w:footnote>
        </w:footnotes>""")
        archive.writestr("word/endnotes.xml", f"""<w:endnotes {namespace}>
          <w:endnote w:id="1"><w:p><w:r><w:t>Android 16 only.</w:t></w:r></w:p></w:endnote>
        </w:endnotes>""")
    text = parse_file(str(path))["text"]
    assert "Required [脚注 1: Except low RAM devices.]" in text
    assert "| 4 GB [尾注 1: Android 16 only.] |" in text
    assert "[脚注 9: 原文缺失]" in text
    assert "Not evidence" not in text


def test_pdf_does_not_discard_corrupt_page_if_ocr_returns_nothing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from foundation import document_parser

    monkeypatch.setattr(document_parser, "_page_count", lambda _: 1)
    monkeypatch.setattr(document_parser, "_convert",
                        lambda path, full_page=False, **kwargs:
                        SimpleNamespace(pages={1: None}, export_to_dict=lambda: {},
                                        export_to_markdown=lambda **kw: "" if full_page else "rk�"))
    with pytest.raises(document_parser.PdfParseError, match="文本缺失"):
        parse_file(str(tmp_path / "source.pdf"))


def test_pdf_evidence_uses_only_selected_page_and_exact_text():
    from features.knowledge.pdf_evidence import pdf_locations

    text = "## PDF 第 1 页\n\nAPI Level 33"
    bbox = {"l": 1, "t": 2, "r": 3, "b": 4, "coord_origin": "TOPLEFT"}
    artifact = {"pages": [{"page": 1, "selected": "ocr", "status": "text",
                          "start": 0, "end": len(text)}],
                "native": {"texts": [{"text": "API Level 99"}]},
                "ocr_overrides": {"1": {"texts": [{"text": "API Level 33",
                    "prov": [{"page_no": 1, "charspan": [0, 12], "bbox": bbox}]}]}}}
    locations = pdf_locations(artifact, text, 14, len(text))
    assert locations[0]["page"] == 1
    assert locations[0]["regions"][0]["bbox"] == bbox
    artifact["ocr_overrides"]["1"]["texts"][0]["text"] = "API Level 99"
    assert pdf_locations(artifact, text, 14, len(text))[0]["regions"] == []


def test_pdf_assets_are_content_addressed():
    import base64
    import hashlib

    from features.knowledge.pdf_evidence import pdf_assets, read_pdf_asset

    raw = b"test picture"
    name = "pdf-images/" + hashlib.sha256(raw).hexdigest() + ".png"
    artifact = {"assets": {name: base64.b64encode(raw).decode(), "../bad.png": "bad"}}
    assert pdf_assets(artifact) == [{"path": name, "image": True, "pdf": True}]
    assert read_pdf_asset(artifact, name) == raw


def test_pdf_runtime_unavailable_is_not_an_invalid_document(tmp_path, monkeypatch):
    monkeypatch.setenv("GMS_PDF_PYTHON", str(tmp_path / "missing-python"))
    from foundation.document_parser import DocumentDependencyError, document_api_error

    with pytest.raises(DocumentDependencyError, match="解析解释器不可用") as raised:
        parse_file(str(tmp_path / "source.pdf"))
    assert raised.value.status_code == 503
    assert document_api_error(raised.value).code == "DEPENDENCY_UNAVAILABLE"


def test_pdf_explicit_decoder_selected_on_any_controller_version(tmp_path, monkeypatch):
    from foundation import document_parser

    executable = tmp_path / "python"
    executable.touch(mode=0o700)
    monkeypatch.setenv("GMS_PDF_PYTHON", str(executable))
    calls = []

    def decode(root, python, path, include_structure):
        calls.append((python, path, include_structure))
        return document_parser.ParsedPdf("decoded", {})

    monkeypatch.setattr(document_parser, "_parse_isolated", decode)
    path = tmp_path / "source.pdf"
    assert document_parser.parse_pdf_markdown(path) == "decoded"
    assert calls == [(executable, path, False)]



def test_pdf_native_reconciliation_only_changes_proven_whitespace_and_identifiers():
    from foundation.pdf_native_fidelity import reconcile_text

    assert reconcile_text("BUILD WITH GOOGLE FRP := true", "BUILD_WITH_GOOGLE_FRP := true") == "BUILD_WITH_GOOGLE_FRP := true"
    assert reconcile_text("BOARD _ SELINUX _ ENFORCING ?= true", "BOARD_SELINUX_ENFORCING ?= true", code=True) == "BOARD_SELINUX_ENFORCING ?= true"
    assert reconcile_text("source build/envsetup.sh lunch rk3588s _ t-user", "source build/envsetup.sh\r\nlunch rk3588s_t-user", code=True) == "source build/envsetup.sh\nlunch rk3588s_t-user"
    assert reconcile_text("API_LEVEL := 33", "API_LEVEL := 34", code=True) == "API_LEVEL := 33"
    assert reconcile_text("a _ b", "a\ufffdb") == "a _ b"
    assert reconcile_text("Android GMS", "Android\nGMS") == "Android GMS"


def test_pdf_picture_recovery_preserves_raster_figures_and_ambiguous_regions():
    from foundation.pdf_native_fidelity import picture_text_kind

    box = (10, 10, 200, 35)
    assert picture_text_kind("固件基础配置", box, []) == "heading"
    assert picture_text_kind("固件基础配置", box, [box]) is None
    assert picture_text_kind("A diagram with labels", box, []) is None
    text = "GtsExampleTestCases\n├─ com.example.Test#first\n└─ com.example.Test#second"
    assert picture_text_kind(text, (10, 10, 400, 100), []) == "code"
    assert picture_text_kind(text, (10, 10, 400, 100), [(20, 20, 30, 30)]) is None


def test_pdf_reports_measured_page_progress_without_changing_conversion(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from foundation import document_parser
    from foundation.document_progress import document_progress

    def convert(path, *, full_page=False, page_range=None, timeout=None):
        pages = {2: "Recovered"} if full_page else {1: "First", 2: "Broken�", 3: ""}
        if full_page and page_range == (3, 3):
            pages = {3: ""}
        return SimpleNamespace(pages=pages, export_to_dict=lambda: {},
                               export_to_markdown=lambda page_no, **kwargs: pages[page_no])

    monkeypatch.setattr(document_parser, "_page_count", lambda _: 3)
    monkeypatch.setattr(document_parser, "_convert", convert)
    events = []
    with document_progress(events.append):
        result = parse_file(str(tmp_path / "source.pdf"))
    assert "Recovered" in result["text"]
    assert {"phase": "converting", "total": 3} in events
    assert [event["completed"] for event in events if event["phase"] == "exporting"] == [0, 1, 2, 3]
    assert [event["completed"] for event in events if event["phase"] == "ocr_retry"] == [1, 2]
    assert events[-1] == {"phase": "serializing"}


def test_isolated_decoder_relays_progress_before_process_exit(tmp_path, monkeypatch):
    import json
    import subprocess
    from pathlib import Path

    from foundation import document_parser
    from foundation.document_progress import document_progress

    events = []

    class FakeProcess:
        returncode = None

        def __init__(self, args, **kwargs):
            self.args = args
            self.output = Path(args[-2])
            self.progress = self.output.with_name("progress.json")
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                self.progress.write_text(json.dumps({"phase": "converting", "total": 8}))
                raise subprocess.TimeoutExpired(self.args, timeout)
            if self.calls == 2:
                assert {"phase": "converting", "total": 8} in events
                self.progress.write_text(json.dumps({"phase": "exporting", "completed": 4, "total": 8}))
                raise subprocess.TimeoutExpired(self.args, timeout)
            assert {"phase": "exporting", "completed": 4, "total": 8} in events
            self.output.write_text(json.dumps({"markdown": "decoded", "structure": {}}))
            self.returncode = 0
            return 0

    monkeypatch.setattr(document_parser.subprocess, "Popen", FakeProcess)
    with document_progress(events.append):
        result = document_parser._parse_isolated(tmp_path, sys.executable, tmp_path / "source.pdf", True)
    assert result.markdown == "decoded"
    assert events[0]["phase"] == "waiting_decoder"


def test_document_progress_scope_and_invalid_counters():
    from foundation.document_progress import document_progress, emit_document_progress

    outer, inner = [], []
    with document_progress(outer.append):
        emit_document_progress("converting", total=3)
        with document_progress(inner.append):
            emit_document_progress("exporting", completed=2, total=3)
            emit_document_progress("exporting", completed=9, total=3)
            emit_document_progress("invalid", completed=2, total=3)
        emit_document_progress("serializing")
    emit_document_progress("preflight")
    assert outer == [{"phase": "converting", "total": 3}, {"phase": "serializing"}]
    assert inner == [{"phase": "exporting", "total": 3, "completed": 2}, {"phase": "exporting", "total": 3}]



def test_pdf_table_cells_keep_native_technical_tokens_and_soft_wraps():
    from types import SimpleNamespace

    from foundation.pdf_native_fidelity import reconcile_table, reconcile_text

    cases = [
        ("android-cts-xxx- arm _ 64.zip", "android-cts-xxx\ufffe\r\narm_64.zip", "android-cts-xxx-arm_64.zip"),
        ("run cts-on- gsi-soc", "run cts-on\ufffe\r\ngsi-soc", "run cts-on-gsi-soc"),
        ("android-cts-xxx- arm _ 64.zip", "android-cts-xxx\x02arm_64.zip", "android-cts-xxx-arm_64.zip"),
        ("run cts-on- gsi-soc", "run cts-on\x02gsi-soc", "run cts-on-gsi-soc"),
        ("sub- license", "sub\x02license", "sub-license"),
        ("run retry -- retry 0", "run retry --\r\nretry 0", "run retry --retry 0"),
        ("run cts-on-gsi-soc -m module _ name - t case _ name",
         "run cts-on-gsi-soc -m module_name -\r\nt case_name", "run cts-on-gsi-soc -m module_name -t case_name"),
        ("向 Google 申请 android-partner-api@company.co m 账号并申请 RKP",
         "向 Google 申请 android-partner-api@company.co\r\nm 账号并申请 RKP",
         "向 Google 申请 android-partner-api@company.com 账号并申请 RKP"),
        ("「Keymaster 与 Optee（sub- license）」", "「Keymaster 与 Optee（sub\ufffe\r\nlicense）」",
         "「Keymaster 与 Optee（sub-license）」"),
    ]
    for current, native, expected in cases:
        assert reconcile_text(current, native) == expected
    # Preserve cells when a native extraction includes a neighbour or a different value.
    assert reconcile_text("Android 16", "Android 17") == "Android 16"
    assert reconcile_text("module_name", "module_name other") == "module_name"
    box = SimpleNamespace(l=0, r=100, t=10, b=30, coord_origin="TOPLEFT")
    cell = SimpleNamespace(text=cases[0][0], bbox=box)
    table = SimpleNamespace(data=SimpleNamespace(table_cells=[cell]))
    textpage = SimpleNamespace(get_text_bounded=lambda *coords: cases[0][1])
    reconcile_table(table, textpage, 100, 100)
    assert cell.text == cases[0][2]


def test_pdf_duplicate_text_picture_requires_matching_children():
    from types import SimpleNamespace

    from foundation.pdf_native_fidelity import _picture_children_match, reconcile_text

    picture = SimpleNamespace()
    child = SimpleNamespace(text="固件基础配置")
    document = SimpleNamespace(iterate_items=lambda **kw: [(picture, 0), (child, 1)])
    assert _picture_children_match(document, picture, "固件基础配置", "heading")
    assert not _picture_children_match(document, picture, "其他标题", "heading")
    child.text = "GtsExampleTestCases ├ com.example.Test#first └ com.example.Test#second"
    native = "GtsExampleTestCases\n├─ com.example.Test#first\n└─\ncom.example.Test#second"
    assert _picture_children_match(document, picture, native, "code")
    assert reconcile_text(native, native, code=True).splitlines()[-1] == "└─ com.example.Test#second"


@pytest.mark.parametrize("pages, timeout", [(40, 600), (41, 1800)])
def test_document_conversion_budget_follows_page_count(tmp_path, monkeypatch, pages, timeout):
    from foundation import document_parser

    calls = []

    def convert(path, *, timeout):
        calls.append(timeout)
        raise document_parser.PdfParseError("stop after selecting conversion budget")

    monkeypatch.setattr(document_parser, "_page_count", lambda path: pages)
    monkeypatch.setattr(document_parser, "_convert", convert)
    with pytest.raises(document_parser.PdfParseError, match="conversion budget"):
        document_parser.parse_pdf(tmp_path / "source.pdf")
    assert calls == [timeout]


def test_pdf_identifier_fallback_requires_unique_source_and_keeps_surrounding_text():
    from foundation.pdf_native_fidelity import _reconcile_identifiers

    current = '$(ANDROID _ PARTNER _ GMS _ HOME)/products'
    source = '-$(ANDROID_PARTNER_GMS_HOME)/products'
    assert _reconcile_identifiers(current, source) == '$(ANDROID_PARTNER_GMS_HOME)/products'
    assert _reconcile_identifiers(current, source + ' ANDROID_PARTNER_GMSHOME') == current
    assert _reconcile_identifiers(current + ' ' + current, source) == current + ' ' + current
    command = 'getprop ro.vendor.api_level\ngetprop ro.vendor.build_date'
    from foundation.pdf_native_fidelity import reconcile_text

    assert reconcile_text(command, command, code=True) == command

def test_pdf_bookmarks_preserve_author_hierarchy(tmp_path):
    from pypdf import PdfWriter

    from foundation.document_parser import _pdf_bookmarks

    path = tmp_path / "bookmarks.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=300)
    writer.add_blank_page(width=200, height=300)
    root = writer.add_outline_item("Chapter", 0)
    writer.add_outline_item("Subsection", 1, parent=root)
    writer.write(path)
    assert _pdf_bookmarks(path, 2) == [
        {"title": "Chapter", "level": 1, "page": 1},
        {"title": "Subsection", "level": 2, "page": 2},
    ]


def test_pdf_run_command_explicit_continuations_and_soft_wraps():
    from foundation.pdf_native_fidelity import reconcile_text, restore_code_lines

    current = "run gts \\ --module-arg Example:config-url:https://example.org/test-media.json \\ --module-arg Example:flag:true"
    source = "run gts \\\n--module-arg Example:config-url:https://example.org/test-\nmedia.json \\\n--module-arg Example:flag:true"
    expected = "run gts \\\n--module-arg Example:config-url:https://example.org/test-media.json \\\n--module-arg Example:flag:true"
    assert reconcile_text(current, source, code=True) == expected
    assert restore_code_lines(current).count("\\\n") == 2
    assert restore_code_lines(r"echo C:\path\file") == r"echo C:\path\file"


@pytest.mark.parametrize("sparse", [False, True])
def test_pdf_table_row_merge_requires_native_ruling_and_matching_cell_text(sparse):
    from dataclasses import dataclass, replace
    from types import SimpleNamespace

    from foundation.pdf_native_fidelity import reconcile_wrapped_rows

    @dataclass
    class Box:
        l: float  # noqa: E741 - Docling bounding box field
        b: float
        r: float
        t: float
        coord_origin: str = "BOTTOMLEFT"

        def model_copy(self, update):
            return replace(self, **update)

    @dataclass
    class Cell:
        text: str
        bbox: Box
        start_row_offset_idx: int
        end_row_offset_idx: int
        start_col_offset_idx: int = 0
        row_span: int = 1
        col_span: int = 1
        column_header: bool = False
        row_header: bool = False

        def model_copy(self, update):
            return replace(self, **update)

    cells = [
        Cell("命令", Box(10, 82, 45, 95), 0, 1, column_header=True),
        Cell("run cts-on-", Box(10, 52, 45, 65), 1, 2),
        Cell("gsi-soc", Box(10, 32, 45, 45), 2, 3),
        Cell("参数", Box(55, 82, 90, 95), 0, 1, start_col_offset_idx=1, column_header=True),
        Cell("unchanged", Box(55, 52, 90, 65), 1, 2, start_col_offset_idx=1),
    ]
    if not sparse:
        cells.append(Cell("", None, 2, 3, start_col_offset_idx=1))
    table = SimpleNamespace(data=SimpleNamespace(table_cells=cells, num_rows=3, num_cols=2))
    page = SimpleNamespace(get_text_bounded=lambda left, *_: "run cts-on-\ngsi-soc" if left < 50 else "unchanged")
    box = (10, 20, 90, 100)
    reconcile_wrapped_rows(table, page, 100, 100, [], box)
    assert table.data.num_rows == 3
    paths = [(10, y, 90, y + .5) for y in (20, 75, 99.5)]
    reconcile_wrapped_rows(table, page, 100, 100, paths, box)
    assert table.data.num_rows == 2
    assert table.data.table_cells[2].text == "run cts-on-gsi-soc"
    assert table.data.table_cells[2].end_row_offset_idx == 2
    assert table.data.table_cells[3].text == "unchanged"



def test_pdf_run_continuations_do_not_rewrite_quoted_or_escaped_arguments():
    from foundation.pdf_native_fidelity import restore_code_lines

    quoted = r'run gts --module-arg "Example:flag: \ --literal" \ --module-arg Example:flag:true'
    actual = restore_code_lines(quoted)
    assert r'"Example:flag: \ --literal"' in actual
    assert actual.count("\\\n") == 1
    escaped = r"run gts --module-arg Example:literal:\\ --module-arg Example:flag:true"
    assert restore_code_lines(escaped) == escaped
    explicit = "run gts \\\n--module-arg Example:flag:true"
    assert restore_code_lines(explicit) == explicit


def test_pdf_run_continuations_survive_an_unconfirmed_native_hyphen():
    from foundation.pdf_native_fidelity import reconcile_text

    current = "run cts -m Media \\ --module-arg Media:configurl:fixture"
    native = "run cts -m Media \\\r\n--module-arg Media:config\x02url:fixture"
    assert reconcile_text(current, native, code=True) == "run cts -m Media \\\n    --module-arg Media:configurl:fixture"
    assert reconcile_text(current, native.replace("run cts", "run gts"), code=True) == current

@pytest.mark.parametrize("suffix", [".txt", ".md", ".html", ".docx", ".zip", ".pdf"])
def test_all_formats_honor_document_cancellation_before_decode(tmp_path, suffix):
    from threading import Event

    from foundation.document_progress import DocumentDecodeCancelledError, document_cancellation

    cancelled = Event()
    cancelled.set()
    with document_cancellation(cancelled), pytest.raises(DocumentDecodeCancelledError):
        parse_file(str(tmp_path / ("cancelled" + suffix)))


def test_html_checks_cancellation_during_traversal(tmp_path, monkeypatch):
    from features.knowledge import parsers
    from foundation.document_progress import DocumentDecodeCancelledError

    path = tmp_path / "document.html"
    path.write_text("<html><body><p>first</p><p>second</p></body></html>", encoding="utf-8")
    checks = 0

    def cancel_during_traversal():
        nonlocal checks
        checks += 1
        if checks == 4:
            raise DocumentDecodeCancelledError

    monkeypatch.setattr(parsers, "check_document_cancelled", cancel_during_traversal)
    with pytest.raises(DocumentDecodeCancelledError):
        parse_file(str(path))
