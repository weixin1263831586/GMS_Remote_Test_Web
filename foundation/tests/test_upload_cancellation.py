"""The request must retain upload resources until its blocking copy exits."""

import asyncio
import io
import threading
from unittest.mock import patch

import pytest
from fastapi import UploadFile

from foundation.transfer.uploads import save_upload_to_path


def test_cancelled_upload_waits_for_copy_exit():
    async def exercise():
        started = threading.Event()
        release = threading.Event()
        exited = threading.Event()
        upload = UploadFile(file=io.BytesIO(b"report"), filename="report.xml")

        def blocking_copy(source, destination, max_size):
            started.set()
            try:
                assert release.wait(5)
                assert not source.closed
                return len(source.read())
            finally:
                exited.set()

        with patch("foundation.transfer.uploads.copy_fileobj_to_path", side_effect=blocking_copy):
            task = asyncio.create_task(save_upload_to_path(upload, "unused"))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                release.set()
                try:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    assert exited.is_set()
                finally:
                    await upload.close()

    asyncio.run(exercise())
