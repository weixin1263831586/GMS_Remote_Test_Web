"""Reconcile Docling layout with bounded native PDF text, never guessed OCR edits."""
from __future__ import annotations

import re
import unicodedata
from itertools import pairwise


_TECHNICAL_IDENTIFIER = re.compile(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b")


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


def restore_code_lines(source):
    """Keep explicit command continuations and join wrapped technical tokens."""
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    source = re.sub(r"(?<=[A-Za-z0-9_-])-[ \t]*\n[ \t]*(?=[A-Za-z0-9])", "-", source)
    source = re.sub(r"(?<=\w)_[ \t]*\n[ \t]*(?=\w)", "_", source)
    source = re.sub(r"(?m)^([├└]─)[ \t]*\n[ \t]*(?=\S)", r"\1 ", source)
    if re.match(r"^\s*(?:\$\s+)?run\s+[A-Za-z0-9_-]+(?:\s|$)", source):
        source = _restore_run_continuations(source)
    return source


def _restore_run_continuations(source):
    """Restore standalone backslash continuations, never quoted/escaped data."""
    out = []
    quote = None
    i = 0
    while i < len(source):
        ch = source[i]
        if ch == "\\" and quote != "'":
            # A backslash inside a double-quoted module argument is data.
            if quote is None and i > 0 and source[i-1] in " \t":
                tail = re.match(r"[ \t]*(?:\n[ \t]*)?(?=--[A-Za-z])", source[i+1:])
                if tail and tail.end() and (
                        "\n" in tail[0] or tail[0].strip() == ""):
                    out.append("\\\n" + (tail[0].split("\n", 1)[1] if "\n" in tail[0] else "    "))
                    i += 1 + tail.end()
                    continue
            out.append(source[i:i+2])
            i += 2
            continue
        if ch in {"'", '"'}:
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
        out.append(ch)
        i += 1
    return "".join(out)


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
        return restore_code_lines(source)
    return _unwrap_native(source)


def _reconcile_identifiers(current, source):
    """Repair a unique technical identifier present in both forms of a region."""
    if not _clean(source):
        return current
    spellings = {}
    for token in _TECHNICAL_IDENTIFIER.findall(source):
        spellings.setdefault(token.replace("_", ""), set()).add(token)
    for tokens in spellings.values():
        if len(tokens) != 1:
            continue
        token = next(iter(tokens))
        pattern = r"\b" + r"[ _\t]*".join(token.split("_")) + r"\b"
        matches = list(re.finditer(pattern, current))
        if len(matches) == 1:
            start, end = matches[0].span()
            current = current[:start] + token + current[end:]
    return current


def _assignment(text):
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\s*(?::=|\?=|\+=|=)\s*[^\n]+", text))


def picture_text_kind(text, bounds, image_bounds):
    """Recover narrow text-only headings and technical test trees, not diagrams."""
    if not _clean(text):
        return None
    left, bottom, right, top = bounds
    if any(min(right, x2) > max(left, x1) and min(top, y2) > max(bottom, y1)
           for x1, y1, x2, y2 in image_bounds):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if (len(lines) == 1 and 2 <= len(lines[0]) <= 32
            and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 /（）()]+", lines[0])
            and re.search(r"[\u3400-\u9fff]", lines[0])
            and top - bottom >= 14 and right - left >= 2 * (top - bottom)):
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


def _horizontal_rules(paths, box):
    """Detect native rules spanning most of a table, including segmented lines."""
    l, b, r, t = box
    groups = []
    for x1, y1, x2, y2 in paths:
        if y2-y1 > 1.5 or y2 < b-12 or y1 > t+12 or x2 <= l or x1 >= r:
            continue
        y = (y1+y2)/2
        group = next((g for g in groups if abs(g[0]-y) <= 1.5), None)
        if group is None:
            group = [y, []]
            groups.append(group)
        group[1].append((max(l,x1), min(r,x2)))
    rules = []
    for y, intervals in groups:
        end, coverage = l, 0
        for left, right in sorted(intervals):
            coverage += max(0, right-max(left,end))
            end = max(end,right)
        if coverage >= 0.9*(r-l):
            rules.append(y)
    return sorted(rules, reverse=True)


def reconcile_wrapped_rows(table, textpage, width, height, paths, box):
    """Merge inferred rows only within the same native ruled band.

    Unruled, merged-cell or ambiguous tables retain their original structure.
    """
    data = table.data
    cells = list(data.table_cells)
    nrows, ncols = data.num_rows, data.num_cols
    if not (2 <= nrows <= 200 and 1 <= ncols <= 40) or len(cells) != nrows*ncols:
        return
    grid = {}
    for cell in cells:
        row, col = cell.start_row_offset_idx, cell.start_col_offset_idx
        bounds = _box_bounds(cell.bbox, height)
        if ((cell.text.strip() and not _inside(bounds,width,height)) or cell.row_span != 1 or cell.col_span != 1
                or (row,col) in grid or not (0 <= row < nrows and 0 <= col < ncols)):
            return
        grid[row,col] = (cell,bounds)
    rules = _horizontal_rules(paths, box)
    if len(rules) < 3:
        return
    bands = []
    for row in range(nrows):
        centers = [(bounds[1]+bounds[3])/2 for col in range(ncols)
                   for cell,bounds in [grid[row,col]] if cell.text.strip()]
        candidates = {i for center in centers for i in range(len(rules)-1)
                      if rules[i+1]+0.5 < center < rules[i]-0.5}
        if not centers or len(candidates) != 1:
            return
        band = candidates.pop()
        if any(not rules[band+1]+0.5 < center < rules[band]-0.5 for center in centers):
            return
        bands.append(band)
    if bands != sorted(bands) or len(set(bands)) == nrows:
        return
    new_cells = []
    for idx, band in enumerate(dict.fromkeys(bands)):
        rows = [row for row,value in enumerate(bands) if value == band]
        for col in range(ncols):
            parts = [grid[row,col] for row in rows]
            cell = parts[0][0]
            if len(parts) > 1:
                nonempty = [p for p in parts if p[0].text.strip()]
                if nonempty:
                    cell = nonempty[0][0]
                if any(p[0].column_header != cell.column_header or p[0].row_header != cell.row_header for p in nonempty):
                    return
                if not nonempty:
                    new_cells.append(cell.model_copy(update={"start_row_offset_idx":idx,"end_row_offset_idx":idx+1}))
                    continue
                # Blank inferred cells need not have a meaningful bbox.
                regions = nonempty
                left = min(p[1][0] for p in regions)
                right = max(p[1][2] for p in regions)
                bottom = min(p[1][1] for p in regions)
                top = max(p[1][3] for p in regions)
                current = " ".join(p[0].text.strip() for p in nonempty)
                source = textpage.get_text_bounded(left,bottom,right,top)
                if _compact(source) != _compact(current):
                    return
                corrected = reconcile_text(current,source)
                if not _clean(corrected):
                    return
                bbox = cell.bbox
                origin = getattr(bbox.coord_origin,"value",bbox.coord_origin)
                bbox = bbox.model_copy(update={"l":left,"r":right,
                    "t":height-top if origin == "TOPLEFT" else top,
                    "b":height-bottom if origin == "TOPLEFT" else bottom})
                cell = cell.model_copy(update={"text":corrected,"bbox":bbox})
            new_cells.append(cell.model_copy(update={"start_row_offset_idx":idx,"end_row_offset_idx":idx+1}))
    data.table_cells = new_cells
    data.num_rows = len(set(bands))


def reconcile_table(table, textpage, width, height):
    """Use each cell's own native coordinates; never move data across cells."""
    for cell in table.data.table_cells:
        current = getattr(cell, "text", None)
        box = _box_bounds(getattr(cell, "bbox", None), height)
        if not isinstance(current, str) or not current.strip() or not _inside(box, width, height):
            continue
        source = textpage.get_text_bounded(*box)
        cell.text = reconcile_text(current, source)
    _merge_wrapped_table_row(table.data, textpage, width, height)


def _merge_wrapped_table_row(data, textpage, width, height):
    """Join a trailing row split at a hyphen in every column of a simple table."""
    if getattr(data, "num_rows", 0) < 3 or data.num_cols < 2:
        return
    first_row = data.num_rows - 2
    last_row = first_row + 1
    rows = ({}, {})
    for cell in data.table_cells:
        row = cell.start_row_offset_idx
        if row < first_row:
            if cell.end_row_offset_idx > first_row:
                return
            continue
        column = cell.start_col_offset_idx
        if (row > last_row or cell.row_span != 1 or cell.col_span != 1
                or column in rows[row - first_row]):
            return
        rows[row - first_row][column] = cell
    first_cells, last_cells = rows
    columns = set(range(data.num_cols))
    if first_cells.keys() != columns or last_cells.keys() != columns:
        return

    changes = []
    for column, first in first_cells.items():
        last = last_cells[column]
        left_box, right_box = (_box_bounds(cell.bbox, height) for cell in (first, last))
        if not all(_inside(box, width, height) for box in (left_box, right_box)):
            return
        if not first.text.rstrip().endswith("-") or not re.match(r"[A-Za-z0-9]", last.text.lstrip()):
            return
        left, bottom, right, top = left_box
        other_left, other_bottom, other_right, other_top = right_box
        gap = bottom - other_top
        if not 0 <= gap <= max(top - bottom, other_top - other_bottom) or abs(left - other_left) > 4:
            return
        merged = (min(left, other_left), other_bottom, max(right, other_right), top)
        source = textpage.get_text_bounded(*merged)
        current = first.text.rstrip() + last.text.lstrip()
        if _compact(current) != _compact(source):
            return
        corrected = reconcile_text(current, source)
        if not _clean(corrected):
            return
        changes.append((first, last, corrected))

    for first, last, corrected in changes:
        first.text = corrected
        first.bbox = type(first.bbox).enclosing_bbox([
            first.bbox.to_bottom_left_origin(height), last.bbox.to_bottom_left_origin(height),
        ])
    data.table_cells = [cell for cell in data.table_cells if cell.start_row_offset_idx != last_row]
    data.num_rows -= 1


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


def _merge_one_split_code(document, number, textpage, width, height):
    """Rejoin overlapping, adjacent code items only when their union proves every character."""
    items = list(document.iterate_items(page_no=number, traverse_pictures=True))
    for (item, _), (next_item, _) in pairwise(items):
        if (item.label != "code" or next_item.label != "code" or item.parent != next_item.parent
                or item.children or next_item.children or len(item.prov) != 1 or len(next_item.prov) != 1
                or item.code_language != next_item.code_language
                or item.prov[0].page_no != number or next_item.prov[0].page_no != number):
            continue
        first, last = item.prov[0], next_item.prov[0]
        left_box, right_box = _bounds(first, height), _bounds(last, height)
        if not all(_inside(box, width, height) for box in (left_box, right_box)):
            continue
        left, bottom, right, top = left_box
        next_left, next_bottom, next_right, next_top = right_box
        if not (left < next_left < right < next_right and bottom < next_top <= top and next_bottom < top):
            continue
        merged = (left, min(bottom, next_bottom), next_right, top)
        source = textpage.get_text_bounded(*merged)
        if not _clean(source) or _compact(item.text + next_item.text) != _compact(source):
            continue
        bbox = type(first.bbox).enclosing_bbox([
            first.bbox.to_bottom_left_origin(height), last.bbox.to_bottom_left_origin(height),
        ])
        corrected = reconcile_text(source, source, code=True)
        item.text = corrected
        item.orig = corrected
        item.prov = [first.model_copy(update={"bbox": bbox, "charspan": (0, len(corrected))})]
        document.delete_items(node_items=[next_item])
        return True
    return False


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
                    paths = [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH])]
                    while _merge_one_split_code(document, number, textpage, width, height):
                        pass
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
                            reconcile_wrapped_rows(item, textpage, width, height, paths, box)
                            reconcile_table(item, textpage, width, height)
                            continue
                        if label == "picture":
                            continue
                        current = getattr(item, "text", None)
                        if not isinstance(current, str) or item.children:
                            continue
                        left, bottom, right, top = box
                        descenders = textpage.get_text_bounded(left, max(0, bottom - 1.5), right, top)
                        if (descenders.count("_") > source.count("_") and _clean(descenders)
                                and _compact(descenders) == _compact(current)):
                            source = descenders
                        corrected = reconcile_text(current, source, code=label == "code")
                        if corrected == current:
                            corrected = _reconcile_identifiers(current, source)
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
