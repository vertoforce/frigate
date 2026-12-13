"""Zone signal regressions found in bug-hunt round 2 (2026-12-13).

``confirmed`` must not fire for a zone the object crossed earlier without a
``possible`` and has since left (entered_zones is cumulative), and an MQTT
reconnect must re-sync cameras that no longer send frames.
"""

import unittest

from frigate.test.test_zone_signals import (
    CAMERA,
    IN_ZONE_X,
    OUT_ZONE_X,
    ZONE,
    Runner,
    detection,
)
from frigate.test.test_zone_signals_hunt1 import mqtt_client, with_mqtt
from frigate.track.zone_signals import ENV_FLOOR, ENV_LEFT_FRAMES


def stale_frame(r: Runner, obj_id: str, dt: float = 0.2) -> None:
    """A frame where the tracker did not re-detect the object (old box and
    frame_time), as for unmatched or stationary objects."""
    r.t += dt
    old = r.state.tracked_objects[obj_id].obj_data
    det = detection(
        obj_id, old["frame_time"], old["score"], old["box"][0], old["start_time"]
    )
    r.state.update(f"{CAMERA}{r.t}", r.t, {obj_id: det}, [], [])


class TestZoneSignalsHunt2(unittest.TestCase):
    def test_crossed_below_floor_then_confirmed_elsewhere_sends_nothing(self):
        r = Runner({ENV_FLOOR: "0.6"})
        for _ in range(5):
            r.frame({"a": (0.55, IN_ZONE_X)})
        obj = r.state.tracked_objects["a"]
        self.assertEqual(obj.entered_zones, [ZONE])
        for _ in range(20):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertFalse(obj.false_positive)
        self.assertEqual(obj.current_zones, [])
        self.assertEqual(r.kinds(), [])

    def test_inertia_on_stale_frames_then_confirmed_outside_sends_nothing(self):
        r = Runner()
        r.frame({"a": (0.55, IN_ZONE_X)})
        for _ in range(3):
            stale_frame(r, "a")
        obj = r.state.tracked_objects["a"]
        self.assertEqual(obj.entered_zones, [ZONE])
        self.assertEqual(r.kinds(), [])
        for _ in range(20):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertFalse(obj.false_positive)
        self.assertEqual(r.kinds(), [])

    def test_crossed_then_back_in_zone_confirmed_fires(self):
        r = Runner({ENV_FLOOR: "0.6"})
        for _ in range(5):
            r.frame({"a": (0.55, IN_ZONE_X)})
        for _ in range(10):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertEqual(r.kinds(), [])
        for _ in range(4):
            r.frame({"a": (0.95, IN_ZONE_X)})
        self.assertEqual(
            r.kinds(), [("possible", "possible"), ("confirmed", "confirmed")]
        )

    def test_reconnect_resets_camera_disabled_while_down(self):
        sent: list = []
        r = Runner()
        client = mqtt_client(True, sent)
        with_mqtt(r, client)
        for _ in range(6):
            r.frame({"a": (0.95, IN_ZONE_X)})
        topic = f"frigate/{CAMERA}/{ZONE}/person/confirmed"
        self.assertEqual([p for t, p in sent if t == topic][-1]["active"], 1)
        zs = r.processor.zone_signals
        client.connected = False
        zs.process("othercam", r.t + 0.1, [])  # outage seen
        r.processor.force_end_all_events(CAMERA, r.state)  # camera disabled
        self.assertEqual(zs._active, {})
        client.connected = True
        zs.process("othercam", r.t + 1, [])  # only another camera has frames
        last = [p for t, p in sent if t == topic][-1]
        self.assertEqual((last["type"], last["active"]), ("reset", 0))

    def test_left_frames_one_edge_jitter_rate(self):
        def rate(left_frames: str, out: int) -> float:
            r = Runner({ENV_LEFT_FRAMES: left_frames})
            for _ in range(6):
                r.frame({"a": (0.95, IN_ZONE_X)})
            n0 = len(r.signals())
            frames = 0
            for _ in range(50):
                for _ in range(out):
                    r.frame({"a": (0.95, OUT_ZONE_X)})
                r.frame({"a": (0.95, IN_ZONE_X)})
                frames += out + 1
            return (len(r.signals()) - n0) / frames

        # documented bound: at most about two messages per frame
        self.assertLessEqual(rate("1", 1), 2.0)
        self.assertLess(rate("5", 5), rate("1", 1))


if __name__ == "__main__":
    unittest.main()
