"""Shared wire format and local publish status for the three MQTT roles."""

import json

import paho.mqtt.client as mqtt

import color_log


def encode_command(client_id, command, jsonify):
    if jsonify:
        return json.dumps({"client_id": client_id, "command": command})
    return f"{client_id}|{command}"


def decode_command(payload, jsonify):
    if jsonify:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        client_id, command = data.get("client_id"), data.get("command")
    else:
        client_id, command = payload.split("|", 1)
    if not all(isinstance(field, str) and field.strip() and "\0" not in field
               for field in (client_id, command)):
        raise ValueError("expected a nonempty client ID and command")
    # JSON escapes can decode into unpaired surrogates that break logging or execution.
    client_id.encode("utf-8")
    command.encode("utf-8")
    return client_id, command


def publish(client, topic, payload):
    """Report immediate rejection. QoS 0 acceptance does not confirm delivery."""
    try:
        info = client.publish(topic, payload)
    except (ValueError, OSError) as exc:
        color_log.log_error(f"Publish failed on {topic}: {exc}")
        return False
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        color_log.log_error(f"Publish failed on {topic}: {mqtt.error_string(info.rc)}")
        return False
    return True
