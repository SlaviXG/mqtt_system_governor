# Testing and network emulation

[Overview](../README.md) · [Running the lab](usage.md)

## How a regression test catches a bug

A client can register successfully and miss its acknowledgement. When it retries,
the operator should keep one registry entry and send another acknowledgement.
[The registration test](../tests/test_governor.py) sends three registrations for
the same ID and checks both outcomes. It uses a fake MQTT client that counts
publish calls, so this one check needs no live broker.

After installing the dependencies below, run it directly.

```sh
python -m unittest -v tests.test_governor.GovernorTests.test_repeat_registration
```

The original registration handler sent one acknowledgement and failed with
`AssertionError: 1 != 3`. The current handler sends three. The test runner prints
`OK` on success and exits with a nonzero status if any check fails.

## Verification

Run from the repository root with Python 3.12 on Linux. The integration tests start a
temporary aMQTT broker on loopback using an ephemeral port. They use random topics
and restrict the test SUTs to numbered echo commands. The separate timeout tests
use short local shell jobs. No benchmark or production broker is required.

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -v
MQTT_SOAK=1 MQTT_STRESS=1 python -m unittest discover -v
```

The soak and stress flags add three tests. The soak sends 900 commands in a burst, 660 spaced
100 ms apart, then 90 after 65 seconds of command inactivity. Two clients produce
2,200 expected responses across direct and broadcast traffic. Stress testing adds
ten bursts of 600 commands and four cycles of broker loss and operator replacement.
Checks compare client, command, output, error and multiplicity. The outage test
checks that an offline send fails and that fresh commands work after recovery.

The [command reliability report](command-reliability.md) covers the retry,
restart, contention and shutdown tests, plus the Lean model. To run all
Python checks, including the network scenarios, use the following command.

```sh
MQTT_NETWORK=1 MQTT_STRESS=1 MQTT_SOAK=1 python -W error::ResourceWarning -m unittest discover -v
```

## Network emulation

Run the network tests independently.

```sh
MQTT_NETWORK=1 python -m unittest -v tests.test_network
```

The test starts a real aMQTT broker and two Paho clients on the same host.
A [TCP relay](../tests/link.py) changes the connection between the broker and
alpha. Beta connects directly. Both receive the same broadcast commands.
The relay delays ordered byte streams, limits throughput separately in each
direction and can close a connection. It does not model Wi-Fi radio behavior,
individual IP packet loss or TCP retransmission.

[Network checks](../tests/test_network.py) count executions at each client and
match replies by device, numbered command, output and error. A missing reply is
expected when the relay cuts the return path or a client is offline. Reconnection
alone must leave those jobs alone. A separate test explicitly retries a completed
job by ID after losing the reply and checks that the execution count stays at one.

### Sample measurements

The following values came from one Linux loopback run with Python 3.12,
Paho 2.1.0 and aMQTT 0.12.2. Each phase sent a burst of 60 broadcasts.
Each device answered all 60. The 95th percentile measures time from the
commander's send call to its receipt of feedback. It includes queueing and
command execution, the broadcast database and durable worker writes. Host
load, disk speed and TCP buffering affect the numbers.

| Alpha link profile | Alpha p95 | Beta p95 |
| --- | ---: | ---: |
| Relay with no added delay | 436 ms | 427 ms |
| 100 ms each way with ±30 ms jitter | 594 ms | 394 ms |
| Same delay capped at 4,096 bytes/s each way | 4,316 ms | 337 ms |
| Relay restored | 498 ms | 446 ms |

The same network checks passed with Paho 2.0.0 and 2.2.0. The measurements
describe simulated conditions on one host. Real device performance and
multi-hour stability remain open questions.

### Model a slow serial workload

The test delays each job on alpha while beta runs normally. The default delay
is 0.2 seconds. Only the numbered echo command runs in a shell. The delay
models worker occupancy and does not exercise CPU frequency changes, generate
benchmark load or measure command timeout behavior.

```sh
MQTT_NETWORK=1 MQTT_JOB_SECONDS=5 python -m unittest -v tests.test_network.NetworkTests.test_slow_worker
```

In a run with the bandwidth cap and jitter, all 13 jobs on alpha finished
and returned feedback. The last result arrived after about 65.3 seconds.
Three subsequent commands also completed. To model ten rounds of the example's
13 one-minute jobs, set `MQTT_JOB_SECONDS=60` and `MQTT_WORKLOAD_ROUNDS=10`.
This takes at least 2 hours and 10 minutes of wall time.
