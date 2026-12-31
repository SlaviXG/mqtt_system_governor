import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import paho.mqtt.client as mqtt

from commander import BaseCommander
from governor import Operator
from mqtt_common import decode_command, encode_command
from sut import SUT


def message(topic, payload):
    if isinstance(payload, str):
        payload = payload.encode()
    return SimpleNamespace(topic=topic, payload=payload)


def operator(**overrides):
    options = {
        "broker": "localhost",
        "port": 1883,
        "command_topic": "cmd",
        "response_topic": "out",
        "registration_topic": "reg",
        "ack_topic": "ack",
        "command_loader_topic": "load",
        "registration_timeout": 0,
        "pipelines": {},
        "pipeline_mode": False,
        "realtime_mode": False,
        "jsonify": True,
        "colorlog": False,
        "save_feedback": False,
        "feedback_file": "",
        "receive_commands": True,
    }
    options.update(overrides)
    obj = Operator(**options)
    obj._client = fake_client()
    return obj


def fake_client():
    client = Mock()
    client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    client.is_connected.return_value = True
    return client


def node(jsonify=True, timeout=1):
    obj = SUT(
        "a",
        "localhost",
        1883,
        "cmd",
        "out",
        "reg",
        "ack",
        jsonify,
        False,
        command_timeout=timeout,
        ledger_path=":memory:",
    )
    obj._client = fake_client()
    return obj


class GovernorTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.broadcast_path = temp / "broadcasts.db"
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_entrypoints(self):
        for script in ("commander.py", "governor.py", "sut.py"):
            with self.subTest(script=script):
                result = subprocess.run(
                    [sys.executable, script, "--help"],
                    check=False,
                    timeout=5,
                    capture_output=True,
                    cwd=Path(__file__).resolve().parents[1],
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_repeat_registration(self):
        obj = operator()
        for _ in range(3):
            obj.on_message(obj._client, None, message("reg", "a"))
        self.assertEqual(obj._client_snapshot(), ("a",))
        self.assertEqual(obj._client.publish.call_count, 3)
        obj._client.publish.assert_called_with("ack", "a")

    def test_all_format_combinations(self):
        for loader_json in (True, False):
            for wire_json in (True, False):
                with self.subTest(loader=loader_json, wire=wire_json):
                    obj = operator(
                        jsonify=wire_json,
                        loader_jsonify=loader_json,
                        broadcast_path=self.broadcast_path,
                    )
                    obj._clients.update(["a", "b"])
                    cmd = "echo hello | cat"
                    obj.handle_command_loader(encode_command("ALL", cmd, loader_json))
                    calls = obj._client.publish.call_args_list
                    self.assertCountEqual(
                        [decode_command(c.args[1], wire_json) for c in calls],
                        [("a", cmd), ("b", cmd)],
                    )
                    sut = node(wire_json)
                    for call in calls:
                        sut.on_message(sut._client, None, message(*call.args))
                    self.assertEqual(sut._command_queue.get_nowait()[1], cmd)
                    self.assertTrue(sut._command_queue.empty())

    def test_malformed_then_valid(self):
        for use_json in (True, False):
            obj = operator(loader_jsonify=use_json)
            sut = node(use_json)
            invalid = [
                b"\xff",
                b"",
                b"{}",
                b"[]",
                b"null",
                b"bad",
                b'["a"]',
                b'{"client_id":5,"command":"foo"}',
                b'{"client_id":"a","command":[]}',
                b'{"client_id":"a","command":"\\ud800"}',
                b"[" * 1100,
                b"a| ",
                b"|echo",
            ]
            for payload in invalid:
                obj.on_message(obj._client, None, message("load", payload))
                sut.on_message(sut._client, None, message("cmd", payload))
            obj._client.publish.assert_not_called()
            self.assertTrue(sut._command_queue.empty())
            valid = encode_command("a", "echo 1", use_json)
            obj.on_message(obj._client, None, message("load", valid))
            sut.on_message(sut._client, None, message("cmd", valid))
            self.assertEqual(sut._command_queue.get_nowait()[1], "echo 1")
            self.assertEqual(obj._client.publish.call_count, 1)

    def test_feedback_io_and_encoding_errors(self):
        obj = operator(save_feedback=True)
        with patch.object(obj, "save_feedback_to_file", side_effect=OSError("disk full")):
            obj.on_message(obj._client, None, message("out", "response"))
        obj.on_message(obj._client, None, message("reg", "a"))
        obj._client.publish.assert_called_once_with("ack", "a")
        sender = BaseCommander("localhost", 1883, "load", "out", True)
        for payload in (b"\xff", b"{", b'{"ok":true}'):
            sender.on_message(None, None, message("out", payload))
        self.assertIn("disk full", self.log.getvalue())
        self.assertIn('"ok": true', self.log.getvalue())

    def test_pipeline_does_not_block_callbacks(self):
        obj = operator(pipelines={"p": "one; two;"})
        obj._clients.add("a")
        paused, resume = Event(), Event()

        def delay(_):
            paused.set()
            resume.wait(2)

        with patch("governor.time.sleep", side_effect=delay):
            pipeline = Thread(target=obj.run_pipelines)
            pipeline.start()
            try:
                self.assertTrue(paused.wait(1))
                callback = Thread(
                    target=obj.on_message, args=(obj._client, None, message("reg", "b"))
                )
                callback.start()
                self.assertTrue(obj._first_registration.wait(1))
                callback.join(1)
            finally:
                resume.set()
                pipeline.join(2)
        self.assertFalse(pipeline.is_alive())
        commands = [
            json.loads(c.args[1]) for c in obj._client.publish.call_args_list if c.args[0] == "cmd"
        ]
        self.assertEqual(len({job.pop("command_id") for job in commands}), 2)
        self.assertEqual(commands, [{"client_id": "a", "command": c} for c in ("one", "two")])

    def test_rejected_publish(self):
        sender = BaseCommander("localhost", 1883, "load", "out", True)
        sender._client = fake_client()
        sender._client.publish.return_value.rc = mqtt.MQTT_ERR_NO_CONN
        self.assertFalse(sender.send_command("a", "echo 1"))
        sender._client.publish.side_effect = ValueError("too large")
        self.assertFalse(sender.send_command("a", "echo 2"))
        self.assertNotIn("Queued", self.log.getvalue())

    def test_registration_retry_and_stop_with_no_ack(self):
        sut = node()
        sut.RETRY_SECONDS = 0.03
        sent = Queue()

        def record(*args):
            sent.put(args)
            return SimpleNamespace(rc=0)

        sut._client.publish.side_effect = record
        sut.run()
        try:
            sut.on_connect(sut._client, None, {}, 0)
            for _ in range(2):
                self.assertEqual(sent.get(timeout=1), ("reg", "a"))
            sut.on_message(sut._client, None, message("ack", "b"))
            self.assertFalse(sut._ack_received.is_set())
        finally:
            sut.stop()
        self.assertFalse(sut._registration_thread.is_alive())
        self.assertFalse(sut._worker_thread.is_alive())

    def test_invalid_timeout(self):
        for value in (0, -1, float("nan"), float("inf"), 1e8):
            with self.assertRaises(ValueError):
                node(timeout=value)

    @unittest.skipUnless(os.name == "posix", "POSIX shell")
    def test_timeout_releases_queue_and_kills_children(self):
        sut = node(timeout=0.25)
        responses = Queue()

        def feedback(topic, payload):
            responses.put(json.loads(payload))
            return SimpleNamespace(rc=0)

        sut._client.publish.side_effect = feedback
        sut.run()
        try:
            sut._command_queue.put(("0", "sleep 5 & wait"))
            sut._command_queue.put(("1", "echo next"))
            self.assertIn("timed out", responses.get(timeout=2)["error"])
            self.assertEqual(responses.get(timeout=1)["output"], "next\n")
        finally:
            sut.stop()

    @unittest.skipUnless(os.name == "posix", "POSIX shell")
    def test_stop_interrupts_active_command(self):
        sut = node(timeout=20)
        sut.run()
        sut._command_queue.put(("2", "sleep 5"))
        try:
            deadline = time.monotonic() + 1
            while sut._process is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(sut._process)
        finally:
            start = time.monotonic()
            sut.stop()
        self.assertLess(time.monotonic() - start, 1)
