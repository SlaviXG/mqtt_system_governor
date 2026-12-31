import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from queue import Queue
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from paho.mqtt import MQTTException

from command_ledger import Ledger, storage_path
from commander import init_commander
from mqtt_common import decode_request, encode_command, validate_device
from tests.test_governor import message, node, operator


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "test.sqlite3"
        self.replies = Queue()

    def start(self, jsonify=True):
        worker = node(jsonify=jsonify)
        worker._ledger_path = self.path

        def record(topic, payload):
            self.replies.put(json.loads(payload) if jsonify else payload)
            return SimpleNamespace(rc=0)

        worker._client.publish.side_effect = record
        worker.run()
        self.addCleanup(worker.stop)
        return worker

    def dispatch(self, worker, key, cmd):
        payload = encode_command("a", cmd, worker._jsonify, key)
        worker.on_message(worker._client, None, message("cmd", payload))
        return self.replies.get(timeout=4)

    def test_silent_exit_and_stderr(self):
        worker = self.start()
        for key, cmd, status, code in [
            ("ok", "exit 0", "succeeded", 0),
            ("bad", "exit 7", "failed", 7),
            ("warn", "echo warning >&2", "succeeded", 0),
        ]:
            row = self.dispatch(worker, key, cmd)
            self.assertEqual((row["status"], row["exit_code"]), (status, code))
            if code:
                self.assertNotEqual(row["error"], "None")

    def test_retry_across_restart_and_conflict(self):
        worker = self.start()
        first = self.dispatch(worker, "one", "echo 1")
        worker.stop()
        other = self.start()
        self.assertEqual(self.dispatch(other, "one", "echo 1"), first)
        self.assertEqual(self.dispatch(other, "one", "echo 2")["status"], "conflict")
        self.assertEqual(self.dispatch(other, "two", "echo 1")["status"], "succeeded")

    def test_lost_completion_is_unknown(self):
        ledger = Ledger(self.path)
        self.assertEqual(ledger.reserve("a", "lost", "echo 5")[0], "start")
        ledger.close()
        result = self.dispatch(self.start(), "lost", "echo 5")
        self.assertEqual(result["status"], "unknown")
        self.assertIsNone(result["exit_code"])

    def test_plain_result(self):
        worker = self.start(False)
        first = self.dispatch(worker, "plain", "exit 7")
        self.assertIn("Exit Code: 7", first)
        self.assertIn("Status: failed", first)
        self.assertEqual(self.dispatch(worker, "plain", "exit 7"), first)

    def test_damaged_or_mismatched_row_cannot_run_again(self):
        worker = self.start()
        row = self.dispatch(worker, "k", "echo 1")
        with patch.object(worker, "_execute", wraps=worker._execute) as execute:
            for raw in (
                "{",
                "null",
                json.dumps(dict(row, client_id="b")),
                json.dumps(dict(row, command_id="other")),
                json.dumps(dict(row, exit_code=5)),
            ):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE commands SET result=? WHERE id='k'", (raw,))
                reply = self.dispatch(worker, "k", "echo 1")
                self.assertEqual(reply["status"], "unknown")
            execute.assert_not_called()
            self.assertEqual(self.dispatch(worker, "next", "echo 2")["output"], "2\n")

    def test_concurrent_claims(self):
        Ledger(self.path).close()
        gate = Barrier(12)

        def contender(_):
            with closing(Ledger(self.path)) as ledger:
                gate.wait(timeout=10)
                return [ledger.reserve("same", str(i), "echo 1")[0] for i in range(25)]

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(contender, range(12)))
        for outcomes in zip(*results, strict=True):
            self.assertCountEqual(outcomes, ["start"] + ["unknown"] * 11)

    def test_crash_after_commit(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                ("import os,sys; from command_ledger import Ledger; "
                "assert Ledger(sys.argv[1]).reserve('a','aborted','echo 1')[0]=='start'; os._exit(9)"),
                str(self.path.resolve()),
            ],
            cwd=Path(__file__).resolve().parents[1],
            check=False,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 9)
        self.assertEqual(self.dispatch(self.start(), "aborted", "echo 1")["status"], "unknown")

    def test_storage_paths(self):
        self.assertEqual(storage_path("log.db", self.path), str(self.path.parent / "log.db"))
        for path in ("", "  "):
            with self.assertRaises(ValueError):
                storage_path(path)
        worker = self.start()
        worker._ledger_path = self.path / "missing" / "file"
        with patch.object(worker, "_execute") as execute:
            self.assertEqual(self.dispatch(worker, "bad", "echo 2")["status"], "unknown")
            execute.assert_not_called()

    def test_cancellation_and_stop_twice(self):
        worker = self.start()
        worker._command_timeout = 10
        worker._command_queue.put(("busy", "sleep 5"))
        deadline = time.monotonic() + 3
        while worker._process is None and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertIsNotNone(worker._process)
        for i in range(3):
            worker._command_queue.put((str(i), "echo 2"))
        worker.stop()
        worker.stop()
        self.assertEqual(worker._command_queue.unfinished_tasks, 0)
        for key in ("busy", "0", "1", "2"):
            row = self.replies.get(timeout=1)
            self.assertEqual((row["command_id"], row["status"]), (key, "cancelled"))
        again = self.start()
        self.assertEqual(self.dispatch(again, "2", "echo 2")["status"], "cancelled")

    def test_callback_interrupted_by_shutdown(self):
        worker = self.start()
        entered, release = Event(), Event()

        def delayed_id(key):
            entered.set()
            release.wait(5)
            return key

        msg = message("cmd", encode_command("a", "echo 1", True, "race"))
        with patch("sut.request_id", side_effect=delayed_id):
            thread = Thread(target=worker.on_message, args=(worker._client, None, msg))
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                worker.stop()
            finally:
                release.set()
                thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(worker._command_queue.unfinished_tasks, 0)

    def test_replay_after_publish_failure_and_broken_stdout(self):
        worker = self.start()
        record = worker._client.publish.side_effect
        failed = Event()

        def fail_once(topic, payload):
            if not failed.is_set():
                failed.set()
                raise MQTTException("publish unavailable")
            return record(topic, payload)

        worker._client.publish.side_effect = fail_once
        with (
            patch("builtins.print", side_effect=BrokenPipeError()),
            patch.object(worker, "_execute", wraps=worker._execute) as execute,
        ):
            worker._command_queue.put(("a1", "echo 3"))
            self.assertTrue(failed.wait(3))
            self.assertEqual(self.dispatch(worker, "a1", "echo 3")["output"], "3\n")
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(self.dispatch(worker, "a2", "echo 4")["output"], "4\n")

    def test_broadcast_cohort_survives_operator_restart(self):
        for loader in (True, False):
            for wire in (True, False):
                key = f"cohort-{loader}-{wire}"
                for clients in (["a"], ["a", "b"]):
                    op = operator(loader_jsonify=loader, jsonify=wire, broadcast_path=self.path)
                    op._clients.update(clients)
                    op.handle_command_loader(encode_command("all", "echo 1", loader, key))
                    op._client.publish.assert_called_once()
                    self.assertEqual(
                        decode_request(op._client.publish.call_args.args[1], wire),
                        ("a", "echo 1", key),
                    )
                    op.handle_command_loader(encode_command("all", "echo 2", loader, key))
                    op._client.publish.assert_called_once()

    def test_device_names_and_mixed_feedback(self):
        op = operator()
        for invalid in ("All", ":retry", "a|b", " ", " a"):
            with self.assertRaises(ValueError):
                validate_device(invalid)
            op.on_message(op._client, None, message("reg", invalid))
        self.assertFalse(op._client_snapshot())
        self.path.write_text(
            "[mqtt]\nbroker=localhost\nport=1883\ncommand_loader_topic=load\n"
            "response_topic=resp\n[commander]\njsonify=True\n[operator]\njsonify=False\n"
        )
        sender = init_commander(self.path)
        with patch("color_log.write") as log:
            sender.on_message(None, None, message("resp", "Status: succeeded"))
            log.assert_called_once_with("Received feedback:\nStatus: succeeded")
