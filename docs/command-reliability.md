# Retrying an MQTT command after a missing reply

A worker may have completed a command even if the commander saw no reply.
**Reuse the original ID to retry the same job.** Typing the same command
again without its ID deliberately schedules a new job.

## Retry a request

Upgrade [all three roles](usage.md#upgrading) together. In `commander.py`,
enter `:retry` at the client ID prompt to resend the last request in this
session. The commander reuses its target, exact command text and ID.
For automation, save the ID with the target and command before sending.

```python
from uuid import uuid4

# With a connected BaseCommander named sender
key = uuid4().hex
sender.send_command("alpha", "echo 47", command_id=key)
# If the reply goes missing and the job is still wanted
sender.send_command("alpha", "echo 47", command_id=key)
```

Without an explicit ID, `send_command` generates one and exposes it as
`last_command_id`. Its Boolean return value reports local publish acceptance.
QoS 0 can lose a command or its reply. Retrying sends a real command, so a
worker that missed the original may start it for the first time. To investigate
without starting anything, check the device directly.

For `all`, the operator saves its registered devices when it first handles
the ID. A retry uses that list even after an operator restart. An empty list
stays empty. Devices that joined later require a new request. If the first
publish never reached the operator, the first delivered attempt sets the list.

## Read a result

Match replies by `client_id` and `command_id`. Duplicate replies are possible.
A replay returns the stored timestamps and output. The shell's exit status
determines success even if stderr contains text.

| Status | Meaning and next step |
| --- | --- |
| `succeeded` | The shell exited with code 0. |
| `failed` | Check the nonzero exit code or the error if the process could not be started. |
| `timed_out` | The worker stopped waiting at the time limit. Check for partial effects. |
| `cancelled` | Shutdown stopped the job or cancelled it in the queue. Check for partial effects. |
| `unknown` | No reliable result is available. Check the device and ledger before issuing a fresh ID. |
| `conflict` | The worker already has a different command for this ID. Check the caller's saved request. |

Reusing a broadcast ID for changed text stops at the operator with a log
message. Each direct worker checks its own IDs. Changing the target can run
the job on a different device. Use a unique ID per logical request.

JSON requests carry `client_id`, `command` and `command_id`. The extended
plain format is `|ID|device|command`. IDs are 1–128 ASCII letters, digits,
periods, underscores or hyphens. Legacy JSON without an ID and plain
`device|command` still work. Each ID-less submission counts as a new job.

## Storage and recovery

The operator stores broadcast recipients in `[operator] broadcast_path`.
Each worker stores commands and results in `[sut] ledger_path`. Relative
paths in the CLI resolve beside the config file. Use a writable directory
on persistent local storage. Keep device names and database paths stable.
The worker uses SQLite WAL with full synchronization. Preserve associated
SQLite files and use a consistent backup. Restoring an older snapshot,
deleting history or switching databases can let old jobs run again.
The worker's `:memory:` setting is for isolated tests only.

These files can contain sensitive commands and output even with
`save_feedback=False`. New database files use owner-only permissions on
POSIX. Protect existing files, backups and directories. History has no
automatic expiry. Monitor disk usage and plan retention around the lifetime
of outstanding requests. Durable writes also add [latency](testing.md#sample-measurements).

The worker commits a reservation **before** trying to start a process. It
saves the terminal result before publishing. A duplicate with no saved result
gets `unknown` and cannot claim the same reservation. A worker that cannot
access storage may also report `unknown`. It requires a successful new
reservation to start a job. An incomplete reservation can represent a job
still running, an interrupted start or a completed job whose result was lost.
No automatic recovery can distinguish all three from that row alone.

## Findings and regression checks

Three independent reviews exercised storage, routing and worker shutdown
using isolated local jobs. These are the failures and their regression checks.

| Failure or uncertainty | What the check now requires |
| --- | --- |
| A lost reply led to a second execution on resubmission. | The [relay test](../tests/test_network.py) cuts the reply path. A retry returns the original output after one execution. A fresh ID raises the count to two. |
| Silent exit 7 looked successful. | Exit 7 fails, while stderr with exit 0 succeeds. |
| A broadcast retry included a later registrant. | After operator replacement, only the original device receives the retry in all four JSON/plain format combinations. |
| A damaged or mismatched stored result disrupted the worker or returned unrelated output. | Reject the tested invalid rows, report uncertainty, then process the next job. |
| A closed log stream or failed MQTT publish could end the worker loop. | Replay the stored result without a second execution, then run a fresh command. |
| Shutdown stranded queued work. | On orderly stop, cancel queued work, interrupt the running job and reject late arrivals. |
| A crash left a committed reservation. | A separate process exits abruptly after committing. The next worker reports `unknown`. |

[Outcome tests](../tests/test_outcomes.py) also race 12 connections on
25 IDs. Of 300 reservation attempts, exactly 25 received permission to start
and 275 observed incomplete reservations. These counts measure permissions to start. The [full Python suite](testing.md#verification) passed 33 tests
on Linux with Python 3.12, aMQTT 0.12.2 and Paho 2.1.0. Paho 2.0.0 and 2.2.0
each passed the 30 tests enabled with `MQTT_NETWORK=1`. The remaining three
stress and soak tests ran only in the 2.1.0 run for this comparison.

## What Lean proves

Run the [Lean 4 file](../verification/CommandLedger.lean) from the repository
root with a Lean 4 toolchain. It uses only Lean's built-in modules.

```sh
lean verification/CommandLedger.lean
```

The model follows one device and one ID over any finite history.
`Ledger.reserve` in [command_ledger.py](../command_ledger.py) corresponds to
`claim` only when a new row commits. The worker's [execution path](../sut.py)
can consume that permission once. Retries and lost replies leave the start
count unchanged. An interruption can discard the permission without launching.

- `atMostOneStart` proves that the number of starts is zero or one.
- `ambiguousCrash` constructs both possible histories for an incomplete
  reservation. `cannotInferStarts` proves that the observed phase alone
  cannot always tell which happened.

Lean 4.28.0-pre (WebAssembly build, commit `38f3c0c`) checked the model.
As a negative control, adding a transition from `finished` back to
`permitted` made the invariant proof fail. A finished job may already have
one start, while a permit requires zero.

The proof assumes atomic, durable claims, one consistent store per identity
and workers that follow the modeled transitions. It does not verify Python,
SQLite, MQTT delivery, the OS or the effects of a shell command. A job can
start zero times. Physical boards, power loss on real storage and multi-hour
benchmark workloads still need separate validation.
