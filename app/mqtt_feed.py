"""Board readings over MQTT: the XIAO ESP32S3 Sense (in Velxio or real) publishes JSON readings to a public broker
and the backend subscribes, so the laptop never has to be reachable from the internet.

Topic: aau-hack26/rooms/<room_id>/readings   Payload: the same JSON as POST /api/readings.
Topic: aau-hack26/rooms/<room_id>/frame      Payload: an encrypted camera JPEG (app/vision.py).
Topic: aau-hack26/rooms/<room_id>/audio      Payload: encrypted speech from the microphone (app/voice.py).
Topic: aau-hack26/backends                   Every backend announces itself here (app/hosts.py): one serves the board.
Topic: aau-hack26/rooms/<room_id>/count      Sent by the backend: {"people": n} for every frame it counted. The board
counts by itself while these stop (firmware/xiao_sense/sketch.ino).
Settings: MQTT_HOST (default broker.hivemq.com), MQTT_PORT (1883), MQTT_TOPIC (aau-hack26/rooms/+/readings),
MQTT_FRAME_TOPIC (aau-hack26/rooms/+/frame), MQTT_AUDIO_TOPIC (aau-hack26/rooms/+/audio);
MQTT_FEED=0 turns it off (tests). The broker is public, so anyone can publish there: fine for a demo, use a private
broker with credentials for anything real.
"""

import json
import logging
import os
from collections.abc import Callable

import paho.mqtt.client as mqtt

from app import hosts

log = logging.getLogger(__name__)
COUNT_TOPIC = os.environ.get("MQTT_COUNT_TOPIC", "aau-hack26/rooms/{room}/count")
_client: mqtt.Client | None = None   # set by start(); used by publish_count


def publish_count(room_id: str, people: int) -> None:
    """Tells the board that its frame was counted. Never raises: a lost answer only makes the board count itself."""
    if _client is None:
        return
    try:
        _client.publish(COUNT_TOPIC.format(room=room_id), json.dumps({"people": people}), qos=0, retain=False)
    except Exception:
        log.exception("count for %s not sent", room_id)


def start(handle: Callable[[dict], None], frame: Callable[[str, bytes], None] | None = None,
          audio: Callable[[str, bytes], None] | None = None,
          backend: Callable[[bytes], None] | None = None) -> mqtt.Client:
    host = os.environ.get("MQTT_HOST", "broker.hivemq.com")
    port = int(os.environ.get("MQTT_PORT", "1883"))
    topic = os.environ.get("MQTT_TOPIC", "aau-hack26/rooms/+/readings")
    frame_topic = os.environ.get("MQTT_FRAME_TOPIC", "aau-hack26/rooms/+/frame")
    audio_topic = os.environ.get("MQTT_AUDIO_TOPIC", "aau-hack26/rooms/+/audio")
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

    def on_connect(c, _userdata, _flags, reason_code, _props):
        log.info("MQTT connected to %s (%s), subscribing to %s", host, reason_code, topic)
        c.subscribe(topic)
        if frame:
            c.subscribe(frame_topic)
        if audio:
            c.subscribe(audio_topic)
        if backend:
            c.subscribe(hosts.TOPIC)

    def on_message(_c, _userdata, msg):
        if msg.retain:
            return  # A replay on subscription is not a new heartbeat.
        if frame and mqtt.topic_matches_sub(frame_topic, msg.topic):
            frame(msg.topic.split("/")[-2], msg.payload)
            return
        if audio and mqtt.topic_matches_sub(audio_topic, msg.topic):
            audio(msg.topic.split("/")[-2], msg.payload)
            return
        if backend and msg.topic == hosts.TOPIC:
            backend(msg.payload)
            return
        try:
            data = json.loads(msg.payload)
            if isinstance(data, dict):
                handle(data)
        except Exception:  # a bad message must never stop the subscriber
            log.exception("MQTT reading on %s rejected", msg.topic)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(host, port, keepalive=30)
    client.loop_start()   # background thread, reconnects on its own
    global _client
    _client = client
    return client
