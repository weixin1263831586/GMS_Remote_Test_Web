"""Redmine URL, attachment and naming helpers."""

import base64
import re
import urllib.parse
from datetime import datetime
from pathlib import PurePath
from typing import Any

from foundation.observability.timestamps import try_parse_utc, utc_iso


REDMINE_ISSUE_PATTERN = r'/issues/(\d+)'
REDMINE_ATTACHMENT_PATTERN = r'/attachments/(?:download/)?(\d+)'

COMPILED_REDMINE_ISSUE_PATTERN = re.compile(REDMINE_ISSUE_PATTERN)
COMPILED_REDMINE_ATTACHMENT_PATTERN = re.compile(REDMINE_ATTACHMENT_PATTERN)
COMPILED_REPORT_NAME_PATTERN = re.compile(r'Redmine-(\d+)-(.+)')
COMPILED_CONTENT_DISPOSITION_PATTERN = re.compile(
    r"filename\*=UTF-8''([^\;]+)|filename=\"([^\"]+)\"|filename=([^\s;]+)"
)
COMPILED_ISSUE_LINK_PATTERN = re.compile(r'href=["\'][^"\']*/issues/(\d+)[^"\']*["\']')
SAFE_ATTACHMENT_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
MAX_ATTACHMENT_FILENAME_LENGTH = 180


def parse_iso(value: Any) -> datetime | None:
    """Redmine API timestamps use UTC, including naive SDK datetime values."""
    return try_parse_utc(value)


def to_iso8601(value: Any) -> str:
    """Normalize Redmine API instants at ingestion; calendar dates stay dates."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text if try_parse_utc(text) is not None else ""
    parsed = try_parse_utc(value)
    return utc_iso(parsed, timespec="auto") if parsed is not None else ""


def create_basic_auth_header(username: str, password: str) -> dict[str, str]:
    """Create a Basic Authentication header."""
    credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {'Authorization': f'Basic {credentials}'}


def build_redmine_download_url(base_url: str, attachment_id: str) -> str:
    """Build the canonical Redmine attachment download URL."""
    return f"{base_url}/attachments/download/{urllib.parse.quote(str(attachment_id), safe='')}/"


def extract_filename_from_content_disposition(content_disposition: str) -> str | None:
    """Extract filename from a Content-Disposition header."""
    if not content_disposition:
        return None
    match = COMPILED_CONTENT_DISPOSITION_PATTERN.search(content_disposition)
    if not match:
        return None
    filename = match.group(1) or match.group(2) or match.group(3)
    return urllib.parse.unquote(filename) if filename else None


def sanitize_attachment_filename(filename: str | None, default: str = "attachment") -> str:
    """Return a filesystem/header safe Redmine attachment basename."""
    name = str(filename or "").strip()
    name = PurePath(name.replace("\\", "/")).name.strip()
    name = SAFE_ATTACHMENT_FILENAME_RE.sub("_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name or name in {".", ".."}:
        name = default
    if len(name) > MAX_ATTACHMENT_FILENAME_LENGTH:
        stem, dot, suffix = name.rpartition(".")
        if dot and stem:
            suffix = suffix[:32]
            max_stem = MAX_ATTACHMENT_FILENAME_LENGTH - len(suffix) - 1
            name = f"{stem[:max_stem]}.{suffix}"
        else:
            name = name[:MAX_ATTACHMENT_FILENAME_LENGTH]
        name = name.rstrip(" .") or default
    return name


def attachment_content_disposition(filename: str | None) -> str:
    """Build a safe Content-Disposition header with an RFC 5987 filename field."""
    safe_name = sanitize_attachment_filename(filename)
    # Header 文件名仅保留 ASCII 安全字符。
    ascii_name = safe_name.encode("ascii", "ignore").decode("ascii") or "attachment"
    encoded_name = urllib.parse.quote(safe_name, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}"


def extract_redmine_issue_id_from_text(text: str) -> str | None:
    """Extract a Redmine issue id from URL or dropped HTML/text context."""
    if not text:
        return None
    match = COMPILED_REDMINE_ISSUE_PATTERN.search(text)
    return match.group(1) if match else None


def strip_redmine_report_prefix(filename: str) -> str:
    """Remove an existing Redmine-{issue}- prefix before applying the current issue prefix."""
    match = COMPILED_REPORT_NAME_PATTERN.match(filename or '')
    return match.group(2) if match else (filename or 'downloaded_file.zip')


def bounded_stale_days(value: Any, fallback: Any = 3) -> int:
    """Bound dashboard defaults and direct-call thresholds to the supported range."""
    for candidate in (value, fallback, 3):
        if candidate in (None, "", 0, "0"):
            continue
        try:
            parsed = int(candidate)
        except (TypeError, ValueError, OverflowError):
            continue
        if parsed >= 1:
            return min(parsed, 30)
    return 3


def detect_soc_platform(subject: str, description: str, fixed_version: str) -> str:
    """Extract the Rockchip platform from issue metadata."""
    match = re.search(r"(RK\d{4,})", f"{subject} {description} {fixed_version}", re.IGNORECASE)
    return match.group(1).upper() if match else ""


def detect_android_version(
    subject: str, description: str, fixed_version: str, *, major_only: bool = False,
) -> str:
    """Extract Android version; case matching can normalize to the major version."""
    match = re.search(r"android\s*(\d+(?:\.\d+)*)", f"{subject} {description} {fixed_version}", re.IGNORECASE)
    if not match:
        return ""
    version = match.group(1)
    return f"Android{version.split('.')[0] if major_only else version}"


def search_query_tokens(query: str) -> list[str]:
    """Bound FTS query tokens while preserving whole test identifiers."""
    return [token for token in query.replace('"', " ").split() if len(token) >= 2][:12]


def build_search_fts_query(query: str, *, phrase_symbols: bool = False) -> str:
    """Build a quoted OR query; archive searches preserve test-name phrases."""
    clauses = []
    for token in search_query_tokens(query):
        if phrase_symbols and "_" in token:
            parts = [part for part in re.split(r"[^A-Za-z0-9]+", token) if len(part) >= 2]
            if len(parts) >= 2:
                clauses.append(" ".join(f'"{part}"' for part in parts))
                continue
        clauses.append(f'"{token}"')
    return " OR ".join(clauses) or '"empty"'


def similarity_level(score: float) -> str:
    """Shared display levels; each retrieval path owns its scoring formula."""
    if score >= 70:
        return "high"
    if score >= 40:
        return "medium"
    return "low"
