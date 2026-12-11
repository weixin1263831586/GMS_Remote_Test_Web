"""Unit tests for the PDF native fidelity multi-stage pipeline."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from foundation import pdf_native_fidelity as fidelity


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
