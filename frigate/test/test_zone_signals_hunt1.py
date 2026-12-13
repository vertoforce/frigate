"""Zone signal regressions found in bug-hunt round 1 (2026-12-13).

Each test was first a failing repro against the original zone signals
commit; they now pin the fixed behaviour: ``left`` after an object leaves a
zone, resync after an MQTT reconnect, resets with the feature off and on a
clean stop, and payloads from the live object after a state clear.
"""

import json
import random
import time
import unittest
from collections import defaultdict
from unittest.mock import MagicMock

from frigate.config import FrigateConfig
from frigate.test import test_zone_signals as base
from frigate.test.test_zone_signals import (
    CAMERA,
    CONFIRMED_TOPIC,
    IN_ZONE_X,
    OUT_ZONE_X,
    POSSIBLE_TOPIC,
    Runner,
)
from frigate.track.zone_signals import (
    DEFAULT_LEFT_FRAMES,
    ENV_ENABLED,
    ENV_LEFT_FRAMES,
    read_left_frames,
)


def two_zone_config() -> FrigateConfig:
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
                        "yard": {"coordinates": "0,0,0.5,0,0.5,1,0,1", "inertia": 3},
                        "inner": {
                            "coordinates": "0,0,0.25,0,0.25,1,0,1",
                            "inertia": 1,
                        },
                    },
                }
            },
        }
    )


def check_stream(tc: unittest.TestCase, signals, expect_all_closed=True) -> None:
    """Replay messages; check order, uniqueness per cycle and active counts."""
    holders = defaultdict(set)  # topic -> ids holding it
    cycle_confirmed = defaultdict(set)  # possible topic -> ids confirmed this cycle
    problems = []
    for i, (topic, p) in enumerate(signals):
        kind = topic.rsplit("/", 1)[1]
        zone_topic = topic.rsplit("/", 1)[0]
        oid = p["id"]
        if p["type"] in ("possible", "confirmed"):
            if oid in holders[topic]:
                problems.append(f"{i}: duplicate {p['type']} {oid} on {topic}")
            holders[topic].add(oid)
            if kind == "confirmed":
                if oid not in holders[zone_topic + "/possible"]:
                    problems.append(f"{i}: confirmed before possible {oid}")
                cycle_confirmed[zone_topic].add(oid)
        elif p["type"] in ("cancelled", "end", "left"):
            if oid not in holders[topic]:
                problems.append(f"{i}: {p['type']} without open signal {oid}")
            holders[topic].discard(oid)
            if kind == "possible" and p["type"] != "left":
                was_conf = oid in cycle_confirmed[zone_topic]
                if (p["type"] == "end") != was_conf:
                    problems.append(f"{i}: wrong terminator {p['type']} {was_conf}")
            if kind == "possible":
                cycle_confirmed[zone_topic].discard(oid)
        if p["active"] != len(holders[topic]):
            problems.append(
                f"{i}: active {p['active']} != replay {len(holders[topic])} on {topic}"
            )
    if expect_all_closed:
        for topic, ids in holders.items():
            if ids:
                problems.append(f"left open on {topic}: {sorted(ids)}")
    tc.assertEqual(problems[:10], [])


def mqtt_client(connected: bool, sent: list):
    """A real MqttClient whose paho client records publishes."""
    from frigate.comms.mqtt import MqttClient

    client = MqttClient.__new__(MqttClient)
    client.connected = connected
    client.mqtt_config = MagicMock(topic_prefix="frigate")
    client.config = MagicMock()
    client.client = MagicMock()
    client.client.publish.side_effect = lambda topic, payload, **k: sent.append(
        (topic, json.loads(payload) if payload[:1] == "{" else payload)
    )
    return client


def with_mqtt(r: Runner, client) -> None:
    r.dispatcher.comms = [client]
    r.dispatcher.publish.side_effect = client.publish


class TestZoneSignalsHunt1(unittest.TestCase):
    def _fuzz(self, seed: int, clear_state: bool) -> None:
        rnd = random.Random(seed)
        orig = base.make_config
        base.make_config = two_zone_config
        try:
            r = Runner()
        finally:
            base.make_config = orig
        alive: dict[str, int] = {}
        n = 0
        for _ in range(1500):
            if len(alive) < 12 and rnd.random() < 0.3:
                n += 1
                alive[f"o{n}"] = rnd.choice([100, 300, 700, 1500])
            for oid in list(alive):
                if rnd.random() < 0.05:
                    del alive[oid]
                elif rnd.random() < 0.3:
                    alive[oid] = rnd.choice([100, 300, 700, 1500])
            ev = rnd.random()
            if ev < 0.01:
                r.processor.force_end_all_events(CAMERA, r.state)
                alive.clear()
            elif clear_state and ev < 0.02:
                r.state.tracked_objects.clear()
            r.frame(
                {o: (rnd.choice([0.4, 0.55, 0.7, 0.95]), x) for o, x in alive.items()}
            )
        r.frame({})
        self.assertFalse(r.processor.zone_signals._objects)
        self.assertFalse(r.processor.zone_signals._active)
        sig = r.signals()
        self.assertIn("left", {p["type"] for _, p in sig})
        check_stream(self, sig)

    def test_fuzz_no_state_clear(self):
        for seed in range(5):
            self._fuzz(seed, clear_state=False)

    def test_fuzz_with_state_clear(self):
        for seed in range(5):
            self._fuzz(seed, clear_state=True)

    def test_confirmed_object_leaving_zone_releases_active(self):
        r = Runner()
        for _ in range(6):
            r.frame({"a": (0.95, IN_ZONE_X)})
        for _ in range(300):  # 60 s outside the zone, still tracked
            r.frame({"a": (0.95, OUT_ZONE_X)})
        self.assertEqual(r.state.tracked_objects["a"].current_zones, [])
        last = {t: p for t, p in r.signals()}
        self.assertEqual(last[POSSIBLE_TOPIC]["type"], "left")
        self.assertEqual(last[POSSIBLE_TOPIC]["active"], 0)
        self.assertEqual(last[CONFIRMED_TOPIC]["type"], "left")
        self.assertEqual(last[CONFIRMED_TOPIC]["active"], 0)
        # one left per topic, sent after FRIGATE_ZONE_LEFT_FRAMES frames out
        self.assertEqual(
            r.kinds(),
            [
                ("possible", "possible"),
                ("confirmed", "confirmed"),
                ("possible", "left"),
                ("confirmed", "left"),
            ],
        )
        r.frame({})
        self.assertEqual(len(r.signals()), 4)  # nothing held, nothing to end

    def test_unconfirmed_object_leaving_zone_releases_possible(self):
        r = Runner()
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X)})
        for _ in range(300):
            r.frame({"a": (0.6, OUT_ZONE_X)})
        last = {t: p for t, p in r.signals()}
        self.assertEqual(last[POSSIBLE_TOPIC]["type"], "left")
        self.assertEqual(last[POSSIBLE_TOPIC]["active"], 0)

    def test_left_after_configured_frames(self):
        r = Runner({ENV_LEFT_FRAMES: "2"})
        for _ in range(5):
            r.frame({"a": (0.6, IN_ZONE_X)})
        r.frame({"a": (0.6, OUT_ZONE_X)})
        self.assertEqual(r.kinds(), [("possible", "possible")])
        r.frame({"a": (0.6, OUT_ZONE_X)})
        self.assertEqual(r.kinds(), [("possible", "possible"), ("possible", "left")])

    def test_reentry_after_left_starts_new_cycle(self):
        r = Runner()
        for _ in range(6):
            r.frame({"a": (0.95, IN_ZONE_X)})
        for _ in range(DEFAULT_LEFT_FRAMES + 2):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        for _ in range(4):
            r.frame({"a": (0.95, IN_ZONE_X)})
        r.frame({})
        self.assertEqual(
            r.kinds(),
            [
                ("possible", "possible"),
                ("confirmed", "confirmed"),
                ("possible", "left"),
                ("confirmed", "left"),
                ("possible", "possible"),
                ("confirmed", "confirmed"),
                ("possible", "end"),
                ("confirmed", "end"),
            ],
        )
        check_stream(self, r.signals())

    def test_short_exit_keeps_signal(self):
        r = Runner()
        for _ in range(6):
            r.frame({"a": (0.95, IN_ZONE_X)})
        for _ in range(DEFAULT_LEFT_FRAMES - 1):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        for _ in range(4):
            r.frame({"a": (0.95, IN_ZONE_X)})
        for _ in range(DEFAULT_LEFT_FRAMES - 1):
            r.frame({"a": (0.95, OUT_ZONE_X)})
        r.frame({})
        self.assertEqual(
            r.kinds(),
            [
                ("possible", "possible"),
                ("confirmed", "confirmed"),
                ("possible", "end"),
                ("confirmed", "end"),
            ],
        )

    def test_state_clear_same_id_reports_live_object(self):
        r = Runner()
        for _ in range(8):
            r.frame({"a": (0.95, IN_ZONE_X)})
        r.state.tracked_objects.clear()
        for _ in range(3):
            r.frame({"a": (0.55, OUT_ZONE_X)})  # new TrackedObject elsewhere
        r.frame({})
        ends = [p for _, p in r.signals() if p["type"] in ("end", "cancelled")]
        self.assertTrue(ends)
        for p in ends:
            self.assertEqual(p["box"][0], OUT_ZONE_X, f"stale box in {p}")

    def test_reset_waits_for_mqtt_connection(self):
        sent: list = []
        client = mqtt_client(False, sent)
        r = Runner()
        with_mqtt(r, client)
        r.frame({})  # first frame: broker not connected yet
        self.assertEqual(sent, [])
        client.connected = True
        for _ in range(20):
            r.frame({})
        resets = [t for t, p in sent if t.endswith(("/possible", "/confirmed"))]
        self.assertEqual(
            resets, ["frigate/" + POSSIBLE_TOPIC, "frigate/" + CONFIRMED_TOPIC]
        )

    def test_reconnect_resyncs_after_lost_end(self):
        sent: list = []
        client = mqtt_client(True, sent)
        r = Runner()
        with_mqtt(r, client)
        for _ in range(8):
            r.frame({"a": (0.95, IN_ZONE_X)})
        client.connected = False  # broker restart / network blip
        r.frame({})  # object ends during the blip
        client.connected = True
        for _ in range(50):
            r.frame({})
        last = {t: p for t, p in sent if t.endswith(("/possible", "/confirmed"))}
        self.assertEqual(last["frigate/" + CONFIRMED_TOPIC]["type"], "reset")
        self.assertEqual(last["frigate/" + CONFIRMED_TOPIC]["active"], 0)
        self.assertEqual(last["frigate/" + POSSIBLE_TOPIC]["active"], 0)

    def test_reconnect_syncs_held_signal(self):
        sent: list = []
        client = mqtt_client(True, sent)
        r = Runner()
        with_mqtt(r, client)
        for _ in range(4):
            r.frame({"a": (0.6, IN_ZONE_X)})
        client.connected = False
        for _ in range(8):  # confirmed while disconnected: dropped
            r.frame({"a": (0.95, IN_ZONE_X)})
        client.connected = True
        r.frame({"a": (0.95, IN_ZONE_X)})
        last = {t: p for t, p in sent if t.endswith(("/possible", "/confirmed"))}
        self.assertEqual(last["frigate/" + CONFIRMED_TOPIC]["type"], "sync")
        self.assertEqual(last["frigate/" + CONFIRMED_TOPIC]["active"], 1)
        self.assertTrue(last["frigate/" + CONFIRMED_TOPIC]["confirmed"])

    def test_disabled_still_sends_startup_reset(self):
        r = Runner({ENV_ENABLED: "0"})
        for _ in range(10):
            r.frame({"a": (0.95, IN_ZONE_X)})
        r.frame({})
        sig = r.all_signals()
        self.assertEqual([t for t, _ in sig], [POSSIBLE_TOPIC, CONFIRMED_TOPIC])
        self.assertEqual({p["type"] for _, p in sig}, {"reset"})

    def test_clean_stop_sends_resets(self):
        r = Runner()
        for _ in range(8):
            r.frame({"a": (0.95, IN_ZONE_X)})
        before = len(r.all_signals())
        r.processor.zone_signals.shutdown()
        after = r.all_signals()[before:]
        self.assertEqual([t for t, _ in after], [POSSIBLE_TOPIC, CONFIRMED_TOPIC])
        self.assertEqual(
            [(p["type"], p["active"]) for _, p in after], [("reset", 0)] * 2
        )
        self.assertFalse(r.processor.zone_signals._objects)

    def test_processor_run_exit_calls_shutdown(self):
        r = Runner()
        r.processor.zone_signals = MagicMock()
        r.processor.stop_event = MagicMock()
        r.processor.stop_event.is_set.return_value = True
        r.processor.run()
        r.processor.zone_signals.shutdown.assert_called_once()

    def test_left_frames_setting(self):
        self.assertEqual(read_left_frames({}), DEFAULT_LEFT_FRAMES)
        self.assertEqual(read_left_frames({ENV_LEFT_FRAMES: "8"}), 8)
        for bad in ("0", "-1", "abc", "1.5"):
            self.assertEqual(
                read_left_frames({ENV_LEFT_FRAMES: bad}), DEFAULT_LEFT_FRAMES
            )

    def test_perf(self):
        r = Runner()
        objs = {f"p{i}": (0.95, IN_ZONE_X) for i in range(30)}
        for _ in range(10):
            r.frame(objs)
        zs = r.processor.zone_signals
        live = list(r.state.tracked_objects.values())
        t0 = time.perf_counter()
        for _ in range(2000):
            zs.process(CAMERA, r.t, live)
        per = (time.perf_counter() - t0) / 2000
        self.assertLess(per, 0.001)


if __name__ == "__main__":
    unittest.main()
