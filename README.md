# MQTT System Governor

Run repeatable benchmarks on embedded Linux boards from one terminal.
MQTT System Governor uses Python and MQTT to coordinate test runs across
edge devices. Send a command to one board or a sequence to the whole lab,
then compare start times, finish times, output and errors by device.

[Try the demo](#try-the-demo) · [Run a lab](docs/usage.md) · [Test network failures](docs/testing.md) · [MIT license](LICENSE)

> **Use an isolated, trusted lab.** The standard client executes shell commands
> as its OS user. Restrict who can publish to the broker. The demo below uses
> loopback and accepts only numbered echo commands.

## Try the demo

What does a missing reply mean? Start two test clients and a temporary MQTT broker
on one Linux machine. No boards or separate broker installation are needed.
Run these commands at the root of your checkout with Python 3.12.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-test.txt
MQTT_NETWORK=1 python -m unittest -v tests.test_network.NetworkTests.test_missing_command_and_missing_reply
```

The demo broadcasts commands such as `echo 3`. It interrupts only **alpha** while
**beta** stays connected. The test records completed jobs separately from replies
and checks the following counts.

| Network condition | Alpha completed | Alpha replies | Beta replies |
| --- | ---: | ---: | ---: |
| Both connected | 3 | 3 | 3 |
| Alpha loses its return path | 5 | 0 | 5 |
| Alpha offline | 0 | 0 | 5 |
| Connection restored | 30 | 30 | 30 |

Look for `OK` at the end. In both failure cases the commander saw no replies from
alpha. In one case all five jobs ran. **Check the device before retrying a job
with side effects.** MQTT QoS 0 offers no delivery confirmation.

After upgrading all three roles, type `:retry` at the commander's client ID
prompt to reuse the last request ID. A worker with a saved result returns it.
A worker that missed the original request can run it for the first time.
Entering the same command manually creates a new job.
[See the retry rules and verification results](docs/command-reliability.md).

## How a lab run works

```mermaid
flowchart TD
    C["Commander"] -->|Target or broadcast| B["MQTT broker"]
    B -->|Request| O["Operator"]
    O -->|Per-device commands| B
    B -->|Commands| A["Board A"]
    B -->|Commands| D["Board B"]
    A -->|Results| B
    D -->|Results| B
    B -->|Feedback| C
```

- **Operator** ([`governor.py`](governor.py)) tracks registered devices, accepts terminal input
  and publishes the pipelines in [config.ini](config.ini).
- **System under test** ([`sut.py`](sut.py)) runs one job at a time and returns timing,
  exit status, stdout and stderr. Give each device its own `CLIENT_ID`.
- **Commander** ([`commander.py`](commander.py)) optionally targets one client or `all` from
  a separate terminal.

For a CPU frequency sweep, the example configuration pairs each frequency with
a 60-second `stress-ng` load. Pipeline mode is off by default. Review the
[setup and hardware requirements](docs/usage.md) before enabling it.

## Troubleshooting and verification

- [Upgrading from operator.py](docs/usage.md#upgrading)
- [MQTT command sent but no reply? Check whether the job ran](docs/mqtt-command-no-reply.md)
- [Regression tests, network profiles and measured results](docs/testing.md)

## Project index

[Message formats](mqtt_common.py) · [Network tests](tests/test_network.py) · [Software metadata](codemeta.json) · [Example configuration](config.ini)
