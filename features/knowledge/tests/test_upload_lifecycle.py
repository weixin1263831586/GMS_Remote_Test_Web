"""Knowledge import lifecycle uses native business transitions and owner scope."""
import contextvars

import pytest
from fastapi import HTTPException

from features.knowledge import upload_progress as progress


def test_import_transition_and_stale_context_cannot_change_new_upload():
    upload_id = "a" * 32
    with progress.track_upload("owner", upload_id):
        progress.report_upload("parsing", 30)
        old_context = contextvars.copy_context()
        progress.report_parser_progress({"phase": "converting", "total": 5})
        progress.report_upload("saving", 85)
        progress.report_parser_progress({"phase": "exporting", "total": 5})
        assert progress.upload_status("owner", upload_id) == {"phase": "saving", "percent": 85}
        progress.report_upload("finalizing", 95)
        progress.finish_upload("partial")
        progress.finish_upload("completed")
        assert progress.upload_status("owner", upload_id) == {"phase": "partial", "percent": 95}
    with progress.track_upload("owner", upload_id):
        old_context.run(progress.report_upload, "parsing", 30)
        assert progress.upload_status("owner", upload_id) == {"phase": "received", "percent": 25}
        assert progress.upload_status("other", upload_id) is None
    assert progress.upload_status("owner", upload_id) is None


def test_missing_client_id_cannot_bypass_import_capacity(monkeypatch):
    monkeypatch.setattr(progress, "_MAX_ACTIVE", 1)
    with progress.track_upload("owner", None):
        with pytest.raises(HTTPException) as error:
            with progress.track_upload("other", None):
                pytest.fail("capacity exceeded")
        assert error.value.status_code == 429
    with progress.track_upload("owner", None):
        pass
