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
    r'^(?:(?:报错信息|报错\s*log|测试报错)\d*\s*[：:]|(?:[VDIWEF]/[\w.-]+|[VDIWEF]\s+[A-Z][\w.-]+):\s|error:\s|FAILED:\s)',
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
    if len(lines) >= 3 and sum(line.startswith(('✅', '❌')) for line in lines) >= 3:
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
        contained = len(overlaps) == 1 and (
            _property_node_bounds(box, overlaps[0])
            if is_property_output
            else _contains_box(box, overlaps[0], tolerance=6)
        )
        # Allow a bare-URL hyperlink inside a code box when the URL text is
        # already present verbatim in the native source (e.g. Gerrit links in
        # git diff boxes), while still blocking captions/footnotes/references.
        hyperlink = getattr(item, 'hyperlink', None)
        blocking_annotation = any(getattr(item, key, None) for key in _RICH_ANNOTATION_FIELDS) or (
            bool(hyperlink) and (not compact_source or _compact(str(hyperlink)) not in compact_source)
        )
        if (
            len(prov) != 1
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


def reconcile_table(
    table: Any,
    textpage: Any,
    width: float,
    height: float,
    paths: list[tuple[float, float, float, float]] | None = None,
    table_box: tuple[float, float, float, float] | None = None,
) -> None:
    """Use each cell's own native coordinates; never move data across cells.

    When native horizontal rules are available and sibling cells in the same row
    sit cleanly inside one ruled band, clip any vertically spilling cell box to
    that band before extracting native text so adjacent rows do not bleed in.
    """
    rules = _horizontal_rules(paths, table_box) if paths and table_box else []
    row_bands: dict[int, tuple[float, float]] = {}
    if len(rules) >= 3:
        by_row: dict[int, list[tuple[float, float, float, float]]] = {}
        for cell in table.data.table_cells:
            if getattr(cell, 'row_span', 1) != 1:
                continue
            box = _box_bounds(getattr(cell, 'bbox', None), height)
            if _inside(box, width, height) and (getattr(cell, 'text', '') or '').strip():
                by_row.setdefault(cell.start_row_offset_idx, []).append(box)
        for row_idx, boxes in by_row.items():
            # Identify a band that strictly encloses at least one cell in this row
            # (e.g. the narrow key column) while another cell spills downward.
            strict_bands = []
            for b in boxes:
                for i in range(len(rules) - 1):
                    if b[1] >= rules[i + 1] - 1.5 and b[3] <= rules[i] + 1.5:
                        strict_bands.append((rules[i + 1], rules[i]))
                        break
            if strict_bands and len(set(strict_bands)) == 1:
                row_bands[row_idx] = strict_bands[0]

    for cell in table.data.table_cells:
        current = getattr(cell, 'text', None)
        box = _box_bounds(getattr(cell, 'bbox', None), height)
        if not isinstance(current, str) or not current.strip() or not _inside(box, width, height):
            continue
        band = row_bands.get(getattr(cell, 'start_row_offset_idx', -1))
        if band and getattr(cell, 'row_span', 1) == 1 and (box[1] < band[0] - 2.0 or box[3] > band[1] + 2.0):
            clipped = (box[0], max(box[1], band[0]), box[2], min(box[3], band[1]))
            if clipped[3] > clipped[1] + 2.0:
                clipped_src = _bounded_text(textpage, clipped)
                if _clean(clipped_src) and _compact(clipped_src) in _compact(current):
                    cell.text = _unwrap_native(clipped_src)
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
    """Allow native multi-line recovery when a single CodeItem was flattened or lost wrap hyphens."""
    if not _boxed_code_kind(source) or not _clean(current):
        return False
    a = re.sub(r'[\s_-]+', '', source.translate(_QUOTE_DASH_TRANSLATE))
    b = re.sub(r'[\s_-]+', '', current.translate(_QUOTE_DASH_TRANSLATE))
    if not a or not b:
        return False
    if a == b:
        return True
    if len(source.splitlines()) <= len(current.splitlines()):
        return False
    common = sum((Counter(a) & Counter(b)).values())
    return common / max(len(a), len(b)) >= 0.92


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
                if marker in {'+', '-', '*'} and not text.lstrip().startswith(marker):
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


def _rescue_false_page_headers(
    ctx: _PageItemPipelineContext,
    repeated_header_keys: set[str],
    code_boxes: list[tuple[float, float, float, float]],
) -> None:
    """Promote unique top-of-page body/code items misclassified as page_header back to BODY."""
    from docling_core.types.doc import ContentLayer, DocItemLabel, TextItem

    for item, _ in list(ctx.document.iterate_items(page_no=ctx.number, traverse_pictures=False)):
        if _item_label(item) != 'page_header':
            continue
        text = getattr(item, 'text', None)
        if not isinstance(text, str) or not text.strip() or item.children or _has_rich_annotations(item):
            continue
        stripped = text.strip()
        if _PAGE_NUMBER_ONLY_RE.fullmatch(stripped):
            continue
        key = _header_repeat_key(stripped)
        if key and key in repeated_header_keys:
            continue
        resolved = _single_page_bounds(item, ctx.number, ctx.width, ctx.height)
        if resolved is None:
            continue
        prov_item, box = resolved
        in_code_box = any(_contains_box(cb, box, tolerance=6) for cb in code_boxes)
        substantive = (
            in_code_box
            or len(stripped) >= 12
            or stripped.endswith(('：', ':', '。', '，', ',', '）', ')'))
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
        is_plain_prose = (
            _boxed_code_kind(stripped) is None
            and len(stripped) <= 220
            and bool(re.search(r'[\u4e00-\u9fff]', stripped))
            and not any(tok in stripped for tok in ('$ ', 'git ', ':=', '+=', '<?', '</', '{', '}', '-->', '├──', '└──'))
            and (stripped.endswith(('。', '！', '？', '）', ')')) or '计算公式' in stripped)
        )
        if not (is_callout or is_plain_prose):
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
    next_line = -4.0 <= vertical_gap <= max(line_h * 1.45, 16.0)
    if not (same_line or next_line):
        return False

    # 1. Same visual line split (e.g. "（13）testZeroTouch_" + "zeroTouchWrapperLaunched 报错：...")
    if same_line:
        return True
    # 2. Identifier or path split across a line wrap (e.g. "/GMS-Test-" / "Suite/...", "Make" / "_Model_...")
    if (a.endswith(('_', '-', '/')) and re.match(r'^[A-Za-z0-9_./:-]', b)) or (
        re.search(r'[A-Za-z0-9]$', a) and b.startswith('_')
    ):
        return True
    # 3. Unclosed parenthesis or double quote in left fragment (e.g. "使能下面三个" / "宏）：")
    if a.count('（') > a.count('）') or a.count('(') > a.count(')') or (a.count('"') % 2 == 1):
        return True
    # 4. Incomplete lead-in sentence wrapped onto next line (e.g. "根据报错信息修改应用" / "android:targetSdkVersion：")
    if (
        left_label != 'section_header'
        and not a.endswith(('。', '！', '？', '：', ':', ';', '；', '）', ')'))
        and (
            b.endswith(('：', ':', '）', ')'))
            or (right_label == 'list_item' and len(b) <= 24 and b.endswith(('：', ':', '）', ')', '。')))
            or (re.search(r'[\u4e00-\u9fff]$', a) and re.match(r'^[a-z0-9_.:/"\']', b))
        )
    ):
        return True
    return False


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
                or _has_rich_annotations(left)
                or _has_rich_annotations(right)
            ):
                continue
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
    for item, _ in document.iterate_items(traverse_pictures=False):
        if _item_label(item) != 'page_header':
            continue
        text = getattr(item, 'text', None)
        prov = getattr(item, 'prov', None) or ()
        if isinstance(text, str) and text.strip() and len(prov) == 1:
            key = _header_repeat_key(text)
            if key:
                header_pages.setdefault(key, set()).add(prov[0].page_no)
    repeated_header_keys = {key for key, pages in header_pages.items() if len(pages) >= 2}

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
                    _rescue_false_page_headers(ctx, repeated_header_keys, code_boxes)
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
                    _demote_false_code_blocks(ctx)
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
