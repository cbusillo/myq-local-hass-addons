"""Opt-in isolated broker/app/TLS-hub smoke test; never reaches a real hub."""

import json
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from test_product import UNBOUND_BUNDLE

ROOT = Path(__file__).resolve().parents[1]


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.STDOUT
    ).strip()


def wait(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition_timeout")


def run():
    run_id = uuid.uuid4().hex[:12]
    network = f"myq-test-{run_id}"
    broker_name = f"{network}-broker"
    app_name = f"{network}-app"
    reader = hub = None
    messages = []
    actions = []
    created = []
    with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
        path = Path(temporary)
        (path / "mosquitto.conf").write_text(
            "listener 1883\nallow_anonymous true\npersistence false\n"
        )
        options = {
            "hub_ip": "127.0.0.1",
            "name": "Synthetic garage",
            "control_enabled": True,
            "broker": {"host": broker_name, "port": 1883},
        }
        (path / "options.json").write_text(json.dumps(options))
        try:
            docker("network", "create", network)
            created.append(("network", network))
            docker(
                "run",
                "-d",
                "--name",
                broker_name,
                "--network",
                network,
                "-p",
                "127.0.0.1::1883",
                "-v",
                f"{path}/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro",
                "eclipse-mosquitto:2.0.22",
            )
            created.append(("container", broker_name))
            broker_port = int(docker("port", broker_name, "1883/tcp").rsplit(":", 1)[1])
            connected = threading.Event()
            reader = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5)

            def connected_cb(client, userdata, flags, reason, properties):
                client.subscribe("#", qos=0)
                connected.set()

            reader.on_connect = connected_cb
            reader.on_message = lambda c, u, m: messages.append(
                (m.topic, m.payload.decode())
            )
            reader.connect("127.0.0.1", broker_port)
            reader.loop_start()
            assert connected.wait(5)
            docker(
                "run",
                "-d",
                "--name",
                app_name,
                "--network",
                network,
                "-p",
                "127.0.0.1::8099",
                "-v",
                f"{path}/options.json:/data/options.json:ro",
                "-v",
                f"{ROOT}/tests/fake_hub.py:/test/fake_hub.py:ro",
                "myq-local:0.1.0-test",
            )
            created.append(("container", app_name))
            ui_port = int(docker("port", app_name, "8099/tcp").rsplit(":", 1)[1])
            base = f"http://127.0.0.1:{ui_port}"
            html = ""

            def page():
                nonlocal html
                try:
                    with urllib.request.urlopen(base, timeout=1) as page_response:
                        html = page_response.read().decode()
                    return True
                except OSError:
                    return False

            wait(page)
            token_match = re.search(r"const csrf=(.*?);", html)
            assert token_match is not None
            token = json.loads(token_match.group(1))
            request = urllib.request.Request(
                base + "/enroll",
                data=UNBOUND_BUNDLE,
                headers={"Content-Type": "application/json", "X-Setup-Token": token},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                assert response.status == 200
            wait(lambda: "Local hub listener ready" in docker("logs", app_name))
            hub = subprocess.Popen(
                ["docker", "exec", app_name, "python", "/test/fake_hub.py"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            def collect():
                for line in hub.stdout:
                    actions.append(line.strip())

            collector = threading.Thread(target=collect, daemon=True)
            collector.start()
            wait(lambda: "READY" in actions)

            binding = {}

            def binding_ready():
                nonlocal binding
                with urllib.request.urlopen(
                    base + "/status", timeout=2
                ) as status_response:
                    binding = json.loads(status_response.read())
                return len(binding["candidates"]) == 1

            wait(binding_ready)

            def discovery_received() -> bool:
                components = {topic.split("/")[1] for topic, _ in messages.copy()}
                return {"cover", "button"} <= components

            wait(discovery_received)
            configs = [
                (topic, json.loads(payload))
                for topic, payload in messages
                if topic.startswith("homeassistant/cover/")
            ]
            assert configs[-1][1]["payload_open"] is None
            buttons = [
                payload
                for topic, payload in messages
                if topic.startswith("homeassistant/button/")
            ]
            assert buttons and not buttons[-1], "quiet_close_button_while_disabled"
            assert actions == ["READY"], "binding_sent_motion"
            request = urllib.request.Request(
                base + "/bind",
                data=json.dumps(
                    {"candidate": binding["candidates"][0]["token"]}
                ).encode(),
                headers={"Content-Type": "application/json", "X-Setup-Token": token},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                assert response.status == 200
            with urllib.request.urlopen(base + "/status", timeout=2) as response:
                assert json.loads(response.read())["bound"] is True

            hub.terminate()
            hub.communicate(timeout=3)
            hub = None
            docker("restart", app_name)
            wait(
                lambda: docker("logs", app_name).count("Local hub listener ready") >= 2
            )
            actions.clear()
            hub = subprocess.Popen(
                ["docker", "exec", app_name, "python", "/test/fake_hub.py"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            collector = threading.Thread(target=collect, daemon=True)
            collector.start()
            wait(lambda: "READY" in actions)
            wait(
                lambda: any(
                    topic.endswith("/state") and payload == "closed"
                    for topic, payload in messages
                )
            )
            configs = [
                (topic, json.loads(payload))
                for topic, payload in messages
                if topic.startswith("homeassistant/cover/")
            ]
            assert len(configs) >= 1
            buttons = [
                json.loads(payload)
                for topic, payload in messages
                if topic.startswith("homeassistant/button/") and payload
            ]
            assert buttons and buttons[-1]["payload_press"] == "CLOSE_QUIET"
            config = configs[-1][1]
            assert (
                config["optimistic"] is False
                and config["payload_stop"] is None
                and "position_topic" not in config
                and config["payload_open"] == "OPEN"
            )
            command = config["command_topic"]
            expiry = Properties(PacketTypes.PUBLISH)
            expiry.MessageExpiryInterval = 2
            reader.publish(command, "OPEN", retain=True).wait_for_publish(3)
            time.sleep(1)
            assert actions == ["READY"], "retained_motion_was_not_rejected"
            reader.publish(command, "", retain=True).wait_for_publish(3)
            reader.publish(command, "CLOSE", properties=expiry).wait_for_publish(3)
            time.sleep(0.5)
            assert actions == ["READY"], "closed_to_close_moved"
            for _ in range(2):
                prior = len(actions)
                reader.publish(command, "OPEN", properties=expiry).wait_for_publish(3)
                wait(
                    lambda prior=prior: (
                        len(actions) == prior + 1 and actions[-1] == "OPEN"
                    )
                )
                wait(
                    lambda: any(
                        topic == config["state_topic"] and payload == "open"
                        for topic, payload in messages
                    )
                )
                reader.publish(command, "CLOSE", properties=expiry).wait_for_publish(3)
                wait(
                    lambda prior=prior: (
                        len(actions) == prior + 2 and actions[-1] == "CLOSE"
                    )
                )
            assert actions == ["READY", "OPEN", "CLOSE", "OPEN", "CLOSE"]
            print(
                json.dumps(
                    {
                        "container_smoke": "passed",
                        "invented_credentials_only": True,
                        "unbound_sensor_binding": True,
                        "binding_sent_no_motion": True,
                        "retained_command_rejected": True,
                        "two_explicit_cycles": True,
                        "state_topic_nonoptimistic": True,
                    }
                )
            )
        finally:
            if reader:
                reader.disconnect()
                reader.loop_stop()
            if hub:
                hub.terminate()
                try:
                    hub.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    hub.kill()
                    hub.communicate(timeout=3)
            for kind, name in reversed(created):
                subprocess.run(
                    ["docker", "rm", "-f", name]
                    if kind == "container"
                    else ["docker", "network", "rm", name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )


if __name__ == "__main__":
    run()
