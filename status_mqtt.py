"""Bridge the committed SQLite space status to MQTT in a standalone process."""
import logging
import signal
from sqlite3 import Error as SQLiteError
from threading import Event
from time import monotonic

import paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

import hackhub  # Load the existing status model through the application entry point.
import settings
from status import new_status, status_revision

LOG = logging.getLogger(__name__)
COMMANDS = {b'open': 1, b'closed': 0}


def on_command(client, userdata, message):
    if (message.topic != settings.SPACE_STATUS_MQTT_SET_TOPIC
            or message.retain or message.payload not in COMMANDS):
        return
    try:
        new_status(COMMANDS[message.payload], None, settings.SPACE_STATUS_MQTT_ACTOR)
    except SQLiteError:
        LOG.warning("Could not commit space status command to SQLite")


def make_client():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=settings.SPACE_STATUS_MQTT_CLIENT_ID, protocol=mqtt.MQTTv5)
    client.connect_timeout = 5
    if settings.SPACE_STATUS_MQTT_USERNAME:
        client.username_pw_set(settings.SPACE_STATUS_MQTT_USERNAME, settings.SPACE_STATUS_MQTT_PASSWORD)
    client.tls_set(ca_certs=settings.SPACE_STATUS_MQTT_CA_FILE)
    client.will_set(settings.SPACE_STATUS_MQTT_AVAILABILITY_TOPIC, 'offline', qos=1, retain=True)
    client.on_message = on_command
    return client


def network_step(client):
    if client.loop(timeout=1) != mqtt.MQTT_ERR_SUCCESS:
        raise ConnectionError("MQTT connection lost")


def publish_retained(client, topic, payload):
    acknowledgement = None

    def on_publish(client, userdata, mid, reason, properties):
        nonlocal acknowledgement
        acknowledgement = (mid, reason)

    client.on_publish = on_publish
    try:
        packet = client.publish(topic, payload, qos=1, retain=True)
        if packet.rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError("MQTT publish failed")
        deadline = monotonic() + 5
        while acknowledgement is None and monotonic() < deadline:
            network_step(client)
        if acknowledgement is None or acknowledgement[0] != packet.mid or acknowledgement[1].is_failure:
            raise ConnectionError("MQTT publication was not acknowledged")
    finally:
        client.on_publish = None


def run_connection(client, stop):
    subscribed = False

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure:
            raise ConnectionError("MQTT connection rejected")
        result, _ = client.subscribe(settings.SPACE_STATUS_MQTT_SET_TOPIC, options=mqtt.SubscribeOptions(
            qos=1, retainAsPublished=True, retainHandling=2,
        ))
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError("MQTT subscription failed")

    def on_subscribe(client, userdata, mid, reasons, properties):
        nonlocal subscribed
        if len(reasons) != 1 or reasons[0].is_failure:
            raise ConnectionError("MQTT subscription rejected")
        subscribed = True

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    availability = settings.SPACE_STATUS_MQTT_AVAILABILITY_TOPIC
    last_revision = None
    offline = False
    try:
        result = client.connect(settings.SPACE_STATUS_MQTT_HOST, settings.SPACE_STATUS_MQTT_PORT,
                                keepalive=20, clean_start=True)
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError("MQTT connection failed")
        deadline = monotonic() + 5
        while not subscribed and not stop.is_set():
            network_step(client)
            if not subscribed and monotonic() >= deadline:
                raise ConnectionError("MQTT subscription timed out")
        while subscribed and not stop.is_set():
            revision = status_revision(after=last_revision)
            if revision is None:
                if last_revision is None:
                    raise RuntimeError("Initialise the SQLite space status before starting MQTT")
                network_step(client)
                continue
            revision_id, state = revision
            publish_retained(client, settings.SPACE_STATUS_MQTT_STATE_TOPIC,
                             'open' if state else 'closed')
            if last_revision is None:
                publish_retained(client, availability, 'online')
            last_revision = revision_id
        if subscribed:
            publish_retained(client, availability, 'offline')
            offline = True
    finally:
        # If a graceful offline publish failed, ask the broker to send the will.
        reason = None if offline else ReasonCode(PacketTypes.DISCONNECT, identifier=4)
        client.disconnect(reasoncode=reason)


def main():
    if not settings.SPACE_STATUS_MQTT_ENABLED:
        return
    topics = (settings.SPACE_STATUS_MQTT_SET_TOPIC, settings.SPACE_STATUS_MQTT_STATE_TOPIC,
              settings.SPACE_STATUS_MQTT_AVAILABILITY_TOPIC)
    if (not settings.SPACE_STATUS_MQTT_HOST or len(set(topics)) != 3
            or any(not topic or '#' in topic or '+' in topic for topic in topics)):
        raise SystemExit("Configure an MQTT host and three distinct, concrete status topics")

    stop = Event()

    def stop_service(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, stop_service)
    signal.signal(signal.SIGINT, stop_service)
    while not stop.is_set():
        try:
            run_connection(make_client(), stop)
        except (OSError, SQLiteError):
            LOG.warning("Space status MQTT unavailable; retrying")
            stop.wait(5)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
