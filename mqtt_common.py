"""Shared wire format and local publish status for the three MQTT roles."""

import json
import re
from uuid import uuid4

import paho.mqtt.client as mqtt
from paho.mqtt import MQTTException

import color_log


def request_id(key=None):
    if key is None:
        return uuid4().hex
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", key):
        raise ValueError("invalid command_id")
    return key


def validate_device(name):
    if (not isinstance(name, str) or not name or name != name.strip()
            or name.lower() in {"all", ":retry"} or "|" in name or "\0" in name):
        raise ValueError("invalid or reserved device ID")
    name.encode("utf-8")


def validate_request(client_id, command):
    if not isinstance(client_id, str) or client_id.lower() != "all":
        validate_device(client_id)
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        raise ValueError("expected a nonempty command")
    command.encode("utf-8")


def encode_command(client_id, command, jsonify, command_id=None):
    validate_request(client_id, command)
    data = {"client_id": client_id, "command": command}
    if command_id is not None:
        data["command_id"] = request_id(command_id)
    if jsonify:
        return json.dumps(data)
    # An empty first field distinguishes the extended format from client|command.
    prefix = f"|{command_id}|" if command_id is not None else ""
    return f"{prefix}{client_id}|{command}"


def decode_request(payload, jsonify):
    key = None
    if jsonify:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        client_id, command = data.get("client_id"), data.get("command")
        if "command_id" in data:
            if data["command_id"] is None:
                raise ValueError("null command_id")
            key = request_id(data["command_id"])
    else:
        if payload.startswith("|"):
            _, key, payload = payload.split("|", 2)
            request_id(key)
        client_id, command = payload.split("|", 1)
    validate_request(client_id, command)
    return client_id, command, key


def decode_command(payload, jsonify):
    return decode_request(payload, jsonify)[:2]


def publish(client, topic, payload):
    """Report immediate rejection. QoS 0 acceptance does not confirm delivery."""
    try:
        info = client.publish(topic, payload)
    except (ValueError, OSError, MQTTException) as exc:
        color_log.log_error(f"Publish failed on {topic}: {exc}")
        return False
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        color_log.log_error(f"Publish failed on {topic}: {mqtt.error_string(info.rc)}")
        return False
    return True
