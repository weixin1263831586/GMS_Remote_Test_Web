"""Selective non-thinking LLM repair for ambiguous PDF-extracted code blocks.

Architecture (Layer 2 + Layer 3 over deterministic Layer 1):
- Layer 2 (`detect_code_block_anomalies`): pure-Python structural router that
  flags only the small subset of fenced code blocks exhibiting PDF right-margin
  soft-wraps or collapsed multi-group boundaries.
- Layer 3 (`repair_pdf_markdown_code_blocks`): batches flagged blocks into a
  single-shot, non-thinking LLM call via `foundation.ai_runtime`, then enforces
  a strict deterministic character-conservation gate
  (`re.sub(r"\\s+", "", repaired) == re.sub(r"\\s+", "", original)`).
  Any block with even a single altered, added, or dropped non-whitespace
  character atomically reverts to the Layer 1 verbatim text.

Graceful degradation:
- Disabled via `GMS_PDF_LLM_REPAIR=0` or when `ai_models` is disabled /
  unconfigured / unreachable -> returns Layer 1 Markdown unchanged without
  failing PDF ingestion.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from foundation.ai_runtime import (
    call_provider_chain,
    extract_json_object,
    invoke_chat_completion,
)
from foundation.config import config_manager
from foundation.runtime_env import env_flag, env_get


logger = logging.getLogger(__name__)

DEFAULT_MAX_BLOCKS = 96
DEFAULT_BATCH_SIZE = 3
DEFAULT_TIMEOUT_SECONDS = 25
MAX_REPAIR_BLOCK_CHARS = 6000

_WHITESPACE_RE = re.compile(r"\s+")
_FENCE_BLOCK_RE = re.compile(
    r"(?m)^(?P<fence>`{3,}|~{3,})(?P<info>[^\n]*)\n(?P<body>.*?)\n(?P=fence)[ \t]*$",
    re.DOTALL,
)

# Generic structural anomaly patterns (zero document-specific hardcoding)
_LONG_IDENT_END_RE = re.compile(r"[A-Za-z0-9_./#-]{20,}[A-Za-z0-9_]$")
_IDENT_TAIL_CONT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\[\]]*(?:\s+\\)?$")
_STANDALONE_SUITE_RE = re.compile(
    r"^(?:[A-Z][a-z]+(?:Test|Cases|Host|Suite|Tests|Module)|(?:cts|gts|vts|sts|wvts)_[a-z0-9_]+)"
)
_COMMON_CODE_STARTERS = frozenset(
    {
        "adb",
        "and",
        "awk",
        "bool",
        "break",
        "case",
        "cat",
        "cd",
        "char",
        "chmod",
        "chown",
        "class",
        "const",
        "continue",
        "cp",
        "def",
        "default",
        "do",
        "done",
        "echo",
        "elif",
        "else",
        "end",
        "endif",
        "enum",
        "esac",
        "except",
        "export",
        "false",
        "fastboot",
        "fi",
        "finally",
        "find",
        "float",
        "for",
        "from",
        "func",
        "function",
        "git",
        "grep",
        "if",
        "ifeq",
        "ifdef",
        "ifndef",
        "import",
        "in",
        "include",
        "int",
        "java",
        "let",
        "local",
        "long",
        "ls",
        "make",
        "mkdir",
        "mv",
        "not",
        "null",
        "or",
        "package",
        "pass",
        "private",
        "protected",
        "public",
        "python",
        "python3",
        "return",
        "rm",
        "sed",
        "set",
        "sh",
        "static",
        "string",
        "struct",
        "sudo",
        "switch",
        "then",
        "throw",
        "true",
        "try",
        "type",
        "typedef",
        "unsigned",
        "unset",
        "var",
        "void",
        "while",
    }
)
_ASSERTION_COLON_END_RE = re.compile(
    r"(?:expected|was|actual|got|value|result)\s*:\s*$", re.IGNORECASE
)
_ANGLE_OR_BRACKET_START_RE = re.compile(r"^[<\[{]")
_SHELL_CONT_COMMENT_RE = re.compile(r"\\\s+#{1,2}\s*\S")
_INLINE_HASH_COMMENT_RE = re.compile(r"\s{2,}##\s*\S")
_UNCLOSED_INTERVAL_END_RE = re.compile(r"[\[(][^\]\)\n]{1,80},\s*$")
_INTERVAL_CLOSE_START_RE = re.compile(
    r"^(?:[\s+-]*\d+(?:\.\d+)?|[A-Za-z_][A-Za-z0-9_]*=[^\]\)\n]{1,24})\s*[\])]"
)
_LONG_PROSE_OR_LOG_END_RE = re.compile(r"[A-Za-z0-9_/,\u4e00-\u9fff]$")
_NON_CONT_NEXT_LINE_RE = re.compile(
    r"^(?:#|//|-|\+|\*|\$|\s|\d+\.|\"|'|http://|https://|"
    r"报错|关键|解决|说明|测试|当前|若|将|注意|生成|结果|备注|"
    r"arm64-|armeabi-|x86|"
    r"expected\b|but\s+was\b|actual\b|value\s+of\b|failure\b|error\b|warning\b|note\b|info\b|"
    r"android\.|com\.|org\.|net\.|java\.|javax\.|libcore\.|"
    r"out/|device/|packages/|vendor/|build/|system/|kernel|hardware/|frameworks/|package:|"
    r"PRODUCT_|BOARD_|LOCAL_|TARGET_|CONFIG_)",
    re.IGNORECASE,
)
_PUNCT_FOLD_TABLE = str.maketrans(
    {
        "：": ":",
        "，": ",",
        "（": "(",
        "）": ")",
        "“": '"',
        "”": '"',
        "‘": "'",
        "’": "'",
        "；": ";",
    }
)
_GROUP_HEADER_RE = re.compile(r"^[A-Z][A-Za-z0-9_.-]{5,}$")
_QUALIFIED_ITEM_RE = re.compile(r"^[A-Za-z0-9_./$-]+#[A-Za-z0-9_./$-]+")

_PLAIN_LANGS = frozenset({"", "text", "txt", "log", "plaintext"})

_REPAIR_SYSTEM_PROMPT = (
    "You are a strict PDF code-block whitespace/line-break repair engine.\n"
    "You receive a JSON object containing fenced code blocks extracted from a PDF.\n"
    "Some lines were accidentally split at the PDF right margin (mid-identifier, "
    "mid-assertion, mid-range bracket, or mid-comment) or lost blank lines between "
    "repeated logical groups.\n\n"
    "HARD RULES:\n"
    "1. Return ONLY a single valid JSON object: "
    "{\"blocks\": {\"<id>\": \"<repaired_code>\", ...}}.\n"
    "2. You may ONLY insert, remove, or adjust whitespace and newlines (\\n).\n"
    "3. NEVER add, delete, reorder, translate, or alter ANY non-whitespace character. "
    "Every block is verified by comparing "
    "re.sub(r'\\\\s+', '', repaired) == re.sub(r'\\\\s+', '', original); "
    "any single character mismatch causes immediate rejection.\n"
    "4. Join mid-identifier soft-wraps WITHOUT inserting a space "
    "(e.g. 'testFoo\\nBar' -> 'testFooBar').\n"
    "5. Join split assertions, numeric ranges, or inline comments with natural spacing "
    "(e.g. 'was:\\n<user[]>' -> 'was:<user[]>', '[8.80665,\\n10.8067]' -> '[8.80665, 10.8067]').\n"
    "6. In dense multi-group plain-text/log blocks with repeated header + item + detail entries, "
    "you may insert a single blank line before each new group header.\n"
    "7. If a block needs no change, return it verbatim."
)


@dataclass(frozen=True)
class _FencedBlock:
    index: int
    start: int
    end: int
    fence: str
    info: str
    body: str
    reasons: tuple[str, ...]


def is_whitespace_only_edit(original: str, candidate: str) -> bool:
    """Return True iff `candidate` preserves every non-whitespace char verbatim."""
    if not isinstance(candidate, str):
        return False
    if len(candidate) > len(original) + max(64, len(original) // 4):
        return False
    return _WHITESPACE_RE.sub("", candidate) == _WHITESPACE_RE.sub("", original)


def project_whitespace_edits(original: str, candidate: str) -> str | None:
    """Project only whitespace/newline edits from `candidate` onto verbatim `original` chars.

    Allows exact non-whitespace matches and punctuation-width equivalents (e.g. `：` -> `:`,
    `“` -> `"`), reconstructing the output with 100% verbatim original non-whitespace
    characters while rejecting any real alphanumeric or semantic hallucination.
    """
    if not isinstance(candidate, str) or not original:
        return None
    if is_whitespace_only_edit(original, candidate):
        return candidate

    orig_nonws = [(pos, ch) for pos, ch in enumerate(original) if not ch.isspace()]
    cand_nonws = [(pos, ch) for pos, ch in enumerate(candidate) if not ch.isspace()]
    if len(orig_nonws) != len(cand_nonws) or not orig_nonws:
        return None

    orig_norm = "".join(ch for _, ch in orig_nonws).translate(_PUNCT_FOLD_TABLE)
    cand_norm = "".join(ch for _, ch in cand_nonws).translate(_PUNCT_FOLD_TABLE)
    if orig_norm != cand_norm:
        return None

    out: list[str] = [candidate[: cand_nonws[0][0]]]
    for idx, (_, ch) in enumerate(orig_nonws):
        out.append(ch)
        if idx + 1 < len(orig_nonws):
            out.append(candidate[cand_nonws[idx][0] + 1 : cand_nonws[idx + 1][0]])
    out.append(candidate[cand_nonws[-1][0] + 1 :])
    projected = "".join(out)
    return projected if is_whitespace_only_edit(original, projected) else None


def detect_code_block_anomalies(code: str, lang: str = "") -> list[str]:
    """Detect generic PDF soft-wrap or collapsed-group anomalies in a code block."""
    if not code or len(code) > MAX_REPAIR_BLOCK_CHARS:
        return []
    lines = code.splitlines()
    if len(lines) < 2:
        return []

    reasons: list[str] = []
    norm_lang = (lang or "").strip().lower().split()[0] if (lang or "").strip() else ""

    for idx in range(len(lines) - 1):
        curr = lines[idx].rstrip()
        nxt = lines[idx + 1]
        nxt_stripped = nxt.strip()
        if not curr or not nxt_stripped:
            continue

        # 1. Mid-identifier right-margin soft-wrap (lowercase, uppercase, or numeric tail)
        if (
            "mid_identifier_wrap" not in reasons
            and len(curr) >= 45
            and not nxt.startswith((" ", "\t"))
            and _LONG_IDENT_END_RE.search(curr)
            and _IDENT_TAIL_CONT_RE.match(nxt_stripped)
            and not _STANDALONE_SUITE_RE.match(nxt_stripped)
        ):
            first_word = nxt_stripped.split()[0].rstrip(":;=({[.,")
            if (
                first_word.lower() not in _COMMON_CODE_STARTERS
                and not any(sep in first_word for sep in (".", "/", ":", "#"))
            ):
                reasons.append("mid_identifier_wrap")

        # 2. Dangling assertion/colon wrap (e.g. ...but was:\n<user[]>)
        if (
            "dangling_assertion_wrap" not in reasons
            and len(curr) >= 35
            and _ASSERTION_COLON_END_RE.search(curr)
            and _ANGLE_OR_BRACKET_START_RE.match(nxt_stripped)
        ):
            reasons.append("dangling_assertion_wrap")

        # 3. Shell continuation or inline `##` comment wrapped onto next line
        if (
            "shell_comment_wrap" not in reasons
            and (_SHELL_CONT_COMMENT_RE.search(curr) or _INLINE_HASH_COMMENT_RE.search(curr))
            and not nxt_stripped.startswith(("-", "#", "/", "$"))
            and not _NON_CONT_NEXT_LINE_RE.match(nxt)
            and len(nxt_stripped) <= 36
            and len(nxt_stripped.split()) <= 3
            and "=" not in nxt_stripped
            and ":=" not in nxt_stripped
        ):
            first_word = nxt_stripped.split()[0].rstrip(":;=({[.,")
            if first_word.lower() not in _COMMON_CODE_STARTERS:
                reasons.append("shell_comment_wrap")

        # 4. Unclosed numeric/key-value interval bracket split across lines
        if (
            "unclosed_interval_wrap" not in reasons
            and _UNCLOSED_INTERVAL_END_RE.search(curr)
            and _INTERVAL_CLOSE_START_RE.match(nxt_stripped)
        ):
            reasons.append("unclosed_interval_wrap")

        # 5. Long error/prose/value-list line inside code block wrapped onto a short tail
        if (
            "long_line_soft_wrap" not in reasons
            and norm_lang != "diff"
            and len(curr) >= 72
            and not nxt.startswith((" ", "\t"))
            and len(nxt_stripped) <= 28
            and _LONG_PROSE_OR_LOG_END_RE.search(curr)
            and not _NON_CONT_NEXT_LINE_RE.match(nxt)
            and not _STANDALONE_SUITE_RE.match(nxt_stripped)
            and ":=" not in nxt_stripped
            and "+=" not in nxt_stripped
            and "#" not in nxt_stripped
            and "://" not in nxt_stripped
            and not nxt_stripped.endswith(("{", "}", ";", ":"))
        ):
            first_tok = nxt_stripped.split()[0].rstrip(":;=({[.,")
            if first_tok.lower() not in _COMMON_CODE_STARTERS:
                reasons.append("long_line_soft_wrap")

    # 5. Dense multi-group plain-text/log block with 0 blank lines
    if norm_lang in _PLAIN_LANGS and len(lines) >= 8 and all(line.strip() for line in lines):
        group_headers = 0
        for idx in range(len(lines) - 1):
            curr = lines[idx].strip()
            nxt = lines[idx + 1].strip()
            if _GROUP_HEADER_RE.match(curr) and _QUALIFIED_ITEM_RE.match(nxt):
                group_headers += 1
        if group_headers >= 3:
            reasons.append("dense_multi_group_entries")

    return reasons


def _provider_catalog() -> tuple[list[str], dict[str, dict[str, Any]]]:
    try:
        config = config_manager.load_config() or {}
    except Exception:
        return [], {}
    ai_cfg = config.get("ai_models") if isinstance(config, dict) else None
    if not isinstance(ai_cfg, dict) or not ai_cfg.get("enabled"):
        return [], {}
    providers = ai_cfg.get("providers")
    if not isinstance(providers, dict) or not providers:
        return [], {}

    order: list[str] = []
    primary = str(ai_cfg.get("primary_provider") or "").strip()
    if primary and primary in providers:
        order.append(primary)
    for item in ai_cfg.get("fallback_providers") or []:
        name = str(item or "").strip()
        if name and name in providers and name not in order:
            order.append(name)
    for name in providers:
        if name not in order:
            order.append(name)

    valid_order = [
        name
        for name in order
        if isinstance(providers.get(name), dict)
        and providers[name].get("enabled", True) is not False
        and providers[name].get("base_url")
        and providers[name].get("model")
    ]
    return valid_order, providers


def _default_batch_invoker(
    batch: list[dict[str, Any]],
    *,
    timeout: int,
) -> tuple[dict[str, str] | None, str]:
    order, providers = _provider_catalog()
    if not order:
        return None, "provider_unconfigured"

    payload_text = json.dumps({"blocks": batch}, ensure_ascii=False)
    messages = [{"role": "user", "content": payload_text}]
    total_chars = sum(len(str(item.get("code") or "")) for item in batch)
    token_budget = max(512, min(4096, int(total_chars * 1.4) + 256))

    def _invoke(provider_name: str, provider_cfg: dict[str, Any]) -> dict[str, Any]:
        tuned_cfg = {**provider_cfg, "temperature": 0.0}
        completion = invoke_chat_completion(
            provider_name,
            tuned_cfg,
            messages=messages,
            max_tokens=token_budget,
            system_prompt=_REPAIR_SYSTEM_PROMPT,
            timeout=timeout,
            max_retries=1,
        )
        return {
            "success": completion.success,
            "text": completion.text,
            "error": completion.error,
            "stopped": completion.stopped,
        }

    result = call_provider_chain(order, providers, _invoke)
    if not result.get("success"):
        err_msg = str(result.get("error") or "provider_error")
        logger.warning("PDF LLM repair provider chain failed: %s", err_msg)
        return None, err_msg

    parsed = extract_json_object(str(result.get("text") or ""), required_keys=("blocks",))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("blocks"), dict):
        return None, "invalid_json_payload"

    repaired_map: dict[str, str] = {}
    for key, value in parsed["blocks"].items():
        if isinstance(value, str):
            repaired_map[str(key)] = value
    return repaired_map, ""


def _parse_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = str(env_get(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, min(maximum, int(raw)))
    except ValueError:
        return default


def repair_pdf_markdown_code_blocks(
    markdown: str,
    *,
    enabled: bool | None = None,
    max_blocks: int | None = None,
    batch_size: int | None = None,
    timeout: int | None = None,
    invoker: Callable[[list[dict[str, Any]]], dict[str, str] | None] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Selectively repair anomalous fenced code blocks with strict char conservation."""
    is_enabled = env_flag("GMS_PDF_LLM_REPAIR", default=True) if enabled is None else bool(enabled)
    stats: dict[str, Any] = {
        "enabled": is_enabled,
        "total_blocks": 0,
        "flagged_blocks": 0,
        "attempted_blocks": 0,
        "repaired_blocks": 0,
        "rejected_blocks": 0,
        "unchanged_blocks": 0,
        "batches": 0,
        "split_retries": 0,
        "skipped_reason": "",
    }
    if not markdown or not is_enabled:
        stats["skipped_reason"] = "disabled" if not is_enabled else "empty"
        return markdown, stats

    blocks: list[_FencedBlock] = []
    flagged: list[_FencedBlock] = []
    for idx, match in enumerate(_FENCE_BLOCK_RE.finditer(markdown)):
        info = match.group("info") or ""
        body = match.group("body") or ""
        reasons = tuple(detect_code_block_anomalies(body, info))
        block = _FencedBlock(
            index=idx,
            start=match.start(),
            end=match.end(),
            fence=match.group("fence"),
            info=info,
            body=body,
            reasons=reasons,
        )
        blocks.append(block)
        if reasons:
            flagged.append(block)

    stats["total_blocks"] = len(blocks)
    stats["flagged_blocks"] = len(flagged)
    if not flagged:
        stats["skipped_reason"] = "no_anomalies"
        return markdown, stats

    if invoker is None:
        order, _ = _provider_catalog()
        if not order:
            stats["skipped_reason"] = "provider_unconfigured"
            return markdown, stats

    block_cap = (
        max_blocks
        if max_blocks is not None
        else _parse_int_env("GMS_PDF_LLM_REPAIR_MAX_BLOCKS", DEFAULT_MAX_BLOCKS, 1, 200)
    )
    chunk_size = (
        batch_size
        if batch_size is not None
        else _parse_int_env("GMS_PDF_LLM_REPAIR_BATCH_SIZE", DEFAULT_BATCH_SIZE, 1, 20)
    )
    req_timeout = (
        timeout
        if timeout is not None
        else _parse_int_env("GMS_PDF_LLM_REPAIR_TIMEOUT", DEFAULT_TIMEOUT_SECONDS, 5, 120)
    )

    selected = flagged[:block_cap]
    stats["attempted_blocks"] = len(selected)
    replacements: dict[int, str] = {}

    def _invoke_chunk(sub_chunk: list[_FencedBlock]) -> tuple[dict[str, str], str]:
        stats["batches"] += 1
        batch_payload = [
            {
                "id": str(item.index),
                "lang": item.info.strip(),
                "reasons": list(item.reasons),
                "code": item.body,
            }
            for item in sub_chunk
        ]
        try:
            if invoker is not None:
                repaired_map = invoker(batch_payload)
                err = "" if repaired_map is not None else "invoker_returned_none"
            else:
                repaired_map, err = _default_batch_invoker(batch_payload, timeout=req_timeout)
        except Exception as exc:
            logger.warning("PDF LLM code-block repair batch failed: %s", exc)
            repaired_map = None
            err = str(exc)

        if repaired_map:
            return repaired_map, ""

        if err == "invalid_json_payload" and len(sub_chunk) > 1:
            stats["split_retries"] += 1
            mid = len(sub_chunk) // 2
            left_map, left_err = _invoke_chunk(sub_chunk[:mid])
            right_map, right_err = _invoke_chunk(sub_chunk[mid:])
            merged = {**left_map, **right_map}
            return merged, left_err or right_err

        return {}, err

    for start_idx in range(0, len(selected), chunk_size):
        chunk = selected[start_idx : start_idx + chunk_size]
        repaired_map, err = _invoke_chunk(chunk)
        if err and not stats["skipped_reason"]:
            stats["skipped_reason"] = err

        if not repaired_map:
            stats["unchanged_blocks"] += len(chunk)
            continue

        for item in chunk:
            candidate = repaired_map.get(str(item.index))
            if candidate is None or candidate == item.body:
                stats["unchanged_blocks"] += 1
                continue
            projected = project_whitespace_edits(item.body, candidate)
            if projected is None:
                stats["rejected_blocks"] += 1
                logger.warning(
                    "Rejected PDF LLM repair for code block #%d: non-whitespace mismatch",
                    item.index,
                )
                continue
            cleaned = projected.strip("\n")
            if cleaned == item.body.strip("\n"):
                stats["unchanged_blocks"] += 1
                continue
            replacements[item.index] = cleaned
            stats["repaired_blocks"] += 1

    if not replacements:
        return markdown, stats

    out_parts: list[str] = []
    cursor = 0
    for block in blocks:
        if block.index not in replacements:
            continue
        out_parts.append(markdown[cursor : block.start])
        out_parts.append(f"{block.fence}{block.info}\n{replacements[block.index]}\n{block.fence}")
        cursor = block.end
    out_parts.append(markdown[cursor:])
    return "".join(out_parts), stats


__all__ = [
    "detect_code_block_anomalies",
    "is_whitespace_only_edit",
    "project_whitespace_edits",
    "repair_pdf_markdown_code_blocks",
]
