"""Read GMS policy sections and their related rows from the retained scan."""

from __future__ import annotations

import json
import re
from collections import Counter
from urllib.parse import quote, unquote, urlsplit

from foundation.policy_evidence import PolicyEvidence

from .mainline_records import escape_like
from .sources import SOURCES


SOURCE = "gms_requirements"
SOURCE_URL = next(source.url for source in SOURCES if source.key == SOURCE)
MAX_SECTIONS = 5
MAX_EXACT_SECTIONS = 32
MAX_ROWS = 200
MAX_TEXT = 32000
MAX_RELATED_SECTIONS = 40
MAX_RELATED_CLAUSES = 20
MAX_RELATED_FRAGMENTS = 5
MAX_RELATED_TABLE_ROWS = 20
RAM_TERM = re.compile(r'\bRAM\b|\b(?:advertised|physical|available|system|device|total|usable)\s+memory\b', re.I)
# Subsystem-local memory is not evidence of installed device RAM capacity.
_SUBSYSTEM_MEMORY = re.compile(
    r'\b(?:Android Packet Filtering|APF|Context Hub Runtime Environment|'
    r'Android Virtualization Framework|IOMMU)\b', re.I
)
_GO_DEFINITION = re.compile(
    r'\b(?:A Go device is|Android Go (?:device|edition)|Go devices? (?:are|must|is))\b', re.I
)
CLAUSE_ID = re.compile(r"(?<![A-Za-z0-9])(?:GMS(?:X|-VSR)?|VSR)-[0-9][A-Z0-9_.-]*", re.I)
CHIPSET_LABEL = re.compile(r"(?<![A-Za-z0-9])CHIPSET[-\s]+(\d{1,2})(?!\d)", re.I)
_FEATURE_WORD = r"android\.(?:software|hardware)\.[a-z0-9_]+(?:\.[a-z0-9_]+)*"
_FEATURE_FLAG = re.compile(rf"(?<![A-Za-z0-9_.]){_FEATURE_WORD}(?![A-Za-z0-9_]|\.[A-Za-z0-9_])", re.I)
_FEATURE_QUERY = re.compile(rf"section:feature:({_FEATURE_WORD})(?:;android=(\d{{2}}))?(?:;chipset=(\d{{1,2}}))?", re.I)
_POLICY_VERSION = r"\d{1,2}(?:\.\d{1,2}|L)?"
_TOPIC_QUERY = re.compile(rf"section:topic:([^;]{{1,160}})(?:;android=({_POLICY_VERSION}(?:,{_POLICY_VERSION})*))?(?:;chipset=(\d{{1,2}}))?", re.I)
_ANDROID_VERSIONS = re.compile(rf"\bAndroid\s*({_POLICY_VERSION}(?:\s*[/、,，]\s*{_POLICY_VERSION})*)(?!\w|\.\d)", re.I | re.ASCII)
_SCOPE_FOLLOWUP = re.compile(
    rf"(?:那(?:么)?|以及|再看|换成|what about)?\s*(?:Android\s*(?P<version>{_POLICY_VERSION})|CHIPSET[-\s]+(?P<chipset>\d{{1,2}}))"
    r"\s*(?:呢|怎么样|如何|的要求)?\s*[？?。.]?", re.I,
)
_APPROVAL_TOPIC = re.compile(
    r"(?:approval|certification|launch)\s+(?:windows?|deadlines?|expiration|expiry)"
    r"|(?:认证|审批|批准|准入).{0,18}(?:窗口|截止|过期|到期|有效期|何时结束|什么时候结束)"
    r"|(?:安全补丁|安全回补|security backport|ACK).{0,12}(?:截止|结束|到期|end date|expiration)"
    r"|(?:新设备|新软件|新构建|新版本).{0,12}(?:窗口|截止)"
    r"|\bGMS\s*(?:窗口(?:期|时间)?|截止(?:日期|时间)?)",
    re.I,
)
_TOPIC_TERMS = (
    (_APPROVAL_TOPIC, "GMS approval windows by release"),
    (re.compile(r"安全补丁|security patch", re.I), "Security Patch"),
    (re.compile(r"平台修复|platform fixes", re.I), "Android platform fixes"),
    (re.compile(r"(?:重启后恢复|重启恢复|resume on reboot|\bRoR\b)", re.I), "Resume on reboot"),
)
_LEGACY_ANCHORS = {"gms_approval_windows_by_release": "gms-approval-windows"}
_TOPIC_STOPWORDS = {
    "a", "an", "and", "by", "for", "in", "of", "on", "the", "to", "with",
    "gms", "vsr", "mada", "edla", "google", "partner",
    "policy", "policies", "requirement", "requirements", "certification",
}


def policy_android_versions(message):
    return list(dict.fromkeys(item.upper() for group in _ANDROID_VERSIONS.findall(message)
                              for item in re.split(r"\s*[/、,，]\s*", group)))[:8]


def _topic_query(message, term):
    versions = sorted(policy_android_versions(message))
    suffix = ";android=" + ",".join(versions) if versions else ""
    chipsets = set(CHIPSET_LABEL.findall(message))
    if len(chipsets) == 1:
        suffix += ";chipset=" + next(iter(chipsets))
    return "section:topic:" + term + suffix


def policy_topic_target(message: str, keywords: str) -> str:
    """Convert the Agent's search terms to a bounded local index query."""
    term = " ".join(re.findall(r"[\w.-]+", keywords))[:150]
    return _topic_query(message, term) if term else ""


def is_partner_policy_question(message: str) -> bool:
    return bool(
        re.search(r"\b(?:GMS|VSR|MADA|EDLA)\b|docs\.partner\.android\.com", message, re.I)
        and re.search(r"认证|合规|规范|政策|条款|要求|certification|policy|requirements?", message, re.I)
        and not re.search(r"\bCDD\b|要多久|需要多久|耗时|执行多久", message, re.I)
    )


def policy_followup_target(previous, message):
    """Apply an explicit new scope to a known, version-aware policy query."""
    followup = _SCOPE_FOLLOWUP.fullmatch(message.strip())
    if not followup or not isinstance(previous, str):
        return ""
    version, chipset = followup.groups()
    if feature := _FEATURE_QUERY.fullmatch(previous):
        flag = feature.group(1)
        if version and not re.fullmatch(r"\d{2}", version):
            return ""
        return "section:feature:" + flag + (";android=" + version if version else "") + (
            ";chipset=" + chipset if chipset else "")
    base = previous.split(";", 1)[0]
    if chipset and _TOPIC_QUERY.fullmatch(previous):
        return base + ";chipset=" + chipset
    if chipset and base.startswith("section:VSR-") and CLAUSE_ID.fullmatch(base.removeprefix("section:")):
        return base + ";chipset=" + chipset
    if version and (_TOPIC_QUERY.fullmatch(previous) or (
            re.fullmatch(r"section:Low RAM(?:;android=\d{2})?", previous, re.I) and version.isdigit())):
        return base + ";android=" + version.upper()
    return ""


def policy_lookup_target(message: str) -> str:
    """Route exact policy references and recognized questions to the retained source."""
    document_url = ""
    for url in re.findall(r"https?://[^\s<>，。；]+", message):
        try:
            parsed = urlsplit(url.rstrip(").,;"))
        except ValueError:
            continue
        if (parsed.scheme == "https" and parsed.netloc == "docs.partner.android.com"
                and parsed.path.rstrip("/") == urlsplit(SOURCE_URL).path):
            target = parsed._replace(query="").geturl()
            if len(target) <= 256:
                if parsed.fragment:
                    if parsed.fragment in _LEGACY_ANCHORS:
                        target = parsed._replace(query="", fragment=_LEGACY_ANCHORS[parsed.fragment]).geturl()
                    return target
                document_url = target
    match = CLAUSE_ID.search(message)
    if match:
        clause_id = match.group(0).rstrip(".-").upper()
        chipsets = set(CHIPSET_LABEL.findall(message))
        suffix = ";chipset=" + next(iter(chipsets)) if clause_id.startswith("VSR-") and len(chipsets) == 1 else ""
        return "section:" + clause_id + suffix
    gms = re.search(r"(?<![A-Za-z0-9])GMS(?![A-Za-z0-9])", message, re.I)
    vsr = re.search(r"(?<![A-Za-z0-9])VSR(?![A-Za-z0-9])", message, re.I)
    cdd = re.search(r"(?<![A-Za-z0-9])CDD(?![A-Za-z0-9])", message, re.I)
    memory = re.search(r"(?<![A-Za-z0-9])RAM(?![A-Za-z0-9])|Low\s*RAM|内存|运存|isLowRamDevice", message, re.I)
    policy = re.search(r"认证|要求|条款|规范|准入|门槛|最低|预装|policy|requirement|certif|minimum|threshold|preload",
                       message, re.I)
    versions = set(re.findall(r"Android\s*(\d{2})(?!\d)", message, re.I))
    flags = {item.lower() for item in _FEATURE_FLAG.findall(message)}
    if len(flags) == 1 and (document_url or gms or vsr or (policy and not cdd)):
        flag = next(iter(flags))
        if len(flag) <= 160:
            version = ";android=" + next(iter(versions)) if len(versions) == 1 else ""
            chipsets = set(CHIPSET_LABEL.findall(message))
            chipset = ";chipset=" + next(iter(chipsets)) if len(chipsets) == 1 else ""
            return "section:feature:" + flag + version + chipset
    if gms and memory and policy:
        # A qualified subtopic must not be rewritten to the declaration rule.
        if re.search(r"preload|预装|模块|module|APEX", message, re.I):
            return "section:Module preload requirements for low RAM devices"
        suffix = ";android=" + next(iter(versions)) if len(versions) == 1 else ""
        return "section:Low RAM" + suffix
    certification = gms or vsr or document_url or re.search(r"\b(?:MADA|EDLA)\b", message, re.I)
    if certification and not (cdd and not document_url):
        for pattern, term in _TOPIC_TERMS:
            if pattern.search(message):
                return _topic_query(message, term)
    return document_url


def _like(text):
    return "%" + escape_like(text) + "%"


def _ram_table(headers):
    """Recognize the declaration table by all four column meanings."""
    fields = {" ".join(str(value).casefold().split()) for value in headers}
    return {"os version", "must be low ram", "optionally low ram", "not qualified for gms"} <= fields


def _policy_table_version_column(headers):
    return next((index for index, header in enumerate(headers)
                 if header.strip().casefold() in {"os version", "os version (api level)", "android version"}), None)


def _policy_table_version(label):
    match = re.match(rf"^(?:Android\s+)?({_POLICY_VERSION})(?=\s|$)", label, re.I)
    return match.group(1).upper() if match else ""


def _topic_paths(conn, term):
    direct = conn.execute(
        'SELECT DISTINCT path FROM gms_update_requirement_sections WHERE source_key=? '
        'AND (title=? COLLATE NOCASE OR title LIKE ? ESCAPE "\\") '
        'ORDER BY title=? COLLATE NOCASE DESC, level, path LIMIT ?',
        (SOURCE, term, _like(term), term, MAX_SECTIONS),
    ).fetchall()
    if direct:
        return [row["path"] for row in direct], "heading"

    words = list(dict.fromkeys(
        word for word in re.findall(r"[^\W_]+", term.casefold())
        if len(word) > 1 and word not in _TOPIC_STOPWORDS
    ))[:8]
    if not words:
        return [], "heading"
    matches = []
    candidates = []
    for row in conn.execute(
        "SELECT title,path,level FROM gms_update_requirement_sections WHERE source_key=?", (SOURCE,),
    ):
        title_words = set(re.findall(r"[^\W_]+", row["title"].casefold()))
        matched = {word for word in words if word in title_words or (len(word) >= 4 and any(
            token.startswith(word) for token in title_words))}
        score = (-len(matched), -sum(word in title_words for word in matched), row["level"], row["path"])
        if len(matched) == len(words):
            matches.append(score)
        elif len(matched - {"level", "support", "overview"}) >= 2 and 3 * len(matched) >= 2 * len(words):
            candidates.append(score)
    if matches:
        return list(dict.fromkeys(row[-1] for row in sorted(matches)))[:MAX_SECTIONS], "heading"
    if candidates:
        ranked = sorted(candidates)
        return list(dict.fromkeys(row[-1] for row in ranked if row[0] == ranked[0][0]))[:MAX_SECTIONS], "heading_candidate"

    if len([word for word in words if len(word) >= 4]) < 2:
        return [], "heading"
    predicate = ' AND '.join('text_excerpt LIKE ? ESCAPE "\\"' for _ in words)
    rows = conn.execute(
        "SELECT path FROM gms_update_requirement_sections WHERE source_key=? AND "
        + predicate + " ORDER BY length(text_excerpt),path LIMIT ?",
        (SOURCE, *(_like(word) for word in words), MAX_SECTIONS),
    )
    return [row["path"] for row in rows], "content"


def _matches_android(label, version):
    match = re.fullmatch(r"Android\s+(\d{2})(?:\s+(or higher|and higher|or later|and later))?",
                         str(label).strip(), re.I)
    if not match:
        return False
    minimum = int(match.group(1))
    return version >= minimum if match.group(2) else version == minimum


_EXPLICIT_GO_DEFINITION = re.compile(
    r'\bA Go device is\b.{1,700}?(?=\s+(?:See Android Go|A new S/W|Note:|\[GMS)|$)',
    re.I,
)


def _ram_candidate_version(original, context, version):
    """Classify simple explicit device OS scopes; ambiguous scopes stay unverified."""
    scopes = []
    for text in (context, original):
        match = re.search(
            r'\bDEVICEs?\s+(?:that\s+)?(?:running|run|launching with|launching or upgrading to|'
            r'launching with or upgrading to|upgrading to)\s+Android\s+(\d{2})'
            r'(?:\s+(or higher|or later|and higher|to\s+Android\s+\d{2}))?'
            r'(?=\s*[:.,;]|\s+(?:with|and|that|including|MUST|MAY|are)\b|$)',
            text, re.I,
        )
        if not match:
            continue
        low = int(match.group(1))
        qualifier = (match.group(2) or '').lower()
        high = int(qualifier[-2:]) if qualifier.startswith('to android ') else (
            99 if qualifier else low)
        scopes.append(low <= version <= high)
    if scopes and all(scopes):
        return "version_match"
    if scopes and not any(scopes):
        return "other_version"
    return "unverified"


def _related_ram_evidence(conn, revision, coverage, excluded_keys, android_version):
    """Search the retained revision across sections, not just the declaration rule.

    A RAM mention is a candidate, not an applicable certification threshold.
    Keep the indexed conditions and nearby text for human review.
    """
    sections = {}
    excluded_subsystem_sections = 0
    scanned_sections = 0
    definitions = []
    seen_clauses = set()
    other_version_clauses = 0
    anchors = coverage.get("section_anchors") or {}
    for row in conn.execute(
        "SELECT section_key,path,text_excerpt FROM gms_update_requirement_sections "
        "WHERE source_key=? ORDER BY rowid", (SOURCE,),
    ):
        key = row["section_key"]
        if key in excluded_keys:
            continue
        scanned_sections += 1
        if _SUBSYSTEM_MEMORY.search(row["path"]):
            excluded_subsystem_sections += 1
            continue
        anchor = anchors.get(key)
        sections[key] = {
            "title": row["path"], "section_key": key, "source_revision": revision,
            "source_url": SOURCE_URL + "#" + quote(anchor, safe="-_.:") if anchor else "",
            "clauses": [], "table_rows": [], "fragments": [],
            "go_definition": bool(_GO_DEFINITION.search(row["text_excerpt"])),
            "clause_matches": 0, "table_row_matches": 0, "fragment_matches": 0,
        }
        text = row["text_excerpt"]
        for match in _EXPLICIT_GO_DEFINITION.finditer(text):
            definition = match.group(0).strip()
            if definition and all(item["text"] != definition for item in definitions):
                definitions.append({"text": definition, "title": row["path"],
                                    "source_url": sections[key]["source_url"]})
        # Merge nearby matches so a long condition/list is not represented as
        # several near-identical snippets. These are explicitly excerpts.
        ranges = []
        for match in sorted([*RAM_TERM.finditer(text), *_GO_DEFINITION.finditer(text)], key=lambda m: m.start()):
            start, end = max(0, match.start() - 260), min(len(text), match.end() + 360)
            if ranges and start <= ranges[-1][1] and end - ranges[-1][0] <= 1400:
                ranges[-1] = (ranges[-1][0], end)
            else:
                ranges.append((start, end))
        item = sections[key]
        item["fragment_matches"] = len(ranges)
        item["fragments"] = [
            {"text": text[start:end], "start": start, "end": end,
             "excerpt": start != 0 or end != len(text)}
            for start, end in ranges[:MAX_RELATED_FRAGMENTS]
        ]
    for row in conn.execute(
        "SELECT * FROM gms_update_requirement_clauses WHERE source_key=? AND source_revision=? "
        "ORDER BY rowid", (SOURCE, revision),
    ):
        item = sections.get(row["section_key"])
        if item is None or not RAM_TERM.search(row["original_text"] + "\n" + row["context_text"]):
            continue
        # A firmware buffer measured in bytes is not installed device RAM.
        if not re.search(r'\bRAM\b', row["original_text"] + "\n" + row["context_text"], re.I) and re.search(
            r'\b(?:\d+\s+bytes|APF|Packet Filter)\b', row["original_text"], re.I
        ):
            continue
        identity = (row["requirement_id"], row["original_text"], row["context_text"], row["scope_json"])
        if identity in seen_clauses:
            continue
        seen_clauses.add(identity)
        applicability = _ram_candidate_version(row["original_text"], row["context_text"], android_version)
        if applicability == "other_version":
            other_version_clauses += 1
        item["clause_matches"] += 1
        if len(item["clauses"]) < MAX_RELATED_CLAUSES:
            item["clauses"].append({**{k: row[k] for k in (
                "requirement_id", "original_text", "context_text", "source_url", "content_hash",
                "change_version", "change_kind", "scope_json",
            )}, "version_applicability": applicability})
    for row in conn.execute(
        "SELECT * FROM gms_update_requirement_table_rows WHERE source_key=? "
        "ORDER BY table_index,row_index", (SOURCE,),
    ):
        item = sections.get(row["section_key"])
        if item is None:
            continue
        headers, values = json.loads(row["headers_json"]), json.loads(row["values_json"])
        if not RAM_TERM.search(" ".join(map(str, headers + values))):
            continue
        item["table_row_matches"] += 1
        if len(item["table_rows"]) < MAX_RELATED_TABLE_ROWS:
            item["table_rows"].append({"headers": headers, "values": values,
                                       "content_hash": row["content_hash"]})
    matches = [item for item in sections.values()
               if item["clause_matches"] or item["table_row_matches"] or item["fragment_matches"]]
    # Prefer direct clause evidence, but retain section-only notes and tables.
    matches.sort(key=lambda item: (not item["go_definition"], not item["clause_matches"],
                                   not item["table_row_matches"], item["section_key"]))
    selected = matches[:MAX_RELATED_SECTIONS]
    return {
        "sections": selected, "section_matches": len(matches),
        "clause_matches": sum(item["clause_matches"] for item in matches),
        "table_row_matches": sum(item["table_row_matches"] for item in matches),
        "scanned_sections": scanned_sections,
        "excluded_subsystem_sections": excluded_subsystem_sections,
        "go_product_definitions": definitions[:5],
        "other_version_clauses": other_version_clauses,
        "truncated": len(matches) > len(selected) or any(
            item["clause_matches"] > len(item["clauses"])
            or item["table_row_matches"] > len(item["table_rows"])
            or item["fragment_matches"] > len(item["fragments"]) for item in selected
        ),
        "coverage_complete": False, "applicability_verified": False,
        "scope": "retained_revision_ram_mentions",
    }


def _section_evidence(coverage, key, original, clauses, rows, context_limited):
    """Resolve only retained offsets and selected table/clause identities."""
    links = (coverage.get("section_evidence_links") or {}).get(key, {})
    clause_keys = {item["clause_key"] for item in clauses}
    table_indexes = {item["table_index"] for item in rows}
    tables = [dict(item) for item in links.get("tables", [])
              if item["table_index"] in table_indexes]
    notes = []
    for item in links.get("notes", []):
        start, end = item["start"], item["end"]
        if not 0 <= start < end <= len(original):
            continue
        explicit = [table["table_index"] for table in tables
                    if item.get("anchor") and item["anchor"] in table.get("local_links", [])
                    and item.get("scope") == table.get("scope")]
        # A note in the same clause is useful for review but adjacency alone
        # cannot establish an explicit anchor or binding applicability.
        owned = item.get("clause_key") in clause_keys
        if context_limited and not (explicit or owned):
            continue
        note = {**item, "text": original[start:end], "linked_tables": explicit,
                "association": "explicit_anchor" if explicit else "adjacent_candidate"}
        if note.get("clause_key") not in clause_keys:
            note["clause_key"] = ""
        if note.get("table_index") not in table_indexes:
            note["table_index"] = None
        notes.append(note)
    for table in tables:
        if table.get("clause_key") not in clause_keys:
            table["clause_key"] = ""
    return {"tables": tables[:MAX_ROWS], "notes": notes[:MAX_ROWS],
            "available": key in (coverage.get("section_evidence_links") or {}),
            "truncated": len(tables) > MAX_ROWS or len(notes) > MAX_ROWS,
            "applicability_verified": False}


def requirement_index_consistent(conn, coverage):
    """Check the retained revision against all indexed record families."""
    if not coverage or not coverage.get("source_revision"):
        return False
    counts = conn.execute(
        "SELECT count(*) AS total, count(DISTINCT source_revision) AS revisions, "
        "min(source_revision) AS revision FROM gms_update_requirement_clauses WHERE source_key=?",
        (SOURCE,),
    ).fetchone()
    if (not counts["total"] or counts["total"] != coverage.get("clause_candidates")
            or counts["revisions"] != 1 or counts["revision"] != coverage["source_revision"]):
        return False
    sections = conn.execute(
        "SELECT count(*) FROM gms_update_requirement_sections WHERE source_key=?", (SOURCE,),
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT count(*) FROM gms_update_requirement_table_rows WHERE source_key=?", (SOURCE,),
    ).fetchone()[0]
    return sections == coverage.get("sections") and rows == coverage.get("table_rows")


def read_requirement_index_status(conn):
    row = conn.execute(
        "SELECT * FROM gms_update_requirement_coverage WHERE source_key=?", (SOURCE,),
    ).fetchone()
    latest = conn.execute(
        "SELECT r.run_id,r.state,r.discovered,r.fetched,r.parsed,EXISTS (SELECT 1 FROM gms_update_documents d "
        "WHERE d.run_id=r.run_id AND d.source_key=r.source_key AND d.state='partner_session_unverified') AS session_unverified "
        "FROM gms_update_source_results r WHERE r.source_key=? ORDER BY r.run_id DESC LIMIT 1", (SOURCE,),
    ).fetchone()
    coverage = json.loads(row["coverage_json"]) if row else None
    consistent = requirement_index_consistent(conn, coverage)
    selector_coverage = None
    if coverage is not None and "selector_panels_observed" in coverage:
        panels = coverage.get("selector_panels") or {}
        observed = coverage["selector_panels_observed"]
        selector_coverage = {
            "observed": observed, "indexed": len(panels),
            "by_label": dict(sorted(Counter(item["label"] for item in panels.values()).items())),
            "complete_for_response": consistent and observed == len(panels),
        }
    scan = dict(latest) if latest else None
    refresh_status = "partner_session_unverified" if scan and scan.pop("session_unverified") else (
        scan["state"] if scan else "not_scanned")
    return {
        "coverage": coverage,
        "selector_coverage": selector_coverage,
        "index_consistent": consistent,
        "latest_confirmed": bool(consistent and latest and latest["run_id"] == row["run_id"]
                                 and latest["state"] == "ready"),
        "coverage_complete": False,
        "indexed_run_id": row["run_id"] if row else None,
        "indexed_at": row["indexed_at"] if row else None,
        "latest_scan": scan, "refresh_status": refresh_status,
    }


def _policy_clause(item, revision):
    result = {key: item[key] for key in ("requirement_id", "change_version", "change_kind",
              "source_url", "content_hash", "original_text", "context_text", "scope_json",
              "version_mentions_json", "clause_key")}
    if item["original_text"]:
        evidence = PolicyEvidence(SOURCE, item["clause_key"], revision, item["section_title"],
                                  item["requirement_id"], item["source_url"], "human_only")
        result["evidence_coordinates"] = evidence.coordinates(
            0, len(item["original_text"]), item["original_text"])
    return result


def _feature_clauses(conn, revision, flag, android_version, chipset):
    """Select definitions mentioning the exact feature, preserving their scopes."""
    boundary = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(flag)}(?![A-Za-z0-9_]|\.[A-Za-z0-9_])", re.I)
    rows = conn.execute(
        "SELECT clause_key,section_key,change_version,change_kind,context_text,original_text,scope_json "
        "FROM gms_update_requirement_clauses "
        "WHERE source_key=? AND source_revision=? AND instr(lower(original_text),?)>0 "
        "ORDER BY requirement_id,clause_key", (SOURCE, revision, flag),
    )
    matches = [(row, {scope.upper() for scope in json.loads(row["scope_json"])}) for row in rows
               if boundary.search(row["original_text"])]
    matches = [(row, scopes) for row, scopes in matches if not chipset or chipset in scopes]
    requested_marker = f"Android {android_version}" if android_version is not None else ""
    device_scope = re.compile(rf"(?<![a-z])(?:launch(?:ed|ing)\s+with|running(?:\s+on)?)\s+{requested_marker}(?![0-9A-Z]|\.\d)", re.I)
    bases = {}
    if requested_marker:
        for row, scopes in matches:
            if row["change_kind"] == "removed":
                continue
            if row["change_version"] == requested_marker:
                bases[row["clause_key"]] = "revision_marker"
            elif "DEVICE" in scopes and device_scope.search(row["context_text"]):
                bases[row["clause_key"]] = "scope_condition"
    by_section = {}
    for row, _ in matches:
        if not bases or row["clause_key"] in bases:
            by_section.setdefault(row["section_key"], []).append(row["clause_key"])
    return by_section, bases, len(matches)


def lookup_requirement_sections(conn, query):
    """Return bounded, revision-bound human-readable evidence."""
    status = read_requirement_index_status(conn)
    coverage = status["coverage"]
    latest = status["latest_scan"]
    refresh_status = status["refresh_status"]
    if coverage is None:
        return {"status": "scan_failed" if latest and latest["state"] == "failed" else "not_indexed",
                "sections": [], "coverage_complete": False,
                "latest_scan": latest, "latest_scan_confirmed": False, "refresh_status": refresh_status}
    revision = coverage.get("source_revision") or ""
    if not revision:
        return {"status": "revision_missing", "sections": [], "coverage_complete": False,
                "latest_scan": latest, "latest_scan_confirmed": False}
    params = [SOURCE]
    keys = []
    topic = _TOPIC_QUERY.fullmatch(query.strip())
    requested_versions = topic.group(2).upper().split(",") if topic and topic.group(2) else []
    topic_match = "heading"
    anchors = coverage.get("section_anchors") or {}
    version_match = re.fullmatch(r"section:low ram;android=(\d{2})", query.strip(), re.I)
    android_version = int(version_match.group(1)) if version_match else None
    if version_match:
        query = "section:Low RAM"
    feature_match = _FEATURE_QUERY.fullmatch(query.strip())
    requested_feature = feature_match.group(1).lower() if feature_match else ""
    chipset_match = re.fullmatch(r"(section:[^;]+);chipset=(\d{1,2})", query.strip(), re.I)
    requested_chipset = ""
    if topic and topic.group(3):
        requested_chipset = "CHIPSET-" + topic.group(3)
    if chipset_match and CLAUSE_ID.fullmatch(chipset_match.group(1).removeprefix("section:")):
        query = chipset_match.group(1)
        requested_chipset = "CHIPSET-" + chipset_match.group(2)
    if feature_match:
        if feature_match.group(2):
            android_version = int(feature_match.group(2))
        if feature_match.group(3):
            requested_chipset = "CHIPSET-" + feature_match.group(3)
    ram_scope = query.strip().casefold() in {"section:low ram", "section:gms-10.0-001"}
    clause_query = query.removeprefix("section:").strip()
    exact_clause = clause_query if CLAUSE_ID.fullmatch(clause_query) else ""
    section_limit = MAX_EXACT_SECTIONS if exact_clause or requested_feature or topic else MAX_SECTIONS
    scope_filter = " AND EXISTS (SELECT 1 FROM json_each(scope_json) WHERE value=? COLLATE NOCASE)" if requested_chipset else ""
    scope_params = (requested_chipset,) if requested_chipset else ()
    try:
        parsed = urlsplit(query) if query.startswith(("https://", "http://")) else None
    except ValueError:
        return {"status": "invalid_url", "sections": [], "coverage_complete": False}
    order = "level DESC, section_key"
    order_params = []
    feature_by_section = {}
    feature_bases = {}
    feature_matches = 0
    if parsed:
        if (parsed.scheme != "https" or parsed.netloc != "docs.partner.android.com"
                or parsed.path.rstrip("/") != urlsplit(SOURCE_URL).path or not parsed.fragment):
            return {"status": "anchor_required", "sections": [], "coverage_complete": False}
        anchor = unquote(parsed.fragment)
        anchor = _LEGACY_ANCHORS.get(anchor, anchor)
        ram_scope = anchor in {"low-ram", "GMS-10.0-001"}
        keys = [key for key, value in anchors.items() if value == anchor][:MAX_ROWS]
        # Previously indexed revisions may still have exact clause URLs.
        for hit in conn.execute(
            "SELECT DISTINCT section_key FROM gms_update_requirement_clauses "
            "WHERE source_key=? AND source_revision=? AND anchor_kind='clause' "
            "AND requirement_id=? COLLATE NOCASE",
            (SOURCE, revision, anchor),
        ):
            if hit[0] not in keys:
                keys.append(hit[0])
        if not keys:
            return {"status": "anchor_not_indexed", "sections": [], "coverage_complete": False}
        predicate = "section_key IN (" + ",".join("?" for _ in keys) + ")"
        params.extend(keys)
    elif topic:
        paths, topic_match = _topic_paths(conn, topic.group(1))
        # A heading match owns descendants, while prose hits are individual candidates.
        heading_match = topic_match in {"heading", "heading_candidate"}
        path_test = '(path=? OR path LIKE ? ESCAPE "\\")' if heading_match else "path=?"
        predicate = " OR ".join(path_test for _ in paths)
        predicate = "(" + predicate + ")" if predicate else "0=1"
        for path in paths:
            params.append(path)
            if heading_match:
                params.append(escape_like(path + " / ") + "%")
        # Select the requested panels before applying the result limit. Other
        # policies can cover several Android releases without a chipset panel.
        if requested_chipset:
            prefix = "% / " + requested_chipset
            predicate += " AND (upper(path) LIKE ? OR upper(path) LIKE ?)"
            params.extend((prefix, prefix + " / %"))
        elif requested_versions and all(version.isdecimal() for version in requested_versions):
            choices = ' OR '.join("upper(path) LIKE ? OR upper(path) LIKE ?" for _ in requested_versions)
            predicate += " AND (instr(upper(path),' / CHIPSET-')=0 OR " + choices + ")"
            for version in requested_versions:
                prefix = "% / CHIPSET-" + version
                params.extend((prefix, prefix + " / %"))
        order = "path, section_key"
    elif query.strip().casefold() == "section:low ram":
        # The certification memory intent refers to the declaration rule, not
        # every section that mentions low RAM (preload, performance, etc.).
        # Match the indexed clause or its actual section anchor; never invent text.
        keys = [key for key, anchor in (coverage.get("section_anchors") or {}).items()
                if anchor == "low-ram"]
        for hit in conn.execute(
            "SELECT DISTINCT section_key FROM gms_update_requirement_clauses "
            "WHERE source_key=? AND source_revision=? AND requirement_id=?",
            (SOURCE, revision, "GMS-10.0-001"),
        ):
            if hit[0] not in keys:
                keys.append(hit[0])
        predicate = "section_key IN (" + ",".join("?" for _ in keys) + ")" if keys else "0=1"
        params.extend(keys)
    elif exact_clause:
        predicate = ("section_key IN (SELECT section_key FROM gms_update_requirement_clauses "
                     "WHERE source_key=? AND source_revision=? AND requirement_id=? COLLATE NOCASE" + scope_filter + ")")
        params.extend([SOURCE, revision, exact_clause, *scope_params])
    elif requested_feature:
        feature_by_section, feature_bases, feature_matches = _feature_clauses(
            conn, revision, requested_feature, android_version, requested_chipset,
        )
        keys = list(feature_by_section)[:section_limit + 1]
        predicate = "section_key IN (" + ",".join("?" for _ in keys) + ")" if keys else "0=1"
        params.extend(keys)
    else:
        term = query.removeprefix("section:").strip()
        if not term:
            return {"status": "query_required", "sections": [], "coverage_complete": False}
        predicate = ('(title LIKE ? ESCAPE "\\" OR text_excerpt LIKE ? ESCAPE "\\")')
        params.extend([_like(term), _like(term)])
        order = 'CASE WHEN title LIKE ? ESCAPE "\\" THEN 0 ELSE 1 END, level DESC, section_key'
        order_params.append(_like(term))
    sections = conn.execute(
        "SELECT * FROM gms_update_requirement_sections WHERE source_key=? AND " + predicate
        + " ORDER BY " + order + " LIMIT ?", (*params, *order_params, section_limit + 1)
    ).fetchall()
    result = []
    saw_version_axis = False
    for section in sections[:section_limit]:
        key = section["section_key"]
        # Low RAM still checks for neighboring clauses before showing the section excerpt.
        clause_filter = " AND requirement_id=? COLLATE NOCASE" if exact_clause and (not ram_scope or requested_chipset) else ""
        clause_params = (*((exact_clause,) if clause_filter else ()), *scope_params)
        if requested_feature:
            feature_keys = feature_by_section[key][:MAX_ROWS + 1]
            clause_filter = " AND clause_key IN (" + ",".join("?" for _ in feature_keys) + ")"
            clause_params = (*feature_keys, *scope_params)
        clauses = conn.execute(
            "SELECT * FROM gms_update_requirement_clauses WHERE source_key=? AND section_key=? "
            "AND source_revision=?" + clause_filter + scope_filter + " ORDER BY requirement_id,clause_key LIMIT ?",
            (SOURCE, key, revision, *clause_params, MAX_ROWS + 1),
        ).fetchall()
        rows = conn.execute(
            "SELECT * FROM gms_update_requirement_table_rows WHERE source_key=? AND section_key=? "
            "ORDER BY table_index,row_index LIMIT ?", (SOURCE, key, MAX_ROWS + 1)
        ).fetchall()
        text = section["text_excerpt"]
        panel = (coverage.get("selector_panels") or {}).get(key)
        if topic and panel and panel["label"].casefold().startswith("hide ") and not (clauses or rows):
            continue
        bounded = len(clauses) > MAX_ROWS or len(rows) > MAX_ROWS
        context_limited = False
        if requested_feature:
            clause_keys = {item["clause_key"] for item in clauses}
            table_indexes = {item["table_index"] for item in
                             (coverage.get("section_evidence_links") or {}).get(key, {}).get("tables", [])
                             if item.get("clause_key") in clause_keys}
            rows = [item for item in rows if item["table_index"] in table_indexes]
            context_limited = True
            text = ""
        if ram_scope:
            # Older indexes may attach neighboring storage policy to this heading.
            # Only display the exact clause and a table with the declaration schema.
            filtered_clauses = [item for item in clauses if item["requirement_id"] == "GMS-10.0-001"]
            filtered_rows = [item for item in rows if _ram_table(json.loads(item["headers_json"]))]
            context_limited = (len(filtered_clauses) != len(clauses) or len(filtered_rows) != len(rows)
                               or bounded)
            clauses, rows = filtered_clauses, filtered_rows
            if context_limited:
                # The flattened legacy excerpt cannot reliably separate notes and
                # adjacent policy; do not present it as an exact original section.
                text = ""
        anchor = (coverage.get("section_anchors") or {}).get(key)
        url = SOURCE_URL + "#" + quote(anchor, safe="-_.:") if anchor else ""
        if not url:
            urls = {item["source_url"] for item in clauses if item["anchor_kind"] == "section"}
            if len(urls) == 1:
                url = urls.pop()
        if ram_scope and not clauses:
            continue
        table_rows = [{"headers": json.loads(item["headers_json"]),
                       "values": json.loads(item["values_json"]),
                       "table_index": item["table_index"], "row_index": item["row_index"],
                       "content_hash": item["content_hash"]} for item in rows[:MAX_ROWS]]
        version_rows = []
        if android_version is not None:
            for item in table_rows:
                headers = [" ".join(str(value).casefold().split()) for value in item["headers"]]
                if "os version" not in headers:
                    continue
                index = headers.index("os version")
                if index < len(item["values"]) and _matches_android(item["values"][index], android_version):
                    version_rows.append(item)
        if topic or parsed:
            for item in table_rows:
                column = _policy_table_version_column(item["headers"])
                if column is not None and column < len(item["values"]):
                    item["version_column"] = column
                    item["android_version"] = _policy_table_version(item["values"][column])
            if requested_versions and any("version_column" in item for item in table_rows):
                saw_version_axis = True
                version_rows = [item for item in table_rows if item.get("android_version") in requested_versions]
                if not version_rows:
                    continue
        result.append({
            "context_limited": context_limited, "version_rows": version_rows,
            "section_key": key, "title": section["path"], "source_url": url,
            "selector_panel": panel,
            "source_revision": revision, "text": text[:MAX_TEXT],
            "clauses": [{**_policy_clause(item, revision), **(
                {"version_match_basis": feature_bases[item["clause_key"]]} if item["clause_key"] in feature_bases else {})}
                for item in clauses[:MAX_ROWS]],
            "table_rows": table_rows,
            "structured_evidence": _section_evidence(coverage, key, section["text_excerpt"],
                                                     clauses[:MAX_ROWS], rows[:MAX_ROWS], context_limited),
            "media": [] if context_limited else [item for item in coverage.get("media", [])
                                                 if item.get("section_key") == key][:MAX_ROWS],
            "truncated": (len(text) > MAX_TEXT or bounded),
        })
    related_ram = (_related_ram_evidence(conn, revision, coverage, set(keys), android_version)
                   if version_match else None)
    found_versions = {row.get("android_version") for section in result for row in section["version_rows"]}
    return {"status": "matched" if result or (related_ram and related_ram["sections"]) else "no_match",
            "sections": result, "related_ram": related_ram,
            "requested_android_version": android_version,
            "requested_chipset": requested_chipset or None,
            "requested_feature": requested_feature or None,
            "feature_marked_matches": sum(basis == "revision_marker" for basis in feature_bases.values()),
            "feature_applicability_matches": sum(basis == "scope_condition" for basis in feature_bases.values()),
            "feature_total_matches": feature_matches,
            "lookup_scope": ("policy_topic" if topic else
                             "low_ram_declaration" if ram_scope else "feature_flag" if requested_feature else "section"),
            **({"requested_policy_versions": requested_versions, "topic_title": topic.group(1), "topic_match": topic_match,
                "missing_policy_versions": [version for version in requested_versions if version not in found_versions]
                if saw_version_axis else []} if topic else {}),
            "source_revision": revision, "indexed_at": status["indexed_at"],
            "revision_text_scope": coverage.get("revision_text_scope", "unknown"),
            "historical_applicability_verified": False,
            "index_consistent": status["index_consistent"],
            "latest_scan": latest, "refresh_status": refresh_status, "indexed_run_id": status["indexed_run_id"],
            "latest_scan_confirmed": status["latest_confirmed"],
            "truncated": len(sections) > section_limit or any(item["truncated"] for item in result),
            "coverage_complete": False, "applicability_verified": False,
            "original_document_verified": False, "scope": "retained_partner_html_human_only"}
