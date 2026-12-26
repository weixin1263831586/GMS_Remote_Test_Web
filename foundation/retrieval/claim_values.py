"""Deterministic checks for exact values in quoted technical evidence."""

import re
import unicodedata
from datetime import date
from decimal import Decimal


_NUMBER = r"[+-]?(?:0x[0-9a-f]+|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_UNIT = r"GiB|MiB|KiB|GB|MB|KB|TB|ms|GHz|MHz|Hz|fps|dpi|秒|分钟|小时|%"
_VALUE = re.compile(rf"(?<![a-z0-9_.])(?P<number>{_NUMBER})(?![\d_]|\.\d)(?:\s*(?P<unit>{_UNIT})(?![a-z]))?", re.I)
_DATE = re.compile(r"(?<!\d)(\d{4})\s*(?:[-/]|年)\s*(\d{1,2})\s*(?:[-/]|月)\s*(\d{1,2})日?(?!\d)")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")
_MONTH = r"[a-z]{3,9}"
_EN_DATE = re.compile(rf"\b(?:(?P<m1>{_MONTH})\s+(?P<d1>\d{{1,2}}),?\s+|(?P<d2>\d{{1,2}})\s+(?P<m2>{_MONTH})\s+)(?P<y>\d{{4}})\b", re.I)
_OPERATORS = {
    ">=": r">=|≥|at least|no less than|greater than or equal to|minimum(?: of)?|不(?:低|少|小)于|大于或等于|至少|最低(?:值|要求|版本)?",
    "<=": r"<=|≤|at most|no more than|less than or equal to|maximum(?: of)?|不(?:高|多|大)于|小于或等于|至多|最多|最高(?:值|要求|版本)?",
    ">": r">|greater than|more than|above|高于|大于|超过",
    "<": r"<|less than|below|低于|小于|少于",
    "=": r"(?<![<>!])=(?!=)|exactly|equal to|恰好|等于",
}
_PREFIX = re.compile("(?:" + "|".join(f"(?P<op{i}>{pattern})" for i, pattern in enumerate(_OPERATORS.values()))
                     + r")\s*(?:(?:为|是|需为|of|version)\s*)?[`*\s]*$", re.I)
_SUFFIX = re.compile(
    r"^[`*\s]*(?:(?:\([^\n()]{1,100}\)|\))[`*\s]*)?"
    r"(?:or\s+(?P<en>higher|later|above|lower|earlier|below)\b|(?:及|或|以)(?:以)?(?P<zh>[上下]))", re.I,
)
_SCOPE = {
    "launch": re.compile(r"\b(?:devices?\s+)?launch(?:ed|ing)\s+(?:with|on|in)\b|首发|出厂预装", re.I),
    "run": re.compile(r"\b(?:running|upgraded to)\s+(?:on\s+)?Android\b|运行\s*Android|升级(?:至|到)\s*Android", re.I),
    "vulkan_support": re.compile(r"\bsupport(?:s|ing)?\s+Vulkan\b|支持\s*Vulkan", re.I),
}
_ANDROID = re.compile(r"(?<![a-z0-9])Android\s*(\d{1,2}(?:\.\d{1,2}|L)?)(?![a-z0-9]|\.\d)", re.I)
_BOARD = re.compile(
    r"(?:ro\.board\.(?:first_api_level|api_level)|board(?:[- ]level)?\s+API|板级\s*API)"
    r"(?P<prefix>[^\n。;；]{0,80}?)(?P<value>(?<!\d)\d{6}(?!\d))(?P<tail>[^\n。;；]{0,32})", re.I,
)


def _dates(text):
    def remember(match, year, month, day):
        try:
            values.add(date(int(year), int(month), int(day)))
            return " " * len(match[0])
        except ValueError:
            return match[0]

    values = set()
    text = _DATE.sub(lambda match: remember(match, *match.groups()), text)

    def english(match):
        month = (match["m1"] or match["m2"]).lower()
        for index, name in enumerate(_MONTHS, 1):
            if month in (name, name[:3]):
                return remember(match, match["y"], index, match["d1"] or match["d2"])
        return match[0]

    return _EN_DATE.sub(english, text), values


def _values(text):
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    text = re.sub(r"(?m)^\s*\d{1,2}[.)、]\s+", "", text)
    text, dates = _dates(text)
    values = set()
    for match in _VALUE.finditer(text):
        start, end = match.span()
        number = match["number"].lower().replace(",", "")
        unit = (match["unit"] or "").lower()
        # Embedded digits in identifiers are not standalone values.
        if not unit and end < len(text) and text[end].isascii() and text[end].isalnum():
            continue
        value = Decimal(int(number, 16)) if number.lstrip("+-").startswith("0x") else Decimal(number)
        suffix = _SUFFIX.match(text[end:])
        prefix = _PREFIX.search(text[:start]) if not suffix else None
        operator = ""
        if suffix:
            direction = (suffix["en"] or suffix["zh"]).lower()
            operator = "<=" if direction in {"lower", "earlier", "below", "下"} else ">="
        elif prefix:
            operator = tuple(_OPERATORS)[int(prefix.lastgroup[2:])]
        values.add((value, unit, operator))
    return values, dates


def _board_values(text):
    values = set()
    for match in _BOARD.finditer(text):
        bounds, _ = _values(match["prefix"] + match["value"] + match["tail"])
        number = Decimal(match["value"])
        for value, _, operator in bounds:
            if value == number:
                exact = not operator and bool(re.search(r"\bto\s*$", match["prefix"], re.I))
                values.add((value, "=" if exact else operator))
    return values


def claim_values_supported(statement, quotes, *, conditions=(), versions=(), policy=False):
    """Check values against citations, and explicit policy scope against those citations and their conditions."""
    originals = "\n".join((*quotes, *conditions, *("Android " + str(version) for version in versions)))
    reported, reported_dates = _values(statement)
    cited, cited_dates = _values(originals)
    if not reported_dates <= cited_dates:
        return False
    if any((value, unit, operator) not in cited if operator else
           not any(value == actual and unit == actual_unit for actual, actual_unit, _ in cited)
           for value, unit, operator in reported):
        return False
    if not policy:
        return True
    if not {version.upper() for version in _ANDROID.findall(statement)} <= {
            version.upper() for version in _ANDROID.findall(originals)}:
        return False
    scopes = {scope for scope, pattern in _SCOPE.items() if pattern.search(originals)}
    used = {scope for scope, pattern in _SCOPE.items() if pattern.search(statement)}
    if not used <= scopes or ((reported or reported_dates) and scopes != used):
        return False
    original_board = _board_values(originals)
    return not (reported and original_board and not original_board <= _board_values(statement))
