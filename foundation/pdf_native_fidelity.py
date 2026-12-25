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

from foundation.pdf_table_fidelity import (
    _horizontal_rules,
    _merge_band_cell,
    _vertical_rules,
    reconcile_table,
    reconcile_wrapped_rows,
    split_merged_columns,
)


__all__ = [
    '_horizontal_rules',
    '_merge_band_cell',
    '_vertical_rules',
    'reconcile_table',
    'reconcile_wrapped_rows',
    'split_merged_columns',
]


_TECHNICAL_IDENTIFIER = re.compile(r'\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b')
_PROPERTY_OUTPUT = re.compile(r'^\s*\[[\w.-]+\]:\s*\[[^\]\r\n]*\](?:[ \t]+#.*)?\s*$')
_EMAIL_WRAP = re.compile(r"([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)[ \t]*\n[ \t]*([A-Za-z0-9.-]+)")
_FULL_EMAIL = re.compile(r'[^@\s]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}')
_RICH_ANNOTATION_FIELDS = ('captions', 'references', 'footnotes')
_ALLOWED_BOXED_NODE_LABELS = frozenset({'code', 'text', 'paragraph', 'section_header', 'title', 'list_item'})
_PROMPT_RE = re.compile(r'(?:^|[\s:/\w.-])[$#]\s+\S')
_DIFF_CMD_RE = re.compile(r'(?:^|[$#]\s+)(?:git\s+diff(?:\s|$)|diff\s+--git\s+)')
_DIFF_HEADER_RE = re.compile(r'^(?:---\s+a/|---\s+/dev/null|\+\+\+\s+b/|@@\s+-\d+)')
_PATH_LABEL_RE = re.compile(r'^(?:[\w.-]+/)+[\w.-]+:?$')
_MOUNT_RECORD_RE = re.compile(r'^(?:/|UUID=|LABEL=)\S+\s+/\S*\s+[A-Za-z0-9_.-]+(?:\s|$)')
_SHELL_CMD_RE = re.compile(
    r'^(?:(?:sudo|env)\s+)?(?:'
    r'source|lunch|make|mm|mma|adb|fastboot|git|repo|chmod|chown|cp|mv|rm|mkdir|cd|export|unset|'
    r'tar|unzip|zip|curl|wget|python3?|bash|sh|grep|sed|awk|find|cat|echo|ls|ln|patch|keytool|openssl|'
    r'apksigner|zipalign|aapt2?|avbtool|simg2img|img2simg|java|run\s+(?:cts|gts|vts|sts|tvts|retry)|'
    r'am|pm|wm|settings|cmd|getprop|setprop|dumpsys|logcat|dmesg|lsusb|whereis|which|write_key|'
    r'\./[\w./-]+|(?:[\w.-]+/)+[\w.-]+(?=\s+[\w./\'"-])|>\s+(?:[A-Z]\w+TestCases|run\s+|list\s+)'
    r')(?:\s|$|=)'
)
_MAKE_DIRECTIVE_RE = re.compile(
    r'^(?:ifeq|ifneq|ifdef|ifndef|else|endif|include|-include|\$\(call\s+|\$\(eval\s+)'
)
_XML_TAG_RE = re.compile(r'^<\??(?!details\b|summary\b)[A-Za-z_][\w:.-]*(?:[\s/>]|$)', re.I)
_TEST_CASE_RE = re.compile(r'^[A-Za-z0-9_./-]+#[A-Za-z0-9_./-]+(?:\[[^\]]*\])?(?:\s|$)')
_LOG_ERROR_RE = re.compile(
    r'^(?:(?:报错信息|报错\s*log|测试报错)\d*\s*[：:]|(?:[VDIWEF]/[\w.-]+|[VDIWEF]\s+[A-Z][\w.-]+):\s|'
    r'error:\s|FAILED:\s|fatal:\s|warning:\s|'
    r'test\s+failed\b|command\s+failed\b|permission\s+denied\b|no\s+such\s+file\b)',
    re.I,
)
_EXCEPTION_RE = re.compile(
    r'(?:java\.lang\.\w*(?:Exception|Error)|RuntimeError:|Assertion(?:Failed)?Error:|syntax error:)'
)
_PACKAGE_OR_FEATURE_RE = re.compile(r'^(?:package:/\S+=\S+|feature:[a-z0-9_.-]+(?:=\S+)?)$')
_DOTTED_ANDROID_ID_RE = re.compile(r'^(?:android|com|org)\.[a-z0-9_.-]+(?:=[^\s]+)?$')
_PATH_INLINE_ASSIGN_RE = re.compile(r'^/?(?:[\w.-]+/)+[\w.-]+:\s*[A-Za-z_][\w.-]*\s*(?::=|\?=|\+=|=)\s*\S+')
_DEEP_OR_FILE_PATH_RE = re.compile(
    r'^/?(?:[\w.-]+/){2,}[\w.-]+:?$'
    r'|^/?(?:[\w.-]+/)+[\w.-]+\.(?:patch|diff|mk|xml|apk|zip|sh|prop|pem|ko|dtsi|c|h|py|json|txt|cfg|conf|rc)$'
)
_TREE_LINE_RE = re.compile(r'^[├└│]')
_CALLOUT_EMOJI_PREFIX_RE = re.compile(r'^[📖💡⚠📌📝🔔]')
_PAGE_NUMBER_ONLY_RE = re.compile(r'^[-—–·\s]*(?:第\s*)?\d+(?:\s*/\s*\d+)?(?:\s*页)?[-—–·\s]*$')
_URL_WRAP_RE = re.compile(r'(https?://[^\s\u3400-\u9fff]+)[ \t]*\n[ \t]*([A-Za-z0-9._~:/?#\[\]@!$&\'()*+,;=%-]+)')
_UNDERSCORE_SPACE_RE = re.compile(r'(?<=[A-Za-z0-9])(?:[ \t]+_[ \t]*|[ \t]*_[ \t]+)(?=[A-Za-z0-9])')
_NEW_LIST_OR_ITEM_START_RE = re.compile(
    r'^(?:（\d+）|\(\d+\)|\d+[.、)）]\s*|[•·▪■□●○✅❌📖💡⚠📌📝]|注\s*\d*\s*[：:]|方法\s*\d*\s*[：:])'
)
_QUOTE_DASH_TRANSLATE = str.maketrans({
    '\u201c': '"',
    '\u201d': '"',
    '\u2018': "'",
    '\u2019': "'",
    '\u2013': '-',
    '\u2014': '-',
    '\uff1a': ':',
    '\uff0c': ',',
    '\uff1b': ';',
    '\uff01': '!',
    '\uff1f': '?',
    '\uff08': '(',
    '\uff09': ')',
    '\ufffe': '-',
    '\x02': '-',
})
_HEADING_PREFIX_RE = re.compile(r'^\s*\d+(?:[.．]\d+)*(?:[.．、\s]*|\s+)')
_LANGUAGE_ALIASES = {
    'shell': {'shell', 'bash', 'sh'},
    'diff': {'diff', 'patch'},
    'makefile': {'makefile', 'make'},
    'xml': {'xml'},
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
    return re.sub(r'[\s_]+', '', value.translate(_QUOTE_DASH_TRANSLATE))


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


# Table rule & cell reconciliation helpers are imported from foundation.pdf_table_fidelity above.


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
    if not 1 <= len(lines) <= 500:
        return None
    if _CALLOUT_EMOJI_PREFIX_RE.match(lines[0]):
        return None
    has_diff_cmd = any(_DIFF_CMD_RE.search(line) for line in lines[:4])
    if len(lines) >= 2 and (
        (has_diff_cmd or any(_DIFF_HEADER_RE.match(line) for line in lines[:4]) or _PATH_LABEL_RE.fullmatch(lines[0]))
        and (has_diff_cmd or any(re.match(r'^[-+]\s*\S', line) for line in lines[1:]))
    ):
        return 'diff'
    if len(lines) >= 2 and _PROMPT_RE.search(lines[0]) and (
        any(re.match(r'^(?:\[[\w.]+]:|[\w.-]+:|\S+\s*[:?+]?=|[-+]\s*\S)', line) for line in lines[1:])
        or any(_PROMPT_RE.search(line) for line in lines[1:])
    ):
        return 'shell'
    if _XML_TAG_RE.match(lines[0]) and lines[-1].endswith('>'):
        return 'xml'
    if len(lines) >= 2 and _PATH_LABEL_RE.fullmatch(lines[0]) and _XML_TAG_RE.match(lines[1]) and lines[-1].endswith('>'):
        return 'xml'
    if any(_TEST_CASE_RE.match(line) for line in lines):
        return 'text'
    if len(lines) >= 2 and all(_PROPERTY_OUTPUT.fullmatch(line) for line in lines):
        return 'text'
    if any(_LOG_ERROR_RE.match(line) for line in lines[:3]) or any(_EXCEPTION_RE.search(line) for line in lines[:4]):
        return 'text'
    assignments = sum(_assignment(line) or bool(_PATH_INLINE_ASSIGN_RE.match(line)) for line in lines)
    make_directives = sum(bool(_MAKE_DIRECTIVE_RE.match(line)) for line in lines)
    if assignments and all(
        _assignment(line)
        or _PATH_INLINE_ASSIGN_RE.match(line)
        or _MAKE_DIRECTIVE_RE.match(line)
        or line.startswith('#')
        or _PATH_LABEL_RE.fullmatch(line)
        or line.endswith('\\')
        or re.fullmatch(r'[\w./:=-]+(?:\s*\\)?', line)
        for line in lines
    ):
        return 'makefile'
    if make_directives >= 1 and (
        assignments >= 1 or any(tok in line for line in lines for tok in ('PRODUCT_', 'BOARD_', 'TARGET_', 'LOCAL_'))
    ):
        return 'makefile'
    if any(_PATH_INLINE_ASSIGN_RE.match(line) for line in lines[:3]):
        return 'makefile'
    # A file-path label and multiple concrete configuration records are
    # technical evidence even when a single region mixes several file types.
    if (
        len(lines) >= 2
        and _PATH_LABEL_RE.fullmatch(lines[0])
        and sum(bool(_assignment(line) or _MOUNT_RECORD_RE.match(line)) for line in lines[1:]) >= 2
    ):
        return 'text'
    if not any(ch in source for ch in '。！？') and (
        _PROMPT_RE.search(lines[0])
        or _SHELL_CMD_RE.match(lines[0])
        or (len(lines) >= 2 and sum(bool(_SHELL_CMD_RE.match(line) or _PROMPT_RE.search(line)) for line in lines) >= 2)
    ):
        return 'shell'
    if len(lines) >= 2 and any(_PROMPT_RE.search(line) for line in lines[1:]):
        return 'shell'
    if len(lines) == 1 and (
        _DEEP_OR_FILE_PATH_RE.fullmatch(lines[0]) or _PACKAGE_OR_FEATURE_RE.fullmatch(lines[0])
    ):
        return 'text'
    if len(lines) >= 2 and all(
        _PATH_LABEL_RE.fullmatch(line)
        or _TREE_LINE_RE.match(line)
        or _PACKAGE_OR_FEATURE_RE.fullmatch(line)
        or _DOTTED_ANDROID_ID_RE.fullmatch(line)
        for line in lines
    ) and not all(line.startswith(('http://', 'https://')) for line in lines):
        return 'text'
    if (
        len(lines) >= 2
        and any(re.match(r'^[a-zA-Z_][\w-]*\s*=\s*[^=\n]+', line) for line in lines[:2])
        and any(ch in source for ch in '{}();')
    ):
        return 'text'
    if (
        len(lines) >= 2
        and any(re.match(r'^(?:解决方法|报告|日志)\d*\s*[：:]', line) for line in lines[:2])
        and any(re.search(r'(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|\'[a-z0-9_-]+\'|--[a-z0-9-]+|:=)', line) for line in lines)
    ):
        return 'text'
    if len(lines) >= 3 and sum(bool(re.match(r'^(?:测试项|提示|\d+[.、)])', line)) for line in lines) >= 3:
        return 'text'
    if source.count('→') >= 3:
        return 'text'
    if len(lines) >= 3 and sum(line.startswith(('✅', '❌', '✓', '✔', '✗', '✘', '✕', '✖')) for line in lines) >= 3:
        return 'text'
    if len(lines) >= 2 and re.match(r'^Module\s+Size\s+Used\s+by$', lines[0]):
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
    tokens = source.translate(_QUOTE_DASH_TRANSLATE).split()
    native = ''.join(tokens)
    boundaries: list[tuple[int, int]] = []
    offset = 0
    for token in tokens:
        boundaries.append((offset, offset + len(token)))
        offset += len(token)
    covered = bytearray(len(native))

    for part in fragments:
        normalized_part = part.translate(_QUOTE_DASH_TRANSLATE)
        if not _claim_uncovered_span(native, covered, ''.join(normalized_part.split())):
            if not all(
                _claim_uncovered_span(native, covered, token, boundaries=boundaries)
                for token in normalized_part.split()
            ):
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
    source: str = '',
) -> tuple[list[tuple[int, Any]], bool]:
    """Gather contiguous Docling leaf items covered by a proven code box."""
    items = list(document.iterate_items(page_no=number, traverse_pictures=True))
    selected: list[tuple[int, Any]] = []
    ambiguous = False
    leaf_index = -1
    compact_source = _compact(source) if source else ''
    for item, _ in items:
        prov = getattr(item, 'prov', [])
        if not prov and getattr(item, 'children', None):
            # Ignore layout container nodes (e.g. ListGroup wrapping +/- lines inside a code box)
            # so contiguity tracks actual content leaves rather than tree wrappers.
            continue
        leaf_index += 1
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
        # a proven property region. Normal code regions keep strict bounds
        # with modest padding tolerance for rounded vector code boxes.
        if is_property_output and len(overlaps) == 1 and not _property_node_bounds(box, overlaps[0]):
            if not box[1] <= (overlaps[0][1] + overlaps[0][3]) / 2 <= box[3]:
                continue
        label = _item_label(item)
        # Skip tiny inline glyph/emoji pictures (e.g. ✅/❌ rendered as ~10x10pt icons)
        # inside a proven wide code box; genuine diagrams are much larger.
        if (
            label == 'picture'
            and not is_property_output
            and len(overlaps) == 1
            and (overlaps[0][2] - overlaps[0][0]) <= 20.0
            and (overlaps[0][3] - overlaps[0][1]) <= 20.0
            and (box[2] - box[0]) >= 120.0
            and _contains_box(box, overlaps[0], tolerance=6)
        ):
            continue
        contained = len(overlaps) >= 1 and len(overlaps) == len(prov) and all(
            _property_node_bounds(box, b) if is_property_output else _contains_box(box, b, tolerance=6)
            for b in overlaps
        )
        # Allow a bare-URL hyperlink inside a code box when the URL text is
        # already present verbatim in the native source (e.g. Gerrit links in
        # git diff boxes), while still blocking captions/footnotes/references.
        hyperlink = getattr(item, 'hyperlink', None)
        blocking_annotation = any(getattr(item, key, None) for key in _RICH_ANNOTATION_FIELDS) or (
            bool(hyperlink) and (not compact_source or _compact(str(hyperlink)) not in compact_source)
        )
        if (
            (is_property_output and len(prov) != 1)
            or not contained
            or label not in _ALLOWED_BOXED_NODE_LABELS
            or not isinstance(getattr(item, 'text', None), str)
            or item.children
            or blocking_annotation
        ):
            ambiguous = True
            break
        selected.append((leaf_index, item))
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
    # Rejoin URLs wrapped across lines (e.g. narrow table cells) before
    # collapsing remaining line breaks to spaces.
    prev = None
    while prev != source:
        prev = source
        source = _URL_WRAP_RE.sub(r'\1\2', source)
    source = re.sub(
        r'(?<=[\u3400-\u9fff\u3000-\u303f\uff00-\uffef])[ \t]*\n[ \t]*(?=[\u3400-\u9fff\u3000-\u303f\uff00-\uffef])',
        '',
        source,
    )
    source = re.sub(r'\s+', ' ', source).strip()
    source = _UNDERSCORE_SPACE_RE.sub('_', source)
    source = re.sub(r'[ \t]+(?=[”’）】》」』、，。；：！？])', '', source)
    source = re.sub(r'(?<=[“‘（【《「『])[ \t]+', '', source)
    return source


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
    # when layout corroborates either the hyphen or a hyphen-dropped wrap.
    if '\ufffe' in source or '\x02' in source:
        hyphenated = source.replace('\ufffe', '-').replace('\x02', '-')
        dropped = source.replace('\ufffe', '').replace('\x02', '')
        if (_compact(current) == _compact(hyphenated) and '-' in current) or _compact(current) == _compact(dropped):
            source = hyphenated
        else:
            return _restore_corroborated_continuations(current, source) if code else current
    if not _clean(source) or not _compact(current):
        return _restore_corroborated_continuations(current, source) if code else current
    if _compact(current) != _compact(source) and _compact(current) != _compact(source.replace('-', '')):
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
    """Reconstruct indentation and internal spacing from verified glyph geometry."""

    def _indent_columns(distance: float) -> int:
        if not step or distance < 0.5 * step:
            return 0
        count = round(distance / step)
        return count if 0 <= count <= 120 else 0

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
        indent = ' ' * _indent_columns(glyphs[first][1] - base)
        parts = [indent]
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
        restored.append(candidate if candidate.split() == line.split() else indent + line.lstrip())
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


def _estimate_space_step(region: list[list[tuple[str, float, float, float, float]]]) -> float:
    """Estimate one-space horizontal step from inter-glyph gaps, space boxes, or ASCII widths."""
    # Prefer actual horizontal gap between adjacent non-space glyphs separated by a single space;
    # PDFium frequently reports zero/tight charbox width for space glyphs while preserving true gaps.
    gaps = [
        gs[j + 1][1] - gs[j - 1][3]
        for gs in region
        for j in range(1, len(gs) - 1)
        if gs[j][0] == ' '
        and not gs[j - 1][0].isspace()
        and not gs[j + 1][0].isspace()
        and 0.5 < (gs[j + 1][1] - gs[j - 1][3]) < 12.0
    ]
    if len(gaps) >= 2:
        med = median(gaps)
        if sum(1 for v in gaps if abs(v - med) <= 0.35 * med) / len(gaps) >= 0.6:
            return med
    spaces = [g[4] for glyphs in region for g in glyphs if g[0] == ' ' and g[4] > 0.2]
    if len(spaces) >= 2:
        med = median(spaces)
        if sum(1 for v in spaces if abs(v - med) <= 0.35 * med) / len(spaces) >= 0.6:
            return med
    ascii_widths = [g[4] for glyphs in region for g in glyphs if '!' <= g[0] <= '~' and g[4] > 0.5]
    if len(ascii_widths) >= 4:
        return median(ascii_widths) * 0.6
    return 0.0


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
    if not region:
        return source

    def _norm_glyph_text(glyphs: list[tuple[str, float, float, float, float]]) -> str:
        return ''.join(g[0] for g in glyphs).replace('\ufffe', '-').replace('\x02', '-')

    step = _estimate_space_step(region)
    base = min(next(g[1] for g in glyphs if not g[0].isspace()) for glyphs in region)

    # Fast exact 1-to-1 line correspondence path (also enables wrap continuation merging).
    if len(region) == len(native_lines) and all(
        _norm_glyph_text(glyphs).split() == line.split() for glyphs, line in zip(region, native_lines)
    ):
        restored = _restore_line_spacing(region, native_lines, base, step)
        merged = _merge_wrap_continuations(restored, region, left, base, step, right)
        candidate = '\n'.join(merged)
        return candidate if re.sub(r'\s+', '', candidate) == re.sub(r'\s+', '', source) else source

    # Fallback alignment when PDFium joined soft-hyphenated wrapped lines or minor space tokens differ:
    # consume 1..4 consecutive glyph lines matching each native line's compact characters and apply
    # verified leading indentation from the first physical line's leftmost glyph.
    if not step:
        return source
    aligned: list[tuple[list[tuple[str, float, float, float, float]] | None, str]] = []
    r_idx = 0
    for nline in native_lines:
        if not nline.strip():
            aligned.append((None, nline))
            continue
        nc = re.sub(r'\s+', '', nline)
        matched_first = None
        acc = ''
        for span in range(1, 5):
            if r_idx + span > len(region):
                break
            acc += re.sub(r'\s+', '', _norm_glyph_text(region[r_idx + span - 1]))
            if acc == nc:
                matched_first = region[r_idx]
                r_idx += span
                break
            if len(acc) > len(nc):
                break
        if matched_first is None:
            return source
        aligned.append((matched_first, nline))
    if r_idx != len(region):
        return source

    restored_lines: list[str] = []
    for first_gs, nline in aligned:
        if first_gs is None:
            restored_lines.append(nline)
            continue
        first_i = next(i for i, g in enumerate(first_gs) if not g[0].isspace())
        dist = first_gs[first_i][1] - base
        cols = round(dist / step) if dist >= 0.5 * step else 0
        indent = ' ' * (cols if 0 <= cols <= 120 else 0)
        restored_lines.append(indent + nline.lstrip())
    candidate = '\n'.join(restored_lines)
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


# Table reconciliation helpers live in foundation.pdf_table_fidelity (re-exported above).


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
            split_merged_columns(item, ctx.textpage, ctx.width, ctx.height, ctx.paths, box)
            reconcile_table(item, ctx.textpage, ctx.width, ctx.height, ctx.paths, box)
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
        # Preserve paragraph break when a short standalone parenthesized subheading
        # (e.g. "（3）开机向导 Wi-Fi 设置概率无法 skip") was merged with its body paragraph.
        if (
            label in {'text', 'paragraph'}
            and '\n' in _normalize_newlines(source)
            and not getattr(item, 'hyperlink', None)
        ):
            src_lines = [ln.strip() for ln in _normalize_newlines(source).splitlines() if ln.strip()]
            if (
                len(src_lines) >= 2
                and re.fullmatch(r'[（(]\d+[）)]\s*[^。！？；;，,：:]{2,48}', src_lines[0])
                and not src_lines[0].endswith(('-', '_', '/', '(', '（'))
                and not src_lines[1].startswith(('）', ')', '：', ':', '，', ',', '。', '报错'))
                and _compact(corrected) == _compact(source)
            ):
                corrected = f'{src_lines[0]}\n\n{_unwrap_native(chr(10).join(src_lines[1:]))}'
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


def _single_code_box_corroborated(source: str, current: str) -> bool:
    """Allow native multi-line recovery when a single CodeItem was flattened or column-scrambled."""
    if not _boxed_code_kind(source) or not _clean(current):
        return False
    a = re.sub(r'[\s_-]+', '', source.translate(_QUOTE_DASH_TRANSLATE))
    b = re.sub(r'[\s_-]+', '', current.translate(_QUOTE_DASH_TRANSLATE))
    if not a or not b:
        return False
    if a == b:
        return True
    common = sum((Counter(a) & Counter(b)).values())
    ratio = common / max(len(a), len(b))
    if len(source.splitlines()) > len(current.splitlines()):
        return ratio >= 0.92
    # Also recover when Docling fragmented multi-column terminal output (e.g. lsmod)
    # into more pieces than native lines while preserving >=95% of characters.
    return ratio >= 0.95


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
        if any(
            _boxes_intersect(box, image)
            and ((image[2] - image[0]) > 20.0 or (image[3] - image[1]) > 20.0)
            for image in images
        ):
            continue
        source = _bounded_text(textpage, box)
        if not source or len(source) > 20000:
            continue
        # PDFium emits U+0002 / U+FFFE for discretionary line-wrap hyphens in
        # bounded text. Normalize before candidate collection and matching.
        if '\x02' in source or '\ufffe' in source:
            source = source.replace('\ufffe', '-').replace('\x02', '-')
        property_output = bool(_property_output_lines(source))
        selected, ambiguous = _collect_boxed_region_candidates(
            document, number, box, width, height, property_output, source=source
        )
        if ambiguous or not selected:
            _raise_if_property_output_unresolved(number, property_output, 'ambiguous region')
            continue
        first_index, first = selected[0]
        if any(index != first_index + offset for offset, (index, _) in enumerate(selected)):
            _raise_if_property_output_unresolved(number, property_output, 'noncontiguous layout')
            continue
        same_layer = all(
            getattr(item, 'content_layer', None) == getattr(first, 'content_layer', None) for _, item in selected
        )
        compact_source = _compact(source)
        fragments = []
        for _, item in selected:
            text = item.text
            if _item_label(item) == 'list_item':
                marker = (getattr(item, 'marker', None) or '').strip()
                if marker in {'+', '-', '*', '✅', '❌', '✓', '✔', '✗', '✘', '✕', '✖'} and not text.lstrip().startswith(marker):
                    candidate = f'{marker} {text}'
                    if _compact(candidate) in compact_source:
                        text = candidate
            fragments.append(text)
        if property_output:
            # A complete existing code node can be accepted directly. For
            # sparse fragments, require the stronger literal property proof
            # even when Docling gave the leaves different parent groups.
            exact = len(selected) == 1 and re.sub(r'\s+', '', first.text) == re.sub(r'\s+', '', source)
            literal = _sparse_property_output_matches(source, selected, textpage, box, width, height)
            if not same_layer or not (exact or literal):
                _raise_if_property_output_unresolved(number, property_output, 'unverified fragments')
                continue
        elif not same_layer or not (
            _boxed_code_matches(source, fragments)
            or _boxed_code_corroborated(source, fragments)
            or (len(selected) == 1 and _item_label(first) == 'code' and _single_code_box_corroborated(source, first.text))
            or _single_code_box_corroborated(source, '\n'.join(fragments))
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
        if not kind:
            # Delete empty decorative/vector placeholder pictures that have no
            # raster image and no text, preventing "Image not available" noise.
            if (
                not any(_boxes_intersect(box, image_box) for image_box in ctx.images)
                and not source.strip()
                and not getattr(item, 'children', None)
            ):
                ctx.document.delete_items(node_items=[item])
            continue
        if not _picture_children_match(ctx.document, item, source, kind):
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


def _heading_key(text: str) -> str:
    normalized = unicodedata.normalize('NFKC', text or '')
    normalized = _HEADING_PREFIX_RE.sub('', normalized)
    return re.sub(r'[\s\W_]+', '', normalized).lower()


def _demote_false_heading(document: Any, item: Any, provenance: Any, *, bold: bool = True) -> None:
    """Demote a body-sized or colon-lead-in line misclassified as a section header."""
    from docling_core.types.doc import DocItemLabel, TextItem

    text = getattr(item, 'text', '')
    fields: dict[str, Any] = dict(
        self_ref='#',
        label=DocItemLabel.TEXT,
        text=text,
        orig=getattr(item, 'orig', text),
        prov=[provenance],
        content_layer=item.content_layer,
    )
    if bold:
        try:
            from docling_core.types.doc import Formatting

            fields['formatting'] = Formatting(bold=True)
        except Exception:
            pass
    document.replace_item(new_item=TextItem(**fields), old_item=item)


def _page_body_line_heights(document: Any, page_no: int, width: float, height: float) -> list[float]:
    heights: list[float] = []
    for item, _ in document.iterate_items(page_no=page_no, traverse_pictures=False):
        if _item_label(item) not in {'text', 'paragraph'}:
            continue
        resolved = _single_page_bounds(item, page_no, width, height)
        if resolved is None:
            continue
        _, box = resolved
        text = getattr(item, 'text', '') or ''
        line_count = max(1, len([ln for ln in text.splitlines() if ln.strip()]))
        if line_count == 1 and 6.0 <= (box[3] - box[1]) <= 20.0:
            heights.append(box[3] - box[1])
    return heights


def _header_repeat_key(text: str) -> str:
    """Normalize a page_header text ignoring digits so running headers group together."""
    return re.sub(r'[\d\s\W_]+', '', unicodedata.normalize('NFKC', text or '')).lower()


def _iterate_all_layers(document: Any, **kwargs: Any) -> list[tuple[Any, int]]:
    """Iterate both BODY and FURNITURE layers so misclassified page_header items are visible."""
    from docling_core.types.doc import ContentLayer

    try:
        return list(
            document.iterate_items(
                included_content_layers={ContentLayer.BODY, ContentLayer.FURNITURE},
                **kwargs,
            )
        )
    except TypeError:
        return list(document.iterate_items(**kwargs))


def _rescue_false_page_headers(
    ctx: _PageItemPipelineContext,
    repeated_header_keys: set[str],
    code_boxes: list[tuple[float, float, float, float]],
    repeated_footer_keys: set[str] | None = None,
) -> None:
    """Promote unique page_header/page_footer body or code items misclassified as FURNITURE back to BODY."""
    from docling_core.types.doc import ContentLayer, DocItemLabel, TextItem

    footer_keys = repeated_footer_keys or set()
    for item, _ in _iterate_all_layers(ctx.document, page_no=ctx.number, traverse_pictures=False):
        label = _item_label(item)
        if label not in {'page_header', 'page_footer'}:
            continue
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or not text.strip() or item.children or _has_rich_annotations(item):
            continue
        stripped = text.strip()
        if _PAGE_NUMBER_ONLY_RE.fullmatch(stripped):
            continue
        key = _header_repeat_key(stripped)
        repeated = repeated_header_keys if label == 'page_header' else footer_keys
        if key and key in repeated:
            continue
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None:
            continue
        prov_item, box = resolved
        in_code_box = any(_contains_box(cb, box, tolerance=6) for cb in code_boxes)
        substantive = (
            in_code_box
            or len(stripped) >= 12
            or stripped.endswith(('：', ':', '。', '，', ',', '）', ')', '！', '？'))
            or bool(_boxed_code_kind(stripped))
        )
        if not substantive:
            continue
        new_item = TextItem(
            self_ref='#',
            label=DocItemLabel.TEXT,
            text=text,
            orig=getattr(item, 'orig', text),
            prov=[prov_item],
            content_layer=ContentLayer.BODY,
        )
        parent_cref = getattr(getattr(item, 'parent', None), 'cref', '')
        if parent_cref == '#/furniture':
            body_items = list(ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=False))
            if body_items:
                if label == 'page_header' and hasattr(ctx.document, 'insert_item_before_sibling'):
                    ctx.document.insert_item_before_sibling(new_item=new_item, sibling=body_items[0][0])
                    ctx.document.delete_items(node_items=[item])
                    continue
                if label == 'page_footer' and hasattr(ctx.document, 'insert_item_after_sibling'):
                    ctx.document.insert_item_after_sibling(new_item=new_item, sibling=body_items[-1][0])
                    ctx.document.delete_items(node_items=[item])
                    continue
        ctx.document.replace_item(new_item=new_item, old_item=item)


def _demote_false_code_blocks(ctx: _PageItemPipelineContext) -> None:
    """Demote callout notes or plain CJK prose misclassified as CodeItem back to TextItem."""
    from docling_core.types.doc import DocItemLabel, TextItem

    for item, _ in list(ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=False)):
        if _item_label(item) != 'code' or item.children or _has_rich_annotations(item):
            continue
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or not text.strip():
            continue
        stripped = text.strip()
        is_callout = bool(_CALLOUT_EMOJI_PREFIX_RE.match(stripped))
        is_formula_note = (
            '计算公式' in stripped
            and len(stripped) <= 260
            and len([ln for ln in stripped.splitlines() if ln.strip()]) <= 4
            and not any(tok in stripped for tok in ('$ ', 'git ', ':=', '+=', '<?', '</', '{', '}', '-->'))
        )
        is_plain_prose = (
            _boxed_code_kind(stripped) is None
            and len(stripped) <= 220
            and bool(re.search(r'[\u4e00-\u9fff]', stripped))
            and not any(tok in stripped for tok in ('$ ', 'git ', ':=', '+=', '<?', '</', '{', '}', '-->', '├──', '└──'))
            and stripped.endswith(('。', '！', '？', '）', ')'))
        )
        if not (is_callout or is_formula_note or is_plain_prose):
            continue
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None:
            continue
        prov_item, _ = resolved
        unwrapped = _unwrap_native(stripped)
        new_item = TextItem(
            self_ref='#',
            label=DocItemLabel.TEXT,
            text=unwrapped,
            orig=getattr(item, 'orig', stripped),
            prov=[prov_item.model_copy(update={'charspan': (0, len(unwrapped))})],
            content_layer=item.content_layer,
        )
        ctx.document.replace_item(new_item=new_item, old_item=item)


def _join_fragment_text(left_text: str, right_text: str) -> str:
    """Join two split prose/identifier fragments without corrupting CJK or identifier boundaries."""
    a = left_text.rstrip()
    b = right_text.lstrip()
    if not a:
        return b
    if not b:
        return a
    if a[-1] in '-_/.（(“‘"\'' or b[0] in '-_/.）)”’"\'：:，,。；;！？':
        return a + b
    if '\u4e00' <= a[-1] <= '\u9fff' and '\u4e00' <= b[0] <= '\u9fff':
        return a + b
    return f'{a} {b}'


def _should_merge_split_fragments(
    left_text: str,
    right_text: str,
    left_box: tuple[float, float, float, float],
    right_box: tuple[float, float, float, float],
    body_height: float,
    *,
    left_label: str,
    right_label: str,
) -> bool:
    """Detect intra-sentence or intra-identifier splits using PDF geometry and grammar cues."""
    a = left_text.strip()
    b = right_text.strip()
    if not a or not b:
        return False
    if _NEW_LIST_OR_ITEM_START_RE.match(b):
        return False
    line_h = max(body_height, 10.0)
    center_a = (left_box[1] + left_box[3]) / 2
    center_b = (right_box[1] + right_box[3]) / 2
    same_line = abs(center_a - center_b) <= max(line_h * 0.65, 6.5) and right_box[0] >= left_box[2] - 8.0
    vertical_gap = left_box[1] - right_box[3]
    is_torn_id = (a.endswith(('_', '-', '/')) and bool(re.match(r'^[A-Za-z0-9_./:-]', b))) or (
        bool(re.search(r'[A-Za-z0-9]$', a)) and b.startswith('_')
    )
    is_numbered_leadin = bool(re.match(r'^[（(]\d+[）)]', a)) or '报错' in a
    is_step_leadin = bool(re.match(r'^\d+\.\s+', a))
    if is_torn_id:
        min_gap = -max(line_h * 1.15, 14.0)
        max_gap = max(line_h * 2.2, 28.0)
    elif (is_numbered_leadin and b.endswith(('：', ':'))) or (is_step_leadin and b.startswith(('（', '('))):
        min_gap = -4.0
        max_gap = max(line_h * 1.9, 24.0)
    else:
        min_gap = -4.0
        max_gap = max(line_h * 1.45, 16.0)
    next_line = min_gap <= vertical_gap <= max_gap
    if not (same_line or next_line):
        return False

    # 1. Same visual line split (e.g. "（13）testZeroTouch_" + "zeroTouchWrapperLaunched 报错：...")
    if same_line:
        return True
    # 2. Identifier or path split across a line wrap (e.g. "/GMS-Test-" / "Suite/...", "ro.virtual_" / "ab.userspace...")
    if is_torn_id:
        return True
    # 3. Unclosed parenthesis or double quote in left fragment (e.g. "使能下面三个" / "宏）：")
    if a.count('（') > a.count('）') or a.count('(') > a.count(')') or (a.count('"') % 2 == 1):
        return True
    # 4. Incomplete lead-in sentence wrapped onto next line (e.g. "根据报错信息修改应用" / "android:targetSdkVersion：")
    is_standalone_paren_subheading = (
        bool(re.fullmatch(r'[（(]\d+[）)]\s*[^。！？；;，,：:]{2,48}', a))
        and '报错' not in a
        and not a.endswith(('-', '_', '/', '(', '（'))
        and not b.startswith(('）', ')', '：', ':', '，', ',', '。', '报错'))
    )
    if (
        not is_standalone_paren_subheading
        and (left_label != 'section_header' or is_numbered_leadin or (is_step_leadin and b.startswith(('（', '('))))
        and not a.endswith(('。', '！', '？', '：', ':', ';', '；', '）', ')'))
        and (
            b.endswith(('：', ':', '）', ')'))
            or (right_label == 'list_item' and len(b) <= 24 and b.endswith(('：', ':', '）', ')', '。')))
            or (re.search(r'[\u4e00-\u9fff]$', a) and re.match(r'^[a-zA-Z0-9_.:/"\'（(]', b))
        )
    ):
        return True
    # 5. Colon lead-in followed directly by a single-line file path or arrow navigation chain.
    if (
        left_label != 'section_header'
        and a.endswith(('：', ':'))
        and '\n' not in b
        and (
            bool(re.fullmatch(r'[A-Za-z0-9_./&+@-]+/[A-Za-z0-9_./&+@-]+\.[A-Za-z0-9]{1,8}\s*[。.]?', b))
            or bool(re.fullmatch(r'[^\n]{2,140}→[^\n]{2,140}[。.]?', b))
        )
    ):
        return True
    return False


def _has_blocking_merge_annotations(item: Any) -> bool:
    """Block paragraph merges on hyperlinks or structural annotations, while allowing simple bold/italic."""
    return bool(getattr(item, 'hyperlink', None)) or any(
        getattr(item, key, None) for key in _RICH_ANNOTATION_FIELDS
    )


def _repair_interleaved_path_split(left: Any, right: Any) -> bool:
    """Repair Docling horizontal interleaving where a path wrap (e.g. Rockchip_) spliced into the next list item."""
    lt = getattr(left, 'text', '')
    rt = getattr(right, 'text', '')
    if not isinstance(lt, str) or not isinstance(rt, str):
        return False
    rt_s = rt.strip()
    if not re.fullmatch(r'[A-Za-z0-9_.-]+\.(?:pdf|txt|sh|mk|xml|patch|ko|apk|zip)', rt_s):
        return False
    m = re.search(r'([A-Za-z0-9_./-]+/[A-Za-z0-9_.-]*_)([^\n]+)$', lt.rstrip())
    if not m:
        return False
    interleaved = m.group(2).strip()
    if not re.search(r'[\u4e00-\u9fff]', interleaved) or len(interleaved) < 6:
        return False
    fixed_left = lt[: m.start(2)] + rt_s
    left.text = fixed_left
    left.orig = fixed_left
    right.text = interleaved
    right.orig = interleaved
    return True


def _merge_split_paragraphs(
    ctx: _PageItemPipelineContext,
    body_height: float,
    page_bookmarks: dict[str, int],
) -> None:
    """Rejoin intra-sentence and intra-identifier fragments split by Docling layout segmentation."""
    from docling_core.types.doc import DocItemLabel, TextItem

    eligible_labels = {'text', 'paragraph', 'list_item', 'section_header'}
    changed = True
    while changed:
        changed = False
        items = [
            item
            for item, _ in ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=False)
            if _item_label(item) in eligible_labels
            and isinstance(getattr(item, 'text', None), str)
            and not getattr(item, 'children', None)
        ]
        for left, right in pairwise(items):
            if (
                getattr(left, 'content_layer', None) != getattr(right, 'content_layer', None)
                or _has_blocking_merge_annotations(left)
                or _has_blocking_merge_annotations(right)
            ):
                continue
            if _repair_interleaved_path_split(left, right):
                changed = True
                break
            left_label, right_label = _item_label(left), _item_label(right)
            if left_label == 'section_header' and _heading_key(left.text) in page_bookmarks:
                continue
            if right_label == 'section_header':
                continue
            l_res = _single_page_bounds(left, ctx.number, ctx.width, ctx.height)
            r_res = _single_page_bounds(right, ctx.number, ctx.width, ctx.height)
            if l_res is None or r_res is None:
                continue
            l_prov, l_box = l_res
            r_prov, r_box = r_res
            if not _should_merge_split_fragments(
                left.text,
                right.text,
                l_box,
                r_box,
                body_height,
                left_label=left_label,
                right_label=right_label,
            ):
                continue
            merged_text = _join_fragment_text(left.text, right.text)
            enclosing = type(l_prov.bbox).enclosing_bbox(
                [l_prov.bbox.to_bottom_left_origin(ctx.height), r_prov.bbox.to_bottom_left_origin(ctx.height)]
            )
            new_prov = l_prov.model_copy(update={'bbox': enclosing, 'charspan': (0, len(merged_text))})
            if left_label == 'section_header':
                replacement = TextItem(
                    self_ref='#',
                    label=DocItemLabel.TEXT,
                    text=merged_text,
                    orig=merged_text,
                    prov=[new_prov],
                    content_layer=left.content_layer,
                )
                ctx.document.replace_item(new_item=replacement, old_item=left)
            else:
                left.text = merged_text
                left.orig = merged_text
                left.prov = [new_prov]
            ctx.document.delete_items(node_items=[right])
            changed = True
            break


def _restore_unboxed_code_indentation(ctx: _PageItemPipelineContext) -> None:
    """Restore leading indentation for multi-line CodeItems that bypassed boxed-code recovery."""
    glyph_lines: list[list[tuple[str, float, float, float, float]]] | None = None
    for item, _ in list(ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=False)):
        if _item_label(item) != 'code' or item.children:
            continue
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or '\n' not in text:
            continue
        if any(re.match(r'^ {2,}\S', ln) for ln in text.splitlines()):
            continue
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None:
            continue
        prov_item, box = resolved
        if glyph_lines is None:
            glyph_lines = _native_glyph_lines(ctx.textpage)
        if not glyph_lines:
            return
        padded = (
            max(0.0, box[0] - 2.0),
            max(0.0, box[1] - 2.0),
            min(ctx.width, box[2] + 2.0),
            min(ctx.height, box[3] + 2.0),
        )
        restored = _restore_boxed_lines(text, padded, glyph_lines)
        if restored != text:
            _update_item_text_only(item, prov_item, restored)
            item.orig = restored


def _reconcile_page_headings(
    ctx: _PageItemPipelineContext,
    page_bookmarks: dict[str, int],
    has_document_bookmarks: bool,
    doc_body_height: float = 0.0,
    all_bookmark_keys: set[str] | None = None,
) -> None:
    """Align SectionHeaderItem levels to embedded PDF bookmarks and demote body-sized false headings."""
    if not has_document_bookmarks:
        return
    items = list(ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=False))
    page_heights = _page_body_line_heights(ctx.document, ctx.number, ctx.width, ctx.height)
    body_height = median(page_heights) if page_heights else doc_body_height

    for item, _ in items:
        label = _item_label(item)
        if label != 'section_header':
            continue
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or not text.strip():
            continue
        stripped = text.strip()
        key = _heading_key(stripped)
        if key and key in page_bookmarks:
            target_level = min(6, max(1, int(page_bookmarks[key])))
            if hasattr(item, 'level'):
                item.level = target_level
            continue
        # Not in the author's bookmark tree: demote body-sized bold lines (e.g. 免责声明/商标声明),
        # merged multi-entry TOC lines, and colon-ending lead-in sentences (e.g. 说明：/报错：).
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None or item.children or _has_rich_annotations(item):
            continue
        prov_item, box = resolved
        # Detect merged multi-line TOC headings (e.g. "# 豁免申请附录 A ...附录 B ...").
        if ctx.textpage is not None and all_bookmark_keys:
            native_lines = _nonempty_lines(_bounded_text(ctx.textpage, box))
            if len(native_lines) >= 2 and sum(_heading_key(ln) in all_bookmark_keys for ln in native_lines) >= 2:
                joined = '\n\n'.join(native_lines)
                item.text = joined
                _demote_false_heading(ctx.document, item, prov_item, bold=False)
                continue
        line_count = max(1, len([ln for ln in stripped.splitlines() if ln.strip()]))
        # Estimate visual line count when a long non-bookmark sentence wraps inside one box.
        box_width = max(1.0, box[2] - box[0])
        if body_height and line_count == 1 and (box[3] - box[1]) > body_height * 1.6 and len(stripped) > 25:
            est_lines = max(1, round((box[3] - box[1]) / max(body_height * 1.25, 10.0)))
            per_line_height = (box[3] - box[1]) / est_lines
        else:
            per_line_height = (box[3] - box[1]) / line_count
        is_colon_leadin = stripped.endswith(('：', ':'))
        is_body_sized = bool(body_height) and per_line_height <= body_height * 1.25
        if is_colon_leadin or is_body_sized or (len(stripped) > 45 and box_width > ctx.width * 0.6):
            keep_bold = not is_colon_leadin and len(stripped) <= 35
            _demote_false_heading(ctx.document, item, prov_item, bold=keep_bold)


def reconcile_native_document(
    path: Any,
    document: Any,
    *,
    bookmarks: list[dict[str, Any]] | None = None,
) -> None:
    """Use Docling's reading order and bbox; PDFium supplies native characters.

    Pipeline per page: raw extraction -> structure validation -> fidelity repair
    -> canonical item projection. Ambiguous regions retain layout output.
    """
    if not hasattr(document, 'iterate_items'):
        return
    import pypdfium2 as pdfium

    from foundation.document_progress import emit_document_progress

    bookmarks_by_page: dict[int, dict[str, int]] = {}
    all_bookmark_keys: set[str] = set()
    has_document_bookmarks = bool(bookmarks)
    for entry in bookmarks or ():
        page_no = entry.get('page')
        title = entry.get('title')
        level = entry.get('level', 1)
        if isinstance(page_no, int) and isinstance(title, str):
            key = _heading_key(title)
            if key:
                all_bookmark_keys.add(key)
                bookmarks_by_page.setdefault(page_no, {}).setdefault(key, int(level) if isinstance(level, int) else 1)

    header_pages: dict[str, set[int]] = {}
    footer_pages: dict[str, set[int]] = {}
    for item, _ in _iterate_all_layers(document, traverse_pictures=False):
        label = _item_label(item)
        if label not in {'page_header', 'page_footer'}:
            continue
        text = getattr(item, 'text', None)
        prov = getattr(item, 'prov', None) or ()
        if isinstance(text, str) and text.strip() and len(prov) == 1:
            key = _header_repeat_key(text)
            if key:
                target = header_pages if label == 'page_header' else footer_pages
                target.setdefault(key, set()).add(prov[0].page_no)
    repeated_header_keys = {key for key, pages in header_pages.items() if len(pages) >= 2}
    repeated_footer_keys = {key for key, pages in footer_pages.items() if len(pages) >= 2}

    pdf = pdfium.PdfDocument(str(path))
    try:
        numbers = sorted(document.pages)
        doc_body_heights: list[float] = []
        for number in numbers:
            size = document.pages[number].size
            doc_body_heights.extend(_page_body_line_heights(document, number, size.width, size.height))
        doc_body_height = median(doc_body_heights) if doc_body_heights else 0.0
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
                    code_boxes = _native_code_backgrounds(page, ctx.width, ctx.height)
                    _rescue_false_page_headers(
                        ctx,
                        repeated_header_keys,
                        code_boxes,
                        repeated_footer_keys=repeated_footer_keys,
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
                        code_boxes,
                        ctx.images,
                    )
                    _restore_unboxed_code_indentation(ctx)
                    _demote_false_code_blocks(ctx)
                    _repair_deterministic_code_wraps(ctx)
                    _reconcile_text_pictures(ctx)
                    _merge_split_paragraphs(ctx, doc_body_height, bookmarks_by_page.get(number, {}))
                    _reconcile_page_headings(
                        ctx,
                        bookmarks_by_page.get(number, {}),
                        has_document_bookmarks,
                        doc_body_height=doc_body_height,
                        all_bookmark_keys=all_bookmark_keys,
                    )
                finally:
                    textpage.close()
            finally:
                page.close()
                emit_document_progress('reconciling', completed=completed, total=len(numbers))
    finally:
        pdf.close()


_DETERM_HASH_IDENT_END_RE = re.compile(r'[A-Za-z0-9_.$]+#[A-Za-z0-9_]{8,}$')
_DETERM_IDENT_CONT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_\[\]]*$')
_DETERM_SUITE_RE = re.compile(r'^(?:[A-Z][a-z]+(?:Test|Cases|Host|Suite|Tests|Module)|(?:cts|gts|vts|sts|wvts)_[a-z0-9_]+)')
_DETERM_INTERVAL_END_RE = re.compile(r'[\[(][^\]\)\n]{1,80},\s*$')
_DETERM_INTERVAL_CLOSE_RE = re.compile(r'^(?:[\s+-]*\d+(?:\.\d+)?|[A-Za-z_][A-Za-z0-9_]*=[^\]\)\n]{1,24})\s*[\])]')
_DETERM_CJK_COMMENT_END_RE = re.compile(r'(?:\\\s+#{1,2}|\s{2,}##)\s*\S.*[\u4e00-\u9fff]$')
_DETERM_CLI_STARTERS = frozenset({
    'adb', 'awk', 'cat', 'cd', 'chmod', 'chown', 'cp', 'echo', 'export', 'fastboot',
    'find', 'git', 'grep', 'if', 'import', 'java', 'ls', 'make', 'mkdir', 'mv',
    'python', 'python3', 'return', 'rm', 'sed', 'set', 'sh', 'sudo', 'while',
})
_DETERM_NON_CONT_PREFIX_RE = re.compile(r'^(?:#|//|-|\+|\*|\$|报错|关键|解决|说明|测试|当前|若|将|注意|生成|结果|备注)')


def repair_deterministic_code_text(text: str) -> str:
    """Join unambiguous PDF right-margin wraps inside code blocks without altering content."""
    lines = text.splitlines()
    if len(lines) < 2:
        return text
    merged: list[str] = []
    idx = 0
    while idx < len(lines):
        curr = lines[idx]
        while idx + 1 < len(lines):
            curr_r = curr.rstrip()
            nxt = lines[idx + 1]
            nxt_s = nxt.strip()
            if not curr_r or not nxt_s or nxt.startswith((' ', '\t')):
                break
            first_tok = nxt_s.split()[0].rstrip(':;=({[.,').lower()
            if (
                len(curr_r) >= 45
                and _DETERM_HASH_IDENT_END_RE.search(curr_r)
                and _DETERM_IDENT_CONT_RE.match(nxt_s)
                and not _DETERM_SUITE_RE.match(nxt_s)
                and first_tok not in _DETERM_CLI_STARTERS
            ):
                curr = curr_r + nxt_s
                idx += 1
                continue
            if _DETERM_INTERVAL_END_RE.search(curr_r) and _DETERM_INTERVAL_CLOSE_RE.match(nxt_s):
                curr = curr_r + ' ' + nxt_s
                idx += 1
                continue
            if (
                _DETERM_CJK_COMMENT_END_RE.search(curr_r)
                and len(nxt_s) <= 32
                and len(nxt_s.split()) <= 2
                and '=' not in nxt_s
                and ':=' not in nxt_s
                and first_tok not in _DETERM_CLI_STARTERS
                and not _DETERM_NON_CONT_PREFIX_RE.match(nxt_s)
            ):
                sep = '' if '\u4e00' <= nxt_s[0] <= '\u9fff' else ' '
                curr = curr_r + sep + nxt_s
                idx += 1
                continue
            break
        merged.append(curr)
        idx += 1
    return '\n'.join(merged)


def _repair_deterministic_code_wraps(ctx: _PageItemPipelineContext) -> None:
    """Apply deterministic right-margin wrap joins to native code items on one page."""
    for item, _ in _iterate_all_layers(ctx.document, traverse_pictures=False):
        if _item_label(item) != 'code':
            continue
        prov = getattr(item, 'prov', None) or ()
        if not any(getattr(p, 'page_no', None) == ctx.number for p in prov):
            continue
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or '\n' not in text:
            continue
        repaired = repair_deterministic_code_text(text)
        if repaired != text:
            item.text = repaired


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
