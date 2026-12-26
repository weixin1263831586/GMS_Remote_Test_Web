"""Resolve a Tradefed report's plan from its XML metadata."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from xml.parsers import expat


_CTS_VARIANTS = {"cts-on-gsi", "gsi"}
_GTS_VARIANTS = {"gts-root", "gts-interactive", "apts"}
_PLAN_ATTRIBUTES = ("suite_plan", "test_plan", "suitePlan", "testPlan", "plan")
_VARIANT_ATTRIBUTES = ("suite_variant", "suiteVariant")


def _first_attr(attributes: Mapping[str, str], names: tuple[str, ...]) -> str:
    return next((attributes[name] for name in names if attributes.get(name)), "")


def _normalize_token(raw: str) -> str:
    return raw.strip().lower().replace("_", "-")


def _match_cts_variant(token: str) -> str:
    if token in _CTS_VARIANTS or token.startswith("cts-on-gsi-"):
        return "CTS-ON-GSI"
    return ""


def _match_gts_variant(token: str) -> str:
    if token in _GTS_VARIANTS:
        return token.upper()
    for variant in _GTS_VARIANTS:
        if token.startswith(f"{variant}-"):
            return variant.upper()
    return ""


def canonical_report_test_type(raw: str) -> str:
    """Normalize a report or job test_type string to its canonical display label."""
    token = _normalize_token(raw)
    if not token:
        return ""
    if cts_variant := _match_cts_variant(token):
        return cts_variant
    if gts_variant := _match_gts_variant(token):
        return gts_variant
    return raw.strip().upper()


def merge_report_test_type(existing_type: str, parsed_type: str) -> str:
    """Merge a known job/report test_type with an XML-parsed test_type without downgrading variants."""
    existing = canonical_report_test_type(existing_type)
    parsed = canonical_report_test_type(parsed_type)
    if not parsed:
        return existing
    if not existing or existing in ("UNKNOWN", "XTS"):
        return parsed
    if parsed == "GTS" and _normalize_token(existing) in _GTS_VARIANTS:
        return existing
    if parsed == "CTS" and existing == "CTS-ON-GSI":
        return existing
    return parsed


def report_test_type(result: Mapping[str, str], build: Mapping[str, str]) -> str:
    """Use explicit CTS/GTS variant metadata while preserving suite-family boundaries."""
    suite = _first_attr(result, ("suite_name", "suite", "test_type", "testType", "type", "Type")) or _first_attr(
        build, ("test_type", "testType"),
    )
    normalized_suite = _normalize_token(suite)
    if cts_variant := _match_cts_variant(normalized_suite):
        return cts_variant
    if gts_variant := _match_gts_variant(normalized_suite):
        return gts_variant

    plan = _first_attr(result, _PLAN_ATTRIBUTES) or _first_attr(build, _PLAN_ATTRIBUTES)
    variant = _first_attr(result, _VARIANT_ATTRIBUTES) or _first_attr(build, _VARIANT_ATTRIBUTES)
    for candidate in (_normalize_token(plan), _normalize_token(variant)):
        if not candidate:
            continue
        if normalized_suite in ("", "cts"):
            if cts_variant := _match_cts_variant(candidate):
                return cts_variant
        if normalized_suite in ("", "gts"):
            if gts_variant := _match_gts_variant(candidate):
                return gts_variant
    return suite


class _TypeHeaderDoneError(Exception):
    pass


def read_tradefed_report_type(xml_path: Path) -> str:
    """Quickly read canonical test_type from a Tradefed test_result.xml header."""
    if not xml_path.is_file():
        return ""
    result: dict[str, str] = {}
    build: dict[str, str] = {}
    parser = expat.ParserCreate()

    def reject_doctype(*_args: object) -> None:
        raise ValueError("XML document types and entities are not allowed")

    def start(name: str, attributes: dict[str, str]) -> None:
        if name == "Result" and not result:
            result.update(attributes)
        elif name == "Build" and result and not build:
            build.update(attributes)
            raise _TypeHeaderDoneError
        elif name == "Summary" and result:
            raise _TypeHeaderDoneError

    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.EntityDeclHandler = reject_doctype
    parser.ExternalEntityRefHandler = reject_doctype
    try:
        with xml_path.open("rb") as handle:
            for block in iter(lambda: handle.read(65536), b""):
                parser.Parse(block, False)
            parser.Parse(b"", True)
    except _TypeHeaderDoneError:
        pass
    except (OSError, ValueError, expat.ExpatError):
        return ""
    if not result:
        return ""
    return canonical_report_test_type(report_test_type(result, build))
