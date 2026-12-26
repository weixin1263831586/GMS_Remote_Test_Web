"""Unit tests for the PDF native fidelity multi-stage pipeline."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from foundation.documents import pdf_native_fidelity as fidelity


def _box_model(bounds):
    return SimpleNamespace(
        **dict(zip(('l', 'b', 'r', 't'), bounds)),
        coord_origin='BOTTOMLEFT',
        to_bottom_left_origin=lambda _height: SimpleNamespace(
            model_copy=lambda *, update: SimpleNamespace(**update, coord_origin='BOTTOMLEFT')
        ),
        model_copy=lambda *, update: SimpleNamespace(**dict(zip(('l', 'b', 'r', 't'), bounds)), **update),
    )


def test_reconcile_boxed_code_binds_property_output_per_region(monkeypatch):
    """Ensure unresolved property_output check binds per box, never leaking across loop iterations."""

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    prop_region = (10, 100, 190, 180)
    prop_source = 'device:/ $ getprop | grep level\n[ro.board.first_api_level]: [34]\n[ro.vendor.api_level]: [34]'
    plain_region = (10, 10, 190, 60)
    plain_source = 'Plain prose without code structure\nsecond line'

    prop_item = _Item(
        text='unmatched_fragment_only',
        label='text',
        parent='body',
        children=[],
        content_layer='body',
        prov=[
            _Item(
                page_no=1,
                bbox=_box_model((12, 110, 188, 170)),
            )
        ],
    )
    doc = SimpleNamespace(
        iterate_items=lambda **kw: [(prop_item, 0)],
        delete_items=lambda **kw: None,
    )
    textpage = SimpleNamespace(
        get_text_bounded=lambda *b: prop_source if b == prop_region else (plain_source if b == plain_region else '')
    )

    # First box is valid-looking property output with unverified fragments, second is plain text.
    # Must still fail on first box and must NOT falsely raise for plain_region if prop_region comes after.
    with pytest.raises(fidelity.NativeCodeFidelityError, match='unverified fragments'):
        fidelity._reconcile_boxed_code(doc, 1, textpage, 200, 200, [plain_region, prop_region], [])

    # When only the plain region is checked, prop_region state must never leak into it.
    fidelity._reconcile_boxed_code(doc, 1, textpage, 200, 200, [plain_region], [])


def test_canonical_search_blocks_filters_unclean_and_preserves_page_attribution():
    clean_item = SimpleNamespace(
        label='code',
        text='ro.vendor.api_level = 35',
        prov=[SimpleNamespace(page_no=2)],
    )
    corrupt_item = SimpleNamespace(
        label='text',
        text='bad (cid:12) text',
        prov=[SimpleNamespace(page_no=2)],
    )
    doc = SimpleNamespace(iterate_items=lambda **_kw: [(clean_item, 0), (corrupt_item, 0)])
    blocks = fidelity.canonical_search_blocks(doc)
    assert blocks == [{'label': 'code', 'page_no': 2, 'text': 'ro.vendor.api_level = 35'}]


def test_reconcile_text_normalizes_curly_quotes_and_joins_cjk_wraps():
    current = '本文档按"现状"提供，瑞芯微（"本公司"）不对任何陈述、信息 和内容的准确性提供声明或保 证。'
    source = '本文档按“现状”提供，瑞芯微（“本公司”）不对任何陈述、信息\n和内容的准确性提供声明或保\n证。'
    repaired = fidelity.reconcile_text(current, source)
    assert repaired == '本文档按“现状”提供，瑞芯微（“本公司”）不对任何陈述、信息和内容的准确性提供声明或保证。'


def test_boxed_code_kind_supports_single_line_and_promptless_commands():
    assert fidelity._boxed_code_kind('lunch rk3566_rgo-user') == 'shell'
    assert fidelity._boxed_code_kind('source build/envsetup.sh\nmake -j8') == 'shell'
    assert fidelity._boxed_code_kind('device/rockchip/common/device.mk:\n+PRODUCT_PACKAGES += Foo') == 'diff'
    assert fidelity._boxed_code_kind('ifeq ($(TARGET_ARCH),arm64)\nPRODUCT_NAME := rk3588\nendif') == 'makefile'
    assert fidelity._boxed_code_kind('<permissions>\n  <feature name="android.hardware.wifi" />\n</permissions>') == 'xml'
    assert fidelity._boxed_code_kind('<details>\n<summary>展开</summary>\n</details>') is None
    assert fidelity._boxed_code_kind('Plain prose without code structure\nsecond line') is None


def test_postprocess_pdf_markdown_trims_overexpanded_links_and_cjk_spaces():
    from foundation.documents.parser import _postprocess_pdf_markdown

    raw = (
        '本文档不对信息 和内容的准确性提供保 证。\n\n'
        '[网址： www.rock-chips.com](http://www.rock-chips.com/)\n\n'
        '[客户服务邮箱： fae@rock-chips.com](mailto:fae@rock-chips.com)\n\n'
        '行内代码 `中文 空格 保留` 不应修改。\n\n'
        '```\n'
        'source build/envsetup.sh\n'
        'lunch rk3566_rgo-user\n'
        '```\n'
    )
    cleaned = _postprocess_pdf_markdown(raw)
    assert '信息和内容的准确性提供保证。' in cleaned
    assert '网址： [www.rock-chips.com](http://www.rock-chips.com/)' in cleaned
    assert '客户服务邮箱： [fae@rock-chips.com](mailto:fae@rock-chips.com)' in cleaned
    assert '`中文 空格 保留`' in cleaned
    assert '```shell\nsource build/envsetup.sh\nlunch rk3566_rgo-user\n```' in cleaned


def test_reconcile_page_headings_aligns_bookmarks_and_demotes_body_sized_false_headings(monkeypatch):
    replaced = []

    def _fake_demote(document, item, provenance, *, bold=True):
        replaced.append(item.text)

    monkeypatch.setattr(fidelity, '_demote_false_heading', _fake_demote)

    body_item = SimpleNamespace(
        label='text',
        text='文件标识：RK-YH-YF-237',
        children=[],
        prov=[SimpleNamespace(page_no=1, bbox=_box_model((40, 700, 200, 710)))],
    )
    real_h2 = SimpleNamespace(
        label='section_header',
        level=1,
        text='1. GMS 与认证协议',
        children=[],
        prov=[SimpleNamespace(page_no=1, bbox=_box_model((40, 640, 240, 658)))],
    )
    false_heading = SimpleNamespace(
        label='section_header',
        level=1,
        text='免责声明',
        children=[],
        prov=[SimpleNamespace(page_no=1, bbox=_box_model((40, 600, 120, 610)))],
    )
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(body_item, 0), (real_h2, 0), (false_heading, 0)],
    )
    ctx = fidelity._PageItemPipelineContext(
        number=1,
        width=595.0,
        height=842.0,
        textpage=None,
        images=[],
        paths=[],
        document=doc,
    )
    fidelity._reconcile_page_headings(
        ctx,
        {fidelity._heading_key('GMS 与认证协议'): 2},
        has_document_bookmarks=True,
    )
    assert real_h2.level == 2
    assert replaced == ['免责声明']


def test_inference_threads_scales_with_cpu_and_respects_env(monkeypatch):
    from foundation.documents import parser as document_parser

    monkeypatch.delenv('GMS_PDF_NUM_THREADS', raising=False)
    monkeypatch.setattr(document_parser.os, 'cpu_count', lambda: 16)
    assert document_parser._inference_threads() == 8
    monkeypatch.setattr(document_parser.os, 'cpu_count', lambda: 4)
    assert document_parser._inference_threads() == 4
    monkeypatch.setenv('GMS_PDF_NUM_THREADS', '12')
    assert document_parser._inference_threads() == 12
    monkeypatch.setenv('GMS_PDF_NUM_THREADS', '99')
    assert document_parser._inference_threads() == 16


def test_is_clean_digital_pdf_gates_images_broken_text_and_force_env(tmp_path, monkeypatch):
    import sys

    from foundation.documents import parser as document_parser

    pdf_file = tmp_path / 'sample.pdf'
    pdf_file.write_bytes(b'%PDF-1.4\n')

    class _FakeTextPage:
        def __init__(self, text):
            self._text = text

        def get_text_range(self):
            return self._text

        def close(self):
            pass

    class _FakePage:
        def __init__(self, text, has_image=False):
            self._text = text
            self._has_image = has_image

        def get_objects(self, filter=None):
            return [object()] if self._has_image else []

        def get_textpage(self):
            return _FakeTextPage(self._text)

        def close(self):
            pass

    class _FakePdfDoc:
        def __init__(self, pages):
            self._pages = pages

        def __len__(self):
            return len(self._pages)

        def __getitem__(self, idx):
            return self._pages[idx]

        def close(self):
            pass

    state = {'pages': [_FakePage('Clean digital text page 1'), _FakePage('Clean digital text page 2')]}
    fake_raw = SimpleNamespace(FPDF_PAGEOBJ_IMAGE=3)
    fake_pdfium = SimpleNamespace(PdfDocument=lambda _p: _FakePdfDoc(state['pages']), raw=fake_raw)
    monkeypatch.setitem(sys.modules, 'pypdfium2', fake_pdfium)
    monkeypatch.delenv('GMS_PDF_FORCE_OCR', raising=False)

    assert document_parser._is_clean_digital_pdf(pdf_file, 2) is True

    state['pages'] = [_FakePage('Clean page'), _FakePage('Page with image', has_image=True)]
    assert document_parser._is_clean_digital_pdf(pdf_file, 2) is False

    state['pages'] = [_FakePage('Clean page'), _FakePage('Broken (cid:12) text')]
    assert document_parser._is_clean_digital_pdf(pdf_file, 2) is False

    state['pages'] = [_FakePage('Clean page'), _FakePage('Clean page 2')]
    monkeypatch.setenv('GMS_PDF_FORCE_OCR', '1')
    assert document_parser._is_clean_digital_pdf(pdf_file, 2) is False


def test_parse_local_disables_ocr_and_pictures_for_clean_digital_pdf(tmp_path, monkeypatch):
    from foundation.documents import parser as document_parser

    pdf_file = tmp_path / 'digital.pdf'
    pdf_file.write_bytes(b'%PDF-1.4\n')
    calls = []

    class _FakeDoc:
        pages = {1: SimpleNamespace()}
        pictures = []

        def export_to_markdown(self, **_kw):
            return 'Clean digital markdown'

        def export_to_dict(self):
            return {}

    def _fake_convert(path, *, full_page=False, page_range=None, timeout=600, do_ocr=True, generate_picture_images=True):
        calls.append((do_ocr, generate_picture_images, full_page))
        return _FakeDoc()

    monkeypatch.setattr(document_parser, '_page_count', lambda _p: 1)
    monkeypatch.setattr(document_parser, '_is_clean_digital_pdf', lambda _p, _c: True)
    monkeypatch.setattr(document_parser, '_pdf_bookmarks', lambda _p, _c: [])
    monkeypatch.setattr(document_parser, '_convert', _fake_convert)
    monkeypatch.setattr(fidelity, 'reconcile_native_document', lambda *_a, **_kw: None)

    result = document_parser._parse_local(pdf_file, include_structure=True)
    assert calls == [(False, False, False)]
    assert 'Clean digital markdown' in result.markdown


def test_reconcile_page_headings_uses_doc_body_height_and_demotes_colon_leadins(monkeypatch):
    demoted = []

    def _fake_demote(document, item, provenance, *, bold=True):
        demoted.append((item.text, bold))

    monkeypatch.setattr(fidelity, '_demote_false_heading', _fake_demote)

    # Page has NO single-line body paragraphs (simulating a code/list-heavy page).
    colon_leadin = SimpleNamespace(
        label='section_header',
        level=1,
        text='（2）VtsHalHealthV2_1TargetTest 报错：',
        children=[],
        prov=[SimpleNamespace(page_no=12, bbox=_box_model((40, 620, 320, 636)))],
    )
    short_label = SimpleNamespace(
        label='section_header',
        level=1,
        text='产品版本',
        children=[],
        prov=[SimpleNamespace(page_no=12, bbox=_box_model((40, 580, 120, 590)))],
    )
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(colon_leadin, 0), (short_label, 0)],
    )
    ctx = fidelity._PageItemPipelineContext(
        number=12,
        width=595.0,
        height=842.0,
        textpage=None,
        images=[],
        paths=[],
        document=doc,
    )
    fidelity._reconcile_page_headings(
        ctx,
        {},
        has_document_bookmarks=True,
        doc_body_height=10.0,
    )
    assert demoted == [('（2）VtsHalHealthV2_1TargetTest 报错：', False), ('产品版本', True)]


def test_postprocess_pdf_markdown_shifts_headings_and_trims_wrapped_urls():
    from foundation.documents.parser import _postprocess_pdf_markdown

    raw = (
        '## 认证概览\n\n'
        '### GMS 与认证协议\n\n'
        '#### Android Go 认证\n\n'
        '[最新 mainline 包及 SDK 补丁下载地址：https://docs.partner.android.com/mainline/release/rel ease-notes]'
        '(https://docs.partner.android.com/mainline/release/release-notes)\n\n'
        '```shell\n'
        '## comment inside code must not shift\n'
        '```\n'
    )
    cleaned = _postprocess_pdf_markdown(raw, shift_headings=True)
    assert '\n# 认证概览\n' in f'\n{cleaned}'
    assert '\n## GMS 与认证协议\n' in cleaned
    assert '\n### Android Go 认证\n' in cleaned
    assert '## comment inside code must not shift' in cleaned
    assert (
        '最新 mainline 包及 SDK 补丁下载地址：'
        '[https://docs.partner.android.com/mainline/release/release-notes]'
        '(https://docs.partner.android.com/mainline/release/release-notes)'
    ) in cleaned


def test_reconcile_boxed_code_recovers_list_items_inside_rounded_diff_box(monkeypatch):
    """Recover a diff code box even when Docling turns +/- lines into ListItems inside a ListGroup."""
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    replaced = []
    deleted = []

    class _FakeCodeItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)
            self.code_language = 'text'

    fake_doc_module = SimpleNamespace(CodeItem=_FakeCodeItem, SectionHeaderItem=SimpleNamespace)
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    box = (78.0, 334.0, 518.0, 419.0)
    source = (
        '解决方法：Android_SDK/device/rockchip/common$ git diff\n'
        'overlay/frameworks/base/core/res/res/values/config.xml\n'
        '<resources>\n'
        '+ <!-- The name of the package that will hold the SMS role by default. -->\n'
        '+ <!-- Set it empty here -->\n'
        '+ <string name="config_defaultSms" translatable="false"></string>'
    )
    lead = _Item(
        text='解决方法：Android_SDK/device/rockchip/common$ git diff overlay/frameworks/base/core/res/res/values/config.xml <resources>',
        label='text',
        parent='body',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=68, bbox=_box_model((79.0, 380.0, 517.0, 421.0)))],  # 2pt top bleed on rounded box
    )
    list_group = _Item(
        label='list',
        parent='body',
        children=['li1', 'li2', 'li3'],
        content_layer='body',
        prov=[],
    )
    li1 = _Item(
        text='<!-- The name of the package that will hold the SMS role by default. -->',
        label='list_item',
        marker='+',
        parent='list_group',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=68, bbox=_box_model((79.0, 362.0, 517.0, 376.0)))],
    )
    li2 = _Item(
        text='<!-- Set it empty here -->',
        label='list_item',
        marker='+',
        parent='list_group',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=68, bbox=_box_model((79.0, 348.0, 517.0, 360.0)))],
    )
    li3 = _Item(
        text='<string name="config_defaultSms" translatable="false"></string>',
        label='list_item',
        marker='+',
        parent='list_group',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=68, bbox=_box_model((79.0, 332.0, 517.0, 346.0)))],  # 2pt bottom bleed
    )
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(lead, 0), (list_group, 0), (li1, 1), (li2, 1), (li3, 1)],
        replace_item=lambda *, new_item, old_item: replaced.append((old_item, new_item)),
        delete_items=lambda *, node_items: deleted.extend(node_items),
    )
    textpage = SimpleNamespace(get_text_bounded=lambda *b: source if b == box else '')

    fidelity._reconcile_boxed_code(doc, 68, textpage, 595.0, 841.9, [box], [])

    assert len(replaced) == 1
    assert replaced[0][0] is lead
    assert replaced[0][1].text == source
    assert deleted == [li1, li2, li3]


def test_reconcile_boxed_code_handles_fullwidth_punctuation_and_u0002_hyphen(monkeypatch):
    """Recover shaded code boxes when Docling folds fullwidth colons or PDFium emits U+0002 wrap hyphens."""
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    replaced = []
    deleted = []

    class _FakeCodeItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)
            self.code_language = 'text'

    fake_doc_module = SimpleNamespace(CodeItem=_FakeCodeItem, SectionHeaderItem=SimpleNamespace)
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    box = (74.9, 203.8, 521.1, 299.8)
    raw_source = (
        'CtsSecurityTestCases\n'
        'android.security.cts.CertificateTest#testNoRemovedCertificates\n'
        '报错信息：junit.framework.AssertionFailedError: Missing CA certificates\n'
        '解决方法：回退Google安全补丁 bulletin_2023_08_preview/.../0001-Drop-TrustCor\x02certificates.bulletin.patch'
    )
    n1 = _Item(
        text='CtsSecurityTestCases',
        label='section_header',
        parent='body',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=70, bbox=_box_model((78.0, 280.0, 220.0, 294.0)))],
    )
    n2 = _Item(
        text='android.security.cts.CertificateTest#testNoRemovedCertificates',
        label='text',
        parent='body',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=70, bbox=_box_model((78.0, 260.0, 480.0, 274.0)))],
    )
    n3 = _Item(
        text='报错信息: junit.framework.AssertionFailedError: Missing CA certificates',
        label='text',
        parent='body',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=70, bbox=_box_model((78.0, 240.0, 490.0, 254.0)))],
    )
    n4 = _Item(
        text='解决方法: 回退Google安全补丁 bulletin_2023_08_preview/.../0001-Drop-TrustCor- certificates.bulletin.patch',
        label='text',
        parent='body',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=70, bbox=_box_model((78.0, 210.0, 515.0, 236.0)))],
    )
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(n1, 0), (n2, 0), (n3, 0), (n4, 0)],
        replace_item=lambda *, new_item, old_item: replaced.append((old_item, new_item)),
        delete_items=lambda *, node_items: deleted.extend(node_items),
    )
    textpage = SimpleNamespace(get_text_bounded=lambda *b: raw_source if b == box else '')

    fidelity._reconcile_boxed_code(doc, 70, textpage, 595.0, 841.9, [box], [])

    assert len(replaced) == 1
    assert replaced[0][0] is n1
    assert '\x02' not in replaced[0][1].text
    assert '0001-Drop-TrustCor-certificates.bulletin.patch' in replaced[0][1].text
    assert deleted == [n2, n3, n4]


def test_boxed_code_kind_covers_vts_logs_android_cmds_and_skips_table_cells():
    assert fidelity._boxed_code_kind('VtsHalHealthV2_1TargetTest\nPerInstance/HealthHidlTest#getHealthInfo_2_1/0_default') == 'text'
    assert fidelity._boxed_code_kind('CtsMediaDecoderTestCases\nandroid.media.decoder.cts.VideoDecoderPerfTest#testPerf[0(c2.rk.avc)]') == 'text'
    assert fidelity._boxed_code_kind('检查dts中是否有添加wdt\nAndroid_SDK/kernel-6.1$ git diff rk3576.dtsi\n+ status = "okay";') == 'diff'
    assert fidelity._boxed_code_kind('pm list features | grep android.software.device_id_attestation') == 'shell'
    assert fidelity._boxed_code_kind('报错信息：java.lang.OutOfMemoryError: Java heap space') == 'text'
    assert fidelity._boxed_code_kind('[ro.product.brand]: [rockchip]\n[ro.product.device]: [rk3588_t]') == 'text'
    assert fidelity._boxed_code_kind('vendor/rockchip/common/modular_kernel/5.10\n├── user/incrementalfs.ko\n└── userdebug/incrementalfs.ko') == 'text'
    assert fidelity._boxed_code_kind('vendor/partner_modules') is None
    assert fidelity._boxed_code_kind('说明') is None
    assert fidelity._boxed_code_kind('📖GRF 配置说明：Android 14+ 版本的 GRF 功能配置方法。') is None
    assert fidelity._boxed_code_kind('资质确认 → 硬件确认 → 获取谷歌包 → 申请密钥') == 'text'
    assert fidelity._boxed_code_kind('Module Size Used by\nbcmdhd 1150976 0\nincrementalfs 77824 0') == 'text'
    assert fidelity._boxed_code_kind('✅长度：1-32字符\n✅字符：ASCII\n❌禁止：空行') == 'text'


def test_rescue_false_page_headers_promotes_unique_top_content_and_keeps_running_headers(monkeypatch):
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    class _FakeTextItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_doc_module = SimpleNamespace(
        ContentLayer=SimpleNamespace(BODY='body', FURNITURE='furniture'),
        DocItemLabel=SimpleNamespace(TEXT='text'),
        TextItem=_FakeTextItem,
    )
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    running = _Item(
        label='page_header',
        text='Rockchip Android GMS Guide',
        children=[],
        content_layer='furniture',
        prov=[_Item(page_no=21, bbox=_box_model((40, 800, 260, 815)))],
    )
    unique_body = _Item(
        label='page_header',
        text='开启 A/B 时，uboot 中也要一起打开 A/B 的配置，例如 RK3566/RK3568：',
        children=[],
        content_layer='furniture',
        prov=[_Item(page_no=21, bbox=_box_model((40, 760, 480, 775)))],
    )
    replaced = []
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(running, 0), (unique_body, 0)],
        replace_item=lambda *, new_item, old_item: replaced.append((old_item, new_item)),
    )
    ctx = fidelity._PageItemPipelineContext(
        number=21, width=595.0, height=842.0, textpage=None, images=[], paths=[], document=doc
    )
    repeated = {fidelity._header_repeat_key('Rockchip Android GMS Guide')}
    fidelity._rescue_false_page_headers(ctx, repeated, [])

    assert len(replaced) == 1
    assert replaced[0][0] is unique_body
    assert replaced[0][1].content_layer == 'body'
    assert replaced[0][1].label == 'text'


def test_reconcile_boxed_code_allows_inline_hyperlink_and_restores_flattened_multiline_code(monkeypatch):
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    class _FakeCodeItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)
            self.code_language = 'text'

    fake_doc_module = SimpleNamespace(CodeItem=_FakeCodeItem, SectionHeaderItem=SimpleNamespace)
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    # Case 1: git diff box with inline Gerrit URL hyperlink (p. 75 pattern)
    diff_box = (70.0, 500.0, 520.0, 650.0)
    diff_source = (
        '解决方法：参考 https://android-review.googlesource.com/c/platform/frameworks/base/+/1261388\n'
        'Android_SDK/frameworks/base$ git diff data/etc/privapp-permissions-platform.xml\n'
        '+ <permission name="android.permission.MODIFY_AUDIO_SETTINGS_PRIVILEGED"/>'
    )
    d1 = _Item(
        text='解决方法：参考 https://android-review.googlesource.com/c/platform/frameworks/base/+/1261388',
        label='text',
        hyperlink='https://android-review.googlesource.com/c/platform/frameworks/base/+/1261388',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=75, bbox=_box_model((74.0, 620.0, 510.0, 645.0)))],
    )
    d2 = _Item(
        text='Android_SDK/frameworks/base$ git diff data/etc/privapp-permissions-platform.xml',
        label='text',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=75, bbox=_box_model((74.0, 580.0, 510.0, 610.0)))],
    )
    d3 = _Item(
        text='+ <permission name="android.permission.MODIFY_AUDIO_SETTINGS_PRIVILEGED"/>',
        label='list_item',
        marker='+',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=75, bbox=_box_model((74.0, 510.0, 510.0, 560.0)))],
    )
    replaced = []
    deleted = []
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(d1, 0), (d2, 0), (d3, 0)],
        replace_item=lambda *, new_item, old_item: replaced.append((old_item, new_item)),
        delete_items=lambda *, node_items: deleted.extend(node_items),
    )
    textpage = SimpleNamespace(get_text_bounded=lambda *b: diff_source if b == diff_box else '')
    fidelity._reconcile_boxed_code(doc, 75, textpage, 595.0, 842.0, [diff_box], [])
    assert len(replaced) == 1
    assert replaced[0][1].text == diff_source
    assert deleted == [d2, d3]

    # Case 2: flattened single-line CodeItem with dropped wrap hyphen & underscore spaces (p. 72 pattern)
    dts_box = (70.0, 200.0, 520.0, 380.0)
    dts_source = 'disp_timings0: display-timings {\n    native-mode = <&dsi_timing0>;\n    vback-porch = <40>;\n};'
    flat_item = _Item(
        text='disp_ timings0: display-timings { native-mode = <&dsi _ timing0>; vbackporch = <40>; };',
        label='code',
        code_language='text',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=72, bbox=_box_model((74.0, 210.0, 515.0, 370.0)))],
    )
    doc2 = SimpleNamespace(iterate_items=lambda **_kw: [(flat_item, 0)], delete_items=lambda **_kw: None)
    textpage2 = SimpleNamespace(get_text_bounded=lambda *b: dts_source if b == dts_box else '')
    fidelity._reconcile_boxed_code(doc2, 72, textpage2, 595.0, 842.0, [dts_box], [])
    assert flat_item.text == dts_source


def test_merge_split_paragraphs_repairs_intra_sentence_and_intra_identifier_splits(monkeypatch):
    import sys

    class _BBox(SimpleNamespace):
        def to_bottom_left_origin(self, _h):
            return self

        @classmethod
        def enclosing_bbox(cls, boxes):
            return cls(
                l=min(b.l for b in boxes),
                b=min(b.b for b in boxes),
                r=max(b.r for b in boxes),
                t=max(b.t for b in boxes),
                coord_origin='BOTTOMLEFT',
            )

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    class _FakeTextItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_doc_module = SimpleNamespace(DocItemLabel=SimpleNamespace(TEXT='text'), TextItem=_FakeTextItem)
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    # Screenshot 2 (p. 78): same-line split at "_" + false list_item + wrapped continuation line
    a = _Item(
        label='section_header',
        text='（13）testZeroTouch_',
        orig='（13）testZeroTouch_',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=78, bbox=_BBox(l=75.0, b=500.0, r=195.0, t=512.0, coord_origin='BOTTOMLEFT'))],
    )
    b = _Item(
        label='list_item',
        text='zeroTouchWrapperLaunched 报错：开机向导时需要连接 VPN-Wi-Fi，不要',
        orig='zeroTouchWrapperLaunched 报错：开机向导时需要连接 VPN-Wi-Fi，不要',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=78, bbox=_BBox(l=196.0, b=500.0, r=515.0, t=512.0, coord_origin='BOTTOMLEFT'))],
    )
    c = _Item(
        label='text',
        text='登录 Google 账号（务必确保机器烧 Attestation key）：',
        orig='登录 Google 账号（务必确保机器烧 Attestation key）：',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=78, bbox=_BBox(l=75.0, b=484.0, r=320.0, t=496.0, coord_origin='BOTTOMLEFT'))],
    )
    # Screenshot 1 (p. 77): wrapped identifier continuation line
    d = _Item(
        label='text',
        text='（10）testPreloadedAppsTargetSdkVersion 报错：根据报错信息修改应用',
        orig='（10）testPreloadedAppsTargetSdkVersion 报错：根据报错信息修改应用',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=78, bbox=_BBox(l=75.0, b=300.0, r=510.0, t=312.0, coord_origin='BOTTOMLEFT'))],
    )
    e = _Item(
        label='text',
        text='android:targetSdkVersion：',
        orig='android:targetSdkVersion：',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=78, bbox=_BBox(l=75.0, b=284.0, r=210.0, t=296.0, coord_origin='BOTTOMLEFT'))],
    )
    live = [a, b, c, d, e]

    def _replace(*, new_item, old_item):
        idx = live.index(old_item)
        live[idx] = new_item

    def _delete(*, node_items):
        for n in node_items:
            live.remove(n)

    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(it, 0) for it in list(live)],
        replace_item=_replace,
        delete_items=_delete,
    )
    ctx = fidelity._PageItemPipelineContext(
        number=78, width=595.0, height=842.0, textpage=None, images=[], paths=[], document=doc
    )
    fidelity._merge_split_paragraphs(ctx, 11.0, {})

    assert len(live) == 2
    assert live[0].label == 'text'
    assert live[0].text == '（13）testZeroTouch_zeroTouchWrapperLaunched 报错：开机向导时需要连接 VPN-Wi-Fi，不要登录 Google 账号（务必确保机器烧 Attestation key）：'
    assert live[1].text == '（10）testPreloadedAppsTargetSdkVersion 报错：根据报错信息修改应用 android:targetSdkVersion：'


def test_postprocess_pdf_markdown_repairs_split_links_table_urls_underscores_entities_and_noise():
    from foundation.documents.parser import _postprocess_pdf_markdown

    raw = (
        'https://[support.google.com/androidpartners_gms/answer/9027630?hl=en](https://support.google.com/androidpartners_gms/answer/9027630?hl=en)\n\n'
        '| GTSV | https://docs.partner.android.com/gms/testing/gts/gts-verifi er?hl=en#download | |\n\n'
        '编译：lunch rk3326 _ rgo-user，脚本 Android15 _ SDK/vendor/gms _ tools/merge _ unity.sh\n\n'
        'Languages &amp; input，文件 CN&amp;EN.pdf，行内代码 `keep _ spaces &amp; raw`\n\n'
        '单测命令格式为 run &lt;套件&gt; -m module_name -t case_name。\n\n'
        '<!-- 🖼️❌ Image not available. Please use `PdfPipelineOptions(generate_picture_images=True)` -->\n\n'
        '\ufe0f\n\n'
        '⚠ 注意事项\n'
    )
    cleaned = _postprocess_pdf_markdown(raw)
    assert '[https://support.google.com/androidpartners_gms/answer/9027630?hl=en](https://support.google.com/androidpartners_gms/answer/9027630?hl=en)' in cleaned
    assert 'https://[support.google.com' not in cleaned
    assert '| GTSV | https://docs.partner.android.com/gms/testing/gts/gts-verifier?hl=en#download | |' in cleaned
    assert 'lunch rk3326_rgo-user' in cleaned
    assert 'Android15_SDK/vendor/gms_tools/merge_unity.sh' in cleaned
    assert 'Languages & input，文件 CN&EN.pdf' in cleaned
    assert '单测命令格式为 run `<套件>` -m module_name -t case_name。' in cleaned
    assert '&lt;' not in cleaned
    assert '`keep _ spaces &amp; raw`' in cleaned
    assert 'Image not available' not in cleaned
    assert '\n\ufe0f\n' not in cleaned
    assert '⚠ 注意事项' in cleaned


def test_rescue_false_page_headers_includes_furniture_layer_in_iterate_items(monkeypatch):
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    class _FakeTextItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_doc_module = SimpleNamespace(
        ContentLayer=SimpleNamespace(BODY='body', FURNITURE='furniture'),
        DocItemLabel=SimpleNamespace(TEXT='text'),
        TextItem=_FakeTextItem,
    )
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    top_body = _Item(
        label='page_header',
        text='开启 A/B 时，uboot 中也要一起打开 A/B 的配置，例如 RK3566/RK3568：',
        children=[],
        content_layer='furniture',
        parent=_Item(cref='#/body'),
        prov=[_Item(page_no=21, bbox=_box_model((40, 760, 480, 775)))],
    )
    replaced = []

    def _iterate_items(*, included_content_layers=None, **_kw):
        layers = included_content_layers or {'body'}
        return [(top_body, 0)] if top_body.content_layer in layers else []

    doc = SimpleNamespace(
        iterate_items=_iterate_items,
        replace_item=lambda *, new_item, old_item: replaced.append((old_item, new_item)),
    )
    ctx = fidelity._PageItemPipelineContext(
        number=21, width=595.0, height=842.0, textpage=None, images=[], paths=[], document=doc
    )
    fidelity._rescue_false_page_headers(ctx, set(), [])

    assert len(replaced) == 1
    assert replaced[0][0] is top_body
    assert replaced[0][1].content_layer == 'body'
    assert replaced[0][1].label == 'text'


def test_demote_false_code_blocks_demotes_cjk_formula_with_assignment(monkeypatch):
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    class _FakeTextItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_doc_module = SimpleNamespace(
        DocItemLabel=SimpleNamespace(TEXT='text'),
        TextItem=_FakeTextItem,
    )
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    formula = _Item(
        label='code',
        text='帧率计算公式：clock-frequency / (hactive + hback-porch + hfront-porch + hsync-len)\nclock-frequency = <162000000> ：',
        children=[],
        content_layer='body',
        prov=[_Item(page_no=71, bbox=_box_model((75, 400, 515, 440)))],
    )
    replaced = []
    doc = SimpleNamespace(
        iterate_items=lambda **_kw: [(formula, 0)],
        replace_item=lambda *, new_item, old_item: replaced.append((old_item, new_item)),
    )
    ctx = fidelity._PageItemPipelineContext(
        number=71, width=595.0, height=842.0, textpage=None, images=[], paths=[], document=doc
    )
    fidelity._demote_false_code_blocks(ctx)

    assert len(replaced) == 1
    assert replaced[0][0] is formula
    assert replaced[0][1].label == 'text'


def test_should_merge_split_fragments_handles_section_header_numbered_error_with_wider_gap():
    assert fidelity._should_merge_split_fragments(
        '（10）testPreloadedAppsTargetSdkVersion 报错：根据报错信息修改应用',
        'android:targetSdkVersion：',
        (75.0, 300.0, 510.0, 312.0),
        (75.0, 268.0, 210.0, 280.0),  # 20pt vertical gap
        11.0,
        left_label='section_header',
        right_label='text',
    )


def test_restore_boxed_lines_preserves_indentation_despite_outlier_space_width():
    # Line 1 has an outlier wide space (12pt), lines 2-3 have normal 5pt spaces and 20pt indent
    def _mk_line(text, x0, y, ch_w=5.0, sp_w=5.0):
        out = []
        x = x0
        for ch in text:
            w = sp_w if ch == ' ' else ch_w
            out.append((ch, x, y, x + w, w))
            x += w
        return out

    glyph_lines = [
        _mk_line('disp_timings0: display-timings {', 80.0, 500.0, ch_w=5.0, sp_w=12.0),
        _mk_line('native-mode = <&dsi_timing0>;', 100.0, 486.0, ch_w=5.0, sp_w=5.0),
        _mk_line('hactive = <1200>;', 120.0, 472.0, ch_w=5.0, sp_w=5.0),
        _mk_line('};', 80.0, 458.0, ch_w=5.0, sp_w=5.0),
    ]
    source = (
        'disp_timings0: display-timings {\n'
        'native-mode = <&dsi_timing0>;\n'
        'hactive = <1200>;\n'
        '};'
    )
    restored = fidelity._restore_boxed_lines(source, (70.0, 450.0, 520.0, 515.0), glyph_lines)
    lines = restored.splitlines()
    assert lines[0] == 'disp_timings0: display-timings {'
    assert lines[1].startswith('    native-mode')
    assert lines[2].startswith('        hactive')
    assert lines[3] == '};'


def test_single_code_box_corroborated_accepts_column_fragmented_lsmod_output():
    source = '$ adb shell lsmod\nModule Size Used by\nbcmdhd 1150976 0\nincrementalfs 77824 0'
    scrambled = '$ adb shell lsmod\nModule\nbcmdhd Size Used by\n1150976 0\nincrementalfs 77824 0'
    assert fidelity._single_code_box_corroborated(source, scrambled) is True


def test_repair_interleaved_path_split_untangles_p13_list_interleave():
    left = SimpleNamespace(
        text='大部分平台：请参考 RKDocs/android/Rockchip_RK3572 平台：提供完整 SDK，不需要组合编译',
        orig='',
    )
    right = SimpleNamespace(
        text='Developer_Guide_Android16_SSI_SDK_CN.pdf',
        orig='',
    )
    assert fidelity._repair_interleaved_path_split(left, right) is True
    assert left.text == '大部分平台：请参考 RKDocs/android/Rockchip_Developer_Guide_Android16_SSI_SDK_CN.pdf'
    assert right.text == 'RK3572 平台：提供完整 SDK，不需要组合编译'


def test_merge_split_fragments_handles_torn_underscore_and_path_and_wildcard_escaping():
    from foundation.documents.parser import _postprocess_pdf_markdown

    assert fidelity._should_merge_split_fragments(
        '（7）Enabled 和 vts_virtual_ab_test 报错：需要启用虚拟 A/B 和压缩虚拟 A/B，保证属性 ro.virtual_',
        'ab.userspace.snapshots.enabled=true （见「AVB（Android Verified Boot）与 A/B 升级」）：',
        (75.0, 300.0, 510.0, 312.0),
        (75.0, 265.0, 480.0, 277.0),  # 23pt vertical gap
        11.0,
        left_label='text',
        right_label='text',
    )
    assert fidelity._should_merge_split_fragments(
        '📖Android 14～17 SDK 的签名与注册操作优先参考随附 SDK 文档',
        'RKDocs/android/Rockchip_Developer_Guide_Android14_CN.pdf',
        (75.0, 300.0, 510.0, 312.0),
        (75.0, 284.0, 420.0, 296.0),
        11.0,
        left_label='list_item',
        right_label='text',
    )
    cleaned = _postprocess_pdf_markdown(
        '## 5. 修改系统 ro.product.*** 属性\n\n**保留粗体** 登录 ****@*** .corp-partner.google.com `keep *** raw`\n'
    )
    assert r'ro.product.\*\*\* 属性' in cleaned
    assert '**保留粗体**' in cleaned
    assert r'\*\*\*\*@\*\*\*' in cleaned
    assert '`keep *** raw`' in cleaned


def test_rescue_false_page_footer_promotes_unique_body_line_after_last_body_item(monkeypatch):
    import sys

    class _Item(SimpleNamespace):
        def model_copy(self, *, update):
            return type(self)(**(vars(self) | update))

    class _FakeTextItem:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    fake_doc_module = SimpleNamespace(
        ContentLayer=SimpleNamespace(BODY='body', FURNITURE='furniture'),
        DocItemLabel=SimpleNamespace(TEXT='text'),
        TextItem=_FakeTextItem,
    )
    monkeypatch.setitem(sys.modules, 'docling_core', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', fake_doc_module)

    body_item = _Item(
        label='text',
        text='上一行正文内容',
        orig='上一行正文内容',
        prov=[_Item(page_no=10, bbox=_box_model((72, 200, 500, 214)))],
        children=[],
        content_layer='body',
        parent=_Item(cref='#/body'),
    )
    false_footer = _Item(
        label='page_footer',
        text='配置相关选项的方法如下：',
        orig='配置相关选项的方法如下：',
        prov=[_Item(page_no=10, bbox=_box_model((72, 80, 500, 94)))],
        children=[],
        content_layer='furniture',
        parent=_Item(cref='#/furniture'),
    )
    repeated_footer = _Item(
        label='page_footer',
        text='Company Confidential Documentation',
        orig='Company Confidential Documentation',
        prov=[_Item(page_no=10, bbox=_box_model((72, 30, 500, 42)))],
        children=[],
        content_layer='furniture',
        parent=_Item(cref='#/furniture'),
    )
    page_num_footer = _Item(
        label='page_footer',
        text='- 10 -',
        orig='- 10 -',
        prov=[_Item(page_no=10, bbox=_box_model((72, 18, 500, 28)))],
        children=[],
        content_layer='furniture',
        parent=_Item(cref='#/furniture'),
    )
    events = []

    class _FakeDoc:
        def iterate_items(self, *, included_content_layers=None, page_no=None, traverse_pictures=False):
            if included_content_layers is not None:
                return [(body_item, 1), (false_footer, 1), (repeated_footer, 1), (page_num_footer, 1)]
            return [(body_item, 1)]

        def insert_item_after_sibling(self, *, new_item, sibling):
            events.append(('after', sibling.text, new_item.text, new_item.content_layer))

        def delete_items(self, *, node_items):
            events.append(('delete', [n.text for n in node_items]))

        def replace_item(self, *, new_item, old_item):
            events.append(('replace', old_item.text, new_item.text))

    ctx = fidelity._PageItemPipelineContext(
        number=10, width=595.0, height=842.0, textpage=None, images=[], paths=[], document=_FakeDoc()
    )
    fidelity._rescue_false_page_headers(
        ctx,
        repeated_header_keys=set(),
        code_boxes=[],
        repeated_footer_keys={fidelity._header_repeat_key('Company Confidential Documentation')},
    )
    assert events == [
        ('after', '上一行正文内容', '配置相关选项的方法如下：', 'body'),
        ('delete', ['配置相关选项的方法如下：']),
    ]


def test_boxed_code_kind_recognizes_english_error_messages_and_symbol_checklists():
    assert (
        fidelity._boxed_code_kind(
            'Test failed due to failed service account authentication, please ensure service account key is installed and try again.'
        )
        == 'text'
    )
    assert fidelity._boxed_code_kind('fatal: not a git repository (or any of the parent directories): .git') == 'text'
    assert fidelity._boxed_code_kind('Permission denied while opening /dev/ttyUSB0') == 'text'
    assert (
        fidelity._boxed_code_kind('✓ Length: 1-32 chars\n✓ Charset: ASCII only\n✗ Forbidden: empty lines')
        == 'text'
    )


def test_stitch_cross_page_code_fences_merges_only_proven_continuations():
    from foundation.documents.parser import _stitch_cross_page_code_fences

    split_brace = (
        '## PDF 第 62 页\n\n'
        '```text\n'
        'disp_timings0: display-timings {\n'
        '    hactive = <1200>;\n'
        '```\n\n'
        '## PDF 第 63 页\n\n'
        '```text\n'
        '    vactive = <1920>;\n'
        '};\n'
        '```'
    )
    stitched = _stitch_cross_page_code_fences(split_brace)
    assert 'disp_timings0: display-timings {\n    hactive = <1200>;\n    vactive = <1920>;\n};' in stitched
    assert stitched.endswith('```\n\n## PDF 第 63 页')

    unrelated = (
        '## PDF 第 10 页\n\n'
        '```shell\n'
        '$ echo hello\n'
        '```\n\n'
        '## PDF 第 11 页\n\n'
        '```shell\n'
        '$ echo world\n'
        '```'
    )
    assert _stitch_cross_page_code_fences(unrelated) == unrelated


def test_collect_boxed_region_candidates_allows_same_page_multi_prov_and_tiny_inline_icons():
    box = (74.0, 530.0, 521.0, 598.0)

    def _prov(page_no, b):
        return SimpleNamespace(page_no=page_no, bbox=_box_model(b))

    cmd = SimpleNamespace(
        label='code',
        text='$ adb shell lsmod',
        children=[],
        prov=[_prov(87, (84.8, 580.3, 154.8, 588.8))],
        hyperlink=None,
    )
    split_row = SimpleNamespace(
        label='text',
        text='bcmdhd Size Used by',
        children=[],
        prov=[
            _prov(87, (85.1, 553.6, 117.7, 560.7)),
            _prov(87, (125.0, 553.6, 175.0, 560.7)),
        ],
        hyperlink=None,
    )
    tiny_emoji = SimpleNamespace(
        label='picture',
        text=None,
        children=[],
        prov=[_prov(87, (85.0, 565.0, 95.3, 575.0))],
        hyperlink=None,
    )
    doc = SimpleNamespace(
        iterate_items=lambda **_: [(cmd, 0), (tiny_emoji, 1), (split_row, 1)]
    )
    selected, ambiguous = fidelity._collect_boxed_region_candidates(
        doc, 87, box, 595.0, 842.0, is_property_output=False, source='$ adb shell lsmod\nbcmdhd Size Used by'
    )
    assert ambiguous is False
    assert [item.text for _, item in selected] == ['$ adb shell lsmod', 'bcmdhd Size Used by']


def test_merge_split_fragments_handles_overlapping_torn_identifier_bbox():
    assert fidelity._should_merge_split_fragments(
        '（7）Enabled 和 vts_virtual_ab_test 报错：需要启用虚拟 A/B 和压缩虚拟 A/B，保证属性 ro.virtual_',
        'ab.userspace.snapshots.enabled=true （见「AVB（Android Verified Boot）与 A/B 升级」）：',
        (77.6, 68.7, 472.3, 94.1),
        (119.3, 67.9, 512.5, 78.3),  # vertical_gap = -9.6pt
        11.0,
        left_label='text',
        right_label='text',
    )


def test_split_merged_columns_by_vertical_rules():
    def _cell(r, c, text, box):
        class _C(SimpleNamespace):
            def model_copy(self, *, update=None):
                data = dict(self.__dict__)
                if update:
                    data.update(update)
                return _C(**data)

        def _mk_bbox(b):
            ns = SimpleNamespace(
                l=b[0],
                b=b[1],
                r=b[2],
                t=b[3],
                coord_origin='BOTTOMLEFT',
            )
            ns.model_copy = lambda *, update=None: SimpleNamespace(**{**ns.__dict__, **(update or {})})
            return ns

        return _C(
            start_row_offset_idx=r,
            end_row_offset_idx=r + 1,
            start_col_offset_idx=c,
            end_col_offset_idx=c + 1,
            row_span=1,
            col_span=1,
            column_header=(r == 0),
            row_header=False,
            text=text,
            bbox=_mk_bbox(box),
        )

    table = SimpleNamespace(
        data=SimpleNamespace(
            num_rows=3,
            num_cols=2,
            table_cells=[
                _cell(0, 0, '序号事项', (75.0, 745.0, 358.0, 786.0)),
                _cell(0, 1, '详见', (359.0, 745.0, 521.0, 786.0)),
                _cell(1, 0, '1 申请许可', (75.0, 704.0, 358.0, 744.0)),
                _cell(1, 1, '第 1 节', (359.0, 704.0, 521.0, 744.0)),
                _cell(2, 0, '2 申请密钥', (75.0, 663.0, 358.0, 703.0)),
                _cell(2, 1, '第 2 节', (359.0, 663.0, 521.0, 703.0)),
            ],
        )
    )
    paths = [
        (74.5, 663.0, 75.0, 786.0),
        (111.3, 663.0, 111.8, 786.0),
        (358.0, 663.0, 358.5, 786.0),
        (520.8, 663.0, 521.3, 786.0),
    ]

    class _FakeTextPage:
        def get_text_bounded(self, left, bottom, right, top):
            if top > 760:
                return '序\n号' if right < 115 else ('事项' if left > 105 else '序号事项')
            if top > 720:
                return '1' if right < 115 else ('申请许可' if left > 105 else '1 申请许可')
            return '2' if right < 115 else ('申请密钥' if left > 105 else '2 申请密钥')

    fidelity.split_merged_columns(table, _FakeTextPage(), 595.0, 842.0, paths, (74.5, 663.0, 521.3, 786.0))
    assert table.data.num_cols == 3
    by_rc = {(c.start_row_offset_idx, c.start_col_offset_idx): c.text for c in table.data.table_cells}
    assert by_rc[(0, 0)] == '序号'
    assert by_rc[(0, 1)] == '事项'
    assert by_rc[(0, 2)] == '详见'
    assert by_rc[(1, 0)] == '1'
    assert by_rc[(1, 1)] == '申请许可'
    assert by_rc[(2, 0)] == '2'
    assert by_rc[(2, 1)] == '申请密钥'


def test_reconcile_table_repairs_row_column_order_by_visual_x():
    def _cell(r, c, text, box):
        return SimpleNamespace(
            start_row_offset_idx=r,
            end_row_offset_idx=r + 1,
            start_col_offset_idx=c,
            end_col_offset_idx=c + 1,
            row_span=1,
            col_span=1,
            text=text,
            bbox=_box_model(box),
        )

    table = SimpleNamespace(
        data=SimpleNamespace(
            num_rows=2,
            num_cols=3,
            table_cells=[
                _cell(0, 0, '方法', (75.0, 700.0, 150.0, 720.0)),
                _cell(0, 1, '操作', (160.0, 700.0, 320.0, 720.0)),
                _cell(0, 2, '标识', (330.0, 700.0, 510.0, 720.0)),
                # Scrambled col indices relative to visual X order:
                _cell(1, 0, '开机查看 logcat', (160.0, 670.0, 320.0, 690.0)),
                _cell(1, 1, 'Provision keybox:yes', (330.0, 670.0, 510.0, 690.0)),
                _cell(1, 2, '串口查看', (75.0, 670.0, 150.0, 690.0)),
            ],
        )
    )

    class _EchoTP:
        def get_text_bounded(self, left, bottom, right, top):
            for c in table.data.table_cells:
                if abs(c.bbox.l - left) < 1 and abs(c.bbox.b - bottom) < 1:
                    return c.text
            return ''

    fidelity.reconcile_table(table, _EchoTP(), 595.0, 842.0)
    row1 = sorted(
        (c.start_col_offset_idx, c.text) for c in table.data.table_cells if c.start_row_offset_idx == 1
    )
    assert row1 == [(0, '串口查看'), (1, '开机查看 logcat'), (2, 'Provision keybox:yes')]


def test_reconcile_table_guards_clipping_and_recovers_undersized_band_cell():
    def _cell(r, c, text, box):
        return SimpleNamespace(
            start_row_offset_idx=r,
            end_row_offset_idx=r + 1,
            start_col_offset_idx=c,
            end_col_offset_idx=c + 1,
            row_span=1,
            col_span=1,
            text=text,
            bbox=_box_model(box),
        )

    full_text = '检查 AVB 密钥是否为 Google 测试密钥，确认后生成 OEM 密钥'
    truncated_text = '否为 Google 测试密钥，确认后生成 OEM 密钥'
    table = SimpleNamespace(
        data=SimpleNamespace(
            num_rows=2,
            num_cols=2,
            table_cells=[
                _cell(0, 0, '命令', (75.0, 215.0, 185.0, 237.0)),
                _cell(0, 1, '用途', (190.0, 215.0, 520.0, 237.0)),
                _cell(1, 0, 'rksignature_vbmeta', (75.0, 165.0, 185.0, 185.0)),
                # Under-sized bbox missing top line inside band [141, 213]:
                _cell(1, 1, truncated_text, (190.0, 145.0, 520.0, 190.0)),
            ],
        )
    )
    paths = [
        (74.5, 238.0, 521.5, 238.5),
        (74.5, 213.5, 521.5, 214.0),
        (74.5, 140.5, 521.5, 141.0),
    ]

    class _BandTP:
        def get_text_bounded(self, left, bottom, right, top):
            if left > 180 and bottom < 144 and top > 210:
                return full_text
            if left > 180 and top < 200:
                return truncated_text
            if left < 180 and top < 200:
                return 'rksignature_vbmeta'
            return '命令' if left < 180 else '用途'

    fidelity.reconcile_table(table, _BandTP(), 595.0, 842.0, paths=paths, table_box=(74.5, 140.5, 521.5, 238.5))
    by_rc = {(c.start_row_offset_idx, c.start_col_offset_idx): c.text for c in table.data.table_cells}
    assert by_rc[(1, 1)] == full_text


def test_restore_boxed_lines_recovers_indentation_from_inter_glyph_gap_and_wrapped_lines():
    # Simulate PDFium space charboxes with width=0.0 while actual inter-glyph gap is 2.0pt,
    # and line 0 wrapped across 2 glyph lines due to a soft hyphen (\x02).
    def _mk_line(text, x0, y, char_w=4.5, space_gap=2.0):
        out = []
        x = x0
        for ch in text:
            if ch == ' ':
                out.append((' ', x, y, x, 0.0))  # zero-width space charbox like PDFium
                x += space_gap
            else:
                out.append((ch, x, y, x + char_w, char_w))
                x += char_w
        return out

    glyph_lines = [
        _mk_line('a = vback\x02', 84.0, 800.0),
        _mk_line('porch + fps', 84.0, 786.0),
        _mk_line('disp_timings0: {', 84.0, 770.0),
        _mk_line('native-mode = <1>;', 92.0, 756.0),  # +8pt = 4 spaces
        _mk_line('clock = <162>;', 100.0, 742.0),     # +16pt = 8 spaces
        _mk_line('};', 84.0, 728.0),
    ]
    source = 'a = vback-porch + fps\ndisp_timings0: {\nnative-mode = <1>;\nclock = <162>;\n};'
    restored = fidelity._restore_boxed_lines(source, (74.0, 720.0, 520.0, 810.0), glyph_lines)
    assert restored == (
        'a = vback-porch + fps\n'
        'disp_timings0: {\n'
        '    native-mode = <1>;\n'
        '        clock = <162>;\n'
        '};'
    )


def test_stitch_cross_page_fences_joins_test_module_and_qualified_case():
    from foundation.documents.parser import _stitch_cross_page_code_fences

    split_tests = (
        '## PDF 第 65 页\n\n'
        '```text\n'
        '## VPN\n'
        'CtsNetTestCases\n'
        '```\n\n'
        '## PDF 第 66 页\n\n'
        '```text\n'
        'android.net.cts.MultinetworkApiTest#testResNApi\n'
        '```'
    )
    stitched = _stitch_cross_page_code_fences(split_tests)
    assert 'CtsNetTestCases\nandroid.net.cts.MultinetworkApiTest#testResNApi' in stitched


def test_clean_prose_escapes_nested_brackets_inside_markdown_link():
    from foundation.documents.parser import _clean_prose_line

    raw = '[GMS 认证要求 SN 码匹配正则表达式 ^[A-Za-z0-9]+$ ，不能包含符号：](https://source.android.com/docs/cdd)'
    cleaned = _clean_prose_line(raw)
    assert r'^\[A-Za-z0-9\]+$' in cleaned
    assert cleaned.startswith('[GMS 认证要求')
    assert cleaned.endswith('](https://source.android.com/docs/cdd)')


def test_should_merge_split_fragments_handles_step_paren_and_colon_path():
    assert fidelity._should_merge_split_fragments(
        '2. 首次执行会交互式要求配置客户信息',
        '（CFG_COUNTRY/CFG_PROVINCE），保存为配置。',
        (74.5, 600.0, 320.0, 612.0),
        (74.5, 584.0, 480.0, 596.0),
        11.0,
        left_label='section_header',
        right_label='text',
    )
    assert fidelity._should_merge_split_fragments(
        '详细操作请参考随附的 SDK 文档：',
        'RKDocs/android/Rockchip_Developer_Guide_GKI_CN.pdf 。',
        (74.5, 500.0, 320.0, 512.0),
        (74.5, 486.0, 400.0, 498.0),
        11.0,
        left_label='text',
        right_label='text',
    )
    assert fidelity._should_merge_split_fragments(
        '去掉方法：',
        'Personal→Settings→Passwords & accounts→Work→Remove work profile。',
        (74.5, 500.0, 320.0, 512.0),
        (74.5, 486.0, 460.0, 498.0),
        11.0,
        left_label='text',
        right_label='text',
    )


def test_reconcile_page_items_separates_glued_parenthesized_subheading():
    prov = SimpleNamespace(page_no=64, bbox=_box_model((74.5, 400.0, 420.0, 430.0)), charspan=(0, 34))
    item = SimpleNamespace(
        label='text',
        text='（3）开机向导 Wi-Fi 设置概率无法 skip 性能差导致，可以打补丁：',
        orig='（3）开机向导 Wi-Fi 设置概率无法 skip 性能差导致，可以打补丁：',
        children=[],
        prov=[prov],
        hyperlink=None,
        formatting=None,
    )
    prov.model_copy = lambda *, update=None: SimpleNamespace(**{**prov.__dict__, **(update or {})})

    class _SubheadingTP:
        def get_text_bounded(self, left, bottom, right, top):
            return '（3）开机向导 Wi-Fi 设置概率无法 skip\r\n性能差导致，可以打补丁：'

    doc = SimpleNamespace(iterate_items=lambda **_: [(item, 0)])
    ctx = SimpleNamespace(
        document=doc,
        number=64,
        textpage=_SubheadingTP(),
        width=595.0,
        height=842.0,
        paths=[],
    )
    fidelity._reconcile_page_items(ctx)
    assert item.text == '（3）开机向导 Wi-Fi 设置概率无法 skip\n\n性能差导致，可以打补丁：'


def test_reconcile_table_resolves_adjacent_band_cross_row_bleed():
    def _cell(r, c, text, box):
        return SimpleNamespace(
            start_row_offset_idx=r,
            end_row_offset_idx=r + 1,
            start_col_offset_idx=c,
            end_col_offset_idx=c + 1,
            row_span=1,
            col_span=1,
            text=text,
            bbox=_box_model(box),
        )

    band_r1_native = '验证 VBMeta 与 Boot 分区签名是否一致'
    band_r2_native = '重新签名并生成新的 OEM 密钥文件'
    # Docling shifted the top prefix of Row 2 into Row 1's bottom:
    bleed_r1 = '验证 VBMeta 与 Boot 分区签名是否一致 重新签名并'
    bleed_r2 = '生成新的 OEM 密钥文件'

    table = SimpleNamespace(
        data=SimpleNamespace(
            num_rows=3,
            num_cols=2,
            table_cells=[
                _cell(0, 0, '步骤', (75.0, 260.0, 185.0, 285.0)),
                _cell(0, 1, '说明', (190.0, 260.0, 520.0, 285.0)),
                _cell(1, 0, 'check_sig', (75.0, 205.0, 185.0, 255.0)),
                _cell(1, 1, bleed_r1, (190.0, 205.0, 520.0, 255.0)),
                _cell(2, 0, 'resign_oem', (75.0, 145.0, 185.0, 195.0)),
                _cell(2, 1, bleed_r2, (190.0, 145.0, 520.0, 195.0)),
            ],
        )
    )
    paths = [
        (74.5, 286.0, 521.5, 286.5),
        (74.5, 257.5, 521.5, 258.0),
        (74.5, 199.5, 521.5, 200.0),
        (74.5, 140.5, 521.5, 141.0),
    ]

    class _BleedTP:
        def get_text_bounded(self, left, bottom, right, top):
            if left < 180:
                if top > 260:
                    return '步骤'
                return 'check_sig' if bottom > 195 else 'resign_oem'
            if top > 260:
                return '说明'
            if bottom >= 198 and top <= 260:
                return band_r1_native
            if bottom >= 139 and top <= 202:
                return band_r2_native
            return ''

    fidelity.reconcile_table(table, _BleedTP(), 595.0, 842.0, paths=paths, table_box=(74.5, 140.5, 521.5, 286.5))
    by_rc = {(c.start_row_offset_idx, c.start_col_offset_idx): c.text for c in table.data.table_cells}
    assert by_rc[(1, 1)] == band_r1_native
    assert by_rc[(2, 1)] == band_r2_native


def test_restore_unboxed_code_indentation_recovers_flat_code_item(monkeypatch):
    def _mk_line(text, x0, y, char_w=4.5, space_gap=2.0):
        out = []
        x = x0
        for ch in text:
            if ch == ' ':
                out.append((' ', x, y, x, 0.0))
                x += space_gap
            else:
                out.append((ch, x, y, x + char_w, char_w))
                x += char_w
        return out

    glyph_lines = [
        _mk_line('if (enabled) {', 84.0, 760.0),
        _mk_line('apply_patch();', 92.0, 746.0),
        _mk_line('commit_flag = true;', 100.0, 732.0),
        _mk_line('}', 84.0, 718.0),
    ]
    monkeypatch.setattr(fidelity, '_native_glyph_lines', lambda _tp: glyph_lines)

    prov = SimpleNamespace(page_no=10, bbox=_box_model((80.0, 710.0, 420.0, 770.0)), charspan=(0, 50))
    prov.model_copy = lambda *, update=None: SimpleNamespace(**{**prov.__dict__, **(update or {})})
    flat_code = 'if (enabled) {\napply_patch();\ncommit_flag = true;\n}'
    item = SimpleNamespace(
        label='code',
        text=flat_code,
        orig=flat_code,
        children=[],
        prov=[prov],
    )
    ctx = SimpleNamespace(
        document=SimpleNamespace(iterate_items=lambda **_: [(item, 0)]),
        number=10,
        textpage=object(),
        width=595.0,
        height=842.0,
    )
    fidelity._restore_unboxed_code_indentation(ctx)
    assert item.text == (
        'if (enabled) {\n'
        '    apply_patch();\n'
        '        commit_flag = true;\n'
        '}'
    )


def test_should_merge_split_fragments_preserves_standalone_paren_subheading():
    assert not fidelity._should_merge_split_fragments(
        '（3）开机向导 Wi-Fi 设置概率无法 skip',
        '性能差导致，可以打补丁：',
        (74.5, 500.0, 320.0, 512.0),
        (74.5, 486.0, 260.0, 498.0),
        11.0,
        left_label='text',
        right_label='text',
    )
    assert not fidelity._should_merge_split_fragments(
        '（1）无法创建虚拟环境',
        'VTS 测试时提示权限不足，请检查以下配置：',
        (74.5, 500.0, 220.0, 512.0),
        (74.5, 486.0, 360.0, 498.0),
        11.0,
        left_label='text',
        right_label='text',
    )
    # Parenthesized error heading split before '报错...' lead-in still merges cleanly:
    assert fidelity._should_merge_split_fragments(
        '（22）VtsHalKeymaster',
        '报错信息如下：',
        (74.5, 500.0, 240.0, 512.0),
        (74.5, 486.0, 340.0, 498.0),
        11.0,
        left_label='text',
        right_label='text',
    )


def test_should_merge_split_fragments_merges_colon_path_with_ampersand():
    assert fidelity._should_merge_split_fragments(
        '详细说明请参考 SDK 文档：',
        'RKDocs/android/Rockchip_Developer_Guide_Android_GMS_CN&EN.pdf',
        (74.5, 500.0, 240.0, 512.0),
        (74.5, 486.0, 450.0, 498.0),
        11.0,
        left_label='text',
        right_label='text',
    )
