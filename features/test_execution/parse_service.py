"""Parsing rules for test launch arguments shared by HTTP and the Assistant.

The HTTP route owns the response envelope, help text, request validation and
authentication; the Assistant owns its ``ToolResult``. Both call this module so
one argument string cannot be classified two different ways.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from foundation.task_runtime.execution_spec import normalize_retry_dir

from . import runtime
from .models import TestParseArgsResponse
from .suite_helpers import resolve_suite_reference


# Positional arguments starting with this prefix and containing no path
# separator are treated as short suite names (e.g. android-cts-17_r1) and
# resolved to the suite's tools path before positional parsing.
_SUITE_REFERENCE_PREFIX = "android-"


class ParseArgsError(ValueError):
    """The argument list cannot be parsed; the message is caller-facing."""


@dataclass(frozen=True)
class ParsedTestArgs:
    """Outcome of parsing one test launch argument list."""

    device: str = ""
    test_type: str = ""
    test_module: str = ""
    test_case: str = ""
    test_suite: str = ""
    retry_dir: str = ""
    warnings: list[str] = field(default_factory=list)


def _resolve_suite_references(params: list[str], warnings: list[str]) -> list[str]:
    """Replace android-* short suite names in params with their tools paths."""
    references = {
        index: param
        for index, param in enumerate(params)
        if param.startswith(_SUITE_REFERENCE_PREFIX) and "/" not in param and "\\" not in param
    }
    if not references:
        return list(params)

    config = runtime.config_manager.load_config()
    resolved = list(params)
    reported: set[str] = set()
    for index, reference in references.items():
        try:
            suite, message = resolve_suite_reference(config, reference)
        except RuntimeError:
            # Suite inventory unavailable (e.g. SSH down): keep the raw value
            # so existing positional behavior is preserved.
            suite, message = None, ""
        if suite:
            resolved[index] = str(suite.get("tools_path") or reference)
        elif message and reference not in reported:
            reported.add(reference)
            warnings.append(message)
    return resolved


def parse_test_args(params: list[str]) -> ParsedTestArgs:
    """Classify test launch arguments in direct or ``--retry`` mode.

    Raises :class:`ParseArgsError` when a required argument is missing so both
    callers can map it to their own error envelope.
    """
    if not params:
        raise ParseArgsError("Missing params")

    warnings: list[str] = []
    # Resolve short suite names (android-*) into full tools paths first so
    # positional classification below sees canonical paths.
    resolved = _resolve_suite_references(list(params), warnings)
    first_param = resolved[0]

    if first_param == "--retry":
        if len(resolved) < 2:
            raise ParseArgsError("Report timestamp required for retry mode")
        retry_dir = normalize_retry_dir(resolved[1], strict=False) or resolved[1].strip()
        device = resolved[2] if len(resolved) > 2 else ""
        test_type = ""
        test_suite = ""
        if len(resolved) > 3:
            third_param = resolved[3]
            if "/" in third_param:
                test_suite = third_param
                warnings.append("Test type will be auto-detected from suite path")
            else:
                test_type = third_param
                if len(resolved) > 4:
                    fourth_param = resolved[4]
                    if "/" in fourth_param:
                        test_suite = fourth_param
                    else:
                        warnings.append(
                            f"Fourth parameter ignored (expected suite path, got: {fourth_param})"
                        )
        else:
            warnings.append("Neither test type nor suite specified")
        return ParsedTestArgs(
            device=device,
            test_type=test_type,
            test_suite=test_suite,
            retry_dir=retry_dir,
            warnings=warnings,
        )

    device = resolved[0] if len(resolved) > 0 else ""
    test_type = resolved[1] if len(resolved) > 1 else ""
    param3 = resolved[2] if len(resolved) > 2 else ""
    param4 = resolved[3] if len(resolved) > 3 else ""
    param5 = resolved[4] if len(resolved) > 4 else ""

    test_module = ""
    test_case = ""
    test_suite = ""

    if param3:
        if "/" in param3:
            test_suite = param3
        else:
            test_module = param3

    if param4:
        if test_suite:
            test_case = param4
        elif "/" in param4:
            test_suite = param4
        else:
            test_case = param4

    if param5 and not test_suite:
        if "/" in param5:
            test_suite = param5
        elif test_case:
            warnings.append(f"Fifth parameter ignored (unexpected: {param5})")
        else:
            test_case = param5

    return ParsedTestArgs(
        device=device,
        test_type=test_type,
        test_module=test_module,
        test_case=test_case,
        test_suite=test_suite,
        warnings=warnings,
    )


def parsed_test_args_response(params: list[str]) -> TestParseArgsResponse:
    """Model view of :func:`parse_test_args` for the HTTP route."""
    return TestParseArgsResponse(**vars(parse_test_args(params)))


__all__ = [
    "ParseArgsError",
    "ParsedTestArgs",
    "parse_test_args",
    "parsed_test_args_response",
]
