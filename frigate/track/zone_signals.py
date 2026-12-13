"""Early "possible" and "confirmed" per-zone MQTT signals (local patch).

Frigate publishes nothing about a tracked object until it is confirmed: an
object starts as a false positive and becomes a true positive only once the
median of its recent scores reaches the label's ``threshold``. That takes
several frames, which is too slow for things like turning on a light.

This module adds two MQTT signals per camera, zone and label (every tracked
label, not only people), without changing any existing topic, threshold,
event, review or notification:

``frigate/<camera>/<zone>/<label>/possible``
    Sent when an object that is not yet confirmed is in the zone and its
    score on the current frame is at least the early floor. It may be a
    false positive. A confirmed object that reaches a zone without a prior
    ``possible`` sends one first, so every ``confirmed`` is preceded by a
    ``possible``.

``frigate/<camera>/<zone>/<label>/confirmed``
    Sent when the object is confirmed and has entered the zone (the rule
    Frigate's alerts use for ``required_zones``), as long as it is in the
    zone now or already holds ``possible`` there. An object that crossed a
    zone unnoticed and is confirmed elsewhere sends nothing for that zone.

Message types (the ``type`` field):

``possible`` / ``confirmed``
    The object now holds that signal for the zone. ``confirmed`` follows the
    alerts rule (confirmed, and entered the zone), but only for a zone the
    object is in now or already holds ``possible`` for.
``left``
    The object has been outside the zone for ``FRIGATE_ZONE_LEFT_FRAMES``
    frames in a row and gives up both signals for it. If it comes back into
    the zone later it starts a new cycle: a new ``possible`` and, when
    confirmed, a new ``confirmed``. Going out and back in within the frame
    count changes nothing (the signals are kept).
``cancelled`` / ``end``
    The object ended while holding the signal: ``possible`` gets
    ``cancelled`` (never confirmed in this cycle) or ``end``; ``confirmed``
    gets ``end``. Objects dropped without an end callback (camera removed,
    tracked state cleared) are closed the same way.
``reset``
    No object holds this signal. Sent for every zone and label of a camera
    on its first frame after start-up, again after every MQTT reconnect,
    and once more on a clean stop, so a consumer that was left on turns
    off. A reconnect re-syncs every camera seen since start-up, including
    ones that were disabled or removed while MQTT was down (a removed
    camera or zone keeps the topics it had). Reset and stop messages are sent even when the feature is off.
``sync``
    Sent instead of ``reset`` after an MQTT reconnect for a signal that
    some objects still hold (``active`` > 0), because messages published
    while disconnected are dropped. Do not treat it as a new detection.

Every payload carries ``active``: how many objects currently hold that
signal for the camera, zone and label. Consumers should use ``active > 0``
for on/off and gate on ``frigate/available`` being ``online`` (an unclean
stop sends no reset, only the broker's ``offline`` last will). Messages
are not retained, so a consumer that restarts sees the state again at the
next change.

Settings (environment variables of the Frigate container):

``FRIGATE_ZONE_SIGNALS``
    ``0``/``false``/``off``/``no`` turns the feature off. Default on.
``FRIGATE_POSSIBLE_SCORE_FLOOR``
    Per-frame score an unconfirmed object needs for ``possible``. Default
    0.5. Detections below the label's ``min_score`` (default 0.5) never
    reach the tracker, so lower values behave like ``min_score``.
``FRIGATE_ZONE_LEFT_FRAMES``
    Frames in a row outside a zone before ``left`` is sent. Default 5
    (one second at 5 fps). Whole numbers of 1 or more. At 1, an object
    jittering on a zone edge can send about two messages per frame (left,
    then a new possible/confirmed).
"""

import json
import logging
import os
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

ENV_ENABLED = "FRIGATE_ZONE_SIGNALS"
ENV_FLOOR = "FRIGATE_POSSIBLE_SCORE_FLOOR"
ENV_LEFT_FRAMES = "FRIGATE_ZONE_LEFT_FRAMES"
DEFAULT_FLOOR = 0.5
DEFAULT_LEFT_FRAMES = 5

POSSIBLE = "possible"
CONFIRMED = "confirmed"
CANCELLED = "cancelled"
END = "end"
LEFT = "left"
RESET = "reset"
SYNC = "sync"


def read_enabled(environ: Mapping[str, str]) -> bool:
    value = environ.get(ENV_ENABLED, "").strip().lower()
    return value not in ("0", "false", "off", "no")


def read_floor(environ: Mapping[str, str]) -> float:
    raw = environ.get(ENV_FLOOR)
    if raw is None or raw.strip() == "":
        return DEFAULT_FLOOR
    try:
        value = float(raw)
    except ValueError:
        logger.warning(f"{ENV_FLOOR}={raw!r} is not a number, using {DEFAULT_FLOOR}")
        return DEFAULT_FLOOR
    if not 0.0 <= value <= 1.0:
        logger.warning(f"{ENV_FLOOR}={raw!r} is outside 0..1, using {DEFAULT_FLOOR}")
        return DEFAULT_FLOOR
    return value


def read_left_frames(environ: Mapping[str, str]) -> int:
    raw = environ.get(ENV_LEFT_FRAMES)
    if raw is None or raw.strip() == "":
        return DEFAULT_LEFT_FRAMES
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        logger.warning(
            f"{ENV_LEFT_FRAMES}={raw!r} is not a whole number of 1 or more, "
            f"using {DEFAULT_LEFT_FRAMES}"
        )
        return DEFAULT_LEFT_FRAMES
    return value


def mqtt_connected(dispatcher: Any) -> bool:
    """True when every MQTT client of the dispatcher is connected.

    No MQTT client at all counts as connected (nothing would be lost).
    """
    from frigate.comms.mqtt import MqttClient

    return all(
        comm.connected
        for comm in getattr(dispatcher, "comms", [])
        if isinstance(comm, MqttClient)
    )


@dataclass
class _ObjectSignals:
    camera: str
    label: str
    obj: Any
    possible: set[str] = field(default_factory=set)
    confirmed: set[str] = field(default_factory=set)
    # zone -> frames in a row outside it while a signal is held
    out_frames: dict[str, int] = field(default_factory=dict)
    # zones "left" was sent for and the object has not come back into
    left: set[str] = field(default_factory=set)


class ZoneSignals:
    """Tracks which signals each object holds and publishes changes.

    All methods are called from the tracked object processor thread.
    """

    def __init__(
        self,
        publish: Callable[[str, Any, bool], None],
        environ: Mapping[str, str] | None = None,
        config: Any = None,
        is_connected: Callable[[], bool] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        self.enabled = read_enabled(env)
        self.floor = read_floor(env)
        self.left_frames = read_left_frames(env)
        self._publish = publish
        self._config = config
        self._is_connected = is_connected or (lambda: True)
        # cameras that got their reset/sync since the current MQTT connection
        self._synced: set[str] = set()
        # every camera ever synced: all of them are re-synced on a reconnect,
        # including ones that have no frames any more (disabled, removed)
        self._known: set[str] = set()
        self._was_connected = False
        # camera -> every topic it has had, so a camera (or zone) that was
        # removed from the config still gets its reset
        self._topics_seen: dict[str, list[tuple[str, str, str]]] = {}
        # (camera, object id) -> signals held
        self._objects: dict[tuple[str, str], _ObjectSignals] = {}
        # (camera, zone, label, kind) -> ids of objects holding that signal
        self._active: defaultdict[tuple[str, str, str, str], set[str]] = defaultdict(
            set
        )
        if self.enabled:
            logger.info(
                f"Zone possible/confirmed signals on, floor {self.floor}, "
                f"left after {self.left_frames} frames"
            )

    def process(self, camera: str, frame_time: float, objects: Iterable[Any]) -> None:
        """Handle the objects that are alive on ``camera`` after a frame."""
        try:
            if self._poll_connection(frame_time) and camera not in self._synced:
                self._synced.add(camera)
                self._known.add(camera)
                self._sync(camera, frame_time)

            if not self.enabled:
                return

            seen: set[str] = set()
            for obj in objects:
                if "end_time" in obj.obj_data:
                    continue
                seen.add(obj.obj_data["id"])
                self._update_object(camera, frame_time, obj)

            # objects dropped without an end callback (e.g. tracked state
            # cleared after a detect resolution change)
            for key in [
                k for k in self._objects if k[0] == camera and k[1] not in seen
            ]:
                self._finish(key, frame_time)
        except Exception:
            logger.exception(f"{camera}: zone signal update failed")

    def object_ended(
        self, camera: str, obj: Any, frame_name: str | None = None
    ) -> None:
        """End callback: close any signal the object holds."""
        if not self.enabled:
            return
        try:
            self._poll_connection(time.time())
            key = (camera, obj.obj_data["id"])
            self._finish(key, obj.obj_data.get("end_time") or time.time())
        except Exception:
            logger.exception(f"{camera}: zone signal end failed")

    def forget_camera(self, camera: str) -> None:
        """Camera removed: close every signal its objects hold."""
        now = time.time()
        try:
            self._poll_connection(now)
        except Exception:
            logger.exception(f"{camera}: zone signal connection check failed")
        self._synced.discard(camera)
        if not self.enabled:
            return
        for key in [k for k in self._objects if k[0] == camera]:
            try:
                self._finish(key, now)
            except Exception:
                logger.exception(f"{camera}: zone signal cleanup failed")

    def shutdown(self) -> None:
        """Clean stop: drop all state and send a reset on every topic."""
        try:
            cameras = self._known | {k[0] for k in self._objects}
            self._objects.clear()
            self._active.clear()
            now = time.time()
            for camera in sorted(cameras):
                self._sync(camera, now)
            self._synced.clear()
        except Exception:
            logger.exception("zone signal shutdown failed")

    def _poll_connection(self, timestamp: float) -> bool:
        """Track the MQTT connection; re-sync every known camera on reconnect.

        Called wherever something may be published (frames, end callbacks,
        camera removal), so an outage during which a message was dropped is
        always noticed, even if no frame arrived during it.
        """
        if not self._is_connected():
            # publishes are dropped now; re-sync every camera on reconnect
            self._was_connected = False
            self._synced.clear()
            return False
        if not self._was_connected:
            self._was_connected = True
            for camera in sorted(self._known):
                self._synced.add(camera)
                self._sync(camera, timestamp)
        return True

    def _topics(self, camera: str) -> list[tuple[str, str, str]]:
        """(zone, label, kind) of every topic the camera has or had."""
        topics = self._topics_seen.setdefault(camera, [])
        camera_config = (
            self._config.cameras.get(camera) if self._config is not None else None
        )
        if camera_config is not None:
            for zone_name, zone in camera_config.zones.items():
                for label in zone.objects or camera_config.objects.track:
                    for kind in (POSSIBLE, CONFIRMED):
                        if (zone_name, label, kind) not in topics:
                            topics.append((zone_name, label, kind))
        for cam, zone_name, label, kind in list(self._active):
            if cam == camera and (zone_name, label, kind) not in topics:
                topics.append((zone_name, label, kind))
        return list(topics)

    def _sync(self, camera: str, timestamp: float) -> None:
        """Tell consumers the current count of every topic of ``camera``."""
        for zone_name, label, kind in self._topics(camera):
            active = len(self._active.get((camera, zone_name, label, kind), ()))
            payload = {
                "type": SYNC if active else RESET,
                "id": None,
                "camera": camera,
                "zone": zone_name,
                "label": label,
                "score": None,
                "top_score": None,
                "computed_score": None,
                "box": None,
                "area": None,
                "timestamp": float(timestamp),
                "confirmed": kind == CONFIRMED and active > 0,
                "active": active,
            }
            self._safe_publish(
                f"{camera}/{zone_name}/{label}/{kind}", json.dumps(payload), camera
            )

    def _safe_publish(self, topic: str, payload: str, camera: str) -> None:
        try:
            self._publish(topic, payload, False)
        except Exception:
            logger.exception(f"{camera}: zone signal publish failed")

    def _update_object(self, camera: str, frame_time: float, obj: Any) -> None:
        data = obj.obj_data
        key = (camera, data["id"])
        state = self._objects.get(key)
        if state is not None:
            # the tracked object can be replaced under the same id (state
            # cleared after a detect resolution change); report the live one
            state.obj = obj
            self._check_left(state, obj, frame_time)

        confirmed = not obj.false_positive
        detected_now = data.get("frame_time") == frame_time
        score = data.get("score") or 0.0

        if not confirmed:
            if not (detected_now and score >= self.floor):
                return
            for zone in obj.current_zones:
                if state is not None and zone in state.possible:
                    continue
                state = state or self._new_state(key, camera, obj)
                self._send(state, zone, POSSIBLE, POSSIBLE, frame_time)
            return

        for zone in obj.entered_zones:
            if state is not None and (zone in state.confirmed or zone in state.left):
                continue
            # entered_zones is cumulative: a zone the object crossed earlier
            # without a possible must not light up after it has left it
            if zone not in obj.current_zones and not (
                state is not None and zone in state.possible
            ):
                continue
            state = state or self._new_state(key, camera, obj)
            if zone not in state.possible:
                self._send(state, zone, POSSIBLE, POSSIBLE, frame_time)
            self._send(state, zone, CONFIRMED, CONFIRMED, frame_time)

    def _check_left(self, state: _ObjectSignals, obj: Any, timestamp: float) -> None:
        """Send ``left`` for zones the object has been out of for long enough."""
        current = set(obj.current_zones)
        # back in a zone it left: it may signal there again
        state.left -= current
        for zone in sorted(state.possible | state.confirmed):
            if zone in current:
                state.out_frames.pop(zone, None)
                continue
            frames = state.out_frames.get(zone, 0) + 1
            if frames < self.left_frames:
                state.out_frames[zone] = frames
                continue
            state.out_frames.pop(zone, None)
            if zone in state.possible:
                self._send(state, zone, POSSIBLE, LEFT, timestamp, ending=True)
            if zone in state.confirmed:
                self._send(state, zone, CONFIRMED, LEFT, timestamp, ending=True)
            state.possible.discard(zone)
            state.confirmed.discard(zone)
            state.left.add(zone)

    def _new_state(self, key: tuple[str, str], camera: str, obj: Any) -> _ObjectSignals:
        state = _ObjectSignals(camera=camera, label=obj.obj_data["label"], obj=obj)
        self._objects[key] = state
        return state

    def _finish(self, key: tuple[str, str], timestamp: float) -> None:
        state = self._objects.pop(key, None)
        if state is None:
            return
        for zone in sorted(state.possible):
            kind = END if zone in state.confirmed else CANCELLED
            self._send(state, zone, POSSIBLE, kind, timestamp, ending=True)
        for zone in sorted(state.confirmed):
            self._send(state, zone, CONFIRMED, END, timestamp, ending=True)

    def _send(
        self,
        state: _ObjectSignals,
        zone: str,
        topic_kind: str,
        message_type: str,
        timestamp: float,
        ending: bool = False,
    ) -> None:
        obj_id = state.obj.obj_data["id"]
        # remember every topic that ever carried a message, so a zone or label
        # added by a live config change still gets its reset after removal
        seen = self._topics_seen.setdefault(state.camera, [])
        if (zone, state.label, topic_kind) not in seen:
            seen.append((zone, state.label, topic_kind))
        active = self._active[(state.camera, zone, state.label, topic_kind)]
        if ending:
            active.discard(obj_id)
        else:
            getattr(state, topic_kind).add(zone)
            active.add(obj_id)

        data = state.obj.obj_data
        box = data.get("box")
        payload = {
            "type": message_type,
            "id": obj_id,
            "camera": state.camera,
            "zone": zone,
            "label": state.label,
            "score": _num(data.get("score")),
            "top_score": _num(getattr(state.obj, "top_score", None)),
            "computed_score": _num(getattr(state.obj, "computed_score", None)),
            "box": [int(v) for v in box] if box is not None else None,
            "area": int(data["area"]) if data.get("area") is not None else None,
            "timestamp": float(timestamp),
            "confirmed": not state.obj.false_positive,
            "active": len(active),
        }
        if not active:
            del self._active[(state.camera, zone, state.label, topic_kind)]

        self._safe_publish(
            f"{state.camera}/{zone}/{state.label}/{topic_kind}",
            json.dumps(payload),
            state.camera,
        )


def _num(value: Any) -> float | None:
    return None if value is None else round(float(value), 4)
