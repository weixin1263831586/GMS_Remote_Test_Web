"""Reconcile Docling layout with bounded native PDF text, never guessed OCR edits."""
from __future__ import annotations

import re
import unicodedata


def _compact(value):
    return re.sub(r"[\s_]+", "", value)


def _clean(value):
    return bool(value.strip()) and not any(
        ch == "\ufffd" or unicodedata.category(ch) in {"Co", "Cs"}
        or (unicodedata.category(ch) == "Cc" and ch not in "\r\n\t")
        for ch in value
    ) and not re.search(r"\(cid:\d+\)", value, re.I)


def reconcile_text(current, source, *, code=False):
    """Only change whitespace/underscores when the same region proves the text."""
    if not _clean(source) or not _compact(current) or _compact(current) != _compact(source):
        return current
    source = source.replace("\r\n", "\n").replace("\r", "\n").strip()
    if code:
        return source
    # Do not introduce line breaks from normal wrapped prose.
    return re.sub(r"\s+", " ", source)


def _assignment(text):
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\s*(?::=|\?=|\+=|=)\s*[^\n]+", text))


def picture_text_kind(text, bounds, image_bounds):
    """Recover narrow text-only headings and technical test trees, not diagrams."""
    if not _clean(text):
        return None
    l, b, r, t = bounds
    if any(min(r, x2) > max(l, x1) and min(t, y2) > max(b, y1)
           for x1, y1, x2, y2 in image_bounds):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if (len(lines) == 1 and 2 <= len(lines[0]) <= 32
            and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 /（）()]+", lines[0])
            and re.search(r"[\u3400-\u9fff]", lines[0])
            and t - b >= 14 and r - l >= 2 * (t - b)):
        return "heading"
    if (len(lines) >= 3 and re.fullmatch(r"[A-Za-z0-9_]+TestCases", lines[0])
            and sum(bool(re.search(r"[A-Za-z0-9_.]+#[A-Za-z0-9_]+", line)) for line in lines) >= 2
            and any(line.startswith(("├", "└", "│")) for line in lines)):
        return "code"
    return None


def _bounds(provenance, height):
    box = provenance.bbox
    origin = getattr(box.coord_origin, "value", box.coord_origin)
    if origin == "TOPLEFT":
        return box.l, height - box.b, box.r, height - box.t
    if origin == "BOTTOMLEFT":
        return box.l, box.b, box.r, box.t
    return None


def _replace(document, item, source, kind, provenance):
    from docling_core.types.doc import CodeItem, SectionHeaderItem

    fields = dict(self_ref=item.self_ref, parent=item.parent, text=source, orig=source,
                  prov=[provenance.model_copy(update={"charspan": (0, len(source))})],
                  content_layer=item.content_layer)
    new_item = SectionHeaderItem(level=1, **fields) if kind == "heading" else CodeItem(**fields)
    document.replace_item(new_item=new_item, old_item=item)


def reconcile_native_document(path, document):
    """Use Docling's reading order and bbox; PDFium supplies native characters.

    No page-wide text substitution, no OCR on already valid regions, no removal
    of raster figures or captions. Ambiguous matches retain the layout output.
    """
    if not hasattr(document, "iterate_items"):
        return
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    from foundation.document_progress import emit_document_progress

    pdf = pdfium.PdfDocument(str(path))
    try:
        numbers = sorted(document.pages)
        for completed, number in enumerate(numbers, 1):
            page = pdf[number - 1]
            try:
                if page.get_rotation():
                    continue
                width, height = page.get_size()
                size = document.pages[number].size
                if abs(width - size.width) > 1 or abs(height - size.height) > 1:
                    continue
                textpage = page.get_textpage()
                try:
                    images = [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])]
                    for item, _ in list(document.iterate_items(page_no=number)):
                        prov = getattr(item, "prov", [])
                        if len(prov) != 1 or prov[0].page_no != number:
                            continue
                        box = _bounds(prov[0], height)
                        if not box or not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height):
                            continue
                        source = textpage.get_text_bounded(*box).replace("\r\n", "\n").strip()
                        label = getattr(item.label, "value", item.label)
                        if label == "picture":
                            if any(getattr(item, key, None) for key in ("children", "captions", "references", "footnotes")):
                                continue
                            kind = picture_text_kind(source, box, images)
                            if kind:
                                _replace(document, item, source, kind, prov[0])
                            continue
                        current = getattr(item, "text", None)
                        if not isinstance(current, str) or item.children:
                            continue
                        corrected = reconcile_text(current, source, code=label == "code")
                        if (label in {"text", "paragraph"} and _assignment(corrected)
                                and not getattr(item, "hyperlink", None)
                                and not getattr(item, "formatting", None)
                                and _clean(source) and _compact(current) == _compact(source)):
                            _replace(document, item, corrected, "code", prov[0])
                        elif corrected != current:
                            # Retain original extractor text and avoid claiming a
                            # character span against a different-length string.
                            item.text = corrected
                            item.prov = [prov[0].model_copy(update={"charspan": (0, len(corrected))})]
                finally:
                    textpage.close()
            finally:
                page.close()
                emit_document_progress("reconciling", completed=completed, total=len(numbers))
    finally:
        pdf.close()
