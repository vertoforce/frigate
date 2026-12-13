"""Media endpoints must not do file I/O or image work on the event loop.

A slow read (snapshots are often symlinks to an NFS share) used to stall
every other request, including nginx's /auth subrequest that gates the
whole UI. Each test parks the slow part of one endpoint and checks that
/version still answers while it is parked.
"""

import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from frigate.models import Event
from frigate.test.http_api.base_http_test import AuthTestClient, BaseTestHttp


class TestHttpMediaEventLoop(BaseTestHttp):
    def setUp(self):
        super().setUp([Event])
        self.minimal_config["cameras"]["front_door"]["snapshots"] = {"enabled": True}
        self.app = super().create_app()

    def _assert_not_blocking(self, target: str, url: str, result):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(timeout=5)
            finished.set()
            return result

        with (
            AuthTestClient(self.app) as client,
            patch(target, slow),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            pending = executor.submit(client.get, url)
            self.assertTrue(started.wait(timeout=2))
            version = client.get("/version")
            blocked = finished.is_set()
            release.set()

            self.assertEqual(version.status_code, 200)
            self.assertFalse(blocked)
            return pending.result()

    def test_event_snapshot_does_not_block_event_loop(self):
        self.insert_mock_event("ev1", start_time=1000, end_time=1010)
        response = self._assert_not_blocking(
            "frigate.api.media.get_event_snapshot_bytes",
            "/events/ev1/snapshot.jpg",
            (b"jpeg", 1005.0),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"jpeg")

    def test_event_snapshot_clean_does_not_block_event_loop(self):
        self.insert_mock_event("ev1", start_time=1000, end_time=1010)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "front_door-ev1-clean.webp")
            with open(path, "wb") as f:
                f.write(b"webp")

            response = self._assert_not_blocking(
                "frigate.api.media.get_event_snapshot_path",
                "/events/ev1/snapshot-clean.webp",
                (path, True),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"webp")

    def test_event_thumbnail_does_not_block_event_loop(self):
        self.insert_mock_event("ev1", start_time=1000, end_time=1010)
        _, encoded = cv2.imencode(".jpg", np.zeros((10, 10, 3), np.uint8))
        response = self._assert_not_blocking(
            "frigate.api.media.get_event_thumbnail_bytes",
            "/events/ev1/thumbnail.jpg",
            encoded.tobytes(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")

    def test_latest_frame_does_not_block_event_loop(self):
        processor = MagicMock()
        processor.get_current_frame_time.return_value = time.time() + 60
        processor.get_current_frame.side_effect = lambda *a, **k: _FrameSource.get()
        self.app.detected_frames_processor = processor
        response = self._assert_not_blocking(
            "frigate.test.http_api.test_http_media_event_loop._FrameSource.get",
            "/front_door/latest.jpg",
            np.zeros((180, 320, 3), np.uint8),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")


class _FrameSource:
    """Indirection so the shared patch helper can park get_current_frame."""

    @staticmethod
    def get(*args, **kwargs):
        raise AssertionError("patched in the test")
