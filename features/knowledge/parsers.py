"""Parse uploaded documents into a structured, searchable text representation."""

from __future__ import annotations

import re
import zlib
from dataclasses import asdict
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from lxml import etree, html

from foundation.documents.parser import (
    CorruptDocumentError,
    DocumentParseError,
    DocumentStorageError,
    DocumentTooLargeError,
    EmptyDocumentError,
    UnsupportedDocumentError,
    parse_pdf,
)
from foundation.documents.progress import DocumentDecodeCancelledError, check_document_cancelled, emit_document_progress
from foundation.retrieval import STRUCTURE_LAYOUT, document_structure

from .markdown_bundle import read_bundle_document
from .structure_index import MAX_STRUCTURE_CHARS


TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".log", ".json", ".yaml", ".yml", ".xml",
    ".css", ".js", ".ts", ".py", ".java", ".kt", ".c", ".cpp", ".h", ".sh",
}
MAX_CHARS = 5_000_000
MAX_DOCX_XML = 20_000_000
_W = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
# Damaged, truncated or mislabelled uploads raise one of these while being
# decoded; anything else is a programming error and must surface as 500.
_CORRUPT_ERRORS = (ValueError, KeyError, etree.LxmlError, BadZipFile, zlib.error, RecursionError)


def _flat(text):
    return " ".join(text.split())


def _table_row(cells):
    return "| " + " | ".join(_flat(cell).replace("|", r"\|") for cell in cells) + " |"


def _html_text(path):
    root = html.fromstring(path.read_bytes(), parser=html.HTMLParser(no_network=True))
    for node in root.xpath("//script|//style|//nav|//form|//noscript|//head|//template"):
        if node.getparent() is not None:
            node.drop_tree()

    def render(node):
        check_document_cancelled()
        tag = node.tag
        if not isinstance(tag, str):
            return ""
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            return "\n\n" + "#" * int(tag[1]) + " " + _flat(node.text_content()) + "\n\n"
        if tag == "tr":
            cells = node.xpath("./th|./td")
            return "\n" + _table_row(cell.text_content() for cell in cells) + "\n" if cells else ""
        if tag == "pre":
            return "\n\n" + node.text_content() + "\n\n"
        if tag == "br":
            return "\n"
        body = (node.text or "") + "".join(render(child) + (child.tail or "") for child in node)
        if tag == "li":
            return "\n- " + body.strip() + "\n"
        if tag in {"p", "div", "section", "article", "table", "ul", "ol", "blockquote", "header", "footer"}:
            return "\n\n" + body + "\n\n"
        return body

    return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", render(root)).strip()


def _word_paragraph(node, notes=None):
    fragments = []
    for part in node.xpath(
        ".//w:t|.//w:tab|.//w:br|.//w:footnoteReference|.//w:endnoteReference",
        namespaces=_W,
    ):
        check_document_cancelled()
        local = etree.QName(part).localname
        if local in {"footnoteReference", "endnoteReference"}:
            kind = local.removesuffix("Reference")
            identity = part.get("{" + _W["w"] + "}id")
            value = (notes or {}).get((kind, identity))
            label = "脚注" if kind == "footnote" else "尾注"
            # Keep the reference and its evidence together, including in table cells.
            fragments.append(f" [{label} {identity}: {value or '原文缺失'}] ")
        else:
            fragments.append(part.text or "" if local == "t" else "\t" if local == "tab" else "\n")
    return "".join(fragments).strip()


def _read_docx_xml(archive: ZipFile, member, label: str) -> bytes:
    if member.file_size > MAX_DOCX_XML:
        raise DocumentTooLargeError(f"{label}超出大小限制")
    try:
        with archive.open(member) as stream:
            data = stream.read(MAX_DOCX_XML + 1)
    except (RuntimeError, zlib.error) as exc:
        raise CorruptDocumentError(f"无法解压 {label}") from exc
    if len(data) > MAX_DOCX_XML:
        raise DocumentTooLargeError(f"{label}超出大小限制")
    return data


def _word_notes(archive):
    """Read bounded internal note parts; never resolve external relationships."""
    notes = {}
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    for kind in ("footnote", "endnote"):
        try:
            member = archive.getinfo(f"word/{kind}s.xml")
        except KeyError:
            continue
        root = etree.fromstring(_read_docx_xml(archive, member, "DOCX 注释"), parser=parser)
        for note in root.xpath(f"./w:{kind}", namespaces=_W):
            check_document_cancelled()
            identity = note.get("{" + _W["w"] + "}id")
            note_type = note.get("{" + _W["w"] + "}type")
            if identity is None or note_type in {"separator", "continuationSeparator", "continuationNotice"}:
                continue
            blocks = [_word_paragraph(paragraph) for paragraph in note.xpath(".//w:p", namespaces=_W)]
            notes[(kind, identity)] = " ".join(block for block in blocks if block)
    return notes


def _docx_text(path):
    # Read the main document and its internal footnote/endnote parts.
    # Do not extract archive members to disk or resolve external relationships.
    with ZipFile(path) as archive:
        member = archive.getinfo("word/document.xml")
        raw = _read_docx_xml(archive, member, "DOCX 文档")
        notes = _word_notes(archive)
    root = etree.fromstring(raw, parser=etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False))
    blocks = []
    for node in root.xpath("./w:body/*", namespaces=_W):
        check_document_cancelled()
        tag = etree.QName(node).localname
        if tag == "p":
            text = _word_paragraph(node, notes)
            if not text:
                continue
            style = node.xpath("./w:pPr/w:pStyle/@w:val", namespaces=_W)
            outline = node.xpath("./w:pPr/w:outlineLvl/@w:val", namespaces=_W)
            level = re.fullmatch(r"Heading([1-6])", style[0], re.IGNORECASE) if style else None
            if level:
                text = "#" * int(level[1]) + " " + text
            elif outline and outline[0] in {"0", "1", "2", "3", "4", "5"}:
                text = "#" * (int(outline[0]) + 1) + " " + text
            blocks.append(text)
        elif tag == "tbl":
            rows = []
            for row in node.xpath("./w:tr", namespaces=_W):
                check_document_cancelled()
                cells = row.xpath("./w:tc", namespaces=_W)
                rows.append(_table_row(_word_paragraph(cell, notes) for cell in cells))
            if rows:
                blocks.append("\n".join(rows))
    return "\n\n".join(blocks)


def _parsed_document(text: str, source: str, structure: dict | None = None) -> dict:
    check_document_cancelled()
    text = text.strip()
    if not text:
        raise EmptyDocumentError("文档中没有可提取的文本")
    if len(text) > MAX_CHARS:
        raise DocumentTooLargeError("解析文本超过大小限制")
    scanned = text[:MAX_STRUCTURE_CHARS]
    return {
        "text": text,
        "source": source,
        "structure": {
            "parser_revision": f"{source}-v1",
            **(structure or {}),
            "format": source,
            "layout": STRUCTURE_LAYOUT,
            "scanned_chars": len(scanned),
            "spans": [asdict(span) for span in document_structure(scanned)],
        },
    }


def parse_file(path: str, filename: str = "", *, policy_import: bool = False) -> dict:
    """Return the document's searchable text and structure.

    Raises ``DocumentParseError`` for every non-cancelled failure: its category
    decides whether the upload (unsupported, damaged, oversized, no text) or the
    Controller (staged file, decoder dependency, decoder timeout) is at fault.
    ``DocumentDecodeCancelledError`` passes through for cooperative cancellation.
    """
    file_path = Path(path)
    suffix = (file_path.suffix or Path(filename).suffix).lower()
    source = suffix.lstrip(".") or "file"
    try:
        check_document_cancelled()
        if suffix != ".pdf":
            emit_document_progress("extracting")
        if suffix in {".html", ".htm"}:
            text, source = _html_text(file_path), "html"
        elif suffix in TEXT_SUFFIXES:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        elif suffix == ".pdf":
            result = parse_pdf(file_path)
            return _parsed_document(result.markdown, source, result.structure)
        elif suffix == ".docx":
            text = _docx_text(file_path)
        elif suffix == ".zip" and not policy_import:
            text, source = read_bundle_document(file_path), "markdown_bundle"
        else:
            raise UnsupportedDocumentError("不支持的文档格式" + (f" .{source}" if source != "file" else ""))
    except (DocumentDecodeCancelledError, DocumentParseError):
        raise
    except OSError as exc:
        # The staged upload is Controller-side storage: unreadable is not the user's fault.
        raise DocumentStorageError("上传文件暂存读取失败，请稍后重试", detail=type(exc).__name__) from exc
    except _CORRUPT_ERRORS as exc:
        raise CorruptDocumentError(f"无法解析 {source} 文档", detail=type(exc).__name__) from exc
    return _parsed_document(text, source)
