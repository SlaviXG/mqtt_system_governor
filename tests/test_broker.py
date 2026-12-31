"""Loopback integration tests. Set MQTT_SOAK=1 to cross two keepalive intervals."""

import asyncio
import contextlib
import io
import json
import multiprocessing
import os
import re
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from queue import Queue
from uuid import uuid4

from commander import BaseCommander
from governor import Operator
from sut import SUT


def broker_process(pipe, port):
    from amqtt.broker import Broker

    async def run():
        broker = Broker(
            {
                "listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{port}"}},
                "plugins": {
                    "amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}
                },
            }
        )
        await broker.start()
        server = broker._servers["default"].instance
        pipe.send(server.sockets[0].getsockname()[1])
        await asyncio.Event().wait()

    asyncio.run(run())


class EchoOnlySUT(SUT):
    def _execute(self, command):
        # Only run numbered test probes, even if another local client publishes.
        if not re.fullmatch(r"echo [0-9]+", command):
            return "", "Unexpected command", None, "failed"
        return super()._execute(command)


class BrokerFixture(unittest.TestCase):
    def start_broker(self, port=0):
        reader, writer = multiprocessing.Pipe(duplex=False)
        process = multiprocessing.get_context("spawn").Process(
            target=broker_process, args=(writer, port)
        )
        process.start()
        writer.close()
        self.broker = process
        self.addCleanup(self.kill_broker, process)
        with reader:
            self.assertTrue(reader.poll(10), "broker startup timeout")
            self.port = reader.recv()

    @staticmethod
    def kill_broker(process):
        if process.is_alive():
            process.terminate()
        process.join(5)

    def until(self, condition, description, timeout=10):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {description}: {self.log.getvalue()[-800:]}")
            time.sleep(0.02)

    def start_operator(self):
        self.op = Operator(
            "127.0.0.1",
            self.port,
            *self.topics,
            0,
            {},
            False,
            False,
            True,
            False,
            False,
            "",
            True,
            broadcast_path=self.workdir / "broadcasts.sqlite3",
        )
        client = self.op._client
        client.connect("127.0.0.1", self.port)
        client.loop_start()
        self.addCleanup(self.close_operator, client)
        self.until(client.is_connected, "operator connection")

    @staticmethod
    def close_operator(client):
        client.disconnect()
        client.loop_stop()

    def setUp(self):
        self.workdir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.log))
        self.start_broker()
        prefix = uuid4().hex
        self.topics = [prefix + "/" + t for t in ("cmd", "response", "reg", "ack", "load")]
        self.start_operator()
        self.results = Queue()
        self.sender = BaseCommander("127.0.0.1", self.port, self.topics[4], self.topics[1], True)
        self.sender._client.on_message = lambda c, u, m: self.results.put(m.payload)
        self.sender.connect()
        self.addCleanup(self.sender.disconnect)
        self.until(self.sender._client.is_connected, "commander connection")
        self.nodes = {}
        for name in ("alpha", "beta"):
            node = self.make_node(name)
            node._ledger_path = self.workdir / f"{name}.sqlite3"
            self.nodes[name] = node
            node.run()
            self.addCleanup(node.stop)
        self.ready()
        self.sequence = 0

    def make_node(self, name):
        return EchoOnlySUT(name, "127.0.0.1", self.port, *self.topics[:4], True, False)

    def ready(self):
        self.until(
            lambda: (
                set(self.op._client_snapshot()) == set(self.nodes)
                and all(n._ack_received.is_set() for n in self.nodes.values())
                and self.sender._client.is_connected()
            ),
            "all clients registered",
            21,
        )


class BrokerTests(BrokerFixture):
    def batch(self, count, pause=0):
        expected = Counter()
        for _ in range(count):
            self.sequence += 1
            target = ("all", "alpha", "beta")[self.sequence % 3]
            command = f"echo {self.sequence}"
            self.assertTrue(self.sender.send_command(target, command))
            for name in self.nodes:
                if target in ("all", name):
                    expected[name, command, f"{self.sequence}\n", "None"] += 1
            if pause:
                time.sleep(pause)
        self.until(lambda: self.results.qsize() >= expected.total(), "feedback", 30)
        actual = Counter()
        while not self.results.empty():
            row = json.loads(self.results.get_nowait())
            actual[row["client_id"], row["command"], row["output"], row["error"]] += 1
        self.assertEqual(actual, expected)

    def test_operator_restart_and_bad_input(self):
        self.check_operator_restart()

    def check_operator_restart(self):
        self.batch(3)
        self.close_operator(self.op._client)
        self.start_operator()
        self.ready()
        for topic in (self.topics[0], self.topics[4]):
            for bad in (b"\xff", b"{}", b"[]", b'{"client_id":3,"command":"echo 0"}'):
                self.sender._client.publish(topic, bad)
        self.batch(30)

    def test_broker_outage(self):
        self.check_broker_outage()

    def check_broker_outage(self):
        self.batch(3)
        self.kill_broker(self.broker)
        clients = [self.sender._client, self.op._client] + [n._client for n in self.nodes.values()]
        self.until(lambda: not any(c.is_connected() for c in clients), "disconnect")
        self.assertFalse(self.sender.send_command("all", "echo 0"))
        for node in self.nodes.values():
            node._ack_received.clear()
        self.start_broker(self.port)
        self.ready()
        self.batch(30)

    @unittest.skipUnless(os.getenv("MQTT_SOAK") == "1", "opt-in soak")
    def test_sustained_and_idle(self):
        self.batch(900)
        self.batch(660, pause=0.1)
        time.sleep(65)
        self.batch(90)
        time.sleep(0.5)
        self.assertTrue(self.results.empty(), "late duplicates")
        self.assertTrue(all(n._command_queue.empty() for n in self.nodes.values()))

    @unittest.skipUnless(os.getenv("MQTT_STRESS") == "1", "opt-in repeated restarts")
    def test_repeated_recovery(self):
        for cycle in range(4):
            with self.subTest(cycle=cycle):
                self.check_broker_outage()
                self.check_operator_restart()

    @unittest.skipUnless(os.getenv("MQTT_STRESS") == "1", "opt-in bursts")
    def test_repeated_bursts(self):
        for _ in range(10):
            self.batch(600)
        time.sleep(0.5)
        self.assertTrue(self.results.empty(), "late duplicates")
