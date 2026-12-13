"""A slow or hung recording read must not hold, or shift, a VOD playlist."""

import asyncio
import json
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from frigate.api import media


def _query(rows):
    query = MagicMock()
    query.where.return_value.order_by.return_value = rows
    return query


def _row():
    row = MagicMock()
    row.path = "/media/frigate/recordings/x.mp4"
    row.duration = 10.0
    row.start_time = 100.0
    row.end_time = 110.0
    return row


def _first_clip(response):
    return json.loads(response.body)["sequences"][0]["clips"][0]


class TestVodKeyframeLookup(unittest.IsolatedAsyncioTestCase):
    async def _wait_idle(self):
        for _ in range(100):
            if media._vod_keyframe_inflight == 0:
                return
            await asyncio.sleep(0.05)
        self.fail("keyframe workers never came back")

    async def test_snaps_to_keyframe_when_lookup_answers(self):
        with (
            patch.object(media, "get_keyframe_before", lambda p, o: 4000),
            patch.object(media.Recordings, "select", return_value=_query([_row()])),
        ):
            response = await media.vod_ts("cam", 105.0, 3700.0)
        clip = _first_clip(response)
        self.assertEqual(clip["clipFrom"], 4000)
        self.assertEqual(clip["keyFrameDurations"], [6000])

    async def test_failed_lookup_keeps_requested_start(self):
        # hunt 2: dropping clipFrom started playback at the segment start,
        # leaving the timeline late by up to a whole segment
        with (
            patch.object(media, "get_keyframe_before", lambda p, o: None),
            patch.object(media.Recordings, "select", return_value=_query([_row()])),
        ):
            response = await media.vod_ts("cam", 105.0, 3700.0)
        clip = _first_clip(response)
        self.assertEqual(clip["clipFrom"], 5000)
        self.assertEqual(clip["keyFrameDurations"], [5000])

    async def test_failed_lookup_with_short_tail_uses_full_clip(self):
        # 1 s of the clip is inside the window: no keyframe may follow, so the
        # whole clip is played (upstream behaviour) rather than risk an empty one
        with (
            patch.object(media, "get_keyframe_before", lambda p, o: None),
            patch.object(media.Recordings, "select", return_value=_query([_row()])),
        ):
            response = await media.vod_ts("cam", 109.0, 3700.0)
        clip = _first_clip(response)
        self.assertNotIn("clipFrom", clip)
        self.assertEqual(clip["keyFrameDurations"], [10000])

    async def test_hung_reads_time_out_then_skip_then_recover(self):
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def hung(path, offset_ms):
            calls.append(path)
            release.wait(30)
            return 4000

        with (
            patch.object(media, "get_keyframe_before", hung),
            patch.object(media, "VOD_KEYFRAME_TIMEOUT_S", 0.3),
            patch.object(
                media.Recordings, "select", side_effect=lambda *a: _query([_row()])
            ),
        ):
            # as many hung lookups as there are workers: each waits out the deadline
            started = time.monotonic()
            first = await asyncio.gather(
                *(
                    media.vod_ts("cam", 105.0, 3700.0)
                    for _ in range(media.VOD_KEYFRAME_WORKERS)
                )
            )
            self.assertLess(time.monotonic() - started, 1.5)

            # pool full of stuck reads: later requests must not wait at all
            started = time.monotonic()
            later = await asyncio.gather(
                *(media.vod_ts("cam", 105.0, 3700.0) for _ in range(6))
            )
            self.assertLess(time.monotonic() - started, 0.2)
            self.assertEqual(len(calls), media.VOD_KEYFRAME_WORKERS)

            # the shared pool still serves other endpoints meanwhile
            self.assertEqual(
                await asyncio.wait_for(asyncio.to_thread(lambda: "ok"), 1), "ok"
            )

            for response in first + later:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(_first_clip(response)["clipFrom"], 5000)

            # storage answers again: workers free up and lookups snap again
            release.set()
            await self._wait_idle()
            response = await media.vod_ts("cam", 105.0, 3700.0)
            self.assertEqual(_first_clip(response)["clipFrom"], 4000)


if __name__ == "__main__":
    unittest.main()
