"""Tests for the early possible/confirmed zone signals (local patch).

The processor and camera state are the real ones; only the IPC endpoints and
the frame manager are mocked. Detections are fed straight into
CameraState.update(), the way the tracked object queue would.
"""

import json
import os
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np

from frigate.config import FrigateConfig
from frigate.track.zone_signals import (
    DEFAULT_FLOOR,
    ENV_ENABLED,
    ENV_FLOOR,
    ZoneSignals,
    read_enabled,
    read_floor,
)

CAMERA = "cam"
ZONE = "yard"
IN_ZONE_X = 300  # bottom centre 350 px: inside the left-half zone
OUT_ZONE_X = 1500  # bottom centre 1550 px: outside it


def make_config() -> FrigateConfig:
    return FrigateConfig(
        **{
            "mqtt": {"host": "mqtt"},
            "cameras": {
                CAMERA: {
                    "ffmpeg": {
                        "inputs": [
                            {"path": "rtsp://10.0.0.1:554/video", "roles": ["detect"]}
                        ]
                    },
                    "detect": {"height": 1080, "width": 1920, "fps": 5},
                    "zones": {
                        ZONE: {"coordinates": "0,0,0.5,0,0.5,1,0,1", "inertia": 3}
                    },
                }
            },
        }
    )


_PATCHED = [
    "InterProcessRequestor",
    "DetectionPublisher",
    "EventUpdatePublisher",
    "EventEndSubscriber",
    "EventMetadataSubscriber",
    "CameraConfigUpdateSubscriber",
    "SharedMemoryFrameManager",
]


def make_processor(env: dict[str, str]):
    """Build a TrackedObjectProcessor with IPC mocked out."""
    from frigate.track import object_processing

    patchers = [patch.object(object_processing, name) for name in _PATCHED]
    mocks = {name: p.start() for name, p in zip(_PATCHED, patchers)}
    try:
        config = make_config()
        shape = config.cameras[CAMERA].frame_shape_yuv
        mocks["SharedMemoryFrameManager"].return_value.get.side_effect = (
            lambda *_: np.zeros(shape, np.uint8)
        )
        dispatcher = MagicMock()
        with patch.dict(os.environ, env, clear=False):
            processor = object_processing.TrackedObjectProcessor(
                config, dispatcher, MagicMock(), MagicMock(), MagicMock()
            )
    finally:
        for p in patchers:
            p.stop()
    return processor, dispatcher


def detection(
    obj_id: str, frame_time: float, score: float, x: int, start: float
) -> dict[str, Any]:
    box = (x, 400, x + 100, 700)
    return {
        "id": obj_id,
        "label": "person",
        "score": score,
        "score_history": [score],
        "box": box,
        "area": 100 * 300,
        "ratio": 100 / 300,
        "region": (0, 0, 640, 640) if x < 1000 else (1280, 0, 1920, 640),
        "centroid": (x + 50, 550),
        "frame_time": frame_time,
        "start_time": start,
        "motionless_count": 0,
        "position_changes": 0,
        "attributes": [],
        "estimate_velocity": np.zeros((2, 2)),
    }


class Runner:
    """Feeds one object's frames through a processor and records MQTT."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        base = {ENV_ENABLED: "1", ENV_FLOOR: ""}
        base.update(env or {})
        self.processor, self.dispatcher = make_processor(base)
        self.state = self.processor.camera_states[CAMERA]
        self.t = 1000.0

    def frame(self, objects: dict[str, tuple[float, int]], dt: float = 0.2) -> None:
        """objects: id -> (score, x). An id missing from the dict has ended."""
        self.t += dt
        dets = {}
        for obj_id, (score, x) in objects.items():
            existing = self.state.tracked_objects.get(obj_id)
            start = existing.obj_data["start_time"] if existing else self.t
            dets[obj_id] = detection(obj_id, self.t, score, x, start)
        self.state.update(f"{CAMERA}{self.t}", self.t, dets, [], [])

    def published(self) -> list[tuple[str, Any]]:
        return [(c.args[0], c.args[1]) for c in self.dispatcher.publish.call_args_list]

    def all_signals(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (topic, json.loads(payload))
            for topic, payload in self.published()
            if topic.endswith("/possible") or topic.endswith("/confirmed")
        ]

    def signals(self) -> list[tuple[str, dict[str, Any]]]:
        """Signals other than the start-up reset."""
        return [(t, p) for t, p in self.all_signals() if p["type"] != "reset"]

    def kinds(self) -> list[tuple[str, str]]:
        return [(t.rsplit("/", 1)[1], p["type"]) for t, p in self.signals()]

    def others(self) -> list[tuple[str, Any]]:
        return [
            (t, p)
            for t, p in self.published()
            if not (t.endswith("/possible") or t.endswith("/confirmed"))
        ]


POSSIBLE_TOPIC = f"{CAMERA}/{ZONE}/person/possible"
CONFIRMED_TOPIC = f"{CAMERA}/{ZONE}/person/confirmed"


def run_confirming_person(env: dict[str, str] | None = None) -> Runner:
    """A person in the zone: 6 frames at 0.6, then 0.95 until confirmed, then gone."""
    r = Runner(env)
    for _ in range(6):
        r.frame({"a": (0.6, IN_ZONE_X)})
    for _ in range(8):
        r.frame({"a": (0.95, IN_ZONE_X)})
    r.frame({})
    return r


class TestZoneSignals(unittest.TestCase):
    def test_possible_then_confirmed_once_each(self):
        r = run_confirming_person()
        self.assertEqual(
            r.kinds(),
            [
                ("possible", "possible"),
                ("confirmed", "confirmed"),
                ("possible", "end"),
                ("confirmed", "end"),
            ],
        )
        topics = [t for t, _ in r.signals()]
        self.assertEqual(
            topics,
            [POSSIBLE_TOPIC, CONFIRMED_TOPIC, POSSIBLE_TOPIC, CONFIRMED_TOPIC],
        )
        possible = r.signals()[0][1]
        self.assertEqual(possible["id"], "a")
        self.assertEqual(possible["score"], 0.6)
        self.assertFalse(possible["confirmed"])
        self.assertEqual(possible["active"], 1)
        self.assertEqual(possible["box"], [IN_ZONE_X, 400, IN_ZONE_X + 100, 700])
        self.assertEqual(possible["area"], 30000)
        confirmed = r.signals()[1][1]
        self.assertTrue(confirmed["confirmed"])
        self.assertGreater(confirmed["timestamp"], possible["timestamp"])
        # ends report no objects left
        self.assertEqual([p["active"] for _, p in r.signals()[2:]], [0, 0])

    def test_possible_fires_before_frigate_event(self):
        r = run_confirming_person()
        published = r.published()
        first_possible = next(
            i
            for i, (t, p) in enumerate(published)
            if t == POSSIBLE_TOPIC and json.loads(p)["type"] == "possible"
        )
        first_event = next(i for i, (t, _) in enumerate(published) if t == "events")
        first_confirmed = next(
            i
            for i, (t, p) in enumerate(published)
            if t == CONFIRMED_TOPIC and json.loads(p)["type"] == "confirmed"
        )
        self.assertLess(first_possible, first_event)
        self.assertEqual(json.loads(published[first_event][1])["type"], "new")
        # confirmed goes out on the same frame as Frigate's "new" event
        self.assertEqual(
            json.loads(published[first_confirmed][1])["timestamp"],
            json.loads(published[first_event][1])["after"]["frame_time"],
        )

    def test_never_confirmed_gets_cancelled_and_no_confirmed(self):
        r = Runner()
        for _ in range(10):
            r.frame({"a": (0.6, IN_ZONE_X)})
        r.frame({})
        self.assertEqual(
            r.kinds(), [("possible", "possible"), ("possible", "cancelled")]
        )
        cancelled = r.signals()[1][1]
        self.assertFalse(cancelled["confirmed"])
        self.assertEqual(cancelled["active"], 0)
        self.assertNotIn("events", [t for t, _ in r.published()])

    def test_floor_blocks_low_scores(self):
        r = Runner({ENV_FLOOR: "0.65"})
        for _ in range(10):
            r.frame({"a": (0.6, IN_ZONE_X)})
        r.frame({})
        self.assertEqual(r.signals(), [])

    def test_no_signal_outside_zone_or_before_inertia(self):
        r = Runner()
        for _ in range(3):  # new + 2 updates: inertia of 3 not reached yet
            r.frame({"a": (0.6, IN_ZONE_X)})
        self.assertEqual(r.signals(), [])
        r2 = Runner()
        for _ in range(12):
            r2.frame({"b": (0.95, OUT_ZONE_X)})
        r2.frame({})
        self.assertEqual(r2.signals(), [])

    def test_reentering_zone_does_not_refire(self):
        r = Runner()
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X)})
        for _ in range(3):
            r.frame({"a": (0.6, OUT_ZONE_X)})
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X)})
        self.assertEqual(r.kinds(), [("possible", "possible")])

    def test_confirmed_outside_then_enters_sends_possible_first(self):
        r = Runner()
        for _ in range(12):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertEqual(r.signals(), [])
        for _ in range(4):
            r.frame({"a": (0.95, IN_ZONE_X)})
        self.assertEqual(
            r.kinds(), [("possible", "possible"), ("confirmed", "confirmed")]
        )
        self.assertTrue(r.signals()[0][1]["confirmed"])

    def test_two_objects_active_count(self):
        r = Runner()
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X), "b": (0.6, IN_ZONE_X + 200)})
        r.frame({"b": (0.6, IN_ZONE_X + 200)})
        r.frame({})
        sig = [p for _, p in r.signals()]
        # the order of objects within one frame is not defined
        self.assertEqual({p["id"] for p in sig[:2]}, {"a", "b"})
        self.assertEqual([p["type"] for p in sig[:2]], ["possible", "possible"])
        self.assertEqual(
            [(p["id"], p["type"], p["active"]) for p in sig],
            [
                (sig[0]["id"], "possible", 1),
                (sig[1]["id"], "possible", 2),
                ("a", "cancelled", 1),
                ("b", "cancelled", 0),
            ],
        )

    def test_existing_publishes_unchanged(self):
        on = run_confirming_person({ENV_ENABLED: "1"})
        off = run_confirming_person({ENV_ENABLED: "0"})
        # off: only the start-up reset of each topic
        self.assertEqual(
            [(t, p["type"]) for t, p in off.all_signals()],
            [(POSSIBLE_TOPIC, "reset"), (CONFIRMED_TOPIC, "reset")],
        )
        self.assertTrue(on.signals())
        self.assertEqual(on.others(), off.others())
        self.assertIn("events", [t for t, _ in off.others()])
        self.assertEqual(
            on.processor.event_sender.publish.call_args_list,
            off.processor.event_sender.publish.call_args_list,
        )

    def test_disabled_camera_end_closes_signals(self):
        r = Runner()
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X)})
        r.processor.force_end_all_events(CAMERA, r.state)
        self.assertEqual(
            r.kinds(), [("possible", "possible"), ("possible", "cancelled")]
        )

    def test_cleared_state_without_end_callback_is_closed(self):
        r = Runner()
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X)})
        r.state.tracked_objects.clear()  # as after a detect resolution change
        r.frame({})
        self.assertEqual(
            r.kinds(), [("possible", "possible"), ("possible", "cancelled")]
        )

    def test_publish_errors_do_not_escape(self):
        r = Runner()
        calls = []

        def publish(topic, payload, retain=False):
            calls.append(topic)
            if topic.endswith("/possible"):
                raise RuntimeError("broker gone")

        r.dispatcher.publish.side_effect = publish
        for _ in range(6):
            r.frame({"a": (0.6, IN_ZONE_X)})
        r.frame({})
        # reset + possible + cancelled
        self.assertEqual(calls.count(POSSIBLE_TOPIC), 3)

    def test_reset_once_per_camera_on_first_frame(self):
        r = Runner()
        r.frame({})
        r.frame({})
        resets = [(t, p) for t, p in r.all_signals() if p["type"] == "reset"]
        self.assertEqual([t for t, _ in resets], [POSSIBLE_TOPIC, CONFIRMED_TOPIC])
        self.assertEqual([p["active"] for _, p in resets], [0, 0])
        # the reset comes before any real signal
        r2 = run_confirming_person()
        self.assertEqual(r2.all_signals()[0][1]["type"], "reset")
        self.assertEqual([p["type"] for _, p in r2.all_signals()].count("reset"), 2)
        # a removed camera gets a fresh reset when it comes back
        r.processor.zone_signals.forget_camera(CAMERA)
        r.frame({})
        resets = [p for _, p in r.all_signals() if p["type"] == "reset"]
        self.assertEqual(len(resets), 4)


class TestZoneSignalSettings(unittest.TestCase):
    def test_enabled(self):
        self.assertTrue(read_enabled({}))
        self.assertTrue(read_enabled({ENV_ENABLED: "1"}))
        for off in ("0", "false", "OFF", "no"):
            self.assertFalse(read_enabled({ENV_ENABLED: off}))

    def test_floor(self):
        self.assertEqual(read_floor({}), DEFAULT_FLOOR)
        self.assertEqual(read_floor({ENV_FLOOR: "0.62"}), 0.62)
        self.assertEqual(read_floor({ENV_FLOOR: "abc"}), DEFAULT_FLOOR)
        self.assertEqual(read_floor({ENV_FLOOR: "1.5"}), DEFAULT_FLOOR)
        self.assertEqual(read_floor({ENV_FLOOR: "-0.1"}), DEFAULT_FLOOR)

    def test_disabled_does_nothing(self):
        publish = MagicMock()
        signals = ZoneSignals(publish, {ENV_ENABLED: "0"})
        obj = MagicMock()
        obj.obj_data = {"id": "x", "label": "person", "frame_time": 1.0, "score": 0.9}
        obj.false_positive = False
        obj.current_zones = obj.entered_zones = [ZONE]
        signals.process(CAMERA, 1.0, [obj])
        signals.object_ended(CAMERA, obj)
        signals.forget_camera(CAMERA)
        publish.assert_not_called()

    def test_forget_camera_closes_signals(self):
        publish = MagicMock()
        signals = ZoneSignals(publish, {})
        obj = MagicMock()
        obj.obj_data = {
            "id": "x",
            "label": "person",
            "frame_time": 1.0,
            "score": 0.9,
            "box": (1, 2, 3, 4),
            "area": 4,
        }
        obj.false_positive = False
        obj.top_score = obj.computed_score = 0.9
        obj.current_zones = obj.entered_zones = [ZONE]
        signals.process(CAMERA, 1.0, [obj])
        signals.forget_camera(CAMERA)
        types = [
            (c.args[0].rsplit("/", 1)[1], json.loads(c.args[1])["type"])
            for c in publish.call_args_list
        ]
        self.assertEqual(
            types,
            [
                ("possible", "possible"),
                ("confirmed", "confirmed"),
                ("possible", "end"),
                ("confirmed", "end"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
