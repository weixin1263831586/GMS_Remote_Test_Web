"""Unified document parsing, progress tracking, and PDF fidelity package."""
from __future__ import annotations

from . import parser, pdf_native_fidelity, pdf_table_fidelity, progress
from .parser import (
    CorruptDocumentError,
    DocumentDependencyError,
    DocumentParseError,
    DocumentParseTimeoutError,
    DocumentStorageError,
    DocumentTooLargeError,
    EmptyDocumentError,
    ParsedPdf,
    PdfParseError,
    PdfRuntimeUnavailableError,
    UnsupportedDocumentError,
    document_api_error,
    document_error,
    has_broken_text,
    parse_pdf,
    parse_pdf_markdown,
)
from .progress import (
    DocumentDecodeCancelledError,
    check_document_cancelled,
    document_progress,
    emit_document_progress,
)


__all__ = [
    "CorruptDocumentError",
    "DocumentDecodeCancelledError",
    "DocumentDependencyError",
    "DocumentParseError",
    "DocumentParseTimeoutError",
    "DocumentStorageError",
    "DocumentTooLargeError",
    "EmptyDocumentError",
    "ParsedPdf",
    "PdfParseError",
    "PdfRuntimeUnavailableError",
    "UnsupportedDocumentError",
    "check_document_cancelled",
    "document_api_error",
    "document_error",
    "document_progress",
    "emit_document_progress",
    "has_broken_text",
    "parse_pdf",
    "parse_pdf_markdown",
    "parser",
    "pdf_native_fidelity",
    "pdf_table_fidelity",
    "progress",
]
