"""Shared local PDF-to-Markdown conversion for document and attachment consumers.

PDF text is evidence, not a language-model completion. Never silently publish
replacement characters or a partial conversion as a successful import.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from threading import Lock

logger = logging.getLogger(__name__)
MAX_PDF_PAGES = 500
MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_PDF_CHARS = 5_000_000
# Reuse heavyweight models and serialize access to their mutable pipelines.
_CONVERSION_LOCK = Lock()
_CID = re.compile(r"\(cid:\d+\)", re.IGNORECASE)


class PdfParseError(ValueError):
    """A PDF cannot safely be used as searchable evidence."""


def has_broken_text(text: str) -> bool:
    """Reject known lossy extraction markers, including a single bad digit."""
    return bool(_CID.search(text)) or any(
        ch == "\ufffd" or unicodedata.category(ch) in {"Co", "Cs"}
        or (unicodedata.category(ch) == "Cc" and ch not in "\n\r\t")
        for ch in text
    )


@lru_cache(maxsize=2)
def _converter(full_page: bool):
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = PdfPipelineOptions(
        do_ocr=True,
        do_table_structure=True,
        enable_remote_services=False,
        document_timeout=600,
        accelerator_options=AcceleratorOptions(num_threads=4, device=AcceleratorDevice.CPU),
        ocr_options=RapidOcrOptions(
            backend="onnxruntime", lang=["ch"], force_full_page_ocr=full_page,
            replace_broken_text_layer=True,
        ),
    )
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
    )


def _page_count(path: Path) -> int:
    # pypdf is used only for preflight; its text extraction is not a fallback.
    from pypdf import PdfReader

    if not path.is_file() or path.stat().st_size > MAX_PDF_BYTES:
        raise PdfParseError("PDF 文件不存在或超过大小限制")
    with path.open("rb") as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted:
            raise PdfParseError("不支持加密 PDF")
        count = len(reader.pages)
    if not 0 < count <= MAX_PDF_PAGES:
        raise PdfParseError("PDF 页数超出限制")
    return count


def _convert(path: Path, *, full_page: bool = False, page_range=None):
    from docling.datamodel.base_models import ConversionStatus

    kwargs = {"max_num_pages": MAX_PDF_PAGES, "max_file_size": MAX_PDF_BYTES}
    if page_range is not None:
        kwargs["page_range"] = page_range
    result = _converter(full_page).convert(path, **kwargs)
    if result.status != ConversionStatus.SUCCESS:
        raise PdfParseError("PDF 解析未完整完成")
    return result.document


def _markdown(document, number: int) -> str:
    # Preserve original identifiers, e.g. PRODUCT_SHIPPING_API_LEVEL.
    return document.export_to_markdown(
        page_no=number, escape_underscores=False,
    ).strip()


def _has_text(markdown: str) -> bool:
    return bool(re.sub(r"<!--.*?-->", "", markdown, flags=re.DOTALL).strip())


def parse_pdf_markdown(path: str | Path) -> str:
    """Convert locally, retry suspect pages, retain physical page numbering.

    An image-only/blank page may remain without text after OCR. Such pages are
    not fabricated; a document with no usable text is rejected.
    """
    path = Path(path)
    try:
        count = _page_count(path)
        with _CONVERSION_LOCK:
            document = _convert(path)
            if set(document.pages) != set(range(1, count + 1)):
                raise PdfParseError("PDF 解析页码不完整")
            parts = []
            total = 0
            for number in range(1, count + 1):
                markdown = _markdown(document, number)
                broken = has_broken_text(markdown)
                if broken or not _has_text(markdown):
                    recovered = _convert(path, full_page=True, page_range=(number, number))
                    if set(recovered.pages) != {number}:
                        raise PdfParseError(f"PDF 第 {number} 页 OCR 页码不匹配")
                    markdown = _markdown(recovered, number)
                    if broken and not _has_text(markdown):
                        raise PdfParseError(f"PDF 第 {number} 页 OCR 后文本缺失")
                if has_broken_text(markdown):
                    raise PdfParseError(f"PDF 第 {number} 页 OCR 后仍存在乱码")
                if not _has_text(markdown):
                    continue
                part = f"## PDF 第 {number} 页\n\n{markdown}"
                total += len(part) + 2
                if total > MAX_PDF_CHARS:
                    raise PdfParseError("PDF 解析文本超过大小限制")
                parts.append(part)
            if not parts:
                raise PdfParseError("PDF OCR 后仍无可检索文本")
            return "\n\n".join(parts)
    except PdfParseError:
        raise
    except ImportError as exc:
        raise PdfParseError("PDF 解析依赖未安装，请检查 Docling / RapidOCR") from exc
    except Exception as exc:
        logger.warning("PDF conversion failed: %s", type(exc).__name__)
        raise PdfParseError("PDF 解析失败，请检查文件或本地 OCR 模型") from exc
