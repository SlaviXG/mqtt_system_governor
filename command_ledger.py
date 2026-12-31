"""One durable reservation per (device, command ID), before starting a job."""

import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from mqtt_common import validate_device


def storage_path(path, config_file=None):
    if not str(path).strip() or path is None:
        raise ValueError("ledger path must not be blank")
    if str(path) == ":memory:":
        return ":memory:"
    base = Path(config_file).resolve().parent if config_file else Path.cwd()
    return str(base / path)


def _connect(path, timeout):
    # Files contain command text and sometimes output. Restrict new databases.
    if path != ":memory:":
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        except OSError as exc:
            raise sqlite3.OperationalError("cannot create ledger") from exc
    return sqlite3.connect(path, timeout=timeout)


def broadcast_targets(path, key, command, clients):
    """Freeze the first recipient set even when a broadcast is retried after restart."""
    with closing(_connect(path, timeout=0.25)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS broadcasts (
            id TEXT PRIMARY KEY, command TEXT NOT NULL, targets TEXT NOT NULL)""")
        db.execute(
            "INSERT INTO broadcasts VALUES(?,?,?) ON CONFLICT(id) DO NOTHING",
            (key, command, json.dumps(clients)),
        )
        original, encoded = db.execute(
            "SELECT command, targets FROM broadcasts WHERE id=?", (key,)
        ).fetchone()
        if command != original:
            raise ValueError("broadcast ID already used for another command")
        targets = json.loads(encoded)
        if not isinstance(targets, list):
            raise TypeError("invalid broadcast ledger")
        for target in targets:
            validate_device(target)
        if len(set(targets)) != len(targets):
            raise ValueError("duplicate broadcast target")
        return targets


def read_result(raw, device, key, command):
    try:
        row = json.loads(raw)
        if not isinstance(row, dict) or (row["client_id"], row["command_id"], row["command"]) != (
            device,
            key,
            command,
        ):
            raise ValueError("wrong request")
        for field in ("output", "error"):
            if not isinstance(row[field], str):
                raise TypeError("invalid text")
            row[field].encode("utf-8")
        for field in ("start_time", "end_time"):
            if row[field] is None and row["status"] == "cancelled":
                continue
            if not isinstance(row[field], str) or not math.isfinite(float(row[field])):
                raise ValueError("invalid timestamp")
        code = row["exit_code"]
        if code is not None and type(code) is not int:
            raise ValueError("invalid exit code")
        status = row["status"]
        if not (
            (status == "succeeded" and code == 0)
            or (status == "failed" and code != 0)
            or (status in ("cancelled", "timed_out") and code is None)
        ):
            raise ValueError("invalid outcome")
        return row
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise sqlite3.DataError("invalid stored outcome") from exc


class Ledger:
    def __init__(self, path):
        self.db = _connect(storage_path(path), timeout=2)
        try:
            self._initialize()
        except sqlite3.Error:
            self.db.close()
            raise

    def _initialize(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS commands (
            device TEXT NOT NULL, id TEXT NOT NULL, command TEXT NOT NULL, result TEXT,
            PRIMARY KEY (device, id))""")

    def reserve(self, device, key, command):
        # Only a committed, newly inserted row authorizes a start. A crash
        # leaves the reservation in place even if the job never actually ran.
        with self.db:
            inserted = self.db.execute(
                "INSERT INTO commands(device,id,command) VALUES (?,?,?) "
                "ON CONFLICT(device,id) DO NOTHING",
                (device, key, command),
            ).rowcount
            if inserted == 1:
                return "start", None
            original, result = self.db.execute(
                "SELECT command,result FROM commands WHERE device=? AND id=?", (device, key)
            ).fetchone()
            if original != command:
                return "conflict", None
            if result is None:
                return "unknown", None
            return "replay", read_result(result, device, key, command)

    def finish(self, device, key, result):
        with self.db:
            updated = self.db.execute(
                "UPDATE commands SET result=? WHERE device=? AND id=? AND result IS NULL",
                (json.dumps(result), device, key),
            ).rowcount
            if updated != 1:
                raise sqlite3.IntegrityError("Missing or completed reservation")

    def close(self):
        self.db.close()
