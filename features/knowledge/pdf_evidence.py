"""Version-scoped PDF resources and conservative source-region evidence."""
from __future__ import annotations

import base64
import hashlib
import math
import re
from pathlib import Path


_RESOURCE = re.compile(r"pdf-images/([a-f0-9]{64})\.(png|jpeg|webp)")


def pdf_assets(artifact):
    return [{"path": name, "image": True, "pdf": True}
            for name in (artifact or {}).get("assets", {}) if _RESOURCE.fullmatch(name)]


def read_pdf_asset(artifact, name):
    match = _RESOURCE.fullmatch(name)
    encoded = (artifact or {}).get("assets", {}).get(name)
    if not match or not isinstance(encoded, str) or len(encoded) > 16 * 1024 * 1024:
        raise KeyError(name)
    raw = base64.b64decode(encoded, validate=True)
    if hashlib.sha256(raw).hexdigest() != match[1]:
        raise ValueError("PDF asset digest mismatch")
    return raw


def load_pdf_evidence(store, owner, doc, body):
    # Do not map raw coordinates onto redacted text, even if lengths match.
    if (Path(doc.get("source_file") or "").suffix.lower() != ".pdf"
            or body != doc.get("content_md") or not hasattr(store, "get_document_artifact")):
        return None
    return store.get_document_artifact(owner, doc["doc_id"], expected_markdown=body)


def pdf_locations(artifact, body, start, end):
    """Map an exact Markdown span to physical pages and uniquely matched text blocks.

    Table cells and reformatted/escaped Markdown may only have page-level
    evidence. Do not invent a region or claim that an entire snippet fits it.
    """
    if not artifact or not 0 <= start < end <= len(body):
        return []
    locations = []
    for page in artifact.get("pages", []):
        if page.get("status") != "text":
            continue
        first, last = page.get("start", -1), page.get("end", -1)
        if not 0 <= first < last <= len(body) or first >= end or last <= start:
            continue
        number = page["page"]
        selected = page.get("selected")
        document = (artifact.get("ocr_overrides", {}).get(str(number), {})
                    if selected == "ocr" else artifact.get("native", {}))
        section = body[first:last]
        regions = []
        for item in document.get("texts", []):
            value = item.get("text")
            if not isinstance(value, str) or not value.strip():
                continue
            offset = section.find(value)
            if offset < 0 or section.find(value, offset + 1) >= 0:
                continue
            left, right = first + offset, first + offset + len(value)
            if left >= end or right <= start:
                continue
            for provenance in item.get("prov", []):
                box = provenance.get("bbox", {})
                coords = [box.get(k) for k in ("l", "t", "r", "b")]
                if (provenance.get("page_no") != number
                        or provenance.get("charspan") != [0, len(value)]
                        or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in coords)
                        or box.get("coord_origin") not in {"TOPLEFT", "BOTTOMLEFT"}):
                    continue
                regions.append({"start": left, "end": right, "bbox": box})
                if len(regions) >= 8:
                    break
            if len(regions) >= 8:
                break
        locations.append({"page": number, "start": max(first, start), "end": min(last, end),
                          "selected": selected, "regions": regions})
    return locations
