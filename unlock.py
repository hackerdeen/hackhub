from threading import Event

import paho.mqtt.client as mqtt

import settings


def unlock(user=None):
    acknowledged = Event()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id="hackhub", protocol=mqtt.MQTTv5)
    client.username_pw_set(settings.MQTT_BROKER_USER, settings.MQTT_BROKER_PW)
    client.tls_set()

    def on_connect(client, userdata, flags, reason_code, properties):
        if not reason_code.is_failure:
            client.subscribe("cmd")

    def on_subscribe(client, userdata, mid, reason_codes, properties):
        if reason_codes and not reason_codes[0].is_failure:
            client.publish("cmd", "open")

    def on_message(client, userdata, message):
        if b"ACK" in message.payload:
            acknowledged.set()

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message

    client.connect(settings.MQTT_BROKER, settings.MQTT_BROKER_PORT)
    client.loop_start()
    try:
        if acknowledged.wait(timeout=4):
            return True, "unlocked"
        return False, "Timeout waiting for lock to ACK command"
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    print(unlock())
