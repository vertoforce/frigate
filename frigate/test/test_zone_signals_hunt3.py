"""Zone signal regressions found in bug-hunt round 3 (2026-12-13).

A camera removed while MQTT is down still gets its reset (its topics are
remembered), and an outage that no frame saw is still noticed (the
connection is checked by the end callback and camera removal too).
"""

import unittest

from frigate.test.test_zone_signals import (
    CAMERA,
    IN_ZONE_X,
    OUT_ZONE_X,
    ZONE,
    Runner,
)
from frigate.test.test_zone_signals_hunt1 import mqtt_client, with_mqtt
from frigate.track.zone_signals import ENV_LEFT_FRAMES

TOPIC_C = f"frigate/{CAMERA}/{ZONE}/person/confirmed"
TOPIC_P = f"frigate/{CAMERA}/{ZONE}/person/possible"


def last(sent, topic):
    return [p for t, p in sent if t == topic][-1]


class TestZoneSignalsHunt3(unittest.TestCase):
    def _holder(self):
        sent: list = []
        r = Runner()
        client = mqtt_client(True, sent)
        with_mqtt(r, client)
        for _ in range(6):
            r.frame({"a": (0.95, IN_ZONE_X)})
        self.assertEqual(last(sent, TOPIC_C)["active"], 1)
        return r, client, sent

    def test_camera_removed_while_mqtt_down_gets_reset(self):
        r, client, sent = self._holder()
        zs = r.processor.zone_signals
        client.connected = False
        zs.process("othercam", r.t + 0.1, [])  # outage seen
        # what TrackedObjectProcessor.run does on a "remove" update:
        # updater.py:98 pops the config, then object_processing.py:725-727
        r.processor.config.cameras.pop(CAMERA)
        r.state.shutdown()
        r.processor.camera_states.pop(CAMERA)
        zs.forget_camera(CAMERA)
        self.assertEqual(zs._active, {})
        client.connected = True
        zs.process("othercam", r.t + 1, [])
        got = last(sent, TOPIC_C)
        self.assertEqual((got["type"], got["active"]), ("reset", 0), got)

    def test_outage_with_no_frames_still_resyncs(self):
        """End lost in an outage that no frame observed (only camera disabled
        while MQTT is down, MQTT back before it is re-enabled)."""
        r, client, sent = self._holder()
        client.connected = False
        r.processor.force_end_all_events(CAMERA, r.state)  # disabled: end dropped
        client.connected = True  # reconnect; no frame arrived in between
        r.state.tracked_objects.clear()
        for _ in range(3):  # camera re-enabled, empty frames
            r.frame({})
        got = last(sent, TOPIC_C)
        self.assertEqual(got["active"], 0, got)

    # behaviour checks that passed in round 3 and must keep passing
    def test_confirmed_while_briefly_outside_holding_possible(self):
        r = Runner()
        for _ in range(4):
            r.frame({"a": (0.6, IN_ZONE_X)})
        self.assertEqual(r.kinds(), [("possible", "possible")])
        r.frame({"a": (0.95, OUT_ZONE_X)})
        r.frame({"a": (0.95, OUT_ZONE_X)})
        r.frame({"a": (0.95, OUT_ZONE_X)})
        for _ in range(6):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        zs = r.processor.zone_signals
        self.assertEqual(zs._active, {})
        # every confirmed is closed by left
        kinds = r.kinds()
        self.assertEqual(
            kinds.count(("confirmed", "confirmed")), kinds.count(("confirmed", "left"))
        )

    def test_left_same_frame_as_confirmation(self):
        r = Runner({ENV_LEFT_FRAMES: "3"})
        for _ in range(4):
            r.frame({"a": (0.6, IN_ZONE_X)})
        for _ in range(12):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertEqual(r.processor.zone_signals._active, {})
        for _ in range(4):
            r.frame({"a": (0.95, IN_ZONE_X)})
        r.frame({})
        self.assertEqual(r.processor.zone_signals._active, {})
        self.assertEqual(r.processor.zone_signals._objects, {})

    def test_entered_and_confirmed_same_frame(self):
        r = Runner()
        # confirmed outside first
        for _ in range(6):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertFalse(r.state.tracked_objects["a"].false_positive)
        for _ in range(3):
            r.frame({"a": (0.95, IN_ZONE_X)})
        self.assertEqual(
            r.kinds(), [("possible", "possible"), ("confirmed", "confirmed")]
        )

    def test_repeated_reconnects_known_set(self):
        r, client, _sent = self._holder()
        zs = r.processor.zone_signals
        r.processor.force_end_all_events(CAMERA, r.state)
        for i in range(50):
            client.connected = False
            zs.process(f"cam{i % 3}", r.t + i, [])
            client.connected = True
            zs.process(f"cam{i % 3}", r.t + i + 0.5, [])
        self.assertLessEqual(len(zs._known), 4)


if __name__ == "__main__":
    unittest.main()
