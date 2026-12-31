"""Loopback TCP relay for one MQTT client. No system network configuration."""

import random
import select
import socket
import socketserver
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    delay_ms: float = 0
    jitter_ms: float = 0
    bytes_per_second: int = 0
    pause_replies: bool = False
    offline: bool = False


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        if self.server.profile.offline:
            return
        try:
            with socket.create_connection(
                ("127.0.0.1", self.server.broker_port), timeout=3
            ) as broker:
                self.request.settimeout(3)
                self.forward(broker)
        except (ConnectionError, TimeoutError):
            return

    def forward(self, broker):
        # Independent full-duplex schedules. Jitter must never reorder TCP bytes.
        peer = {broker: self.request, self.request: broker}
        queues = {sock: deque() for sock in peer}
        free_at = dict.fromkeys(peer, 0.0)
        rng = random.Random(2718)
        while not self.server.profile.offline:
            now = time.monotonic()
            profile = self.server.profile
            wait = 0.01
            for source, pending in queues.items():
                if source is self.request and profile.pause_replies:
                    continue
                while pending and pending[0][0] <= now:
                    peer[source].sendall(pending.popleft()[1])
                if pending:
                    wait = min(wait, pending[0][0] - now)
            # Apply TCP backpressure rather than accumulating unlimited traffic.
            readable = [sock for sock in peer if len(queues[sock]) < 128]
            for source in select.select(readable, [], [], wait)[0]:
                chunk = source.recv(1024)
                if not chunk:
                    return
                p = self.server.profile
                cost = len(chunk) / p.bytes_per_second if p.bytes_per_second else 0
                free_at[source] = max(free_at[source], time.monotonic()) + cost
                delay = max(0, p.delay_ms + rng.uniform(-p.jitter_ms, p.jitter_ms))
                queues[source].append((free_at[source] + delay / 1000, chunk))


@contextmanager
def loopback_link(broker_port):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Relay) as link:
        link.broker_port = broker_port
        link.profile = Profile()
        thread = threading.Thread(target=link.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield link
        finally:
            link.profile = Profile(offline=True)
            link.shutdown()
            thread.join()
