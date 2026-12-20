"""Unit tests for zigbee_monitor. Standard library only; no network,
no paho, no real clocks. Run from the image directory:

    python -m unittest discover -s test -t . -v
"""

import json
import os
import queue
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from zigbee_monitor import (  # noqa: E402
    BoundedDropOldestQueue,
    Config,
    DeviceRegistry,
    MinIntervalGate,
    MonitorService,
    SpacingGate,
    HealthServer,
    PING_RETRY_SLEEP_SECONDS,
    flatten_snippet,
    format_body,
    is_noise_topic,
    parse_bridge_state,
    parse_device_list,
    parse_group_names,
    slugify,
    unique_slug,
)

ROOT = "zigbee2mqtt"


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


FIXED_WALL = 1797500000.0

DEVICE_A = {
    "friendly_name": "Kitchen Overhead Lights",
    "ieee_address": "0x94deb8fffe314fb0",
    "power_source": "Mains (single phase)",
    "model": "VZM31-SN",
    "type": "Router",
    "interviewing": False,
}
DEVICE_B = {
    "friendly_name": "Office Environment Sensor",
    "ieee_address": "0x00158d00070893c0",
    "power_source": "Battery",
    "model": "WLD-Zigbee-Temperature-Humidity",
    "type": "EndDevice",
    "interviewing": False,
}
GROUPS = [{"friendly_name": "Kitchen Switches Group", "ID": 4, "members": []}]


def make_config(**overrides):
    env = {
        "PING_BASE": "https://hc.example.invalid/ping",
        "CREATION_THROTTLE_PER_SECOND": "0",
        "DEVICE_PING_MIN_INTERVAL_SECONDS": "15",
        "UNKNOWN_NAME_GRACE_SECONDS": "30",
        "HEARTBEAT_INTERVAL_SECONDS": "300",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return Config(env=env)


class Recorder:
    """Records pings and notifications; optionally fails the first N pings."""

    def __init__(self, fail_first=0):
        self.pings = []
        self.notifications = []
        self.fail_first = fail_first

    def ping(self, url, body):
        self.pings.append((url, body))
        return self.fail_first <= 0 or len(self.pings) > self.fail_first

    def notify(self, text):
        self.notifications.append(text)
        return True


def make_service(clock=None, rec=None, **config_overrides):
    clock = clock or FakeClock()
    rec = rec or Recorder()
    service = MonitorService(
        make_config(**config_overrides),
        clock=clock,
        wall_time=lambda: FIXED_WALL,
        ping_fn=rec.ping,
        notify_fn=rec.notify,
        sleep_fn=lambda _seconds: None,
    )
    return service, clock, rec


def devices_payload(devices):
    return json.dumps(devices).encode("utf-8")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

class TestSlugify(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(slugify("Kitchen Overhead Lights"), "kitchen-overhead-lights")

    def test_invalid_chars_and_runs(self):
        self.assertEqual(slugify("Upstairs//Hallway  Stair!! Lights"),
                         "upstairs-hallway-stair-lights")

    def test_unicode_and_underscores_kept(self):
        self.assertEqual(slugify("Büro Licht"), "b-ro-licht")
        self.assertEqual(slugify("foo_bar-1"), "foo_bar-1")

    def test_length_cap(self):
        long_name = "a" * 100
        self.assertEqual(len(slugify(long_name)), 60)

    def test_empty_result(self):
        self.assertEqual(slugify("///"), "")


class TestUniqueSlug(unittest.TestCase):
    def test_free_base(self):
        self.assertEqual(unique_slug("kitchen", set()), "kitchen")

    def test_collision_ieee_suffix(self):
        taken = {"kitchen"}
        self.assertEqual(unique_slug("kitchen", taken, "0x94deb8fffe314fb0"),
                         "kitchen-4fb0")
        self.assertEqual(unique_slug("kitchen", {"kitchen"}, "0xAABBCCDD"),
                         "kitchen-ccdd")

    def test_collision_without_ieee_uses_counter(self):
        taken = {"kitchen", "kitchen-2"}
        self.assertEqual(unique_slug("kitchen", taken), "kitchen-3")

    def test_counter_fallback(self):
        taken = {"dev", "dev-2"}
        self.assertEqual(unique_slug("", taken), "dev-3")


class TestParsers(unittest.TestCase):
    def test_parse_device_list_bytes_and_str(self):
        payload = devices_payload([DEVICE_A, DEVICE_B])
        for raw in (payload, payload.decode()):
            result = parse_device_list(raw)
            self.assertIsNotNone(result)
            self.assertEqual(len(result), 2)
            self.assertEqual(result[0]["friendly_name"], "Kitchen Overhead Lights")
            self.assertEqual(result[1]["power_source"], "Battery")

    def test_parse_device_list_skips_nameless_entries(self):
        result = parse_device_list(json.dumps([{"ieee_address": "0x1"}, DEVICE_B]))
        self.assertEqual(len(result), 1)

    def test_parse_device_list_malformed(self):
        self.assertIsNone(parse_device_list(b"{not json"))
        self.assertIsNone(parse_device_list(json.dumps({"friendly_name": "x"})))

    def test_parse_group_names(self):
        self.assertEqual(parse_group_names(json.dumps(GROUPS)),
                         {"Kitchen Switches Group"})
        self.assertIsNone(parse_group_names(b"nope"))

    def test_parse_bridge_state(self):
        self.assertEqual(parse_bridge_state(b'{"state":"online"}'), "online")
        self.assertEqual(parse_bridge_state(b'{"state":"offline"}'), "offline")
        self.assertEqual(parse_bridge_state(b'"online"'), "online")
        self.assertIsNone(parse_bridge_state(b"???"))
        self.assertIsNone(parse_bridge_state(None))

    def test_flatten_snippet(self):
        self.assertEqual(flatten_snippet(b'{"a":1}\n{"b":2}'), '{"a":1} {"b":2}')
        self.assertTrue(flatten_snippet(b"x" * 600).endswith("..."))
        self.assertLessEqual(len(flatten_snippet(b"x" * 600)), 515)

    def test_format_body_skips_empty(self):
        body = format_body([("a", "1"), ("b", ""), ("c", "2")])
        self.assertEqual(body, "a=1\nc=2\n")


class TestGates(unittest.TestCase):
    def test_min_interval_gate(self):
        clock = FakeClock()
        gate = MinIntervalGate(15, clock)
        self.assertTrue(gate.allow("dev"))
        self.assertFalse(gate.allow("dev"))
        clock.advance(14.9)
        self.assertFalse(gate.allow("dev"))
        clock.advance(0.2)
        self.assertTrue(gate.allow("dev"))

    def test_spacing_gate_sleeps_the_gap(self):
        clock = FakeClock()
        slept = []
        gate = SpacingGate(0.5, clock, sleep_fn=lambda s: (slept.append(s), clock.advance(s)))
        gate.wait_then_touch()
        self.assertEqual(slept, [])
        gate.wait_then_touch()
        self.assertAlmostEqual(slept[0], 0.5)
        clock.advance(10)
        gate.wait_then_touch()
        self.assertEqual(len(slept), 1)


class TestRegistry(unittest.TestCase):
    def test_first_snapshot_creates_all(self):
        registry = DeviceRegistry()
        created, removed = registry.apply_devices([DEVICE_A, DEVICE_B])
        self.assertEqual(len(created), 2)
        self.assertEqual(removed, [])
        names = {info["slug"] for info in created}
        self.assertEqual(names, {"kitchen-overhead-lights", "office-environment-sensor"})

    def test_delta_add_remove(self):
        registry = DeviceRegistry()
        registry.apply_devices([DEVICE_A, DEVICE_B])
        created, removed = registry.apply_devices([DEVICE_A])
        self.assertEqual(created, [])
        self.assertEqual(removed, ["Office Environment Sensor"])
        # Re-adding a previously removed device counts as created again;
        # its Healthchecks check already exists, so the ping is an
        # idempotent refresh.
        extra = dict(DEVICE_A, friendly_name="New Plug")
        created, removed = registry.apply_devices([DEVICE_A, DEVICE_B, extra])
        self.assertEqual([info["friendly_name"] for info in created],
                         ["Office Environment Sensor", "New Plug"])
        self.assertEqual(removed, [])

    def test_case_insensitive_find_and_groups(self):
        registry = DeviceRegistry()
        registry.apply_devices([DEVICE_A])
        registry.set_groups({"Kitchen Switches Group"})
        found = registry.find("kitchen overhead lights")
        self.assertIsNotNone(found)
        self.assertEqual(found["slug"], "kitchen-overhead-lights")
        self.assertTrue(registry.is_group("kitchen switches group"))
        self.assertFalse(registry.is_group("Kitchen Overhead Lights"))

    def test_slug_collision_gets_suffix(self):
        registry = DeviceRegistry()
        created, _ = registry.apply_devices([
            DEVICE_A,
            dict(DEVICE_A, friendly_name="kitchen overhead lights!",
                 ieee_address="0x1122334455667788"),
        ])
        slugs = {info["slug"] for info in created}
        self.assertEqual(len(slugs), 2)


# ---------------------------------------------------------------------------
# Service behaviour
# ---------------------------------------------------------------------------

class TestInitialPopulation(unittest.TestCase):
    def test_pings_every_device_silently_in_order(self):
        service, clock, rec = make_service()
        service.set_connected(True)
        service.process_message(f"{ROOT}/bridge/groups", json.dumps(GROUPS).encode())
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_B, DEVICE_A]))
        urls = [url for url, _ in rec.pings]
        self.assertEqual(urls, [
            "https://hc.example.invalid/ping/kitchen-overhead-lights",
            "https://hc.example.invalid/ping/office-environment-sensor",
        ])
        bodies = [body for _, body in rec.pings]
        self.assertTrue(all("event=check-created" in b for b in bodies))
        self.assertTrue(all("initial-population" in b for b in bodies))
        self.assertEqual(rec.notifications, [])
        self.assertIn("power_source=Battery", bodies[1])
        self.assertTrue(service.snapshot()["initial_populated"])

    def test_restart_repopulates(self):
        service, _clock, rec = make_service()
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        self.assertEqual(len(rec.pings), 1)
        service2, _clock2, rec2 = make_service()
        service2.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        self.assertEqual(len(rec2.pings), 1)

    def test_malformed_inventory_ignored(self):
        service, _clock, rec = make_service()
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        before = len(rec.pings)
        service.process_message(f"{ROOT}/bridge/devices", b"broken{")
        self.assertEqual(len(rec.pings), before)
        self.assertEqual(len(service.registry.devices), 1)


class TestNewDeviceAlerts(unittest.TestCase):
    def test_delta_announces_once(self):
        service, clock, rec = make_service()
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        rec.pings.clear()
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        self.assertEqual(len(rec.pings), 1)
        self.assertIn("office-environment-sensor", rec.pings[0][0])
        self.assertEqual(len(rec.notifications), 1)
        self.assertIn("Office Environment Sensor", rec.notifications[0])
        self.assertIn("Tune its timeout", rec.notifications[0])
        # repeating the same snapshot announces and pings nothing
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        self.assertEqual(len(rec.pings), 1)
        self.assertEqual(len(rec.notifications), 1)

    def test_removed_device_keeps_check(self):
        service, clock, rec = make_service()
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        rec.pings.clear()
        rec.notifications.clear()
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        self.assertEqual(rec.pings, [])
        self.assertEqual(rec.notifications, [])
        self.assertNotIn("Office Environment Sensor", service.registry.devices)


class TestDeviceMessages(unittest.TestCase):
    def seed(self, service):
        service.process_message(f"{ROOT}/bridge/groups", json.dumps(GROUPS).encode())
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        service.counters["pings_sent"] = 0
        service.pending.clear()

    def test_any_message_counts_and_rate_limits(self):
        service, clock, rec = make_service()
        self.seed(service)
        rec.pings.clear()
        service.process_message(f"{ROOT}/Kitchen Overhead Lights",
                                b'{"state":"ON"}')
        service.process_message(f"{ROOT}/Kitchen Overhead Lights/linkquality",
                                b'{"linkquality":195}')
        self.assertEqual(len(rec.pings), 1)
        self.assertEqual(service.counters["rate_limited_drops"], 1)
        self.assertIn("topic=zigbee2mqtt/Kitchen Overhead Lights", rec.pings[0][1])
        clock.advance(15)
        service.process_message(f"{ROOT}/Kitchen Overhead Lights", b'{"state":"OFF"}')
        self.assertEqual(len(rec.pings), 2)

    def test_case_variant_matches(self):
        service, clock, rec = make_service()
        self.seed(service)
        rec.pings.clear()
        service.process_message(f"{ROOT}/kitchen overhead lights", b'{"state":"ON"}')
        self.assertEqual(len(rec.pings), 1)
        self.assertIn("kitchen-overhead-lights", rec.pings[0][0])

    def test_group_messages_never_checked(self):
        service, clock, rec = make_service()
        self.seed(service)
        rec.pings.clear()
        service.process_message(f"{ROOT}/Kitchen Switches Group", b'{"state":"ON"}')
        self.assertEqual(rec.pings, [])
        self.assertEqual(service.counters["groups_ignored"], 1)
        self.assertEqual(service.pending, {})

    def test_bridge_internals_ignored(self):
        service, clock, rec = make_service()
        self.seed(service)
        rec.pings.clear()
        service.process_message(ROOT, b"something")
        service.process_message(f"{ROOT}/bridge/logger", b"log line")
        service.process_message(f"{ROOT}/bridge/info", b'{}')
        self.assertEqual(rec.pings, [])


class TestUnconfirmedNames(unittest.TestCase):
    def test_provisioned_once_after_grace(self):
        service, clock, rec = make_service()
        service.process_message(f"{ROOT}/Some Mystery Thing", b"hello")
        clock.advance(10)
        service.tick()
        self.assertEqual(rec.pings, [])
        clock.advance(25)  # total 35 >= grace 30
        service.tick()
        self.assertEqual(len(rec.pings), 1)
        self.assertIn("check-created-unconfirmed", rec.pings[0][1])
        self.assertIn("some-mystery-thing", rec.pings[0][0])
        service.tick()
        service.tick()
        self.assertEqual(len(rec.pings), 1)

    def test_late_confirmation_announces_after_initial_population(self):
        service, clock, rec = make_service()
        # Seed a first (initial) population so later adds are deltas.
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        rec.pings.clear()
        rec.notifications.clear()
        service.process_message(f"{ROOT}/Mystery Plug", b"hi")
        clock.advance(31)
        service.tick()
        self.assertEqual(len(rec.pings), 1)
        self.assertIn("check-created-unconfirmed", rec.pings[0][1])
        rec.pings.clear()
        rec.notifications.clear()
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A,
                                                 dict(DEVICE_A, friendly_name="Mystery Plug",
                                                      ieee_address="0xdeadbeef")]))
        # confirmed by inventory: provisioned again (idempotent create) + announced once
        self.assertEqual(len(rec.pings), 1)
        self.assertIn("mystery-plug", rec.pings[0][0])
        self.assertEqual(len(rec.notifications), 1)
        self.assertIn("Mystery Plug", rec.notifications[0])


class TestWatchdog(unittest.TestCase):
    def assert_ticked(self, service, clock, rec, expect_ping):
        before = len(rec.pings)
        service.tick()
        delta = len(rec.pings) - before
        if expect_ping:
            self.assertEqual(delta, 1)
        else:
            self.assertEqual(delta, 0)

    def test_pings_when_online_and_connected(self):
        service, clock, rec = make_service()
        service.set_connected(True)
        service.process_message(f"{ROOT}/bridge/state", b'{"state":"online"}')
        self.assert_ticked(service, clock, rec, expect_ping=True)
        self.assertIn("zigbee-monitor-watchdog", rec.pings[-1][0])
        self.assertIn("event=watchdog", rec.pings[-1][1])
        # second tick inside the interval does not ping again
        self.assert_ticked(service, clock, rec, expect_ping=False)
        clock.advance(300)
        self.assert_ticked(service, clock, rec, expect_ping=True)

    def test_skips_when_disconnected_or_bridge_offline(self):
        service, clock, rec = make_service()
        service.set_connected(False)
        service.process_message(f"{ROOT}/bridge/state", b'{"state":"online"}')
        self.assert_ticked(service, clock, rec, expect_ping=False)
        service.set_connected(True)
        service.process_message(f"{ROOT}/bridge/state", b'{"state":"offline"}')
        self.assert_ticked(service, clock, rec, expect_ping=False)
        service.process_message(f"{ROOT}/bridge/state", b'{"state":"online"}')
        self.assert_ticked(service, clock, rec, expect_ping=True)


class TestHealthEndpoint(unittest.TestCase):
    def test_http_get_returns_json_snapshot(self):
        service, clock, rec = make_service()
        service.set_connected(True)
        server = HealthServer(service, 0)
        server.start()
        try:
            port = server.bound_port
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
                self.assertEqual(response.status, 200)
                data = json.loads(response.read().decode())
            self.assertEqual(data["status"], "ok")
            self.assertTrue(data["mqtt_connected"])
            self.assertIn("counters", data)
        finally:
            server.stop()


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        config = Config(env={})
        self.assertEqual(config.mqtt_host, "localhost")
        self.assertEqual(config.mqtt_port, 1883)
        self.assertEqual(config.topic_root, "zigbee2mqtt")
        self.assertEqual(config.ping_base, "http://localhost:8000/ping")
        self.assertEqual(config.watchdog_slug, "zigbee-monitor-watchdog")

    def test_overrides_and_trailing_slash(self):
        config = Config(env={"PING_BASE": "https://example/ping/",
                             "MQTT_PORT": "8883",
                             "TOPIC_ROOT": "/custom-root/"})
        self.assertEqual(config.ping_base, "https://example/ping")
        self.assertEqual(config.mqtt_port, 8883)
        self.assertEqual(config.topic_root, "custom-root")

    def test_creation_throttle_interval(self):
        self.assertEqual(Config(env={"CREATION_THROTTLE_PER_SECOND": "2"}).creation_min_interval, 0.5)
        self.assertEqual(Config(env={"CREATION_THROTTLE_PER_SECOND": "0"}).creation_min_interval, 0.0)

    def test_breaker_and_queue_defaults(self):
        config = Config(env={})
        self.assertEqual(config.breaker_failure_threshold, 5)
        self.assertEqual(config.breaker_open_seconds, 60)
        self.assertEqual(config.work_queue_size, 5000)


# ---------------------------------------------------------------------------
# v0.1.1 resilience: noise filter, bounded queue, circuit breaker, retries
# ---------------------------------------------------------------------------

class ControllablePing:
    """ping_fn stand-in whose success flips on command."""

    def __init__(self, succeeding=True):
        self.calls = []
        self.succeeding = succeeding

    def __call__(self, url, body):
        self.calls.append(url)
        return self.succeeding


def make_failing_service(threshold=2, open_seconds=60, **extra):
    clock = FakeClock()
    ping = ControllablePing(succeeding=False)
    notes = []
    service = MonitorService(
        make_config(BREAKER_FAILURE_THRESHOLD=str(threshold),
                    BREAKER_OPEN_SECONDS=str(open_seconds), **extra),
        clock=clock,
        wall_time=lambda: FIXED_WALL,
        ping_fn=ping,
        notify_fn=lambda text: notes.append(text),
        sleep_fn=lambda _s: None,
    )
    return service, clock, ping, notes


class TestNoiseTopic(unittest.TestCase):
    def test_filters_bridge_logging(self):
        root = "zigbee2mqtt"
        self.assertTrue(is_noise_topic(f"{root}/bridge/logging", root))
        self.assertTrue(is_noise_topic(f"{root}/bridge/logger", root))

    def test_keeps_everything_else(self):
        root = "zigbee2mqtt"
        for topic in (f"{root}/bridge/state", f"{root}/bridge/devices",
                      f"{root}/bridge/groups", f"{root}/Kitchen Light",
                      "other-root/bridge/logging"):
            self.assertFalse(is_noise_topic(topic, root), topic)


class TestBoundedDropOldestQueue(unittest.TestCase):
    def test_drops_oldest_on_overflow(self):
        q = BoundedDropOldestQueue(2)
        q.put("a")
        q.put("b")
        q.put("c")
        self.assertEqual(q.dropped, 1)
        self.assertEqual(q.get(timeout=0.1), "b")
        self.assertEqual(q.get(timeout=0.1), "c")
        with self.assertRaises(queue.Empty):
            q.get(timeout=0.1)

    def test_under_capacity_preserves_order(self):
        q = BoundedDropOldestQueue(10)
        for i in range(5):
            q.put(i)
        self.assertEqual(q.dropped, 0)
        self.assertEqual([q.get(timeout=0.1) for _ in range(5)], [0, 1, 2, 3, 4])


class TestCircuitBreaker(unittest.TestCase):
    def test_opens_after_threshold_then_skips_without_network(self):
        service, clock, ping, _notes = make_failing_service(threshold=2)
        # Initial population of two devices = two failures -> breaker open.
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        self.assertEqual(len(ping.calls), 2)
        self.assertTrue(service.snapshot()["breaker_open"])
        service.process_message(f"{ROOT}/Kitchen Overhead Lights", b'{"state":"ON"}')
        service.tick()
        self.assertEqual(len(ping.calls), 2)  # nothing reached the network
        self.assertGreaterEqual(service.counters["breaker_skips"], 2)

    def test_half_open_probe_closes_on_success(self):
        service, clock, ping, _notes = make_failing_service(threshold=2,
                                                            open_seconds=60)
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        opened_calls = len(ping.calls)
        clock.advance(61)
        ping.succeeding = True
        service.process_message(f"{ROOT}/Kitchen Overhead Lights", b'{"state":"ON"}')
        self.assertEqual(len(ping.calls), opened_calls + 1)  # exactly one probe
        self.assertFalse(service.snapshot()["breaker_open"])
        clock.advance(15)
        service.process_message(f"{ROOT}/Kitchen Overhead Lights/linkquality",
                                b'{"linkquality":9}')
        self.assertEqual(len(ping.calls), opened_calls + 2)
        clock.advance(15)
        service.process_message(f"{ROOT}/Kitchen Overhead Lights", b'{"state":"OFF"}')
        self.assertEqual(len(ping.calls), opened_calls + 3)  # traffic flows again

    def test_failed_probe_reopens(self):
        service, clock, ping, _notes = make_failing_service(threshold=2,
                                                            open_seconds=30)
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        calls_when_open = len(ping.calls)
        clock.advance(31)
        service.tick()  # probe fails; breaker re-opens
        self.assertEqual(len(ping.calls), calls_when_open + 1)
        self.assertTrue(service.snapshot()["breaker_open"])
        before = len(ping.calls)
        service.tick()  # still open: skipped
        self.assertEqual(len(ping.calls), before)

    def test_watchdog_respects_breaker(self):
        service, clock, ping, _notes = make_failing_service(threshold=1,
                                                            open_seconds=60)
        service.set_connected(True)
        service.process_message(f"{ROOT}/bridge/state", b'{"state":"online"}')
        service.tick()  # watchdog probe fails -> breaker opens
        self.assertTrue(service.snapshot()["breaker_open"])
        calls = len(ping.calls)
        clock.advance(300)
        service.tick()  # inside open window? no: 300 > 60 -> probe allowed
        self.assertEqual(len(ping.calls), calls + 1)
        # fail again -> re-open; immediate tick must skip
        clock.advance(61)
        service.tick()
        self.assertEqual(len(ping.calls), calls + 2)
        calls2 = len(ping.calls)
        service.tick()
        self.assertEqual(len(ping.calls), calls2)


class TestProvisionRetry(unittest.TestCase):
    def test_delta_announcement_deferred_until_provision_succeeds(self):
        service, clock, ping, notes = make_failing_service(threshold=100)
        ping.succeeding = True
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        # Device appears while Healthchecks is unreachable.
        ping.succeeding = False
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        self.assertEqual(notes, [])  # not announced: check does not exist yet
        self.assertEqual(service.snapshot()["provisions_pending"], 1)
        # Recovery: next tick provisions and announces once.
        ping.succeeding = True
        service.tick()
        self.assertEqual(service.snapshot()["provisions_pending"], 0)
        self.assertEqual(len(notes), 1)
        self.assertIn("Office Environment Sensor", notes[0])
        service.tick()
        self.assertEqual(len(notes), 1)  # no duplicate announcement

    def test_stale_provision_pruned_when_device_gone(self):
        service, clock, ping, notes = make_failing_service(threshold=100)
        ping.succeeding = True
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        ping.succeeding = False
        service.process_message(f"{ROOT}/bridge/devices",
                                devices_payload([DEVICE_A, DEVICE_B]))
        self.assertEqual(service.snapshot()["provisions_pending"], 1)
        # Device B leaves the inventory before ever being provisioned.
        ping.succeeding = True
        service.process_message(f"{ROOT}/bridge/devices", devices_payload([DEVICE_A]))
        service.tick()
        self.assertEqual(service.snapshot()["provisions_pending"], 0)
        self.assertEqual(notes, [])


class TestHttpPingRetry(unittest.TestCase):
    def setUp(self):
        import zigbee_monitor as zm
        self.zm = zm
        self._orig_urlopen = zm.urlopen

    def tearDown(self):
        self.zm.urlopen = self._orig_urlopen

    def _run(self, exc_sequence):
        calls = {"n": 0}
        sleeps = []

        class FakeOk:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *args):
                return False

            def read(self_inner):
                return b""

        def fake_urlopen(request, timeout=None):
            idx = calls["n"]
            calls["n"] += 1
            outcome = exc_sequence[min(idx, len(exc_sequence) - 1)]
            if outcome is None:
                return FakeOk()
            raise outcome

        self.zm.urlopen = fake_urlopen
        ok = self.zm.http_ping("http://example.invalid/ping/x", "body",
                               sleep_fn=sleeps.append)
        return ok, calls["n"], sleeps

    def _http_error(self, code):
        return urllib.error.HTTPError("http://x", code, "err", {}, None)

    def test_success_single_call(self):
        ok, n, sleeps = self._run([None])
        self.assertTrue(ok)
        self.assertEqual(n, 1)
        self.assertEqual(sleeps, [])

    def test_5xx_retries_once_with_short_sleep(self):
        ok, n, sleeps = self._run([self._http_error(500), self._http_error(500)])
        self.assertFalse(ok)
        self.assertEqual(n, 2)
        self.assertEqual(sleeps, [PING_RETRY_SLEEP_SECONDS])

    def test_5xx_then_success(self):
        ok, n, sleeps = self._run([self._http_error(502), None])
        self.assertTrue(ok)
        self.assertEqual(n, 2)

    def test_4xx_never_retries(self):
        ok, n, sleeps = self._run([self._http_error(404)])
        self.assertFalse(ok)
        self.assertEqual(n, 1)
        self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main()