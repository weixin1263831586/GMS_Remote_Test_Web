"""Shared local PDF-to-Markdown conversion for document and attachment consumers.

PDF text is evidence, not a language-model completion. Never silently publish
replacement characters or a partial conversion as a successful import.
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

from foundation.config.runtime_env import env_flag, env_get, pdf_python
from foundation.documents.progress import (
    DocumentDecodeCancelledError,
    check_document_cancelled,
    document_progress,
    emit_document_progress,
)
from foundation.proc.processes import _kill_process_group, open_process_group
from foundation.web.error_model import ApiError


logger = logging.getLogger(__name__)
MAX_PDF_PAGES = 500
MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_PDF_CHARS = 5_000_000
MAX_STRUCTURE_BYTES = 64 * 1024 * 1024
STANDARD_CONVERSION_TIMEOUT = 600
LONG_CONVERSION_TIMEOUT = 1800
LONG_DOCUMENT_PAGES = 40
PDF_PARSER_REVISION = "docling-2.154.0-rapidocr-v25"
# Reuse heavyweight models and serialize access to their mutable pipelines.
_CONVERSION_LOCK = Lock()
_CID = re.compile(r"\(cid:\d+\)", re.IGNORECASE)
_ESCAPED_PLACEHOLDER_RE = re.compile(r"&lt;([A-Za-z0-9_.\-/:\u4e00-\u9fff]+)&gt;")
_WILDCARD_STARS_RE = re.compile(r"(?<!\\)\*{3,}")


# Category -> API outcome for every non-cancelled document failure. A user-side
# cause (unsupported format, damaged or oversized document, no extractable text)
# is a 4xx that retrying the same upload cannot fix; a Controller-side cause
# (staged file unreadable, missing decoder dependency, decoder timeout) is a 5xx
# so agents retry or escalate instead of blaming the upload. Cooperative
# cancellation (DocumentDecodeCancelledError) is not a parse error.
DOCUMENT_ERROR_STATUSES = {
    "unsupported_format": 400,
    "corrupt_document": 400,
    "no_extractable_text": 400,
    "document_too_large": 413,
    "storage_error": 503,
    "dependency_unavailable": 503,
    "timeout": 504,
}


class DocumentParseError(ValueError):
    """A document cannot safely be used as searchable evidence.

    Consumers catch this base class; ``category`` decides the API outcome and
    ``detail`` names the failing step without reflecting document content.
    """

    category = "corrupt_document"

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message)
        self.detail = detail

    @property
    def status_code(self) -> int:
        return DOCUMENT_ERROR_STATUSES[self.category]


class UnsupportedDocumentError(DocumentParseError):
    category = "unsupported_format"


class CorruptDocumentError(DocumentParseError):
    """The uploaded bytes are not a readable document of their claimed format."""


class DocumentTooLargeError(DocumentParseError):
    category = "document_too_large"


class EmptyDocumentError(DocumentParseError):
    category = "no_extractable_text"


class DocumentStorageError(DocumentParseError):
    category = "storage_error"


class DocumentDependencyError(DocumentParseError):
    category = "dependency_unavailable"


class DocumentParseTimeoutError(DocumentParseError):
    category = "timeout"


class PdfParseError(CorruptDocumentError):
    """A PDF cannot safely be used as searchable evidence."""


class PdfRuntimeUnavailableError(DocumentDependencyError):
    """The local PDF decoder runtime is unavailable; the input is not at fault."""


# Reconstitute a decoder child's typed failure from its category name.
_ERROR_TYPES = {
    cls.category: cls for cls in (
        UnsupportedDocumentError, CorruptDocumentError, DocumentTooLargeError, EmptyDocumentError,
        DocumentStorageError, DocumentDependencyError, DocumentParseTimeoutError,
    )
}


def document_error(category: str, message: str, *, detail: str | None = None) -> DocumentParseError:
    """Return the typed parse error for ``category`` (unknown -> corrupt document)."""
    return _ERROR_TYPES.get(category, PdfParseError)(message, detail=detail)


def document_api_error(exc: DocumentParseError) -> ApiError:
    """Map a typed parse failure to the public error envelope.

    The category travels in ``details`` so clients and agents can tell an
    unsupported or damaged upload from a Controller-side storage, dependency or
    timeout failure without parsing the message.
    """
    details = {"category": exc.category, **({"detail": exc.detail} if exc.detail else {})}
    status = exc.status_code
    if status == 413:
        return ApiError.payload_too_large(str(exc), details=details)
    if status == 503:
        return ApiError.dependency_unavailable(
            str(exc), details=details, next_actions=({"action": "retry later"}, {"action": "contact administrator"},),
        )
    if status == 504:
        return ApiError.dependency_timeout(str(exc), details=details)
    return ApiError.malformed_request(str(exc), details=details)


def has_broken_text(text: str) -> bool:
    """Reject known lossy extraction markers, including a single bad digit."""
    return bool(_CID.search(text)) or any(
        ch == "\ufffd" or unicodedata.category(ch) in {"Co", "Cs"}
        or (unicodedata.category(ch) == "Cc" and ch not in "\n\r\t")
        for ch in text
    )


def _inference_threads() -> int:
    """Scale CPU inference threads to host cores without starving the controller."""
    configured = str(env_get("GMS_PDF_NUM_THREADS", "") or "").strip()
    if configured:
        try:
            value = int(configured)
            if value >= 1:
                return min(16, value)
        except ValueError:
            pass
    cores = os.cpu_count() or 4
    return min(8, max(4, cores // 2))


def _is_clean_digital_pdf(path: Path, page_count: int) -> bool:
    """Detect image-free digital PDFs with intact native text so full-page OCR can be skipped."""
    if not path.is_file() or page_count <= 0:
        return False
    if env_flag("GMS_PDF_FORCE_OCR", default=False):
        return False
    try:
        import pypdfium2 as pdfium
        from pypdfium2 import raw
    except Exception:
        return False
    pdf = None
    try:
        pdf = pdfium.PdfDocument(str(path))
        if len(pdf) != page_count:
            return False
        text_pages = 0
        for index in range(page_count):
            page = pdf[index]
            try:
                if any(True for _ in page.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE])):
                    return False
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range() or ""
                finally:
                    textpage.close()
                if has_broken_text(text):
                    return False
                if text.strip():
                    text_pages += 1
            finally:
                page.close()
        return text_pages > 0 and text_pages * 5 >= page_count * 4
    except Exception:
        return False
    finally:
        if pdf is not None:
            try:
                pdf.close()
            except Exception:
                pass


@lru_cache(maxsize=4)
def _converter(
    full_page: bool,
    timeout: int,
    do_ocr: bool = True,
    generate_picture_images: bool = True,
):
    if (sys.version_info < (3, 11) or sys.version_info.releaselevel != "final"
            or not hasattr(sys, "get_int_max_str_digits")):
        raise PdfRuntimeUnavailableError(
            "PDF 解析需要正式发布的 Python 3.11+，请管理员运行 scripts/deployment/install_pdf_runtime.sh"
        )
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    pipeline_kwargs = dict(
        do_ocr=do_ocr,
        do_table_structure=True,
        generate_picture_images=generate_picture_images,
        enable_remote_services=False,
        document_timeout=timeout,
        accelerator_options=AcceleratorOptions(num_threads=_inference_threads(), device=AcceleratorDevice.CPU),
        ocr_options=RapidOcrOptions(
            backend="onnxruntime", lang=["ch"], force_full_page_ocr=full_page,
            replace_broken_text_layer=True,
        ),
    )
    try:
        from docling.datamodel.pipeline_options import TableFormerMode, TableStructureOptions

        mode_name = str(env_get("GMS_PDF_TABLE_MODE", "fast") or "fast").strip().lower()
        table_mode = TableFormerMode.ACCURATE if mode_name == "accurate" else TableFormerMode.FAST
        pipeline_kwargs["table_structure_options"] = TableStructureOptions(mode=table_mode)
    except Exception:
        pass
    options = PdfPipelineOptions(**pipeline_kwargs)
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
    )


def _page_count(path: Path) -> int:
    # pypdf is used only for preflight; its text extraction is not a fallback.
    from pypdf import PdfReader

    if not path.is_file():
        raise DocumentStorageError("PDF 暂存文件不存在", detail="missing")
    if path.stat().st_size > MAX_PDF_BYTES:
        raise DocumentTooLargeError("PDF 文件超过大小限制")
    with path.open("rb") as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted:
            raise PdfParseError("不支持加密 PDF")
        count = len(reader.pages)
    if not 0 < count <= MAX_PDF_PAGES:
        raise PdfParseError("PDF 页数超出限制")
    return count


def _pdf_bookmarks(path: Path, page_count: int) -> list[dict]:
    """Read embedded author bookmarks; never derive an outline from OCR labels."""
    if not path.is_file():
        return []
    from pypdf import PdfReader

    result = []
    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream)
            def visit(entries, level):
                if level > 32:
                    return
                for entry in entries:
                    if len(result) >= 2000:
                        return
                    if isinstance(entry, list):
                        visit(entry, level + 1)
                        continue
                    title = getattr(entry, "title", "")
                    if not isinstance(title, str) or not title.strip() or len(title) > 1000 or has_broken_text(title):
                        continue
                    page = reader.get_destination_page_number(entry)
                    if isinstance(page, int) and 0 <= page < page_count:
                        result.append({"title": title.strip(), "level": level, "page": page + 1})
            visit(reader.outline, 1)
    except Exception as exc:
        logger.warning("PDF bookmark extraction unavailable: %s", type(exc).__name__)
        return []
    return result


def _convert(
    path: Path,
    *,
    full_page: bool = False,
    page_range=None,
    timeout: int = STANDARD_CONVERSION_TIMEOUT,
    do_ocr: bool = True,
    generate_picture_images: bool = True,
):
    converter = _converter(
        full_page,
        timeout,
        do_ocr=do_ocr,
        generate_picture_images=generate_picture_images,
    )
    from docling.datamodel.base_models import ConversionStatus

    kwargs = {"max_num_pages": MAX_PDF_PAGES, "max_file_size": MAX_PDF_BYTES}
    if page_range is not None:
        kwargs["page_range"] = page_range
    result = converter.convert(path, **kwargs)
    if result.status != ConversionStatus.SUCCESS:
        raise PdfParseError("PDF 解析未完整完成")
    return result.document


def _convert_accepts_fast_flags() -> bool:
    try:
        params = inspect.signature(_convert).parameters
    except (TypeError, ValueError):
        return False
    return (
        "do_ocr" in params and "generate_picture_images" in params
    ) or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


_MARKDOWN_FENCE = re.compile(r"^( {0,3})(\x60{3,}|~{3,})([^\r\n]*)(\r?\n|$)")
_INLINE_CODE_SPAN = re.compile(r"(\x60+[^\x60\r\n]*?\x60+)")
_MD_LINK_RE = re.compile(r"\[([^\]\r\n]+)\]\(((?:https?://|mailto:)[^\s)\r\n]+)\)")
_NESTED_BRACKET_LINK_RE = re.compile(
    r"\[([^\r\n]*\[[^\]\r\n]+\][^\r\n]*)\]\(((?:https?://|mailto:)[^\s)\r\n]+)\)"
)
_SPLIT_SCHEME_LINK_RE = re.compile(r"(https?://)\[([^\]\r\n]+)\]\((https?://[^\s)\r\n]+)\)")
_TABLE_WRAPPED_URL_CELL_RE = re.compile(
    r"(\|\s*)(https?://[^\s|]+(?:[ \t]+[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+)+)(\s*(?=\|))"
)
_UNDERSCORE_SPACE_RE = re.compile(r"(?<=[A-Za-z0-9])(?:[ \t]+_[ \t]*|[ \t]*_[ \t]+)(?=[A-Za-z0-9])")
_DOCLING_IMAGE_PLACEHOLDER_RE = re.compile(r"^\s*<!--\s*🖼️❌\s*Image not available\b.*?-->\s*$")
_ORPHAN_VARIATION_LINE_RE = re.compile(r"^[ \t]*[\ufe0e\ufe0f\u200b\u200c\u200d\ufeff]+[ \t]*\r?\n?$")
_CJK_INTER_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])")
_CJK_BEFORE_CLOSE = re.compile(r"[ \t]+(?=[”’）】》」』、，。；：！？])")
_CJK_AFTER_OPEN = re.compile(r"(?<=[“‘（【《「『])[ \t]+")
_PROJECTABLE_FENCE_LANGUAGES = frozenset({"diff", "shell", "makefile", "xml"})


_HEADING_SHIFT_RE = re.compile(r"^(#{2,6})([ \t]+)")


def _trim_overexpanded_link(match: re.Match[str]) -> str:
    label, url = match.group(1), match.group(2)
    candidates: list[str] = []
    if url.startswith("mailto:"):
        candidate = url[len("mailto:"):].strip()
        if candidate:
            candidates.append(candidate)
    else:
        stripped = re.sub(r"^https?://", "", url).rstrip("/")
        for candidate in (url, url.rstrip("/"), stripped):
            if candidate:
                candidates.append(candidate)
    for candidate in candidates:
        if label.strip() == candidate:
            return match.group(0)
    for candidate in candidates:
        if candidate in label and label.strip() != candidate:
            idx = label.find(candidate)
            prefix = label[:idx]
            suffix = label[idx + len(candidate):]
            if prefix.strip() or suffix.strip():
                return f"{prefix}[{candidate}]({url}){suffix}"
    # Fallback for line-wrapped URLs where Docling inserted a space inside the URL
    # (e.g. "[下载网址：https://example.com/rel ease-notes](https://example.com/release-notes)").
    scheme_match = re.search(r"https?://", label)
    if scheme_match and not url.startswith("mailto:"):
        prefix = label[:scheme_match.start()]
        raw_tail = label[scheme_match.start():]
        # Separate any trailing Chinese/closing punctuation after the URL
        tail_punct = re.search(r"([，。；：、）】》」』.,;:!?\s]+)$", raw_tail)
        suffix = tail_punct.group(1) if tail_punct else ""
        url_body = raw_tail[: len(raw_tail) - len(suffix)] if suffix else raw_tail
        compact_body = re.sub(r"\s+", "", url_body)
        if compact_body.rstrip("/") == url.rstrip("/") and (prefix.strip() or suffix.strip() or compact_body != url_body):
            return f"{prefix}[{compact_body}]({url}){suffix}"
    return match.group(0)


def _merge_split_scheme_link(match: re.Match[str]) -> str:
    scheme, label, url = match.group(1), match.group(2), match.group(3)
    combined = scheme + label
    if combined.rstrip("/") == url.rstrip("/"):
        return f"[{combined}]({url})"
    return match.group(0)


def _compact_table_url_cell(match: re.Match[str]) -> str:
    prefix, raw_url, suffix = match.group(1), match.group(2), match.group(3)
    return prefix + re.sub(r"[ \t]+", "", raw_url) + suffix


def _escape_nested_link_brackets(match: re.Match[str]) -> str:
    label, url = match.group(1), match.group(2)
    escaped = label.replace("[", r"\[").replace("]", r"\]")
    return f"[{escaped}]({url})"


def _clean_prose_segment(segment: str) -> str:
    segment = _SPLIT_SCHEME_LINK_RE.sub(_merge_split_scheme_link, segment)
    segment = _NESTED_BRACKET_LINK_RE.sub(_escape_nested_link_brackets, segment)
    segment = _MD_LINK_RE.sub(_trim_overexpanded_link, segment)
    segment = _TABLE_WRAPPED_URL_CELL_RE.sub(_compact_table_url_cell, segment)
    segment = _UNDERSCORE_SPACE_RE.sub("_", segment)
    segment = segment.replace("&amp;", "&")
    segment = _ESCAPED_PLACEHOLDER_RE.sub(r"`<\1>`", segment)
    segment = _WILDCARD_STARS_RE.sub(lambda m: r"\*" * len(m.group(0)), segment)
    segment = _CJK_INTER_SPACE.sub("", segment)
    segment = _CJK_BEFORE_CLOSE.sub("", segment)
    segment = _CJK_AFTER_OPEN.sub("", segment)
    return segment


def _clean_prose_line(line: str, *, shift_headings: bool = False) -> str:
    if shift_headings:
        line = _HEADING_SHIFT_RE.sub(lambda m: m.group(1)[1:] + m.group(2), line, count=1)
    parts = _INLINE_CODE_SPAN.split(line)
    for idx in range(0, len(parts), 2):
        parts[idx] = _clean_prose_segment(parts[idx])
    return "".join(parts)


def _postprocess_pdf_markdown(markdown: str, *, shift_headings: bool = False) -> str:
    """Project verified fence languages and repair CJK spacing / over-expanded links outside code."""
    from foundation.documents.pdf_native_fidelity import _boxed_code_kind

    lines = markdown.splitlines(keepends=True)
    opening = None
    for index, line in enumerate(lines):
        match = _MARKDOWN_FENCE.fullmatch(line)
        if opening is None:
            if match:
                opening = (index, match)
            elif _DOCLING_IMAGE_PLACEHOLDER_RE.fullmatch(line) or _ORPHAN_VARIATION_LINE_RE.fullmatch(line):
                lines[index] = ""
            else:
                lines[index] = _clean_prose_line(line, shift_headings=shift_headings)
            continue
        start, first = opening
        if not (match and match[2][0] == first[2][0]
                and len(match[2]) >= len(first[2]) and not match[3].strip()):
            continue
        opening = None
        info = first[3].strip().casefold()
        if info not in {"", "text", "unknown", "none", "plain", "plaintext"}:
            continue
        body = "".join(lines[start+1:index])
        kind = _boxed_code_kind(body)
        if kind in _PROJECTABLE_FENCE_LANGUAGES:
            lines[start] = first[1] + first[2] + kind + first[4]
    rendered = "".join(lines)
    return re.sub(r"\n{3,}", "\n\n", rendered)


_CROSS_PAGE_FENCE_RE = re.compile(
    r"(```([^\n`]*)\n((?:(?!\n```)[\s\S])*?)\n```)"
    r"\n\n(## PDF 第 \d+ 页)\n\n"
    r"(```([^\n`]*)\n((?:(?!\n```)[\s\S])*?)\n```)",
)


def _should_stitch_cross_page_fences(lang1: str, body1: str, lang2: str, body2: str) -> bool:
    """Return True when two code fences separated only by a page marker form one split block."""
    l1 = lang1.strip().casefold()
    l2 = lang2.strip().casefold()
    generic = {"", "text", "unknown", "none", "plain", "plaintext"}
    if l1 != l2 and l1 not in generic and l2 not in generic:
        return False
    lines1 = [ln for ln in body1.splitlines() if ln.strip()]
    lines2 = [ln for ln in body2.splitlines() if ln.strip()]
    if not lines1 or not lines2:
        return False
    last1 = lines1[-1].rstrip()
    first2_raw = lines2[0]
    first2 = first2_raw.lstrip()
    # Unclosed delimiters across the first block strongly indicate a page-break split.
    if (
        body1.count("{") > body1.count("}")
        or body1.count("(") > body1.count(")")
        or body1.count("[") > body1.count("]")
    ):
        return True
    # Explicit line continuation / trailing operator / diff hunk continuation.
    if last1.endswith(("\\", ",", ";", "=", "|", "&&", "||", "→", "{")):
        return True
    if first2_raw.startswith((" ", "\t")) or first2.startswith(("}", "]", ")", "</", "├", "└", "│", "@@")):
        return True
    # Matching concrete code language (e.g. diff, makefile, xml) without starting a fresh shell command.
    if l1 == l2 and l1 in {"diff", "makefile", "xml"}:
        return True
    if (l1 == "shell" or l2 == "shell") and not re.match(r"^(?:[$#]\s+)", first2):
        return True
    # Test suite / module header followed across a page break by qualified test case(s) (pkg.Class#method).
    is_test_head = bool(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*(?:TestCases|Tests?|Suite)", last1)
        or re.fullmatch(r"[A-Za-z_][\w.]*#[A-Za-z_]\w*(?:\[[^\]]*\])?", last1)
    )
    is_test_cont = bool(re.fullmatch(r"[A-Za-z_][\w.]*#[A-Za-z_]\w*(?:\[[^\]]*\])?", first2))
    if is_test_head and is_test_cont:
        return True
    return False


def _stitch_cross_page_code_fences(markdown: str) -> str:
    """Merge adjacent fenced code blocks separated only by a page header when continuation is proven."""
    changed = True
    while changed:
        changed = False

        def _repl(match: re.Match[str]) -> str:
            nonlocal changed
            _, lang1, body1, page_hdr, _, lang2, body2 = match.groups()
            if not _should_stitch_cross_page_fences(lang1, body1, lang2, body2):
                return match.group(0)
            changed = True
            chosen_lang = lang1.strip() or lang2.strip()
            return f"```{chosen_lang}\n{body1}\n{body2}\n```\n\n{page_hdr}"

        markdown = _CROSS_PAGE_FENCE_RE.sub(_repl, markdown)
    return markdown


def _pdf_code_fence_languages(markdown):
    """Backward-compatible alias retained for callers and tests."""
    return _postprocess_pdf_markdown(markdown)


def _markdown(document, number: int, *, shift_headings: bool = False) -> str:
    # Preserve original identifiers, e.g. PRODUCT_SHIPPING_API_LEVEL.
    return _postprocess_pdf_markdown(
        document.export_to_markdown(
            page_no=number, escape_underscores=False, traverse_pictures=True,
        ),
        shift_headings=shift_headings,
    ).strip()


_EMBEDDED_PICTURE = re.compile(
    r"!\[([^\]\n]*)\]\(data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)\)"
)


def _picture_markdown(document, number, assets, *, shift_headings: bool = False):
    """Retain Docling's caption/order but replace inline data with immutable assets."""
    from docling_core.types.doc import ImageRefMode

    markdown = document.export_to_markdown(page_no=number, escape_underscores=False,
                                           image_mode=ImageRefMode.EMBEDDED, traverse_pictures=True).strip()

    def replace(match):
        alt, kind, encoded = match.groups()
        if len(encoded) > 16 * 1024 * 1024:
            raise PdfParseError("PDF 单张图片超出大小限制")
        raw = base64.b64decode(encoded, validate=True)
        digest = hashlib.sha256(raw).hexdigest()
        name = f"pdf-images/{digest}.{kind}"
        assets[name] = encoded
        return f"![{alt}]({name})"

    return _postprocess_pdf_markdown(_EMBEDDED_PICTURE.sub(replace, markdown), shift_headings=shift_headings)


def _document_dict(document):
    data = document.export_to_dict()
    # Embedded pixels are held once in the versioned resource manifest.
    for picture in data.get("pictures", []):
        picture.pop("image", None)
    return data


def _has_text(markdown: str) -> bool:
    return bool(re.sub(r"<!--.*?-->", "", markdown, flags=re.DOTALL).strip())


@dataclass(frozen=True)
class ParsedPdf:
    markdown: str
    structure: dict


def parse_pdf_markdown(path: str | Path) -> str:
    return parse_pdf(path, include_structure=False).markdown


def parse_pdf(path: str | Path, *, include_structure: bool = True) -> ParsedPdf:
    """Honor the configured decoder on every controller Python version."""
    root = Path(__file__).resolve().parents[2]
    configured = pdf_python()
    executable = Path(configured) if configured else root / ".venv-pdf/bin/python"
    if configured or executable.is_file():
        if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
            raise PdfRuntimeUnavailableError("PDF 解析解释器不可用，请管理员检查 GMS_PDF_PYTHON 或安装独立解析环境")
        # Pin the venv directory without resolving its python symlink to the base interpreter.
        pinned_executable = executable.parent.resolve() / executable.name
        current = Path(sys.executable).absolute()
        if pinned_executable != current.parent.resolve() / current.name:
            return _parse_isolated(root, pinned_executable, Path(path), include_structure)
    return _parse_local(path, include_structure=include_structure)


def _forward_decoder_progress(path, previous):
    """Read only a bounded, atomic event from our private subprocess directory."""
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return previous
        event = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(event, dict) or event == previous:
            return previous
        emit_document_progress(event.get("phase"), completed=event.get("completed"), total=event.get("total"))
        return event
    except (OSError, ValueError, TypeError):
        return previous


@contextmanager
def _conversion_slot():
    while True:
        check_document_cancelled()
        if _CONVERSION_LOCK.acquire(timeout=.25):
            break
    try:
        check_document_cancelled()
        yield
    finally:
        _CONVERSION_LOCK.release()


def _parse_isolated(root, executable, path, include_structure):
    # Keep document data off stdout/stderr; a separate bounded sidecar carries
    # only phase and page counts. Do not split Docling's whole-document pass.
    emit_document_progress("waiting_decoder")
    try:
        with _conversion_slot(), TemporaryDirectory(prefix="gms-pdf-") as directory:
            output = Path(directory) / "result.json"
            progress = output.with_name("progress.json")
            emit_document_progress("preflight")
            deadline = monotonic() + 3600
            previous = None
            with open_process_group(
                [str(executable), "-m", "foundation.documents.parser", str(path.resolve()),
                 str(output), "1" if include_structure else "0"],
                cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    while True:
                        check_document_cancelled()
                        previous = _forward_decoder_progress(progress, previous)
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(process.args, 3600)
                        try:
                            process.wait(timeout=min(.5, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if process.poll() is None:
                        _kill_process_group(process)
                check_document_cancelled()
                _forward_decoder_progress(progress, previous)
                if process.returncode or not output.is_file():
                    raise PdfRuntimeUnavailableError("独立 PDF 解析进程失败，请管理员检查解析环境及日志")
                if output.stat().st_size > 100 * 1024 * 1024:
                    raise DocumentTooLargeError("PDF 解析产物超过大小限制")
            result = json.loads(output.read_text(encoding="utf-8"))
            if result.get("error"):
                # Older decoders publish only the runtime flag.
                category = result.get("category") or (
                    "dependency_unavailable" if result.get("runtime_unavailable") else "corrupt_document"
                )
                raise document_error(category, result["error"])
            return ParsedPdf(result["markdown"], result["structure"])
    except (DocumentDecodeCancelledError, DocumentParseError):
        raise
    except subprocess.TimeoutExpired as exc:
        raise DocumentParseTimeoutError("PDF 解析超时，请检查文件及解析环境") from exc
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        logger.warning("Isolated PDF decoder failed: %s", type(exc).__name__)
        raise PdfRuntimeUnavailableError("独立 PDF 解析进程异常，请管理员检查本地解析环境") from exc


def _parse_local(path: str | Path, *, include_structure: bool = True) -> ParsedPdf:
    """Convert locally, retry suspect pages, retain physical page numbering.

    An image-only/blank page may remain without text after OCR. Such pages are
    not fabricated; a document with no usable text is rejected.
    """
    path = Path(path)
    try:
        emit_document_progress("preflight")
        count = _page_count(path)
        fast_digital = _is_clean_digital_pdf(path, count)
        emit_document_progress("waiting_decoder")
        with _conversion_slot():
            emit_document_progress("converting", total=count)
            timeout = LONG_CONVERSION_TIMEOUT if count > LONG_DOCUMENT_PAGES else STANDARD_CONVERSION_TIMEOUT
            if fast_digital and _convert_accepts_fast_flags():
                document = _convert(path, timeout=timeout, do_ocr=False, generate_picture_images=False)
            else:
                document = _convert(path, timeout=timeout)
            check_document_cancelled()
            if set(document.pages) != set(range(1, count + 1)):
                raise PdfParseError("PDF 解析页码不完整")
            from foundation.documents.pdf_native_fidelity import (
                NativeCodeFidelityError,
                reconcile_native_document,
            )

            bookmarks = _pdf_bookmarks(path, count)
            emit_document_progress("reconciling", completed=0, total=count)
            try:
                reconcile_native_document(path, document, bookmarks=bookmarks)
            except NativeCodeFidelityError as exc:
                # A visibly complete native technical block must not become a
                # successful import with missing parameters or false headings.
                raise PdfParseError(str(exc)) from exc
            emit_document_progress("reconciling", completed=count, total=count)
            emit_document_progress("serializing")
            parts = []
            page_map = []
            # Native Docling JSON retains layout, provenance, table cells and
            # coordinate origin. An OCR override supersedes its native page.
            native = _document_dict(document) if include_structure else {}
            overrides = {}
            assets = {}
            total = 0
            shift_headings = bool(bookmarks)
            emit_document_progress("exporting", completed=0, total=count)
            for number in range(1, count + 1):
                check_document_cancelled()
                markdown = _markdown(document, number, shift_headings=shift_headings)
                selected = "native"
                selected_document = document
                broken = has_broken_text(markdown)
                if broken or not _has_text(markdown):
                    emit_document_progress("ocr_retry", completed=number - 1, total=count)
                    recovered = _convert(path, full_page=True, page_range=(number, number))
                    if set(recovered.pages) != {number}:
                        raise PdfParseError(f"PDF 第 {number} 页 OCR 页码不匹配")
                    markdown = _markdown(recovered, number, shift_headings=shift_headings)
                    selected = "ocr"
                    selected_document = recovered
                    if include_structure:
                        overrides[str(number)] = _document_dict(recovered)
                    if broken and not _has_text(markdown):
                        raise PdfParseError(f"PDF 第 {number} 页 OCR 后文本缺失")
                if has_broken_text(markdown):
                    raise PdfParseError(f"PDF 第 {number} 页 OCR 后仍存在乱码")
                has_text = _has_text(markdown)
                if include_structure and getattr(selected_document, "pictures", None):
                    markdown = _picture_markdown(selected_document, number, assets, shift_headings=shift_headings)
                    if has_broken_text(markdown):
                        raise PdfParseError(f"PDF 第 {number} 页图文导出后存在乱码")
                if not has_text and not re.search(r"!\[[^\]]*\]\(pdf-images/", markdown):
                    page_map.append({"page": number, "selected": selected, "status": "no_text"})
                    emit_document_progress("exporting", completed=number, total=count)
                    continue
                part = f"## PDF 第 {number} 页\n\n{markdown}"
                start = total
                page_map.append({"page": number, "selected": selected, "status": "text" if has_text else "image_only",
                                 "start": start, "end": start + len(part)})
                total += len(part) + 2
                if total > MAX_PDF_CHARS:
                    raise DocumentTooLargeError("PDF 解析文本超过大小限制")
                parts.append(part)
                emit_document_progress("exporting", completed=number, total=count)
            emit_document_progress("serializing")
            if not any(page["status"] == "text" for page in page_map):
                raise PdfParseError("PDF OCR 后仍无可检索文本")
            structure = {"parser_revision": PDF_PARSER_REVISION, "page_count": count,
                         "pages": page_map, "native": native, "ocr_overrides": overrides, "assets": assets,
                         "bookmarks": bookmarks if include_structure else []}
            if include_structure and len(json.dumps(structure, ensure_ascii=False).encode("utf-8")) > MAX_STRUCTURE_BYTES:
                raise DocumentTooLargeError("PDF 结构化解析产物超过大小限制")
            stitched = _stitch_cross_page_code_fences("\n\n".join(parts))
            try:
                from foundation.documents.pdf_llm_repair import repair_pdf_markdown_code_blocks

                stitched, repair_stats = repair_pdf_markdown_code_blocks(stitched)
                if include_structure:
                    structure["llm_repair"] = repair_stats
            except Exception as repair_exc:
                logger.warning("PDF selective LLM repair skipped: %s", repair_exc)
            return ParsedPdf(stitched, structure if include_structure else {})
    except (DocumentDecodeCancelledError, DocumentParseError):
        raise
    except ImportError as exc:
        logger.warning("PDF decoder dependency import failed: %s", exc.name or type(exc).__name__)
        raise PdfRuntimeUnavailableError("PDF 解析依赖未安装或无法导入，请管理员运行 scripts/deployment/install_pdf_runtime.sh") from exc
    except Exception as exc:
        logger.warning("PDF conversion failed: %s", type(exc).__name__)
        raise PdfParseError("PDF 解析失败，请检查文件或本地 OCR 模型") from exc


def _decoder_main():
    # The isolated interpreter executes this entrypoint directly. Do not call
    # parse_pdf here: an incorrectly configured interpreter must not recurse.
    if len(sys.argv) != 4 or sys.version_info < (3, 11):
        return 2
    path, output, include = sys.argv[1:]
    progress = Path(output).with_name("progress.json")

    def publish(event):
        # Atomic replacement prevents the parent from observing partial JSON.
        temporary = progress.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(event), encoding="utf-8")
            temporary.replace(progress)
        except OSError:
            # Telemetry is optional; failure to write it must not corrupt a valid import.
            logger.debug("PDF decoder progress sidecar unavailable")

    try:
        with document_progress(publish):
            result = _parse_local(path, include_structure=include == "1")
        payload = {"markdown": result.markdown, "structure": result.structure}
    except DocumentParseError as exc:
        payload = {"error": str(exc), "category": exc.category,
                   "runtime_unavailable": isinstance(exc, DocumentDependencyError)}
    Path(output).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_decoder_main())
