# MQTT command sent but no reply? Check whether the job ran

A silent device can mean a lost command, a busy worker or a lost result.
In MQTT System Governor, the commander reports when Paho accepts a publish
locally. The operator then routes the job to the target device. The result
travels back on a separate topic. **Do not repeat a job with side effects
until you know whether it ran.**

## Two failures that look identical

We sent five numbered echo commands to each of two Linux test clients.
A local TCP relay let us interrupt one client, alpha, while beta remained
connected. We recorded completion at the worker and feedback at the commander.

| What the relay did | Jobs alpha completed | Replies from alpha | Replies from beta |
| --- | ---: | ---: | ---: |
| Held outbound results, then closed the connection | 5 | 0 | 5 |
| Kept alpha disconnected during the next five commands | 0 | 0 | 5 |

Both times, the commander saw five missing replies. Only the execution record
distinguished the failures. After reconnection both clients returned all 30
fresh results. These counts come from a loopback simulation with MQTT QoS 0.
The test counts completed jobs independently of MQTT. The worker also saves
results in SQLite before publishing. With all roles upgraded and storage
intact, use `:retry` at the commander's client ID prompt to retry the last
request. This can start a missed job or return an existing result.
If you see `unknown`, check the device before deciding on a new job.
[Read the recovery rules](command-reliability.md).

## Trace one command through the lab

On an isolated test setup, try a harmless command with a distinct value such
as `echo 471`. Match the command ID in brackets across the three logs.

| Last observation | What it tells you | Next check |
| --- | --- | --- |
| Commander reports `Publish failed` | The local client rejected the publish. | Check the connection and error text before trying a fresh probe. |
| Commander logs `Queued command` but the operator is silent | The publish was accepted locally. | Compare the broker address, `command_loader_topic`, `receive_commands` and commander format settings. |
| Direct probes work but `all` misses a device | A new broadcast snapshots the registry. A retry uses its saved list. | Look for `Registered client` after restarting the operator. Allow 15 seconds for connected clients to refresh. |
| Operator logs the command but a device never queues it | Routing or delivery may have failed. | Check the unique `CLIENT_ID`, `command_topic`, connection and message format on the device. |
| The device logs `Queued for` but has yet to log `Executing command` | Earlier jobs may still be running. | Check the pending count and current job. The timeout starts at execution. |
| The device logged `Executing command` but no result arrived | The worker reserved the ID and is attempting execution. | Check local job output or other evidence of completion, publish errors and the `response_topic` subscriptions. |

## How a busy worker can look disconnected

One client handles jobs sequentially. The sample pipelines schedule thirteen
60-second CPU loads per device. A probe placed behind them can wait about
13 minutes even with a healthy network. In the [slow-worker experiment](testing.md#model-a-slow-serial-workload),
thirteen five-second delays pushed the last reply past 65 seconds. Three fresh
commands completed after the queue drained.

## Reproduce the two failures locally

With Python 3.12 on Linux, run these commands in a virtual environment at the
repository root. The [test](../tests/test_network.py) starts its own broker,
limits commands to numbered echoes and checks both clients before exiting.

```sh
python -m pip install -r requirements-test.txt
MQTT_NETWORK=1 python -m unittest -v tests.test_network.NetworkTests.test_missing_command_and_missing_reply
```

Look for `return path cut`, `offline` and `reconnected` in the output.
The final `OK` means the observed counts matched the expected outcomes,
including the deliberately missing replies.

[Project overview](../README.md) · [Configuration](usage.md#configuration-guide) · [Latency and throughput measurements](testing.md#sample-measurements)
