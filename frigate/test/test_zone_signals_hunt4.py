"""Zone signal regression found in bug-hunt round 4 (2026-12-13).

A zone added by a live config change after the camera's last sync must
still get its reset when it is removed while MQTT is down.
"""

import unittest

from frigate.test.test_zone_signals import CAMERA, IN_ZONE_X, ZONE, Runner
from frigate.test.test_zone_signals_hunt1 import mqtt_client, with_mqtt

NEW = "yard2"
TOPIC_NEW_C = f"frigate/{CAMERA}/{NEW}/person/confirmed"


def last(sent, topic):
    got = [p for t, p in sent if t == topic]
    return got[-1] if got else None


class TestZoneSignalsHunt4(unittest.TestCase):
    def test_zone_added_live_then_removed_while_mqtt_down_gets_reset(self):
        sent: list = []
        r = Runner()
        client = mqtt_client(True, sent)
        with_mqtt(r, client)
        r.frame({})  # start-up sync: only ZONE exists
        cfg = r.processor.config.cameras[CAMERA]
        cfg.zones[NEW] = cfg.zones[ZONE]  # zone added live
        for _ in range(6):
            r.frame({"a": (0.95, IN_ZONE_X)})
        self.assertEqual(last(sent, TOPIC_NEW_C)["active"], 1)
        client.connected = False
        r.frame({})  # object ends during the outage: end dropped
        cfg.zones.pop(NEW)  # zone removed live during the outage
        client.connected = True
        r.frame({})  # reconnect: re-sync
        got = last(sent, TOPIC_NEW_C)
        self.assertEqual((got["type"], got["active"]), ("reset", 0), got)


if __name__ == "__main__":
    unittest.main()
