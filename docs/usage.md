# Running MQTT System Governor

[Overview](../README.md) · [Testing](testing.md)

## Upgrading

The operator entry point is now `python governor.py`. Update launch scripts and remove
any leftover copy of `operator.py` from the application directory. That name shadows
Python's standard library and can prevent all three programs from starting.
Install the dependencies below and restart all three roles to use registration refresh.

Upgrade the commander, operator and workers together before using command IDs.
Older versions may drop IDs or ignore the extended plain format. Give each
worker a stable, unique `CLIENT_ID`. The names `all` and `:retry` are reserved
regardless of case. Avoid surrounding whitespace, NUL and `|` in device IDs.

Both SQLite files below use paths relative to the configuration file.
Create their parent directories on persistent local storage and restrict
access to the service account. See [storage and recovery](command-reliability.md#storage-and-recovery).

## Prerequisites

- **Operating System**: Linux (Debian-based distributions recommended for compatibility with `cpufreq-set` and `stress-ng`
   commands (as in example), but generally make sure that all the commands are compatible with executing system.)
- **Python 3** (tested on 3.12)
- **Python Libraries**:
  - `paho-mqtt` 2.x
  - `colorama` library
- **MQTT Broker**: Ensure you have an MQTT broker running, such as Mosquitto.

## Installation

1. **Clone the Repository:**
   ```bash
   git clone https://github.com/SlaviXG/mqtt_system_governor.git
   cd mqtt_system_governor
   ```

2. **Install the Required Python Packages:**
   ```bash
   python -m pip install -r requirements.txt
   ```

3. **Set Up the MQTT Broker:** <br>
   Install and run an MQTT broker (e.g., Mosquitto).

   ### For Ubuntu:
   ```bash
   sudo apt-get update
   sudo apt-get install mosquitto mosquitto-clients
   sudo systemctl enable mosquitto
   sudo systemctl start mosquitto
   ```

   For local testing keep the broker on loopback. The SUT runs shell commands as
   its OS user. Anyone who can publish commands or command-loader messages can direct
   that execution. Use only an isolated, trusted lab with restricted broker access.
   Do not expose an anonymous listener to a network.

   ### For Windows:

   [Mosquitto download link.](https://mosquitto.org/download/)

## Running the example

1. **Start a local client**
   ```bash
   export MQTT_BROKER=localhost
   export CLIENT_ID=client1
   python sut.py
   ```
   Run each process from a separate terminal with the same environment activated. Give each client a unique ID.

2. **Run the operator**

   On the broker machine, run:
   ```bash
   export MQTT_BROKER=localhost  # For Windows use `set MQTT_BROKER=localhost`
   python governor.py
   ```

3. **Run a first command**

   Wait for the operator to list `client1`. At the real-time prompt, enter `echo 42`.
   Look for `42` in the returned `output` field. Enter `exit` and follow the prompt
   to stop the operator. Stop the SUT with Ctrl+C.

## Diagnosing missing feedback

[Trace a missing reply](mqtt-command-no-reply.md) through the commander, operator
and worker logs. Check the current job and pending count before repeating a command.
Each SUT needs a unique `CLIENT_ID`, which defaults to `client1`.

## Configuration Guide
This guide explains how to set up the configuration file (`config.ini`) and what each configuration option does.

### [mqtt] Section

- **broker**: The address of the MQTT broker. Use `localhost` if running locally.
- **port**: The port on which the MQTT broker is listening. Default is `1883`.
- **command_topic**: The MQTT topic for sending commands to the clients. Default is `system_performance/commands`.
- **response_topic**: The MQTT topic for receiving responses from the clients. Default is `system_performance/responses`.
- **registration_topic**: The MQTT topic for client registration. Default is `clients/registration`.
- **ack_topic**: The MQTT topic for acknowledgment of client registration. Default is `clients/acknowledgment`.
- **command_loader_topic**: The MQTT topic for loading commands to be sent to clients. Default is system_performance/command_loader.

### [operator] Section

- **broadcast_path** stores the original recipients of each broadcast. The default
  is `.mqtt-broadcasts.sqlite3`. Keep this file across operator restarts.

- **registration_timeout**: Seconds to collect additional clients after the first registration. Default is `5`. Pipelines use the clients present at the end of this window. Increase it to cover the 15-second refresh interval when restarting with multiple running SUTs.
- **enable_pipeline_mode**: Boolean option to enable or disable pipeline mode. If `True`, the defined pipelines will be executed in order. Default is `False`.
- **enable_realtime_mode**: Boolean option to enable or disable real-time mode. If `True`, commands can be sent to clients in real-time via the terminal. Default is `True`.
- **jsonify**: Boolean option to enable or disable JSON formatting of messages. If `True`, messages will be formatted as JSON. Default is `True`.
- **colorlog**: Boolean option to enable or disable color logging in the terminal. If `True`, logs will be colored for better readability. Default is `True`.
- **save_feedback**: Boolean option to enable or disable saving feedback to a file. If `True`, feedback from clients will be saved to the specified feedback file. Default is `False`.
- **feedback_file**: The name of the file where feedback will be saved. Default is `feedback.txt`.
- **receive_commands**: Boolean option to receive commands from the program that implements BaseCommander. Default is `True`.

### [sut] Section

- **ledger_path** stores command reservations and results. The default is
  `.mqtt-governor.sqlite3`. Keep this file across worker restarts.
- **command_timeout** sets the time limit in seconds (greater than zero and
  at most 2,147,483), starting
  when execution begins. The default is `300`, including for old config files.
  Increase it for longer benchmarks. A timeout reports an error and discards partial
  output. On POSIX the SUT kills the command's process group. On Windows it kills
  the shell only. Keep jobs in the foreground and use noninteractive commands.

### [commander] Section
**jsonify**: Boolean option to enable or disable JSON formatting of messages. If True, messages will be formatted as JSON. Default is True.

### Pipeline Commands

- **pipeline1, pipeline2, ...**: Define the sequence of commands to be executed as part of each pipeline. Each pipeline is executed in the order defined in the configuration file. Each command within a pipeline is separated by a `;`.

## Example configuration for a dedicated benchmark machine

This example enables CPU frequency changes and CPU load tests. Review the commands and permissions for the specific hardware first. The shipped configuration leaves pipeline mode disabled.

```ini
[mqtt]
broker = localhost
port = 1883
command_topic = system_performance/commands
response_topic = system_performance/responses
registration_topic = clients/registration
ack_topic = clients/acknowledgment
command_loader_topic = system_performance/command_loader

[operator]
registration_timeout = 5
enable_pipeline_mode = True
enable_realtime_mode = True
jsonify = True
colorlog = True
save_feedback = True
feedback_file = feedback.txt
receive_commands = True
pipeline1 = sudo cpufreq-set -r -f 600000; stress-ng --cpu 0 --timeout 60s --metrics-brief
pipeline2 = sudo cpufreq-set -r -f 1200000; stress-ng --cpu 0 --timeout 60s --metrics-brief
pipeline3 = sudo cpufreq-set -r -f 1800000; stress-ng --cpu 0 --timeout 60s --metrics-brief

[commander]
jsonify = True

[sut]
command_timeout = 300
```

## Commander Introduction

The Commander is a customizable MQTT client designed to send commands to specific clients (Systems Under Test, or SUTs)
via the MQTT broker and receive feedback on command execution. The Commander can be configured to format messages
in JSON or plain text, and it can be extended or implemented in other custom programs to suit specific needs.

![image](https://github.com/SlaviXG/mqtt_system_governor/assets/78792148/770e92cf-c445-4d67-ae7a-88a452224d1e)


### Key Features

- **Send Commands**: Send commands to clients using the MQTT command_loader_topic.
- **Receive Feedback**: Receive and process feedback from clients using the MQTT response_topic.
- **Configurable Format**: Configure whether messages are formatted as JSON or plain text.
- **Customizable**: Extend the base Commander class to implement custom behavior or integrate with other systems.

### How to Use

1. **Set Up Configuration**: Ensure the config.ini file is properly configured with the MQTT broker details and the
desired settings for JSON formatting.
2. **Run the Commander**: Execute the commander.py script to start the Commander.
3. **Send Commands**: Enter the client ID (or 'all' to send to all clients) and the command to send when prompted. The Commander will publish the command to the command_loader_topic.
4. **Retry the previous request** if needed by typing `:retry` at the client ID
   prompt in the same session. This resends the original target, command and ID.
   It can start a job if the first attempt never reached that worker.
   [Check the result status](command-reliability.md) before starting a fresh job.
5. **Receive Feedback**: The Commander will automatically subscribe to the response_topic and print received feedback to the console.

### Example Usage

```shell
python commander.py
```

### Customizing the Commander

The BaseCommander class is designed as a customizable base. You can extend this class to implement custom behavior
or integrate with other systems. For example, you could override the on_message method to process feedback differently
or add new methods to handle specific types of commands.

### Example of Extending the BaseCommander

Here is an example of how you can extend the BaseCommander to create a custom commander:
```python
import configparser
import json
import os
import time

from commander import BaseCommander

class CustomCommander(BaseCommander):
    def on_message(self, client, userdata, msg):
        feedback = msg.payload.decode()
        if self._jsonify:
            try:
                feedback = json.loads(feedback)
                # Custom processing of feedback
                print(f"Custom received feedback:\n{json.dumps(feedback, indent=2)}")
            except json.JSONDecodeError as e:
                print(f"Failed to decode JSON feedback: {e}\nRaw feedback: {feedback}")
        else:
            print(f"Custom received feedback:\n{feedback}")

if __name__ == '__main__':
    config = configparser.ConfigParser()
    config.read('config.ini')
    broker = os.getenv('MQTT_BROKER') or config['mqtt']['broker']
    port = int(config['mqtt']['port'])
    command_loader_topic = config['mqtt']['command_loader_topic']
    response_topic = config['mqtt']['response_topic']
    jsonify = config.getboolean('commander', 'jsonify')

    custom_commander = CustomCommander(broker, port, command_loader_topic, response_topic, jsonify)
    custom_commander.connect()

    try:
        while True:
            client_id = input("Enter the client ID: ")
            command = input("Enter the command to send: ")
            custom_commander.send_command(client_id, command)
            time.sleep(1)  # Add a small delay to ensure commands are processed
    except KeyboardInterrupt:
        print("Exiting...")
    finally:
        custom_commander.disconnect()
```
