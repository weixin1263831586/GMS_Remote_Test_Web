"""Reconcile Docling layout with bounded native PDF text, never guessed OCR edits."""
from __future__ import annotations

import re
import unicodedata


def _compact(value):
    return re.sub(r"[\s_]+", "", value.replace("\ufffe", "-").replace("\x02", "-"))


def _clean(value):
    return bool(value.strip()) and not any(
        ch in {"\ufffd", "\ufffe", "\uffff"} or unicodedata.category(ch) in {"Co", "Cs"}
        or (unicodedata.category(ch) == "Cc" and ch not in "\r\n\t")
        for ch in value
    ) and not re.search(r"\(cid:\d+\)", value, re.I)


def _unwrap_native(source):
    """Join source line wraps in prose and table cells, not code blocks."""
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    # A visible hyphen or underscore at a line boundary belongs to a token.
    source = re.sub(r"(?<=[A-Za-z0-9_-])-[ \t]*\n[ \t]*(?=[A-Za-z0-9])", "-", source)
    source = re.sub(r"(?<=\w)_[ \t]*\n[ \t]*(?=\w)", "_", source)
    source = re.sub(r"(?<=\w)[ \t]*\n[ \t]*(?=_\w)", "", source)
    source = re.sub(r"(?<=\s)-[ \t]*\n[ \t]*(?=[A-Za-z])", "-", source)
    # Within an email, a domain can wrap at any character. Join only when
    # the result is a complete address and the break is inside that address.
    source = re.sub(
        r"([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)[ \t]*\n[ \t]*([A-Za-z0-9.-]+)",
        lambda m: m[1] + m[2] if re.fullmatch(
            r"[^@\s]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}", m[1] + m[2])
        and ("." in m[2] or (len(m[1].rsplit(".", 1)[-1]) <= 2 and len(m[2]) <= 3))
        else m[0], source,
    )
    source = re.sub(r"(?<=[\u3400-\u9fff])[ \t]*\n[ \t]*(?=[\u3400-\u9fff])", "", source)
    return re.sub(r"\s+", " ", source).strip()


def reconcile_text(current, source, *, code=False):
    """Only change whitespace/underscores when the same region proves the text."""
    # PDFium uses U+FFFE in full-page text and U+0002 in bounded text
    # for some visually rendered discretionary hyphens. Accept the mapping
    # only if the existing layout text corroborates the literal hyphen.
    if "\ufffe" in source or "\x02" in source:
        if "-" not in current or _compact(current) != _compact(source):
            return current
        source = source.replace("\ufffe", "-").replace("\x02", "-")
    if not _clean(source) or not _compact(current) or _compact(current) != _compact(source):
        return current
    source = source.replace("\r\n", "\n").replace("\r", "\n").strip()
    if code:
        # Tree drawing prefix can be on a separate physical line.
        return re.sub(r"(?m)^([├└]─)[ \t]*\n[ \t]*(?=\S)", r"\1 ", source)
    return _unwrap_native(source)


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


def _box_bounds(box, height):
    if box is None:
        return None
    origin = getattr(box.coord_origin, "value", box.coord_origin)
    if origin == "TOPLEFT":
        return box.l, height - box.b, box.r, height - box.t
    if origin == "BOTTOMLEFT":
        return box.l, box.b, box.r, box.t
    return None


def _bounds(provenance, height):
    return _box_bounds(provenance.bbox, height)


def _inside(box, width, height):
    return box and 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height


def reconcile_table(table, textpage, width, height):
    """Use each cell's own native coordinates; never move data across cells."""
    for cell in table.data.table_cells:
        current = getattr(cell, "text", None)
        box = _box_bounds(getattr(cell, "bbox", None), height)
        if not isinstance(current, str) or not current.strip() or not _inside(box, width, height):
            continue
        source = textpage.get_text_bounded(*box)
        cell.text = reconcile_text(current, source)


def _picture_key(text, kind):
    # Tree glyphs are decorative; compare the actual test identifiers verbatim.
    if kind == "code":
        text = re.sub(r"[├└│─]", "", text)
    return _compact(text)


def _picture_children_match(document, item, source, kind):
    """Replacing the picture must not discard unmatched child content."""
    children = list(document.iterate_items(root=item, traverse_pictures=True))
    texts = []
    for child, _ in children:
        if child is item:
            continue
        value = getattr(child, "text", None)
        if not isinstance(value, str) or getattr(child, "hyperlink", None):
            return False
        texts.append(value)
    return not texts or _picture_key(" ".join(texts), kind) == _picture_key(source, kind)


def _overlap_fraction(a, b):
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return intersection / min((a[2]-a[0]) * (a[3]-a[1]), (b[2]-b[0]) * (b[3]-b[1]))


def _replace(document, item, source, kind, provenance):
    from docling_core.types.doc import CodeItem, SectionHeaderItem

    fields = dict(self_ref="#", text=source, orig=source,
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
                    items = list(document.iterate_items(page_no=number, traverse_pictures=True))
                    for item, _ in items:
                        prov = getattr(item, "prov", [])
                        if len(prov) != 1 or prov[0].page_no != number:
                            continue
                        box = _bounds(prov[0], height)
                        if not _inside(box, width, height):
                            continue
                        source = textpage.get_text_bounded(*box).replace("\r\n", "\n").strip()
                        label = getattr(item.label, "value", item.label)
                        if label in {"table", "document_index"} and getattr(item, "data", None):
                            reconcile_table(item, textpage, width, height)
                            continue
                        if label == "picture":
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
                    # Re-read the live tree after structural edits. Text children
                    # of pictures are now corrected as well as ordinary text.
                    for item, _ in list(document.iterate_items(page_no=number)):
                        if getattr(item.label, "value", item.label) != "picture":
                            continue
                        prov = getattr(item, "prov", [])
                        if len(prov) != 1 or prov[0].page_no != number:
                            continue
                        box = _bounds(prov[0], height)
                        if not _inside(box, width, height):
                            continue
                        if any(getattr(item, key, None) for key in ("captions", "references", "footnotes")):
                            continue
                        source = textpage.get_text_bounded(*box).replace("\r\n", "\n").strip()
                        kind = picture_text_kind(source, box, images)
                        if not kind or not _picture_children_match(document, item, source, kind):
                            continue
                        # A matching sibling can already represent this exact region.
                        duplicate = False
                        for other, _ in document.iterate_items(page_no=number):
                            other_prov = getattr(other, "prov", [])
                            if (other is item or len(other_prov) != 1
                                    or getattr(other, "parent", None) != item.parent
                                    or not isinstance(getattr(other, "text", None), str)
                                    or _picture_key(other.text, kind) != _picture_key(source, kind)):
                                continue
                            other_box = _bounds(other_prov[0], height)
                            if _inside(other_box, width, height) and _overlap_fraction(box, other_box) >= 0.9:
                                duplicate = True
                                if kind == "code":
                                    other.text = reconcile_text(source, source, code=True)
                                    other.prov = [other_prov[0].model_copy(update={"charspan": (0, len(other.text))})]
                                break
                        if duplicate:
                            document.delete_items(node_items=[item])
                        else:
                            _replace(document, item, reconcile_text(source, source, code=kind == "code"), kind, prov[0])
                finally:
                    textpage.close()
            finally:
                page.close()
                emit_document_progress("reconciling", completed=completed, total=len(numbers))
    finally:
        pdf.close()
