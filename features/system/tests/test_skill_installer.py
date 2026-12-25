"""Verify retired /api/system/skills wrapper is no longer exposed."""

from __future__ import annotations

import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.system.api import router


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    return app


class SkillInstallerTests(unittest.TestCase):
    def test_legacy_skills_zip_endpoint_is_removed(self):
        client = TestClient(_build_app(), base_url="https://testserver")
        response = client.get("/api/system/skills")
        self.assertEqual(response.status_code, 404)
