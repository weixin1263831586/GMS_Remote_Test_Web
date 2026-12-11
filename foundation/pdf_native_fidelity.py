"""PDF native fidelity pipeline: raw parse -> structure validation -> fidelity repair -> canonical output -> search index.

Reconcile Docling layout with bounded native PDFium text without guessed OCR
edits, document-name special cases, or fixed page-number heuristics.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from statistics import median
from typing import Any


_TECHNICAL_IDENTIFIER = re.compile(r'\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b')
_PROPERTY_OUTPUT = re.compile(r'^\s*\[[\w.-]+\]:\s*\[[^\]\r\n]*\](?:[ \t]+#.*)?\s*$')
_EMAIL_WRAP = re.compile(r"([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)[ \t]*\n[ \t]*([A-Za-z0-9.-]+)")
_FULL_EMAIL = re.compile(r'[^@\s]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}')
_RICH_ANNOTATION_FIELDS = ('captions', 'references', 'footnotes')
_ALLOWED_BOXED_NODE_LABELS = frozenset({'code', 'text', 'paragraph', 'section_header', 'title'})
_PROMPT_RE = re.compile(r'(?:^|[\s:/\w.-])[$#]\s+\S')
_DIFF_CMD_RE = re.compile(r'(?:^|[$#]\s+)(?:git\s+diff(?:\s|$)|diff\s+--git\s+)')
_PATH_LABEL_RE = re.compile(r'^(?:[\w.-]+/)+[\w.-]+:$')
_MOUNT_RECORD_RE = re.compile(r'^(?:/|UUID=|LABEL=)\S+\s+/\S*\s+[A-Za-z0-9_.-]+(?:\s|$)')
_LANGUAGE_ALIASES = {
    'shell': {'shell', 'bash', 'sh'},
    'diff': {'diff', 'patch'},
    'makefile': {'makefile', 'make'},
}


class NativeCodeFidelityError(ValueError):
    """A native technical region could not safely be represented in the tree."""


@dataclass(frozen=True)
class _PageContext:
    """Native PDFium extraction snapshot for one validated PDF page."""

    number: int
    width: float
    height: float
    textpage: Any
    images: list[tuple[float, float, float, float]]
    paths: list[tuple[float, float, float, float]]


# ---------------------------------------------------------------------------
# Stage 1: Raw Parse & Native Extraction
# ---------------------------------------------------------------------------


def _normalize_newlines(source: str) -> str:
    return source.replace('\r\n', '\n').replace('\r', '\n')


def _bounded_text(textpage: Any, box: tuple[float, float, float, float]) -> str:
    return _normalize_newlines(textpage.get_text_bounded(*box)).strip()


def _nonempty_lines(source: str) -> list[str]:
    return [line.strip() for line in source.splitlines() if line.strip()]


def _compact(value: str) -> str:
    return re.sub(r'[\s_]+', '', value.replace('\ufffe', '-').replace('\x02', '-'))


def _clean(value: str) -> bool:
    return (
        bool(value.strip())
        and not any(
            ch in {'\ufffd', '\ufffe', '\uffff'}
            or unicodedata.category(ch) in {'Co', 'Cs'}
            or (unicodedata.category(ch) == 'Cc' and ch not in '\r\n\t')
            for ch in value
        )
        and not re.search(r'\(cid:\d+\)', value, re.I)
    )


def _box_bounds(box: Any, height: float) -> tuple[float, float, float, float] | None:
    if box is None:
        return None
    origin = getattr(box.coord_origin, 'value', box.coord_origin)
    if origin == 'TOPLEFT':
        return box.l, height - box.b, box.r, height - box.t
    if origin == 'BOTTOMLEFT':
        return box.l, box.b, box.r, box.t
    return None


def _bounds(provenance: Any, height: float) -> tuple[float, float, float, float] | None:
    return _box_bounds(provenance.bbox, height)


def _inside(box: tuple[float, float, float, float] | None, width: float, height: float) -> bool:
    return bool(box and 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height)


def _boxes_intersect(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _contains_box(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    tolerance: float = 0,
) -> bool:
    return (
        outer[0] - tolerance <= inner[0]
        and outer[1] - tolerance <= inner[1]
        and outer[2] + tolerance >= inner[2]
        and outer[3] + tolerance >= inner[3]
    )


def _overlap_fraction(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return intersection / min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))


def _horizontal_rules(
    paths: list[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
) -> list[float]:
    """Detect native rules spanning most of a table, including segmented lines."""
    left_edge, bottom, right_edge, top = box
    groups: list[list[Any]] = []
    for x1, y1, x2, y2 in paths:
        if y2 - y1 > 1.5 or y2 < bottom - 12 or y1 > top + 12 or x2 <= left_edge or x1 >= right_edge:
            continue
        y = (y1 + y2) / 2
        group = next((g for g in groups if abs(g[0] - y) <= 1.5), None)
        if group is None:
            group = [y, []]
            groups.append(group)
        group[1].append((max(left_edge, x1), min(right_edge, x2)))
    rules: list[float] = []
    for y, intervals in groups:
        end, coverage = left_edge, 0.0
        for left, right in sorted(intervals):
            coverage += max(0.0, right - max(left, end))
            end = max(end, right)
        if coverage >= 0.9 * (right_edge - left_edge):
            rules.append(y)
    return sorted(rules, reverse=True)


def _native_glyph_lines(textpage: Any) -> list[list[tuple[str, float, float, float, float]]]:
    """Read glyph origins and advance boxes once per page, not once per region."""
    if not hasattr(textpage, 'count_chars'):
        return []
    import ctypes

    from pypdfium2 import raw

    lines: list[list[tuple[str, float, float, float, float]]] = []
    line: list[tuple[str, float, float, float, float]] = []
    x, y = ctypes.c_double(), ctypes.c_double()
    for index in range(textpage.count_chars()):
        value = raw.FPDFText_GetUnicode(textpage, index)
        if not value or value > 0x10FFFF:
            continue
        ch = chr(value)
        if ch in '\r\n':
            if line:
                lines.append(line)
                line = []
            continue
        if not raw.FPDFText_GetCharOrigin(textpage, index, ctypes.byref(x), ctypes.byref(y)):
            continue
        try:
            left, _, right, _ = textpage.get_charbox(index, loose=True)
        except (ValueError, RuntimeError):
            # Geometry is supplementary evidence; an unmeasurable glyph must
            # not invalidate a document with otherwise intact native text.
            return []
        if line and abs(line[-1][2] - y.value) > 1:
            lines.append(line)
            line = []
        line.append((ch, x.value, y.value, right, right - left))
    if line:
        lines.append(line)
    return lines


def _native_code_backgrounds(page: Any, width: float, height: float) -> list[tuple[float, float, float, float]]:
    """Locate wide, light, filled PDF paths, excluding unfilled rules and raster images."""
    import ctypes

    from pypdfium2 import raw

    boxes = []
    for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH]):
        box = obj.get_bounds()
        if not _inside(box, width, height) or box[2] - box[0] < width * 0.45 or box[3] - box[1] < 24:
            continue
        mode, stroke = ctypes.c_int(), ctypes.c_int()
        rgba = [ctypes.c_uint() for _ in range(4)]
        if (
            not raw.FPDFPath_GetDrawMode(obj, ctypes.byref(mode), ctypes.byref(stroke))
            or mode.value == raw.FPDF_FILLMODE_NONE
            or not raw.FPDFPageObj_GetFillColor(obj, *(ctypes.byref(v) for v in rgba))
        ):
            continue
        red, green, blue, alpha = (v.value for v in rgba)
        lo, hi = min(red, green, blue), max(red, green, blue)
        if alpha == 255 and lo >= 225 and hi < 255 and hi - lo <= 12:
            boxes.append(box)
    # PDF producers can draw the same background several times, or nest a
    # slightly smaller filled text box. Only process the outermost bounds.
    result = []
    for box in sorted(set(boxes), key=lambda b: -(b[2] - b[0]) * (b[3] - b[1])):
        if not any(_contains_box(outer, box) for outer in result):
            result.append(box)
    return result


def _extract_page_context(page: Any, document: Any, number: int, textpage: Any) -> _PageContext | None:
    """Validate page geometry parity against Docling and extract native vectors/images."""
    from pypdfium2 import raw

    if page.get_rotation():
        return None
    width, height = page.get_size()
    size = document.pages[number].size
    if abs(width - size.width) > 1 or abs(height - size.height) > 1:
        return None
    images = [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])]
    paths = [obj.get_bounds() for obj in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH])]
    return _PageContext(number=number, width=width, height=height, textpage=textpage, images=images, paths=paths)


# ---------------------------------------------------------------------------
# Stage 2: Structure Validation & Evidence Corroboration
# ---------------------------------------------------------------------------


def _item_label(item: Any) -> Any:
    return getattr(item.label, 'value', item.label)


def _has_rich_annotations(item: Any) -> bool:
    return bool(getattr(item, 'hyperlink', None) or any(getattr(item, key, None) for key in _RICH_ANNOTATION_FIELDS))


def _single_page_bounds(
    item: Any, number: int, width: float, height: float
) -> tuple[Any, tuple[float, float, float, float]] | None:
    prov = getattr(item, 'prov', [])
    if len(prov) != 1 or prov[0].page_no != number:
        return None
    box = _bounds(prov[0], height)
    if not _inside(box, width, height):
        return None
    return prov[0], box


def _assignment(text: str) -> bool:
    return bool(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*\s*(?::=|\?=|\+=|=)\s*[^\n]+', text))


def picture_text_kind(
    text: str,
    bounds: tuple[float, float, float, float],
    image_bounds: list[tuple[float, float, float, float]],
) -> str | None:
    """Recover narrow text-only headings and technical test trees, not diagrams."""
    if not _clean(text):
        return None
    if any(_boxes_intersect(bounds, image_box) for image_box in image_bounds):
        return None
    left, bottom, right, top = bounds
    lines = _nonempty_lines(text)
    if (
        len(lines) == 1
        and 2 <= len(lines[0]) <= 32
        and re.fullmatch(r'[\u3400-\u9fffA-Za-z0-9 /（）()]+', lines[0])
        and re.search(r'[\u3400-\u9fff]', lines[0])
        and top - bottom >= 14
        and right - left >= 2 * (top - bottom)
    ):
        return 'heading'
    if (
        len(lines) >= 3
        and re.fullmatch(r'[A-Za-z0-9_]+TestCases', lines[0])
        and sum(bool(re.search(r'[A-Za-z0-9_.]+#[A-Za-z0-9_]+', line)) for line in lines) >= 2
        and any(line.startswith(('├', '└', '│')) for line in lines)
    ):
        return 'code'
    return None


def _picture_key(text: str, kind: str) -> str:
    # Tree glyphs are decorative; compare the actual test identifiers verbatim.
    if kind == 'code':
        text = re.sub(r'[├└│─]', '', text)
    return _compact(text)


def _picture_children_match(document: Any, item: Any, source: str, kind: str) -> bool:
    """Replacing the picture must not discard unmatched child content."""
    children = list(document.iterate_items(root=item, traverse_pictures=True))
    texts = []
    for child, _ in children:
        if child is item:
            continue
        value = getattr(child, 'text', None)
        if not isinstance(value, str) or getattr(child, 'hyperlink', None):
            return False
        texts.append(value)
    return not texts or _picture_key(' '.join(texts), kind) == _picture_key(source, kind)


def _boxed_code_kind(source: str) -> str | None:
    """Recognize technical blocks only inside independently proven PDF regions."""
    if not _clean(source):
        return None
    lines = _nonempty_lines(source)
    if not 2 <= len(lines) <= 500:
        return None
    if _DIFF_CMD_RE.search(lines[0]) and any(re.match(r'^[-+]\s*\S', line) for line in lines[1:]):
        return 'diff'
    if _PROMPT_RE.search(lines[0]) and (
        any(re.match(r'^(?:\[[\w.]+]:|[\w.-]+:|\S+\s*[:?+]?=|[-+]\s*\S)', line) for line in lines[1:])
        or any(_PROMPT_RE.search(line) for line in lines[1:])
    ):
        return 'shell'
    if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', lines[0]) and any(
        re.match(r'^[A-Za-z0-9_.]+#[A-Za-z0-9_]+(?:\s|$)', line) for line in lines[1:]
    ):
        return 'text'
    assignments = sum(_assignment(line) for line in lines)
    if assignments and all(_assignment(line) or line.startswith('#') for line in lines):
        return 'makefile'
    # A file-path label and multiple concrete configuration records are
    # technical evidence even when a single region mixes several file types.
    if (
        _PATH_LABEL_RE.fullmatch(lines[0])
        and sum(bool(_assignment(line) or _MOUNT_RECORD_RE.match(line)) for line in lines[1:]) >= 2
    ):
        return 'text'
    return None


def _property_output_lines(source: str) -> list[str]:
    """Recognize a complete native terminal property-output region."""
    lines = _nonempty_lines(source)
    if (
        _boxed_code_kind(source) == 'shell'
        and len(lines) >= 3
        and all(_PROPERTY_OUTPUT.fullmatch(line) for line in lines[1:])
    ):
        return lines
    return []


def _property_node_bounds(box: tuple[float, float, float, float], bounds: tuple[float, float, float, float]) -> bool:
    """Layout boxes may include surrounding horizontal whitespace.

    Require the vertical center and substantial horizontal overlap. Literal
    matching of the entire node is a separate, mandatory check.
    """
    left, bottom, right, top = bounds
    overlap = min(box[2], right) - max(box[0], left)
    return (
        box[1] <= (bottom + top) / 2 <= box[3] and overlap > 0 and overlap >= 0.5 * min(right - left, box[2] - box[0])
    )


def _claim_uncovered_span(
    native: str,
    covered: bytearray,
    value: str,
    boundaries: list[tuple[int, int]] | None = None,
) -> bool:
    """Claim the first non-overlapping native match, optionally aligned to whole token boundaries."""
    if not value:
        return False
    if boundaries is not None:
        candidates = (start for start, end in boundaries if end - start == len(value) and native[start:end] == value)
    else:

        def _starts():
            pos = native.find(value)
            while pos >= 0:
                yield pos
                pos = native.find(value, pos + 1)

        candidates = _starts()
    for start in candidates:
        end = start + len(value)
        if not any(covered[start:end]):
            covered[start:end] = b'\x01' * len(value)
            return True
    return False


def _boxed_code_matches(source: str, fragments: list[str]) -> bool:
    """Accept complete corroboration; retain the bounded layout reorder recovery."""
    if not _boxed_code_kind(source) or not fragments or not all(_clean(part) for part in fragments):
        return False
    native = _compact(source)
    decoded = ''.join(_compact(part) for part in fragments)
    if Counter(native) != Counter(decoded):
        return False
    return all(_compact(token) in native for part in fragments for token in part.split())


def _boxed_code_corroborated(source: str, fragments: list[str]) -> bool:
    """Recover omitted native lines with non-overlapping, whole-token proof.

    Layout fragments can split a native identifier, or omit an inline comment
    and reorder its text as a heading. Permit a split only when the fragments
    collectively cover the complete native token. Never accept a shortened
    number, a changed identifier, or a repeated fragment.
    """
    if not _boxed_code_kind(source) or not fragments or not all(_clean(part) for part in fragments):
        return False
    tokens = source.split()
    native = ''.join(tokens)
    boundaries: list[tuple[int, int]] = []
    offset = 0
    for token in tokens:
        boundaries.append((offset, offset + len(token)))
        offset += len(token)
    covered = bytearray(len(native))

    for part in fragments:
        if not _claim_uncovered_span(native, covered, ''.join(part.split())):
            if not all(_claim_uncovered_span(native, covered, token, boundaries=boundaries) for token in part.split()):
                return False
    complete = 0
    for start, end in boundaries:
        count = sum(covered[start:end])
        if count and count != end - start:
            return False
        if count:
            complete += 1
    return complete >= 3 and sum(covered) * 2 >= len(native)


def _sparse_property_output_matches(
    source: str,
    selected: list[tuple[int, Any]],
    textpage: Any,
    box: tuple[float, float, float, float],
    width: float,
    height: float,
) -> bool:
    """Use a verified native region rather than unreliable individual OCR boxes.

    All surviving layout fragments must be literal, non-overlapping pieces of
    the native region. The command and at least one complete bracketed value
    must be corroborated. This permits split identifiers and omitted comments
    without accepting changed digits or unrelated prose.
    """
    lines = _property_output_lines(source)
    if not lines or len(selected) < 2:
        return False

    def _literal(value: str) -> str:
        return re.sub(r'\s+', '', value)

    native = _literal(source)
    covered = bytearray(len(native))
    # Longer fragments first: the same value or comment may occur twice.
    # A fragment may not claim a character already claimed by another node.
    fragments: list[str] = []
    for _, item in selected:
        fragment = getattr(item, 'text', '')
        bounds = _bounds(item.prov[0], height)
        if not _clean(fragment) or not _inside(bounds, width, height) or not _property_node_bounds(box, bounds):
            return False
        fragments.append(_literal(fragment))
    for fragment in sorted(fragments, key=len, reverse=True):
        if not _claim_uncovered_span(native, covered, fragment):
            return False

    prompt_end = len(_literal(lines[0]))
    if not all(covered[:prompt_end]):
        return False
    # Test the precise positions of values, not a substring that might be
    # an unrelated occurrence elsewhere in the region.
    for match in re.finditer(r':(\[[^\]]+\])', native[prompt_end:]):
        start, end = match.span(1)
        if all(covered[prompt_end + start : prompt_end + end]):
            return True
    return False


def _raise_if_property_output_unresolved(number: int, is_property_output: bool, reason: str) -> None:
    """Fail closed when a verified property-output region loses native fidelity."""
    if is_property_output:
        raise NativeCodeFidelityError(f'PDF page {number}: native property output reconciliation failed ({reason})')


def _collect_boxed_region_candidates(
    document: Any,
    number: int,
    box: tuple[float, float, float, float],
    width: float,
    height: float,
    is_property_output: bool,
) -> tuple[list[tuple[int, Any]], bool]:
    """Gather contiguous Docling leaf items covered by a proven code box."""
    items = list(document.iterate_items(page_no=number, traverse_pictures=True))
    selected: list[tuple[int, Any]] = []
    ambiguous = False
    for index, (item, _) in enumerate(items):
        prov = getattr(item, 'prov', [])
        overlaps = []
        for p in prov:
            if p.page_no != number:
                continue
            bounds = _bounds(p, height)
            if _inside(bounds, width, height) and _boxes_intersect(box, bounds):
                overlaps.append(bounds)
        if not overlaps:
            continue
        # Ignore only edge-touching nodes whose vertical center is outside
        # a proven property region. Normal code regions keep strict bounds.
        if is_property_output and len(overlaps) == 1 and not _property_node_bounds(box, overlaps[0]):
            if not box[1] <= (overlaps[0][1] + overlaps[0][3]) / 2 <= box[3]:
                continue
        label = _item_label(item)
        contained = len(overlaps) == 1 and (
            _property_node_bounds(box, overlaps[0])
            if is_property_output
            else _contains_box(box, overlaps[0], tolerance=1)
        )
        if (
            len(prov) != 1
            or not contained
            or label not in _ALLOWED_BOXED_NODE_LABELS
            or not isinstance(getattr(item, 'text', None), str)
            or item.children
            or _has_rich_annotations(item)
        ):
            ambiguous = True
            break
        selected.append((index, item))
    return selected, ambiguous


# ---------------------------------------------------------------------------
# Stage 3: Fidelity Repair (Text, Identifiers, Tables & Native Code Recovery)
# ---------------------------------------------------------------------------


def _join_wrapped_identifiers(source: str) -> str:
    """Rejoin hyphenated or underscored identifiers split across PDF visual wraps."""
    source = re.sub(r'(?<=[A-Za-z0-9_-])-[ \t]*\n[ \t]*(?=[A-Za-z0-9])', '-', source)
    return re.sub(r'(?<=\w)_[ \t]*\n[ \t]*(?=\w)', '_', source)


def _unwrap_native(source: str) -> str:
    """Join source line wraps in prose and table cells, not code blocks."""
    source = _join_wrapped_identifiers(_normalize_newlines(source))
    source = re.sub(r'(?<=\w)[ \t]*\n[ \t]*(?=_\w)', '', source)
    source = re.sub(r'(?<=\s)-[ \t]*\n[ \t]*(?=[A-Za-z])', '-', source)
    # Within an email, a domain can wrap at any character. Join only when
    # the result is a complete address and the break is inside that address.
    source = _EMAIL_WRAP.sub(
        lambda m: (
            m[1] + m[2]
            if _FULL_EMAIL.fullmatch(m[1] + m[2])
            and ('.' in m[2] or (len(m[1].rsplit('.', 1)[-1]) <= 2 and len(m[2]) <= 3))
            else m[0]
        ),
        source,
    )
    source = re.sub(r'(?<=[\u3400-\u9fff])[ \t]*\n[ \t]*(?=[\u3400-\u9fff])', '', source)
    return re.sub(r'\s+', ' ', source).strip()


def restore_code_lines(source: str) -> str:
    """Keep explicit command continuations and join wrapped technical tokens."""
    source = _join_wrapped_identifiers(_normalize_newlines(source))
    source = re.sub(r'(?m)^([├└]─)[ \t]*\n[ \t]*(?=\S)', r'\1 ', source)
    if re.match(r'^\s*(?:\$\s+)?run\s+[A-Za-z0-9_-]+(?:\s|$)', source):
        source = _restore_run_continuations(source)
    return source


def _restore_run_continuations(source: str) -> str:
    """Restore standalone backslash continuations, never quoted/escaped data."""
    out = []
    quote = None
    i = 0
    while i < len(source):
        ch = source[i]
        if ch == '\\' and quote != "'":
            # A backslash inside a double-quoted module argument is data.
            if quote is None and i > 0 and source[i - 1] in ' \t':
                tail = re.match(r'[ \t]*(?:\n[ \t]*)?(?=--[A-Za-z])', source[i + 1 :])
                if tail and tail.end() and ('\n' in tail[0] or tail[0].strip() == ''):
                    out.append('\\\n' + (tail[0].split('\n', 1)[1] if '\n' in tail[0] else '    '))
                    i += 1 + tail.end()
                    continue
            out.append(source[i : i + 2])
            i += 2
            continue
        if ch in {"'", '"'}:
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
        out.append(ch)
        i += 1
    return ''.join(out)


def _restore_corroborated_continuations(current: str, source: str) -> str:
    """Restore line breaks when both views contain the same explicit run continuations."""
    prefix = re.compile(r'^\s*(?:\$\s+)?run[ \t]+[^\\\r\n]+(?=[ \t]\\)')
    decoded, native = prefix.match(current), prefix.match(source)
    if not decoded or not native or _compact(decoded[0]) != _compact(native[0]):
        return current
    restored = _restore_run_continuations(current)
    native_breaks = re.findall(r'\\[ \t]*\r?\n[ \t]*(?=--[A-Za-z])', source)
    restored_breaks = re.findall(r'\\[ \t]*\n[ \t]*(?=--[A-Za-z])', restored)
    return restored if native_breaks and len(native_breaks) == len(restored_breaks) else current


def reconcile_text(current: str, source: str, *, code: bool = False) -> str:
    """Only change whitespace/underscores when the same region proves the text."""
    # PDFium uses U+FFFE in full-page text and U+0002 in bounded text
    # for some visually rendered discretionary hyphens. Accept the mapping
    # only if the existing layout text corroborates the literal hyphen.
    if '\ufffe' in source or '\x02' in source:
        if '-' not in current or _compact(current) != _compact(source):
            return _restore_corroborated_continuations(current, source) if code else current
        source = source.replace('\ufffe', '-').replace('\x02', '-')
    if not _clean(source) or not _compact(current) or _compact(current) != _compact(source):
        return _restore_corroborated_continuations(current, source) if code else current
    source = _normalize_newlines(source).strip()
    if code:
        return restore_code_lines(source)
    return _unwrap_native(source)


def _reconcile_identifiers(current: str, source: str) -> str:
    """Repair a unique technical identifier present in both forms of a region."""
    if not _clean(source):
        return current
    spellings: dict[str, set[str]] = {}
    for token in _TECHNICAL_IDENTIFIER.findall(source):
        spellings.setdefault(token.replace('_', ''), set()).add(token)
    for tokens in spellings.values():
        if len(tokens) != 1:
            continue
        token = next(iter(tokens))
        pattern = r'\b' + r'[ _\t]*'.join(token.split('_')) + r'\b'
        matches = list(re.finditer(pattern, current))
        if len(matches) == 1:
            start, end = matches[0].span()
            current = current[:start] + token + current[end:]
    return current


def _restore_line_spacing(
    region: list[list[tuple[str, float, float, float, float]]],
    native_lines: list[str],
    base: float,
    step: float,
) -> list[str]:
    """Reconstruct indentation and internal spacing from verified monospace glyph columns."""

    def _columns(distance: float) -> int:
        if not step or distance < 0:
            return 0
        count = round(distance / step)
        return count if 0 <= count <= 120 and abs(distance - count * step) <= 0.22 * step else 0

    restored: list[str] = []
    for glyphs, line in zip(region, native_lines):
        if not step:
            restored.append(line)
            continue
        first = next(i for i, g in enumerate(glyphs) if not g[0].isspace())
        parts = [' ' * _columns(glyphs[first][1] - base)]
        index = first
        while index < len(glyphs):
            ch = glyphs[index][0]
            if not ch.isspace():
                parts.append(ch)
                index += 1
                continue
            end = index + 1
            while end < len(glyphs) and glyphs[end][0].isspace():
                end += 1
            if end < len(glyphs):
                count = _columns(glyphs[end][1] - glyphs[index - 1][3])
                parts.append(' ' * max(1, end - index, count))
            index = end
        candidate = ''.join(parts)
        restored.append(candidate if candidate.split() == line.split() else line)
    return restored


def _merge_wrap_continuations(
    restored: list[str],
    region: list[list[tuple[str, float, float, float, float]]],
    left: float,
    base: float,
    step: float,
    right: float,
) -> list[str]:
    """Rejoin generic syntax-proven wrapped lines at the right margin of a code block."""
    result: list[str] = []
    for index, line in enumerate(restored):
        if index and result:
            previous = result[-1]
            last = next(g for g in reversed(region[index - 1]) if not g[0].isspace())
            following = list(region[index])
            while following and following[0][0].isspace():
                following.pop(0)
            word = []
            for glyph in following:
                if glyph[0].isspace():
                    break
                word.append(glyph)
            padding = max(0.0, base - left)
            wraps = (
                bool(word)
                and abs(word[0][1] - base) <= max(1.0, step)
                and last[3] + word[-1][3] - word[0][1] + step > right - padding
            )
            expression = re.match(r'^\s*[+-]?\s*[A-Za-z_]\w*\s*[:?+]?=\s*\$\(shell\b', previous)
            make_continuation = (
                expression
                and previous.count('(') > previous.count(')')
                and not any(ch in previous for ch in '\'"#\\')
                and re.fullmatch(r'\s*(?:[0-9]+|\$\([A-Za-z_]\w*\))(?:\s*[-+*/%]\s*[0-9]+)?\)+\s*', line)
                and (previous + line).count('(') == (previous + line).count(')')
            )
            mount_continuation = re.fullmatch(
                r'\s*(?:/|UUID=|LABEL=)\S+\s+/\S*\s+[A-Za-z0-9_.-]+', previous
            ) and re.fullmatch(r'\s*[\w.-]+(?:=[\w./:-]+)?(?:,[\w.-]+(?:=[\w./:-]+)?)+\s*', line)
            diff_annotation = re.match(r'^\s*[+-]\s*.*;\s+##\s+\S', previous) and re.fullmatch(
                r'\s*[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\s*', line
            )
            if wraps and (make_continuation or mount_continuation or diff_annotation):
                result[-1] = previous.rstrip() + ' ' + line.lstrip()
                continue
        result.append(line)
    return result


def _restore_boxed_lines(
    source: str,
    box: tuple[float, float, float, float],
    glyph_lines: list[list[tuple[str, float, float, float, float]]],
) -> str:
    """Recover horizontal spacing only when glyphs corroborate each physical line.

    PDF has no original source-line metadata. Keep ambiguous wrapping and
    indentation rather than inventing a compilable command.
    """
    left, bottom, right, top = box
    native_lines = source.splitlines()
    region = []
    for line in glyph_lines:
        glyphs = [g for g in line if left <= g[1] <= right and bottom <= g[2] <= top]
        if any(not g[0].isspace() for g in glyphs):
            region.append(glyphs)
    # Both character order and token boundaries must agree before changing
    # horizontal spacing; do not insert/remove spaces inside a native token.
    if (
        not region
        or len(region) != len(native_lines)
        or any(''.join(g[0] for g in glyphs).split() != line.split() for glyphs, line in zip(region, native_lines))
    ):
        return source
    spaces = [g[4] for glyphs in region for g in glyphs if g[0] == ' ' and g[4] > 0.2]
    step = median(spaces) if len(spaces) >= 2 else 0.0
    if step and any(abs(v - step) > 0.2 * step for v in spaces):
        step = 0.0
    base = min(next(g[1] for g in glyphs if not g[0].isspace()) for glyphs in region)
    restored = _restore_line_spacing(region, native_lines, base, step)
    merged = _merge_wrap_continuations(restored, region, left, base, step, right)
    candidate = '\n'.join(merged)
    return candidate if re.sub(r'\s+', '', candidate) == re.sub(r'\s+', '', source) else source


def _merge_one_split_code(document: Any, number: int, textpage: Any, width: float, height: float) -> bool:
    """Rejoin overlapping, adjacent code items only when their union proves every character."""
    items = list(document.iterate_items(page_no=number, traverse_pictures=True))
    for (item, _), (next_item, _) in pairwise(items):
        if (
            item.label != 'code'
            or next_item.label != 'code'
            or item.parent != next_item.parent
            or item.children
            or next_item.children
            or len(item.prov) != 1
            or len(next_item.prov) != 1
            or item.code_language != next_item.code_language
            or item.prov[0].page_no != number
            or next_item.prov[0].page_no != number
        ):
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
        bbox = type(first.bbox).enclosing_bbox(
            [first.bbox.to_bottom_left_origin(height), last.bbox.to_bottom_left_origin(height)]
        )
        corrected = reconcile_text(source, source, code=True)
        item.text = corrected
        item.orig = corrected
        item.prov = [first.model_copy(update={'bbox': bbox, 'charspan': (0, len(corrected))})]
        document.delete_items(node_items=[next_item])
        return True
    return False


def _merge_band_cell(parts: list[tuple[Any, Any]], idx: int, textpage: Any, height: float) -> Any | None:
    """Merge vertically split table cells within a validated ruled band, or return None on ambiguity."""
    cell = parts[0][0]
    if len(parts) > 1:
        nonempty = [p for p in parts if p[0].text.strip()]
        if nonempty:
            cell = nonempty[0][0]
        if any(p[0].column_header != cell.column_header or p[0].row_header != cell.row_header for p in nonempty):
            return None
        if not nonempty:
            return cell.model_copy(update={'start_row_offset_idx': idx, 'end_row_offset_idx': idx + 1})
        # Blank inferred cells need not have a meaningful bbox.
        left = min(p[1][0] for p in nonempty)
        right = max(p[1][2] for p in nonempty)
        bottom = min(p[1][1] for p in nonempty)
        top = max(p[1][3] for p in nonempty)
        current = ' '.join(p[0].text.strip() for p in nonempty)
        source = textpage.get_text_bounded(left, bottom, right, top)
        if _compact(source) != _compact(current):
            return None
        corrected = reconcile_text(current, source)
        if not _clean(corrected):
            return None
        bbox = cell.bbox
        origin = getattr(bbox.coord_origin, 'value', bbox.coord_origin)
        bbox = bbox.model_copy(
            update={
                'l': left,
                'r': right,
                't': height - top if origin == 'TOPLEFT' else top,
                'b': height - bottom if origin == 'TOPLEFT' else bottom,
            }
        )
        cell = cell.model_copy(update={'text': corrected, 'bbox': bbox})
    return cell.model_copy(update={'start_row_offset_idx': idx, 'end_row_offset_idx': idx + 1})


def reconcile_wrapped_rows(
    table: Any,
    textpage: Any,
    width: float,
    height: float,
    paths: list[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
) -> None:
    """Merge inferred rows only within the same native ruled band.

    Unruled, merged-cell or ambiguous tables retain their original structure.
    """
    data = table.data
    cells = list(data.table_cells)
    nrows, ncols = data.num_rows, data.num_cols
    if not (2 <= nrows <= 200 and 1 <= ncols <= 40) or not cells or len(cells) > nrows * ncols:
        return
    grid: dict[tuple[int, int], tuple[Any, tuple[float, float, float, float] | None]] = {}
    for cell in cells:
        row, col = cell.start_row_offset_idx, cell.start_col_offset_idx
        bounds = _box_bounds(cell.bbox, height)
        if (
            (cell.text.strip() and not _inside(bounds, width, height))
            or cell.row_span != 1
            or cell.col_span != 1
            or (row, col) in grid
            or not (0 <= row < nrows and 0 <= col < ncols)
        ):
            return
        grid[row, col] = (cell, bounds)
    rules = _horizontal_rules(paths, box)
    if len(rules) < 3:
        return
    bands = []
    for row in range(nrows):
        centers = [
            (bounds[1] + bounds[3]) / 2
            for col in range(ncols)
            if (row, col) in grid
            for cell, bounds in [grid[row, col]]
            if cell.text.strip()
        ]
        candidates = {
            i for center in centers for i in range(len(rules) - 1) if rules[i + 1] + 0.5 < center < rules[i] - 0.5
        }
        if not centers or len(candidates) != 1:
            return
        band = candidates.pop()
        if any(not rules[band + 1] + 0.5 < center < rules[band] - 0.5 for center in centers):
            return
        bands.append(band)
    if bands != sorted(bands) or len(set(bands)) == nrows:
        return
    new_cells = []
    for idx, band in enumerate(dict.fromkeys(bands)):
        rows = [row for row, value in enumerate(bands) if value == band]
        for col in range(ncols):
            parts = [grid[row, col] for row in rows if (row, col) in grid]
            if not parts:
                return
            merged_cell = _merge_band_cell(parts, idx, textpage, height)
            if merged_cell is None:
                return
            new_cells.append(merged_cell)
    data.table_cells = new_cells
    data.num_rows = len(set(bands))


def reconcile_table(table: Any, textpage: Any, width: float, height: float) -> None:
    """Use each cell's own native coordinates; never move data across cells."""
    for cell in table.data.table_cells:
        current = getattr(cell, 'text', None)
        box = _box_bounds(getattr(cell, 'bbox', None), height)
        if not isinstance(current, str) or not current.strip() or not _inside(box, width, height):
            continue
        source = textpage.get_text_bounded(*box)
        cell.text = reconcile_text(current, source)


# ---------------------------------------------------------------------------
# Stage 4: Canonical Document Projection
# ---------------------------------------------------------------------------


def _set_code_language(item: Any, source: str) -> None:
    """Use only language identifiers supported by the installed Docling model."""
    kind = _boxed_code_kind(source)
    current = getattr(item, 'code_language', None)
    if kind not in _LANGUAGE_ALIASES or current is None:
        return
    # Some versions expose a string, others a ProgrammingLanguage enum.
    # Never synthesize an enum value that the serializer does not support.
    members = getattr(type(current), '__members__', {})
    if str(getattr(current, 'value', current)).lower() not in {'unknown', 'text', 'none', ''}:
        return
    for name, member in members.items():
        if name.lower() in _LANGUAGE_ALIASES[kind] or str(member.value).lower() in _LANGUAGE_ALIASES[kind]:
            item.code_language = member
            return


def _replace(document: Any, item: Any, source: str, kind: str, provenance: Any) -> None:
    from docling_core.types.doc import CodeItem, SectionHeaderItem

    fields = dict(
        self_ref='#',
        text=source,
        orig=source,
        prov=[provenance.model_copy(update={'charspan': (0, len(source))})],
        content_layer=item.content_layer,
    )
    new_item = SectionHeaderItem(level=1, **fields) if kind == 'heading' else CodeItem(**fields)
    if kind == 'code':
        _set_code_language(new_item, source)
    document.replace_item(new_item=new_item, old_item=item)


def _update_item_text_only(item: Any, provenance: Any, text: str) -> None:
    # Retain original extractor text and avoid claiming a charspan against a different length.
    item.text = text
    item.prov = [provenance.model_copy(update={'charspan': (0, len(text))})]


def _reconcile_page_items(ctx: _PageContext) -> None:
    """Reconcile tables, plain text items, identifiers, and single-line assignments."""
    items = list(ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=True))
    for item, _ in items:
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None:
            continue
        prov_item, box = resolved
        label = _item_label(item)
        if label in {'table', 'document_index'} and getattr(item, 'data', None):
            reconcile_wrapped_rows(item, ctx.textpage, ctx.width, ctx.height, ctx.paths, box)
            reconcile_table(item, ctx.textpage, ctx.width, ctx.height)
            continue
        if label == 'picture':
            continue
        current = getattr(item, 'text', None)
        if not isinstance(current, str) or item.children:
            continue
        source = _bounded_text(ctx.textpage, box)
        left, bottom, right, top = box
        descenders = ctx.textpage.get_text_bounded(left, max(0, bottom - 1.5), right, top)
        if (
            descenders.count('_') > source.count('_')
            and _clean(descenders)
            and _compact(descenders) == _compact(current)
        ):
            source = descenders
        corrected = reconcile_text(current, source, code=label == 'code')
        if corrected == current:
            corrected = _reconcile_identifiers(current, source)
        if (
            label in {'text', 'paragraph'}
            and _assignment(corrected)
            and not getattr(item, 'hyperlink', None)
            and not getattr(item, 'formatting', None)
            and _clean(source)
            and _compact(current) == _compact(source)
        ):
            _replace(ctx.document, item, corrected, 'code', prov_item)
        elif corrected != current:
            _update_item_text_only(item, prov_item, corrected)


def _reconcile_boxed_code(
    document: Any,
    number: int,
    textpage: Any,
    width: float,
    height: float,
    boxes: list[tuple[float, float, float, float]],
    images: list[tuple[float, float, float, float]],
) -> None:
    """Recover one code item from a bounded native background and its layout fragments."""
    glyph_lines = None
    for box in boxes:
        if any(_boxes_intersect(box, image) for image in images):
            continue
        source = _bounded_text(textpage, box)
        if not source or len(source) > 20000:
            continue
        property_output = bool(_property_output_lines(source))
        selected, ambiguous = _collect_boxed_region_candidates(document, number, box, width, height, property_output)
        if ambiguous or not selected:
            _raise_if_property_output_unresolved(number, property_output, 'ambiguous region')
            continue
        first_index, first = selected[0]
        if any(index != first_index + offset for offset, (index, _) in enumerate(selected)):
            _raise_if_property_output_unresolved(number, property_output, 'noncontiguous layout')
            continue
        same_parent = all(item.parent == first.parent for _, item in selected)
        fragments = [item.text for _, item in selected]
        if property_output:
            # A complete existing code node can be accepted directly. For
            # sparse fragments, require the stronger literal property proof
            # even when Docling gave the leaves different parent groups.
            exact = len(selected) == 1 and re.sub(r'\s+', '', first.text) == re.sub(r'\s+', '', source)
            literal = _sparse_property_output_matches(source, selected, textpage, box, width, height)
            same_layer = all(
                getattr(item, 'content_layer', None) == getattr(first, 'content_layer', None) for _, item in selected
            )
            if not same_layer or not (exact or literal):
                _raise_if_property_output_unresolved(number, property_output, 'unverified fragments')
                continue
        elif not same_parent or not (
            _boxed_code_matches(source, fragments) or _boxed_code_corroborated(source, fragments)
        ):
            continue
        if glyph_lines is None:
            glyph_lines = _native_glyph_lines(textpage)
        source = _restore_boxed_lines(source, box, glyph_lines)
        prov = first.prov[0]
        bbox = prov.bbox.to_bottom_left_origin(height).model_copy(update=dict(zip(('l', 'b', 'r', 't'), box)))
        provenance = prov.model_copy(update={'bbox': bbox, 'charspan': (0, len(source))})
        if len(selected) == 1 and _item_label(first) == 'code':
            first.text = source
            first.orig = source
            first.prov = [provenance]
            _set_code_language(first, source)
            continue
        _replace(document, first, source, 'code', provenance)
        if len(selected) > 1:
            document.delete_items(node_items=[item for _, item in selected[1:]])


def _reconcile_text_pictures(ctx: _PageContext) -> None:
    """Promote text-only pictures cleanly after structural edits, deduplicating siblings."""
    for item, _ in list(ctx.document.iterate_items(page_no=ctx.number)):
        if _item_label(item) != 'picture':
            continue
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None:
            continue
        prov_item, box = resolved
        if any(getattr(item, key, None) for key in _RICH_ANNOTATION_FIELDS):
            continue
        source = _bounded_text(ctx.textpage, box)
        kind = picture_text_kind(source, box, ctx.images)
        if not kind or not _picture_children_match(ctx.document, item, source, kind):
            continue
        # A matching sibling can already represent this exact region.
        duplicate = False
        for other, _ in ctx.document.iterate_items(page_no=ctx.number):
            other_prov = getattr(other, 'prov', [])
            if (
                other is item
                or len(other_prov) != 1
                or getattr(other, 'parent', None) != item.parent
                or not isinstance(getattr(other, 'text', None), str)
                or _picture_key(other.text, kind) != _picture_key(source, kind)
            ):
                continue
            other_box = _bounds(other_prov[0], ctx.height)
            if _inside(other_box, ctx.width, ctx.height) and _overlap_fraction(box, other_box) >= 0.9:
                duplicate = True
                if kind == 'code':
                    _update_item_text_only(other, other_prov[0], reconcile_text(source, source, code=True))
                break
        if duplicate:
            ctx.document.delete_items(node_items=[item])
        else:
            _replace(ctx.document, item, reconcile_text(source, source, code=kind == 'code'), kind, prov_item)


@dataclass(frozen=True)
class _PageItemPipelineContext(_PageContext):
    """Per-page pipeline context including the live mutable Docling document."""

    document: Any = None


def reconcile_native_document(path: Any, document: Any) -> None:
    """Use Docling's reading order and bbox; PDFium supplies native characters.

    Pipeline per page: raw extraction -> structure validation -> fidelity repair
    -> canonical item projection. Ambiguous regions retain layout output.
    """
    if not hasattr(document, 'iterate_items'):
        return
    import pypdfium2 as pdfium

    from foundation.document_progress import emit_document_progress

    pdf = pdfium.PdfDocument(str(path))
    try:
        numbers = sorted(document.pages)
        for completed, number in enumerate(numbers, 1):
            page = pdf[number - 1]
            try:
                textpage = page.get_textpage()
                try:
                    raw_ctx = _extract_page_context(page, document, number, textpage)
                    if raw_ctx is None:
                        continue
                    ctx = _PageItemPipelineContext(
                        number=raw_ctx.number,
                        width=raw_ctx.width,
                        height=raw_ctx.height,
                        textpage=raw_ctx.textpage,
                        images=raw_ctx.images,
                        paths=raw_ctx.paths,
                        document=document,
                    )
                    while _merge_one_split_code(document, number, textpage, ctx.width, ctx.height):
                        pass
                    _reconcile_page_items(ctx)
                    # Recover entire native code regions last; individual text
                    # reconciliation must not flatten their restored indentation.
                    _reconcile_boxed_code(
                        document,
                        number,
                        textpage,
                        ctx.width,
                        ctx.height,
                        _native_code_backgrounds(page, ctx.width, ctx.height),
                        ctx.images,
                    )
                    _reconcile_text_pictures(ctx)
                finally:
                    textpage.close()
            finally:
                page.close()
                emit_document_progress('reconciling', completed=completed, total=len(numbers))
    finally:
        pdf.close()


# ---------------------------------------------------------------------------
# Stage 5: Search Index Eligibility Helpers
# ---------------------------------------------------------------------------


def canonical_search_blocks(document: Any) -> list[dict[str, Any]]:
    """Extract clean, page-attributed canonical blocks for downstream search indexing."""
    if not hasattr(document, 'iterate_items'):
        return []
    blocks: list[dict[str, Any]] = []
    for item, _ in document.iterate_items(traverse_pictures=True):
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or not _clean(text):
            continue
        prov = getattr(item, 'prov', None) or ()
        page_no = getattr(prov[0], 'page_no', None) if len(prov) == 1 else None
        blocks.append({'label': str(_item_label(item)), 'page_no': page_no, 'text': text.strip()})
    return blocks
