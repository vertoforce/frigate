"""Tests for reading keyframe times from mp4 sample tables (VOD clipFrom snap)."""

import os
import struct
import tempfile
import unittest

from frigate.util.media import get_keyframe_before, get_mp4_keyframe_times


def _box(box_type: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", len(body) + 8, box_type) + body


def _full(box_type: bytes, body: bytes, version: int = 0) -> bytes:
    return _box(box_type, bytes([version, 0, 0, 0]) + body)


def _mp4(
    handler: bytes = b"vide",
    timescale: int = 90000,
    stts: list[tuple[int, int]] | None = None,
    stss: list[int] | None = None,
    media_time: int | None = None,
    moov_last: bool = False,
    empty_edit: bool = False,
    stsz_count: int | None = None,
) -> bytes:
    stts = stts or [(150, 6000)]
    if stsz_count is None:
        stsz_count = sum(c for c, _ in stts)
    stbl = _full(b"stts", struct.pack(">I", len(stts)) + b"".join(struct.pack(">II", c, d) for c, d in stts))
    if stsz_count >= 0:
        stbl += _full(b"stsz", struct.pack(">II", 1000, stsz_count))
    if stss is not None:
        stbl += _full(b"stss", struct.pack(">I", len(stss)) + struct.pack(f">{len(stss)}I", *stss))
    mdia = (
        _full(b"mdhd", struct.pack(">IIII", 0, 0, timescale, 0) + b"\x00" * 4)
        + _full(b"hdlr", b"\x00" * 4 + handler + b"\x00" * 13)
        + _box(b"minf", _box(b"stbl", stbl))
    )
    trak = b""
    if media_time is not None:
        edits = [(0, media_time)]
        if empty_edit:
            edits.insert(0, (400, -1))
        trak += _box(
            b"edts",
            _full(
                b"elst",
                struct.pack(">I", len(edits))
                + b"".join(struct.pack(">IiI", d, m, 0x10000) for d, m in edits),
            ),
        )
    trak += _box(b"mdia", mdia)
    moov = _box(b"moov", _box(b"trak", trak))
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    mdat = _box(b"mdat", b"\x00" * 64)
    return ftyp + (mdat + moov if moov_last else moov + mdat)


class TestMp4KeyframeTimes(unittest.TestCase):
    def _write(self, data: bytes) -> str:
        f = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        f.write(data)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_keyframes_every_two_seconds(self):
        path = self._write(_mp4(stss=[1, 31, 61, 91, 121]))
        self.assertEqual(get_mp4_keyframe_times(path), [0.0, 2.0, 4.0, 6.0, 8.0])
        self.assertEqual(get_keyframe_before(path, 0), 0)
        self.assertEqual(get_keyframe_before(path, 1999), 0)
        self.assertEqual(get_keyframe_before(path, 2000), 2000)
        self.assertEqual(get_keyframe_before(path, 9999), 8000)

    def test_no_stss_means_every_sample_is_a_keyframe(self):
        path = self._write(_mp4(stts=[(3, 45000)]))
        self.assertEqual(get_mp4_keyframe_times(path), [0.0, 0.5, 1.0])

    def test_edit_list_shifts_presentation_time(self):
        path = self._write(_mp4(stss=[1, 31], media_time=6000))
        self.assertEqual(get_keyframe_before(path, 2500), 1933)

    def test_corrupt_stts_count_declines_fast(self):
        # hunt 1: a corrupt sample count looped for minutes (with stss) or
        # allocated gigabytes (without); it must decline so ffprobe decides
        import time

        for stss in ([1, 31], None):
            path = self._write(_mp4(stts=[(0x7FFFFFFF, 6000)], stss=stss, stsz_count=150))
            started = time.monotonic()
            self.assertIsNone(get_mp4_keyframe_times(path))
            self.assertLess(time.monotonic() - started, 1.0)

    def test_sample_count_over_cap_declines(self):
        path = self._write(_mp4(stts=[(2_000_000, 1)], stss=[1], stsz_count=2_000_000))
        self.assertIsNone(get_mp4_keyframe_times(path))

    def test_missing_sample_size_table_declines(self):
        self.assertIsNone(get_mp4_keyframe_times(self._write(_mp4(stss=[1], stsz_count=-1))))

    def test_initial_empty_edit_declines(self):
        # hunt 1: an empty edit delays the track; times came out early
        path = self._write(_mp4(stss=[1, 31], media_time=0, empty_edit=True))
        self.assertIsNone(get_mp4_keyframe_times(path))

    def test_moov_after_mdat(self):
        path = self._write(_mp4(stss=[1, 31], moov_last=True))
        self.assertEqual(get_keyframe_before(path, 3000), 2000)

    def test_audio_only_and_garbage_decline(self):
        self.assertIsNone(get_mp4_keyframe_times(self._write(_mp4(handler=b"soun"))))
        self.assertIsNone(get_mp4_keyframe_times(self._write(b"not an mp4 at all")))
        self.assertIsNone(get_mp4_keyframe_times("/nonexistent/file.mp4"))


if __name__ == "__main__":
    unittest.main()
