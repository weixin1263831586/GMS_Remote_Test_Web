"""Parse uploaded documents into a structured, searchable text representation."""

from __future__ import annotations

import re
from pathlib import Path
from zipfile import ZipFile

from lxml import etree, html

from .markdown_bundle import read_bundle_document


TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".log", ".json", ".yaml", ".yml", ".xml",
    ".css", ".js", ".ts", ".py", ".java", ".kt", ".c", ".cpp", ".h", ".sh",
}
MAX_CHARS = 5_000_000
MAX_DOCX_XML = 20_000_000
_W = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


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


def _word_notes(archive):
    """Read bounded internal note parts; never resolve external relationships."""
    notes = {}
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    for kind in ("footnote", "endnote"):
        try:
            member = archive.getinfo(f"word/{kind}s.xml")
        except KeyError:
            continue
        if member.file_size > MAX_DOCX_XML:
            raise ValueError("DOCX note part exceeds size limit")
        root = etree.fromstring(archive.read(member), parser=parser)
        for note in root.xpath(f"./w:{kind}", namespaces=_W):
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
        if member.file_size > MAX_DOCX_XML:
            return ""
        raw = archive.read(member)
        notes = _word_notes(archive)
    root = etree.fromstring(raw, parser=etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False))
    blocks = []
    for node in root.xpath("./w:body/*", namespaces=_W):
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
                cells = row.xpath("./w:tc", namespaces=_W)
                rows.append(_table_row(_word_paragraph(cell, notes) for cell in cells))
            if rows:
                blocks.append("\n".join(rows))
    return "\n\n".join(blocks)


def _pdf_text(path, *, policy_import):
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if policy_import and (reader.is_encrypted or len(reader.pages) > 500):
        return ""
    parts = []
    total = 0
    for number, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").strip()
        if not text:
            continue
        total += len(text)
        if total > MAX_CHARS:
            return ""
        parts.append(f"## PDF 第 {number} 页\n\n{text}")
    return "\n\n".join(parts)


def parse_file(path: str, filename: str = "", *, policy_import: bool = False) -> dict[str, str]:
    file_path = Path(path)
    suffix = (file_path.suffix or Path(filename).suffix).lower()
    source = suffix.lstrip(".") or "file"
    try:
        if suffix in {".html", ".htm"}:
            text, source = _html_text(file_path), "html"
        elif suffix in TEXT_SUFFIXES:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        elif suffix == ".pdf":
            text = _pdf_text(file_path, policy_import=policy_import)
        elif suffix == ".docx":
            text = _docx_text(file_path)
        elif suffix == ".zip" and not policy_import:
            text, source = read_bundle_document(file_path), "markdown_bundle"
        else:
            text = ""
    except Exception:
        # Uploads may be malformed, encrypted or unsupported.
        text = ""
    return {"text": text if len(text) <= MAX_CHARS else "", "source": source}
