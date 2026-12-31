"""Opt-in network and workload experiments against the real MQTT roles."""

import json
import math
import os
import sys
import time
import unittest
from collections import Counter
from queue import Queue

from tests.link import Profile, loopback_link
from tests.test_broker import BrokerFixture, EchoOnlySUT


class ObservedNode(EchoOnlySUT):
    job_seconds = 0

    def _execute(self, command):
        if self.job_seconds:
            time.sleep(self.job_seconds)
        result = super()._execute(command)
        self.completed.put(command)
        return result


@unittest.skipUnless(os.getenv("MQTT_NETWORK") == "1", "opt-in network emulation")
class NetworkTests(BrokerFixture):
    def make_node(self, name):
        port = self.port
        if name == "alpha":
            self.link = self.enterContext(loopback_link(port))
            port = self.link.server_address[1]
        node = ObservedNode(name, "127.0.0.1", port, *self.topics[:4], True, False)
        node.completed = Queue()
        return node

    def setUp(self):
        super().setUp()
        self.alpha = self.nodes["alpha"]
        self.sent = {}
        self.sender._client.on_message = lambda c, u, m: self.results.put(
            (time.monotonic(), m.payload)
        )

    def send(self, count):
        self.sent.clear()
        for _ in range(count):
            self.sequence += 1
            cmd = f"echo {self.sequence}"
            self.sent[cmd] = time.monotonic()
            self.assertTrue(self.sender.send_command("all", cmd))

    def verify(self, label, *, alpha_ran=True, alpha_replied=True, timeout=15):
        # Verify completed commands separately from their potentially lost replies.
        expected = Counter(
            (name, cmd)
            for name in self.nodes
            for cmd in self.sent
            if name != "alpha" or alpha_replied
        )
        self.until(lambda: self.results.qsize() >= expected.total(), label, timeout)
        time.sleep(0.1)
        latencies = {name: [] for name in self.nodes}
        actual = Counter()
        while not self.results.empty():
            at, payload = self.results.get_nowait()
            row = json.loads(payload)
            name, cmd = row["client_id"], row["command"]
            self.assertIn(cmd, self.sent)
            self.assertEqual(row["error"], "None")
            self.assertEqual(row["output"], cmd.split()[1] + "\n")
            actual[name, cmd] += 1
            latencies[name].append((at - self.sent[cmd]) * 1000)
        self.assertEqual(actual, expected)
        report = {"phase": label}
        for name, node in self.nodes.items():
            jobs = []
            while not node.completed.empty():
                jobs.append(node.completed.get_nowait())
            self.assertEqual(jobs, list(self.sent) if name != "alpha" or alpha_ran else [])
            samples = sorted(latencies[name])
            report[name] = {"completed": len(jobs), "replies": len(samples)}
            if samples:
                report[name]["p95_ms"] = round(samples[math.ceil(0.95 * len(samples)) - 1], 1)
        print(json.dumps(report), file=sys.stderr, flush=True)
        return latencies

    def test_delay_jitter_and_bandwidth(self):
        for label, profile in [
            ("baseline", Profile()),
            ("delay", Profile(100, 30)),
            ("slow", Profile(100, 30, 4096)),
            ("restored", Profile()),
        ]:
            self.link.profile = profile
            self.send(60)
            times = self.verify(label)
            if profile.delay_ms:
                # The outward and return legs each add at least 70 ms.
                self.assertGreaterEqual(min(times["alpha"]), 139)
            if profile.bytes_per_second:
                self.assertGreater(max(times["alpha"]), 2000)

    def test_missing_command_and_missing_reply(self):
        self.send(3)
        self.verify("before")
        self.link.profile = Profile(pause_replies=True)
        self.send(5)
        self.until(lambda: self.alpha.completed.qsize() == 5, "execution before disconnect")
        self.until(lambda: self.results.qsize() >= 5, "control replies")
        self.disconnect_alpha()
        self.verify("return path cut", alpha_replied=False)
        self.send(5)
        self.verify("offline", alpha_ran=False, alpha_replied=False)
        start = time.monotonic()
        self.link.profile = Profile()
        self.ready()
        print(f"Registration after restore: {time.monotonic() - start:.2f}s", file=sys.stderr)
        self.send(30)
        self.verify("reconnected")

    def disconnect_alpha(self):
        self.link.profile = Profile(offline=True)
        self.until(lambda: not self.alpha._client.is_connected(), "alpha disconnect")
        self.alpha._ack_received.clear()

    def test_slow_worker(self):
        # Model the duration of a benchmark, without changing CPU settings.
        seconds = float(os.getenv("MQTT_JOB_SECONDS", "0.2"))
        rounds = int(os.getenv("MQTT_WORKLOAD_ROUNDS", "1"))
        self.assertTrue(math.isfinite(seconds) and seconds >= 0.2)
        self.assertGreater(rounds, 0)
        self.link.profile = Profile(100, 30, 4096)
        self.alpha.job_seconds = seconds
        for index in range(rounds):
            self.send(13)
            self.until(lambda: self.alpha._command_queue.qsize() >= 5, "backlog")
            self.assertTrue(self.alpha._client.is_connected())
            times = self.verify(f"serial workload {index + 1}", timeout=13 * seconds + 15)
            self.assertGreaterEqual(max(times["alpha"]), 13000 * seconds)
        self.alpha.job_seconds = 0
        self.send(3)
        self.verify("queue drained")

    def test_retry_after_lost_reply(self):
        self.link.profile = Profile(pause_replies=True)
        self.assertTrue(self.sender.send_command("alpha", "echo 47"))
        key = self.sender.last_command_id
        self.until(lambda: self.alpha.completed.qsize() == 1, "original job")
        self.disconnect_alpha()
        self.assertTrue(self.results.empty())
        self.link.profile = Profile()
        self.ready()
        self.assertTrue(self.sender.send_command("alpha", "echo 47", command_id=key))
        _, raw = self.results.get(timeout=5)
        row = json.loads(raw)
        self.assertEqual((row["command_id"], row["output"]), (key, "47\n"))
        self.assertEqual(self.alpha.completed.qsize(), 1)
        self.assertTrue(self.sender.send_command("alpha", "echo 47"))
        _, raw = self.results.get(timeout=5)
        self.assertNotEqual(json.loads(raw)["command_id"], key)
        self.assertEqual(self.alpha.completed.qsize(), 2)
