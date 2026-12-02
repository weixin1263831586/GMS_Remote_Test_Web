import difflib
import json
import unittest

from pydantic import ValidationError

from app import app
from features.redmine.daily_brief.api import SingleIssueAnalysisRequest
from tests.contract.snapshot_tools import (
    normalized_openapi,
    normalized_routes,
    read_json,
)


class ApiContractTests(unittest.TestCase):
    def test_routes_match_frozen_contract(self):
        self.assertEqual(normalized_routes(app), read_json('routes.json'))

    def test_openapi_matches_frozen_contract(self):
        actual = normalized_openapi(app)
        expected = read_json('openapi.json')
        if actual != expected:
            def lines(value):
                return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).splitlines()

            diff = '\n'.join(difflib.unified_diff(lines(expected), lines(actual), fromfile='snapshot', tofile='runtime'))
            self.fail(diff)

    def test_issue_id_signed_integer_boundary_matches_openapi(self):
        limit = 2**63
        self.assertEqual(SingleIssueAnalysisRequest(issue_id=limit - 1).issue_id, limit - 1)
        with self.assertRaises(ValidationError):
            SingleIssueAnalysisRequest(issue_id=limit)
        schema = normalized_openapi(app)['components']['schemas']['SingleIssueAnalysisRequest']
        self.assertEqual(schema['properties']['issue_id']['exclusiveMaximum'], limit)
