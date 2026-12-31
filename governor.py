import argparse
import configparser
import os
import sqlite3
import time
from threading import Event, Lock

import paho.mqtt.client as mqtt

import color_log
from command_ledger import broadcast_targets, storage_path
from mqtt_common import (
    decode_request,
    encode_command,
    publish,
    request_id,
    validate_device,
)


class Operator:
    def __init__(self,
                 broker: str,
                 port: int,
                 command_topic: str,
                 response_topic: str,
                 registration_topic: str,
                 ack_topic: str,
                 command_loader_topic: str,
                 registration_timeout: int,
                 pipelines: dict,
                 pipeline_mode: bool,
                 realtime_mode: bool,
                 jsonify: bool,
                 colorlog: bool,
                 save_feedback: bool,
                 feedback_file: str,
                 receive_commands: bool,
                 *args, loader_jsonify=True, broadcast_path=".mqtt-broadcasts.sqlite3", **kwargs):
        super().__init__(*args, **kwargs)
        self._broker = broker
        self._port = port
        self._command_topic = command_topic
        self._response_topic = response_topic
        self._registration_topic = registration_topic
        self._ack_topic = ack_topic
        self._command_loader_topic = command_loader_topic
        self._registration_timeout = registration_timeout
        self._pipelines = pipelines
        self._pipeline_mode = pipeline_mode
        self._realtime_mode = realtime_mode
        self._jsonify = jsonify
        self._colorlog = colorlog
        self._save_feedback = save_feedback
        self._feedback_file = feedback_file
        self._receive_commands = receive_commands
        color_log.enable_color_logging(self._colorlog)
        self._clients = set()
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self._client.on_connect = self.on_connect
        self._client.on_message = self.on_message
        self._lock = Lock()
        self._first_registration = Event()
        self._loader_jsonify = loader_jsonify
        self._broadcast_path = storage_path(broadcast_path)
        if self._broadcast_path == ":memory:":
            raise ValueError("broadcast_path requires a persistent file")

    def on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            color_log.log_error(f"Connection failed with code {rc}")
            return
        color_log.log_info(f"Connected with result code {rc}")
        self._client.subscribe(self._registration_topic)
        self._client.subscribe(self._response_topic)
        if self._receive_commands:
            self._client.subscribe(self._command_loader_topic)

    def on_message(self, client, userdata, msg):
        topic = msg.topic
        try:
            payload = msg.payload.decode()
        except UnicodeDecodeError as exc:
            color_log.log_error(f"Ignoring invalid UTF-8 on {topic}: {exc}")
            return

        if topic == self._registration_topic:
            try:
                validate_device(payload)
            except ValueError as exc:
                color_log.log_error(f"Ignoring registration: {exc}")
                return
            with self._lock:
                new = payload not in self._clients
                self._clients.add(payload)
            self._first_registration.set()
            if new:
                color_log.log_info(f"Registered client: {payload}")
            # A lost ACK or a restarted client must be able to retry.
            publish(client, self._ack_topic, payload)
        elif topic == self._response_topic:
            color_log.log_info(f"Received feedback:\n{payload}")
            if self._save_feedback:
                try:
                    self.save_feedback_to_file(payload)
                except (OSError, UnicodeError) as exc:
                    color_log.log_error(f"Cannot save feedback: {exc}")
        elif topic == self._command_loader_topic and self._receive_commands:
            self.handle_command_loader(payload)

    def handle_command_loader(self, payload):
        try:
            client_id, command, key = decode_request(payload, self._loader_jsonify)
        except (ValueError, RecursionError) as exc:
            color_log.log_error(f"Ignoring invalid command: {exc}")
            return
        if client_id.lower() == 'all':
            self.send_command_to_all_clients(command, key)
        else:
            self.send_command_to_client(client_id, command, key)

    def _client_snapshot(self):
        with self._lock:
            return tuple(self._clients)

    def send_command_to_all_clients(self, command, command_id=None):
        key = request_id(command_id)
        try:
            clients = broadcast_targets(self._broadcast_path, key, command, self._client_snapshot())
        except (sqlite3.Error, ValueError, TypeError, RecursionError) as exc:
            color_log.log_error(f"Broadcast skipped: {exc}")
            return
        if not clients:
            color_log.log_warning("No registered clients, command skipped")
        for client_id in clients:
            self.send_command_to_client(client_id, command, key)

    def send_command_to_client(self, client_id, command, command_id=None):
        key = request_id(command_id)
        try:
            message = encode_command(client_id, command, self._jsonify, key)
        except ValueError as exc:
            color_log.log_error(f"Cannot encode command: {exc}")
            return
        if publish(self._client, self._command_topic, message):
            color_log.log_warning(f"Queued command for {client_id} [{key}]: {command}")

    def save_feedback_to_file(self, feedback: str):
        with open(self._feedback_file, 'a', encoding='utf-8') as f:
            f.write(feedback + '\n')

    def run(self):
        self._client.connect(self._broker, self._port, keepalive=60)
        self._client.loop_start()
        try:
            color_log.log_info("Waiting for clients to register...")
            self._first_registration.wait()
            time.sleep(self._registration_timeout)
            color_log.log_info(f"Registered clients: {', '.join(self._client_snapshot())}")

            if self._pipeline_mode:
                self.run_pipelines()
            if self._realtime_mode:
                self.run_realtime_mode()
            input("Press Enter to exit...\n")
        finally:
            self._client.disconnect()
            self._client.loop_stop()

    def run_pipelines(self):
        color_log.log_info("Running pipelines...")
        # Keep the initial cohort. Never sleep while holding the callback lock.
        clients = self._client_snapshot()
        for pipeline in self._pipelines.values():
            for client_id in clients:
                for command in pipeline.split(';'):
                    if command.strip():
                        self.send_command_to_client(client_id, command.strip())
                        time.sleep(1)

    def run_realtime_mode(self):
        color_log.log_info("Entering real-time command mode...")
        while True:
            command = input("Enter command to send to all clients (or 'exit' to quit): \n").strip()
            if command.lower() == 'exit':
                break
            if command:
                self.send_command_to_all_clients(command)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Operator for managing commands and clients.")
    parser.add_argument('--config', type=str, default='config.ini', help='Path to the configuration file.')
    args = parser.parse_args()

    config = configparser.ConfigParser()
    config.read(args.config)
    broker = os.getenv('MQTT_BROKER') or config['mqtt']['broker']
    port = int(config['mqtt']['port'])
    command_topic = config['mqtt']['command_topic']
    response_topic = config['mqtt']['response_topic']
    registration_topic = config['mqtt']['registration_topic']
    ack_topic = config['mqtt']['ack_topic']
    command_loader_topic = config['mqtt']['command_loader_topic']
    registration_timeout = int(config['operator']['registration_timeout'])
    pipeline_mode = config.getboolean('operator', 'enable_pipeline_mode')
    realtime_mode = config.getboolean('operator', 'enable_realtime_mode')
    jsonify = config.getboolean('operator', 'jsonify')
    colorlog = config.getboolean('operator', 'colorlog')
    save_feedback = config.getboolean('operator', 'save_feedback')
    feedback_file = config['operator']['feedback_file']
    receive_commands = config.getboolean('operator', 'receive_commands')
    pipelines = {k: v for k, v in config['operator'].items() if k.startswith('pipeline')}
    broadcast_path = config.get("operator", "broadcast_path", fallback=".mqtt-broadcasts.sqlite3")
    operator = Operator(broker,
                        port,
                        command_topic,
                        response_topic,
                        registration_topic,
                        ack_topic,
                        command_loader_topic,
                        registration_timeout,
                        pipelines,
                        pipeline_mode,
                        realtime_mode,
                        jsonify,
                        colorlog,
                        save_feedback,
                        feedback_file,
                        receive_commands,
                        broadcast_path=storage_path(broadcast_path, args.config),
                        loader_jsonify=config.getboolean('commander', 'jsonify', fallback=True))
    operator.run()
