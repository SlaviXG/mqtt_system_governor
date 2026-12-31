import argparse
import configparser
import json
import os
import signal
import sqlite3
import subprocess
import time
from queue import Queue
from threading import Event, Lock, Thread

import paho.mqtt.client as mqtt

import color_log
from command_ledger import Ledger, storage_path
from mqtt_common import decode_request, publish, request_id, validate_device


class SUT:
    def __init__(self, client_id: str,
                 broker: str,
                 port: int,
                 command_topic: str,
                 response_topic: str,
                 registration_topic: str,
                 ack_topic: str,
                 jsonify: bool,
                 colorlog: bool,
                 *args, command_timeout=300, ledger_path=".mqtt-governor.sqlite3", **kwargs):
        super().__init__(*args, **kwargs)
        validate_device(client_id)
        # Leave room for rounding in the signed 32-bit millisecond poll timeout.
        if not 0 < command_timeout <= 2147483:
            raise ValueError("command_timeout must be in (0, 2147483] seconds")
        self._ledger_path = storage_path(ledger_path)
        self._command_timeout = command_timeout
        self._client_id = client_id
        self._broker = broker
        self._port = port
        self._command_topic = command_topic
        self._response_topic = response_topic
        self._registration_topic = registration_topic
        self._ack_topic = ack_topic
        self._jsonify = jsonify
        self._colorlog = colorlog
        color_log.enable_color_logging(self._colorlog)
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self._client.on_connect = self.on_connect
        self._client.on_message = self.on_message
        self._command_queue = Queue()
        self._stop_event = Event()
        self._ack_received = Event()

        self._registration_due = Event()
        self._admission = Lock()
        self._process_lock = Lock()
        self._interrupted = False
        self._process = None
        self._worker_thread = Thread(target=self._process_commands)
        self._registration_thread = Thread(target=self._send_registration)

    def on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            color_log.log_error(f"Connection failed with code {rc}")
            return
        color_log.log_info(f"Connected successfully to {self._broker}:{self._port}")
        client.subscribe(self._command_topic)
        client.subscribe(self._ack_topic)
        self._ack_received.clear()
        self._registration_due.set()

    def on_message(self, client, userdata, msg):
        try:
            message = msg.payload.decode()
            if msg.topic == self._ack_topic:
                if message == self._client_id:
                    self._ack_received.set()
                return
            if msg.topic != self._command_topic:
                return
            msg_client_id, command, key = decode_request(message, self._jsonify)
        except (ValueError, RecursionError) as exc:
            color_log.log_error(f"Ignoring invalid message on {msg.topic}: {exc}")
            return

        if msg_client_id == self._client_id:
            key = request_id(key)
            with self._admission:
                if self._stop_event.is_set():
                    return
                self._command_queue.put((key, command))
            color_log.log_warning(f"Queued for {self._client_id} [{key}]: {command} "
                                  f"(pending: {self._command_queue.qsize()})")

    RETRY_SECONDS = 5
    REFRESH_SECONDS = 15

    def _send_registration(self):
        # A new operator has no registry even if this MQTT session never dropped.
        delay = None
        while not self._stop_event.is_set():
            self._registration_due.wait(delay)
            self._registration_due.clear()
            if self._stop_event.is_set():
                return
            if not self._client.is_connected():
                delay = None
                continue
            acknowledged = self._ack_received.is_set()
            self._ack_received.clear()
            sent = publish(self._client, self._registration_topic, self._client_id)
            delay = self.REFRESH_SECONDS if sent and acknowledged else self.RETRY_SECONDS

    @staticmethod
    def _kill_process(process):
        try:
            if os.name == "posix":
                # The shell and its children may all hold the output pipes open.
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass

    def _execute(self, command):
        with self._process_lock:
            if self._stop_event.is_set():
                return "", "Stopped", None, "cancelled"
            self._process = process = subprocess.Popen(
                command, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, errors="replace",
                start_new_session=(os.name == "posix"))
        try:
            with process:
                try:
                    output, error = process.communicate(timeout=self._command_timeout)
                    code = process.returncode
                    with self._process_lock:
                        if self._interrupted:
                            return output, "Interrupted by shutdown", None, "cancelled"
                    if code != 0 and not error:
                        error = f"Command exited with status {code}"
                    return output, error, code, "succeeded" if code == 0 else "failed"
                except subprocess.TimeoutExpired:
                    self._kill_process(process)
                    process.wait()
                    return "", f"Command timed out after {self._command_timeout:g} seconds", None, "timed_out"
        finally:
            with self._process_lock:
                self._process = None

    def _result(self, key, command, status, error, *, output="", code=None, start=None):
        return {
            "client_id": self._client_id, "command_id": key, "command": command,
            "start_time": str(start) if start is not None else None,
            "end_time": str(time.time()) if start is not None else None,
            "output": output, "error": error or "None", "exit_code": code, "status": status,
        }

    def _handle_job(self, ledger, key, command):
        action, cached = ledger.reserve(self._client_id, key, command)
        if action == "replay":
            return cached
        if action == "conflict":
            return self._result(key, command, action, "ID already used for another command")
        if action != "start":
            return self._result(key, command, "unknown", "Reserved with no recorded result")
        if self._stop_event.is_set():
            result = self._result(key, command, "cancelled", "Stopped before execution")
            ledger.finish(self._client_id, key, result)
            return result
        color_log.log_info(f"Executing command [{key}]: {command}")
        start = time.time()
        try:
            output, error, code, status = self._execute(command)
        except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
            output, error, code, status = "", f"Failed to execute command: {exc}", None, "failed"
        result = self._result(key, command, status, error, output=output, code=code, start=start)
        ledger.finish(self._client_id, key, result)
        return result

    def _publish_result(self, result):
        if self._jsonify:
            payload = json.dumps(result)
        else:
            payload = (
                "Client: {client_id}\nCommand ID: {command_id}\nCommand: {command}\n"
                "Start Time: {start_time}\nEnd Time: {end_time}\n"
                "Status: {status}\nExit Code: {exit_code}\nOutput: {output}\nError: {error}"
            ).format(**result)
        publish(self._client, self._response_topic, payload)

    def _process_commands(self):
        ledger = None
        try:
            while True:
                item = self._command_queue.get()
                try:
                    if item is None:
                        return
                    key, command = item
                    try:
                        if ledger is None:
                            ledger = Ledger(self._ledger_path)
                        result = self._handle_job(ledger, key, command)
                    except sqlite3.Error as exc:
                        color_log.log_error(f"Command ledger error: {exc}")
                        result = self._result(key, command, "unknown", "Ledger unavailable")
                    self._publish_result(result)
                finally:
                    self._command_queue.task_done()
        finally:
            if ledger is not None:
                ledger.close()

    def run(self):
        color_log.log_info(f"Attempting to connect to broker at {self._broker}:{self._port}")
        self._client.connect_async(self._broker, self._port, 60)
        self._client.loop_start()
        self._worker_thread.start()
        self._registration_thread.start()

    def stop(self):
        with self._admission:
            if self._stop_event.is_set():
                return
            self._stop_event.set()
            self._registration_due.set()
            if self._worker_thread.is_alive():
                self._command_queue.put(None)
        with self._process_lock:
            if self._process is not None and self._process.poll() is None:
                self._interrupted = True
                self._kill_process(self._process)
        for thread in (self._worker_thread, self._registration_thread):
            if thread.is_alive():
                thread.join()
        self._client.disconnect()
        self._client.loop_stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="System Under Test (SUT) for processing commands.")
    parser.add_argument('--config', type=str, default='config.ini', help='Path to the configuration file.')
    args = parser.parse_args()

    config = configparser.ConfigParser()
    config.read(args.config)
    broker = os.getenv('MQTT_BROKER') if os.getenv('MQTT_BROKER') is not None else config['mqtt']['broker']
    port = int(config['mqtt']['port'])
    command_topic = config['mqtt']['command_topic']
    response_topic = config['mqtt']['response_topic']
    registration_topic = config['mqtt']['registration_topic']
    ack_topic = config['mqtt']['ack_topic']
    jsonify = config.getboolean('operator', 'jsonify')
    colorlog = config.getboolean('operator', 'colorlog')
    client_id = os.getenv('CLIENT_ID') or 'client1'  # Default to 'client1' if CLIENT_ID not set
    timeout = config.getfloat('sut', 'command_timeout', fallback=300)
    ledger_path = config.get('sut', 'ledger_path', fallback='.mqtt-governor.sqlite3')
    sut = SUT(client_id, broker, port, command_topic, response_topic, registration_topic,
              ack_topic, jsonify, colorlog, command_timeout=timeout, ledger_path=storage_path(ledger_path, args.config))
    try:
        sut.run()
        sut._stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        sut.stop()
