import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from myq_local.app import settings
from myq_local.mqtt_bridge import Bridge, BrokerSettings
from myq_local.profile import EnrollmentState, InvalidProfile, Profile, save_profile
from myq_local.protocol import ProtocolError, Session, frame

IDENTITY = b"AA12345678"
DOOR = bytes.fromhex("841234567800")
BUNDLE = json.dumps(
    {
        "schema": 1,
        "model": "MYQ-G0401-ES",
        "identity": IDENTITY.decode(),
        "psk": bytes(range(16)).hex(),
        "door_id": DOOR.hex(),
    }
).encode()
UNBOUND_BUNDLE = json.dumps(
    {
        "schema": 2,
        "model": "MYQ-G0401-ES",
        "identity": IDENTITY.decode(),
        "psk": bytes(range(16)).hex(),
    }
).encode()


def client_publish(suffix, body):
    topic = b"S/AA/" + IDENTITY + b"/" + suffix
    return frame(0x30, len(topic).to_bytes(2, "big") + topic + body)


def connect_session(session, inventory=DOOR):
    connect = b"\0\x04MQTT\x04\x02\x01\x68\0\x0a" + IDENTITY
    session.feed(frame(0x10, connect))
    topic = b"G/" + IDENTITY + b"/#"
    session.feed(frame(0x82, b"\0\x01" + len(topic).to_bytes(2, "big") + topic + b"\0"))
    session.feed(client_publish(b"003/0000", b""))
    return session.feed(client_publish(b"014/0008", inventory))


def status(session, code, door=DOOR):
    return session.feed(
        client_publish(
            b"011/0000",
            door + b"\x81\0" + (code << 16 | 0x6000).to_bytes(3, "little") + b"\0",
        )
    )


class ProfileTests(unittest.TestCase):
    def test_profile_is_private_and_atomically_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "enrollment.json"
            save_profile(p, BUNDLE)
            loaded = Profile.load(p)
            self.assertEqual(loaded.identity, IDENTITY)
            self.assertEqual(loaded.door_id, DOOR)
            for value in (IDENTITY.decode(), bytes(range(16)).hex(), DOOR.hex()):
                self.assertNotIn(value, repr(loaded))
            p.chmod(0o644)
            with self.assertRaises(InvalidProfile):
                Profile.load(p)
            link = Path(tmp) / "link"
            link.symlink_to(p)
            with self.assertRaises(OSError):
                Profile.load(link)

    def test_invalid_profiles_do_not_replace_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "enrollment.json"
            save_profile(p, BUNDLE)
            for data in (
                b"{}",
                b"[1]",
                b"x" * 4097,
                BUNDLE.replace(b'"schema": 1', b'"schema": true'),
            ):
                with self.assertRaises(InvalidProfile):
                    save_profile(p, data)
                self.assertEqual(p.read_bytes(), BUNDLE)

    def test_unbound_profile_is_completed_from_authenticated_inventory(self):
        other = bytes.fromhex("84abcdef1200")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enrollment.json"
            save_profile(path, UNBOUND_BUNDLE)
            self.assertFalse(Profile.load(path).bound)
            enrollment = EnrollmentState(path)
            enrollment.record_inventory(IDENTITY, (DOOR, other))
            initial = enrollment.status()
            self.assertFalse(initial["bound"])
            self.assertEqual(len(initial["candidates"]), 2)
            self.assertNotIn(DOOR.hex(), json.dumps(initial))
            enrollment.record_inventory(IDENTITY, (other, DOOR))
            reordered = enrollment.status()
            self.assertEqual(
                [row["token"] for row in reordered["candidates"]],
                [row["token"] for row in initial["candidates"]],
            )
            with self.assertRaisesRegex(InvalidProfile, "identification_required"):
                enrollment.bind(initial["candidates"][0]["token"])
            enrollment.record_state(DOOR, 2)
            enrollment.record_state(other, 2)
            enrollment.start_identification()
            enrollment.record_state(DOOR, 2)
            enrollment.record_state(other, 2)
            enrollment.record_state(DOOR, 9)
            changed = enrollment.status()["candidates"][0]
            self.assertTrue(changed["changed"])
            enrollment.bind(changed["token"])
            self.assertEqual(Profile.load(path).door_id, DOOR)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_unique_compatible_sensor_can_be_confirmed_without_motion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enrollment.json"
            save_profile(path, UNBOUND_BUNDLE)
            enrollment = EnrollmentState(path)
            enrollment.record_inventory(IDENTITY, (b"\x01abcde", DOOR))
            candidate = enrollment.status()["candidates"][0]
            enrollment.bind(candidate["token"])
            self.assertEqual(Profile.load(path).door_id, DOOR)

    def test_replacing_enrollment_clears_authenticated_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enrollment.json"
            save_profile(path, UNBOUND_BUNDLE)
            enrollment = EnrollmentState(path)
            enrollment.record_inventory(IDENTITY, (DOOR,))
            old_token = enrollment.status()["candidates"][0]["token"]
            replacement = json.loads(UNBOUND_BUNDLE)
            replacement["identity"] = "BB12345678"
            enrollment.replace(json.dumps(replacement).encode())
            self.assertEqual(enrollment.status()["candidates"], [])
            with self.assertRaisesRegex(InvalidProfile, "unknown_sensor_candidate"):
                enrollment.bind(old_token)

    def test_inventory_without_a_compatible_sensor_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enrollment.json"
            save_profile(path, UNBOUND_BUNDLE)
            enrollment = EnrollmentState(path)
            enrollment.record_inventory(IDENTITY, (b"\x01abcde",))
            status_row = enrollment.status()
            self.assertTrue(status_row["inventory_seen"])
            self.assertEqual(status_row["candidates"], [])

    def test_multiple_changed_sensors_are_ambiguous_until_restarted(self):
        other = bytes.fromhex("84abcdef1200")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enrollment.json"
            save_profile(path, UNBOUND_BUNDLE)
            enrollment = EnrollmentState(path)
            enrollment.record_inventory(IDENTITY, (DOOR, other))
            enrollment.record_state(DOOR, 2)
            enrollment.record_state(other, 2)
            enrollment.start_identification()
            enrollment.record_state(DOOR, 2)
            enrollment.record_state(other, 2)
            enrollment.record_state(DOOR, 9)
            enrollment.record_state(other, 9)
            status_row = enrollment.status()
            self.assertTrue(status_row["ambiguous"])
            with self.assertRaisesRegex(InvalidProfile, "identification_required"):
                enrollment.bind(status_row["candidates"][0]["token"])
            enrollment.start_identification()
            reset = enrollment.status()
            self.assertFalse(reset["ambiguous"])
            self.assertFalse(any(row["changed"] for row in reset["candidates"]))

    def test_reconnect_requires_fresh_sensor_baselines(self):
        other = bytes.fromhex("84abcdef1200")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "enrollment.json"
            save_profile(path, UNBOUND_BUNDLE)
            enrollment = EnrollmentState(path)
            enrollment.record_inventory(IDENTITY, (DOOR, other))
            enrollment.record_state(DOOR, 2)
            enrollment.record_state(other, 2)
            enrollment.start_identification()
            enrollment.record_state(DOOR, 9)
            self.assertFalse(
                any(row["changed"] for row in enrollment.status()["candidates"])
            )

            enrollment.record_inventory(IDENTITY, (DOOR, other))

            status_row = enrollment.status()
            self.assertFalse(status_row["identifying"])
            self.assertFalse(status_row["ambiguous"])
            self.assertTrue(
                all(row["state"] == "waiting" for row in status_row["candidates"])
            )
            self.assertFalse(any(row["changed"] for row in status_row["candidates"]))
            with self.assertRaisesRegex(InvalidProfile, "baseline_unavailable"):
                enrollment.start_identification()


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.s = Session(Profile.parse(BUNDLE), clock=lambda: self.now)

    def test_exact_native_commands_and_repeatable_cycles(self):
        replies, _ = connect_session(self.s)
        self.assertEqual(replies[0][-12:], DOOR + b"\x80\0" + bytes(4))
        for _ in range(3):
            status(self.s, 2)
            self.assertEqual(
                self.s.command("OPEN")[-12:], DOOR + b"\x80\x02\x00\x01\x01\x00"
            )
            with self.assertRaisesRegex(ProtocolError, "motion_pending"):
                self.s.command("OPEN")
            status(self.s, 9)
            self.assertEqual(
                self.s.command("CLOSE")[-12:], DOOR + b"\x80\x02\x00\x01\x00\x00"
            )
        # The quiet close differs only in bit 0 and completes the same cycle.
        status(self.s, 2)
        with self.assertRaisesRegex(ProtocolError, "state_mismatch"):
            self.s.command("CLOSE_QUIET")
        self.s.command("OPEN")
        status(self.s, 9)
        self.assertEqual(
            self.s.command("CLOSE_QUIET")[-12:], DOOR + b"\x80\x02\x01\x01\x00\x00"
        )
        with self.assertRaisesRegex(ProtocolError, "motion_pending"):
            self.s.command("CLOSE")
        status(self.s, 2)
        self.s.command("OPEN")

    def test_inventory_reordering_and_other_door_do_not_change_target(self):
        other = b"\x84abcde"
        connect_session(self.s, other + DOOR)
        status(self.s, 9, door=other)
        self.assertIsNone(self.s.state)
        status(self.s, 2)
        self.assertEqual(self.s.command("OPEN")[-12:-6], DOOR)

    def test_missing_and_duplicate_binding_rejected(self):
        for inventory in (b"", b"\x84abcde", DOOR + DOOR):
            self.setUp()
            with self.assertRaises(ProtocolError):
                connect_session(self.s, inventory)

    def test_unbound_session_reports_candidates_but_never_enables_motion(self):
        other = bytes.fromhex("84abcdef1200")
        inventories = []
        states = []
        session = Session(
            Profile.parse(UNBOUND_BUNDLE),
            clock=lambda: self.now,
            on_inventory=lambda values: inventories.append(values),
            on_candidate_state=lambda identifier, state: states.append(
                (identifier, state)
            ),
        )
        replies, _ = connect_session(session, DOOR + other)
        self.assertEqual(inventories, [(DOOR, other)])
        self.assertEqual([packet[-12:-6] for packet in replies], [DOOR, other])
        status(session, 2)
        self.assertEqual(states, [(DOOR, 2)])

    def test_unbound_empty_inventory_is_reported_without_a_poll(self):
        inventories = []
        session = Session(
            Profile.parse(UNBOUND_BUNDLE),
            clock=lambda: self.now,
            on_inventory=lambda values: inventories.append(values),
        )

        replies, state = connect_session(session, b"")

        self.assertEqual(replies, [])
        self.assertEqual(state, [])
        self.assertEqual(inventories, [()])
        self.assertFalse(session.bound)
        self.assertFalse(session.fresh())
        with self.assertRaisesRegex(ProtocolError, "fresh_state_required"):
            session.command("OPEN")

    def test_stale_unknown_and_unbound_states_reject_motion(self):
        with self.assertRaises(ProtocolError):
            self.s.command("OPEN")
        connect_session(self.s)
        status(self.s, 2)
        self.now = 91
        with self.assertRaisesRegex(ProtocolError, "fresh_state"):
            self.s.command("OPEN")
        status(self.s, 7)
        self.assertFalse(self.s.fresh())
        with self.assertRaises(ProtocolError):
            self.s.command("CLOSE")
        with self.assertRaises(ProtocolError):
            self.s.command("STOP")

    def test_fragmentation_and_partial_timeout(self):
        raw = frame(0x10, b"\0\x04MQTT\x04\x02\x01\x68\0\x0a" + IDENTITY)
        result = []
        for byte in raw:
            output, _ = self.s.feed(bytes([byte]))
            result.extend(output)
        self.assertEqual(result, [b"\x20\x02\0\0"])
        self.s.feed(b"\x30\x20")
        self.now = 3
        with self.assertRaisesRegex(ProtocolError, "partial_packet"):
            self.s.feed(b"")

    def test_long_sessions_are_rate_bounded_not_packet_total_bounded(self):
        connect_session(self.s)
        for second in range(1200):
            self.now = float(second)
            self.assertEqual(self.s.feed(b"\xc0\0")[0], [b"\xd0\0"])
        with self.assertRaisesRegex(ProtocolError, "packet_rate"):
            for _ in range(600):
                self.s.feed(b"\xc0\0")

    def test_startup_replay_wrong_topic_and_bad_remaining_length_rejected(self):
        connect_session(self.s)
        for packet in (
            client_publish(b"003/0000", b""),
            b"\x30\x80\0",
            b"\x30\xff\xff\x7f",
        ):
            with self.assertRaises(ProtocolError):
                self.s.feed(packet)
            self.setUp()
            connect_session(self.s)
        wrong = client_publish(b"011/0000", bytes(12)).replace(IDENTITY, b"BB12345678")
        with self.assertRaises(ProtocolError):
            self.s.feed(wrong)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.b = Bridge(
            BrokerSettings("localhost"),
            "testnode",
            "Garage",
            True,
            clock=lambda: self.now,
        )
        self.b.client = Mock()
        self.b.connected.set()
        self.b.new_hub_session()
        self.b.publish_state(2, True)
        self.b.tick()

    @staticmethod
    def message(payload=b"OPEN", retain=False, dup=False):
        return SimpleNamespace(
            topic="myq_local/testnode/command",
            payload=payload,
            retain=retain,
            dup=dup,
            properties=SimpleNamespace(MessageExpiryInterval=2),
        )

    def test_only_fresh_explicit_messages_are_delivered(self):
        for msg in (
            self.message(retain=True),
            self.message(dup=True),
            self.message(b"STOP"),
            self.message(b"open"),
        ):
            self.b.on_message(None, None, msg)
        self.assertIsNone(self.b.take_command())
        self.b.on_message(None, None, self.message())
        self.assertEqual(self.b.take_command(), "OPEN")
        self.assertIsNone(self.b.take_command())
        self.b.on_message(None, None, self.message(b"CLOSE_QUIET"))
        self.assertEqual(self.b.take_command(), "CLOSE_QUIET")

    def test_reconnect_and_hub_replacement_drop_queued_commands(self):
        self.b.on_message(None, None, self.message())
        self.b.on_disconnect(None, None, None, None, None)
        self.b.connected.set()
        self.assertIsNone(self.b.take_command())
        self.b.on_message(None, None, self.message())
        self.b.new_hub_session()
        self.b.publish_state(2, True)
        self.assertIsNone(self.b.take_command())

    def test_expired_and_disabled_commands_are_ignored(self):
        self.b.on_message(None, None, self.message())
        self.now = 3
        self.assertIsNone(self.b.take_command())
        self.b.control_enabled = False
        self.b.on_message(None, None, self.message())
        self.assertIsNone(self.b.take_command())

    def test_missing_expiry_and_paused_control_loop_reject_motion(self):
        msg = self.message()
        msg.properties = None
        self.b.on_message(None, None, msg)
        self.assertIsNone(self.b.take_command())
        self.now = 30
        self.b.on_message(None, None, self.message())
        self.assertIsNone(self.b.take_command())
        self.b.tick()
        self.b.on_message(None, None, self.message())
        self.assertEqual(self.b.take_command(), "OPEN")

    def test_state_republished_on_reconnect_only_or_change(self):
        self.b.client.publish.reset_mock()
        self.b.publish_state(2, True)
        self.b.publish_state(2, True)
        self.b.client.publish.assert_not_called()
        self.b.on_connect(
            self.b.client, None, None, SimpleNamespace(is_failure=False), None
        )
        self.b.on_subscribe(None, None, 1, [SimpleNamespace(is_failure=False)], None)
        self.b.client.publish.reset_mock()
        self.b.publish_state(2, True)
        self.assertEqual(self.b.client.publish.call_count, 2)
        self.b.publish_state(9, True)
        self.assertEqual(self.b.client.publish.call_count, 4)

    def test_brief_hub_reconnect_keeps_the_door_available(self):
        # Breaks if a hub session ending flaps Home Assistant to unavailable.
        self.b.client.publish.reset_mock()
        self.b.new_hub_session()
        self.b.publish_state(None, False)  # new session, no status yet
        self.now = 1
        self.b.expire_reconnect_grace()
        self.b.publish_state(2, True)
        self.b.client.publish.assert_not_called()

    def test_door_moving_during_reconnect_is_published_at_once(self):
        # Breaks if the grace period delays a real state change.
        self.b.client.publish.reset_mock()
        self.b.new_hub_session()
        self.now = 1
        self.b.publish_state(9, True)
        self.b.client.publish.assert_any_call(
            "myq_local/testnode/state", "open", retain=True
        )

    def test_hub_gone_past_grace_makes_the_door_unavailable(self):
        # Breaks if the grace period hides a real outage.
        self.b.client.publish.reset_mock()
        self.b.new_hub_session()
        self.now = 29
        self.b.expire_reconnect_grace()
        self.b.client.publish.assert_not_called()
        self.now = 30
        self.b.expire_reconnect_grace()
        self.b.client.publish.assert_any_call(
            "myq_local/testnode/availability", "offline", retain=True
        )
        self.b.client.publish.reset_mock()
        self.b.publish_state(2, True)
        self.b.client.publish.assert_any_call(
            "myq_local/testnode/availability", "online", retain=True
        )

    def test_commands_stop_during_reconnect_grace(self):
        # Breaks if showing the last state also lets motion through.
        self.b.new_hub_session()
        self.b.on_message(None, None, self.message())
        self.assertIsNone(self.b.take_command())

    def test_discovery_exposes_only_validated_controls(self):
        row = self.b.discovery()
        self.assertFalse(row["optimistic"])
        self.assertFalse(row["retain"])
        self.assertIsNone(row["payload_stop"])
        self.assertNotIn("position_topic", row)
        self.b.control_enabled = False
        self.assertIsNone(self.b.discovery()["payload_open"])
        self.assertIsNone(self.b.discovery()["payload_close"])
        self.b.on_connect(
            self.b.client, None, None, SimpleNamespace(is_failure=False), None
        )
        options = self.b.client.subscribe.call_args.kwargs["options"]
        self.assertTrue(options.retainAsPublished)
        self.assertEqual(options.retainHandling, 2)

    def published_button(self):
        topic = "homeassistant/button/testnode/close_quiet/config"
        calls = [c for c in self.b.client.publish.call_args_list if c.args[0] == topic]
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].kwargs["retain"])
        return calls[0].args[1]

    def test_quiet_close_button_exists_only_while_controls_are_enabled(self):
        connected = SimpleNamespace(is_failure=False)
        self.b.on_connect(self.b.client, None, None, connected, None)
        button = json.loads(self.published_button())
        self.assertEqual(button["payload_press"], "CLOSE_QUIET")
        self.assertEqual(button["command_topic"], self.b.discovery()["command_topic"])
        self.assertEqual(button["message_expiry_interval"], {"seconds": 2})
        # The configured name "Garage" gives the id automations use.
        self.assertEqual(button["default_entity_id"], "button.garage_close_quietly")
        self.b.name = "Garage Door #2"
        self.assertEqual(
            self.b.quiet_close_discovery()["default_entity_id"],
            "button.garage_door_2_close_quietly",
        )
        self.b.client.publish.reset_mock()
        self.b.control_enabled = False
        self.b.on_connect(self.b.client, None, None, connected, None)
        self.assertEqual(self.published_button(), "")


class ServiceSettingsTests(unittest.TestCase):
    @staticmethod
    def service_settings(options):
        service = {
            "result": "ok",
            "data": {
                "host": "broker.test",
                "port": 1883,
                "ssl": False,
                "username": "generated",
                "password": "synthetic-generated",
            },
        }
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(
            service
        ).encode()
        with (
            patch.dict("os.environ", {"SUPERVISOR_TOKEN": "synthetic-service-token"}),
            patch("myq_local.app.urllib.request.build_opener", return_value=opener),
        ):
            return settings(options)

    def test_configured_login_overrides_only_service_credentials(self):
        original = self.service_settings({})
        override = self.service_settings(
            {"mqtt_username": "configured", "mqtt_password": "synthetic-configured"}
        )
        self.assertEqual(
            (original.host, original.port, original.tls),
            (override.host, override.port, override.tls),
        )
        self.assertNotEqual(original.username, override.username)
        self.assertEqual(override.password, "synthetic-configured")
        self.assertNotIn(override.password, repr(override))

    def test_partial_credential_override_is_rejected(self):
        for options in (
            {"mqtt_username": "configured"},
            {"mqtt_password": "synthetic-configured"},
        ):
            with self.assertRaises(ValueError):
                self.service_settings(options)
