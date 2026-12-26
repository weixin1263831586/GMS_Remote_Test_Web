"""Tests router - test execution, suite management, and log APIs."""

import logging

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import PlainTextResponse

from features.auth import (
    CurrentUser,
    require_permission_when_auth_required,
)
from features.test_execution.models import (
    TestParseArgsRequest,
)
from foundation.web.responses import error_response

from .parse_service import ParseArgsError, parsed_test_args_response


logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/test/parse-args")
async def parse_test_args(
    request: Request,
    h: str | None = Query(None),
    help: bool = Query(False),
    req: TestParseArgsRequest = Body(None),
    _user: CurrentUser | None = Depends(
        require_permission_when_auth_required("tests.execute")
    ),
):
    """Parse test launch arguments - smart recognition of CLI parameters."""
    if help or req is None:
        help_text = """API: /api/test/parse-args

Function: Smart parse test launch command line arguments

Direct test mode params:
  params: ["DEVICE", "TYPE", "MODULE/SUITE", "CASE/SUITE", "SUITE"]

Retry mode params:
  params: ["--retry", "REPORT_TIMESTAMP", "DEVICE", "TYPE", "SUITE"]

Supported Test Types: CTS, GTS, GTS-ROOT, GTS-INTERACTIVE, STS, VTS, APTS, GSI
"""
        return PlainTextResponse(content=help_text, headers={"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=300"})

    if req is None or not req.params:
        return error_response("Missing params", 400)

    try:
        return parsed_test_args_response(req.params)
    except ParseArgsError as exc:
        return error_response(str(exc), 400)
