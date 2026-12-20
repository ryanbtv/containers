#!/usr/bin/env python3
"""zigbee-monitor: an MQTT-to-Healthchecks dead-man-switch consumer.

Subscribes to a Zigbee2MQTT broker, watches every message under the
Zigbee2MQTT topic root, and pings a Healthchecks.io ping URL for each
device on ANY traffic it sees. A device that silently drops off the mesh
stops producing messages, stops being pinged, and its check times out.

Design points:

* No Zigbee2MQTT ``availability`` feature is required. Any published
  message counts as presence.
* The device inventory comes from the retained ``<root>/bridge/devices``
  topic. The first snapshot in a process lifetime is the initial
  population: every device gets exactly one creation ping, silently.
  Devices that appear in LATER snapshots are announced (optional webhook)
  and get their own creation ping.
* Group topics are recognized from the retained ``<root>/bridge/groups``
  topic and never receive checks.
* Messages from names that are neither known devices nor groups are
  buffered briefly. After a grace period they are provisioned once
  (marked unconfirmed); they are only announced if a later device
  snapshot confirms them.
* Per-device pings are rate limited (Healthchecks allows 5 pings/min per
  check). Creation bursts are throttled globally.
* A watchdog ping proves the whole chain (broker -> this service ->
  reverse proxy -> Healthchecks) is alive. It is skipped while the
  client is disconnected or the bridge reports itself offline, so a
  dead link trips the watchdog instead of masking it.

Resilience (v0.1.1):

* A circuit breaker pauses ALL outbound pings after consecutive
  failures instead of retry-storming a sick backend; outstanding
  check creations are remembered and retried until they succeed.
* High-volume ``bridge/logging`` topics are filtered before the work
  queue, and an overflow policy drops the OLDEST queued message so
  recent presence data survives bursts.

Configuration is environment-driven; see README.md. Only the Python
standard library plus paho-mqtt are used. Core logic is injectable
(clock, ping function, notify function) and unit tested without any
network access.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:  # pragma: no cover - exercised implicitly; container image pins paho.
    import paho.mqtt.client as mqtt_module
    PAHO_AVAILABLE = True
except ImportError:  # pragma: no cover
    mqtt_module = None
    PAHO_AVAILABLE = False

LOG = logging.getLogger("zigbee-monitor")

SLUG_INVALID_RUN = re.compile(r"[^a-z0-9-_]+")
MAX_SLUG_LENGTH = 60
PAYLOAD_SNIPPET_LIMIT = 512


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def _env_get(env, key: str, default: str = "") -> str:
    value = env.get(key)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


class Config:
    """Runtime configuration assembled from the environment."""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.mqtt_host = _env_get(env, "MQTT_HOST", "localhost")
        self.mqtt_port = int(_env_get(env, "MQTT_PORT", "1883"))
        self.mqtt_username = _env_get(env, "MQTT_USERNAME")
        self.mqtt_password = _env_get(env, "MQTT_PASSWORD")
        self.ping_base = _env_get(env, "PING_BASE",
                                  "http://localhost:8000/ping").rstrip("/")
        self.topic_root = _env_get(env, "TOPIC_ROOT", "zigbee2mqtt").strip("/")
        self.discord_webhook_url = _env_get(env, "DISCORD_WEBHOOK_URL")
        self.watchdog_slug = _env_get(env, "WATCHDOG_SLUG",
                                      "zigbee-monitor-watchdog")
        self.heartbeat_interval = float(
            _env_get(env, "HEARTBEAT_INTERVAL_SECONDS", "300"))
        self.creation_throttle_per_second = float(
            _env_get(env, "CREATION_THROTTLE_PER_SECOND", "2.0"))
        self.device_ping_min_interval = float(
            _env_get(env, "DEVICE_PING_MIN_INTERVAL_SECONDS", "15"))
        self.unknown_grace_seconds = float(
            _env_get(env, "UNKNOWN_NAME_GRACE_SECONDS", "30"))
        self.sweep_interval = float(_env_get(env, "SWEEP_INTERVAL_SECONDS", "5"))
        self.http_port = int(_env_get(env, "HTTP_PORT", "8080"))
        self.log_level = _env_get(env, "LOG_LEVEL", "INFO").upper()
        self.breaker_failure_threshold = int(
            _env_get(env, "BREAKER_FAILURE_THRESHOLD", "5"))
        self.breaker_open_seconds = float(
            _env_get(env, "BREAKER_OPEN_SECONDS", "60"))
        self.work_queue_size = int(_env_get(env, "WORK_QUEUE_SIZE", "5000"))

    @property
    def creation_min_interval(self) -> float:
        if self.creation_throttle_per_second <= 0:
            return 0.0
        return 1.0 / self.creation_throttle_per_second


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def slugify(name: str) -> str:
    """Map a Zigbee2MQTT friendly name to a Healthchecks-safe slug.

    Lowercase, anything outside ``a-z0-9-_`` becomes a hyphen, runs of
    hyphens collapse, leading/trailing hyphens are trimmed, and the
    result is capped at ``MAX_SLUG_LENGTH`` characters.
    """
    slug = SLUG_INVALID_RUN.sub("-", name.lower()).strip("-")
    if len(slug) > MAX_SLUG_LENGTH:
        slug = slug[:MAX_SLUG_LENGTH].rstrip("-")
    return slug


def unique_slug(base: str, taken: set, ieee_address: str = "") -> str:
    """Return ``base``, or a variant guaranteed absent from ``taken``."""
    if base and base not in taken:
        return base
    if ieee_address:
        candidate = f"{base}-{ieee_address.replace('0x', '')[-4:].lower()}"
        if candidate and candidate not in taken:
            return candidate[:MAX_SLUG_LENGTH].rstrip("-")
    counter = 2
    while True:
        candidate = f"{base}-{counter}" if base else f"dev-{counter}"
        if candidate not in taken:
            return candidate[:MAX_SLUG_LENGTH].rstrip("-")
        counter += 1


def parse_device_list(payload) -> "list | None":
    """Parse a retained ``bridge/devices`` payload.

    Returns the list of device dicts, or None when the payload is not a
    JSON array. Entries without a usable ``friendly_name`` are skipped.
    Malformed input never raises.
    """
    try:
        data = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    devices = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        name = entry.get("friendly_name")
        if not isinstance(name, str) or not name.strip():
            continue
        devices.append({
            "friendly_name": name.strip(),
            "ieee_address": str(entry.get("ieee_address") or ""),
            "power_source": str(entry.get("power_source") or "Unknown"),
            "model": str(entry.get("model") or ""),
            "type": str(entry.get("type") or ""),
            "interviewing": bool(entry.get("interviewing")),
        })
    return devices


def parse_group_names(payload) -> "set | None":
    """Extract friendly names from a retained ``bridge/groups`` payload."""
    try:
        data = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    names = set()
    for entry in data:
        if isinstance(entry, dict):
            name = entry.get("friendly_name")
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
    return names


def parse_bridge_state(payload) -> "str | None":
    """Normalize a ``bridge/state`` payload to 'online', 'offline', or None."""
    if payload is None:
        return None
    text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    text = text.strip().strip('"').lower()
    if "offline" in text:
        return "offline"
    if "online" in text:
        return "online"
    return None


def flatten_snippet(payload, limit: int = PAYLOAD_SNIPPET_LIMIT) -> str:
    """Compact a message payload into a one-line snippet for ping bodies."""
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", "replace")
    else:
        text = str(payload)
    text = text.replace("\r", " ").replace("\n", " ")
    if len(text) > limit:
        text = text[:limit] + "..."
    return text


def format_body(fields: "list[tuple[str, str]]") -> str:
    return "".join(f"{key}={value}\n" for key, value in fields if value != "")


# Ping bodies carry diagnostic context; keep the between-attempts pause
# short so a transient proxy blip recovers without stalling the worker.
PING_RETRY_SLEEP_SECONDS = 0.5

# Zigbee2MQTT logger output floods the broker; these subtopics are dropped
# before the work queue instead of being processed and discarded later.
NOISE_SUBTOPICS = ("logging", "logger")


def is_noise_topic(topic: str, root: str) -> bool:
    """True for high-volume bridge internals that carry no presence data."""
    prefix = root + "/bridge/"
    if not topic.startswith(prefix):
        return False
    return topic[len(prefix):] in NOISE_SUBTOPICS


class BoundedDropOldestQueue:
    """FIFO work queue with a bounded size.

    On overflow the OLDEST item is dropped so recent data (fresh device
    presence) survives message storms. ``get`` behaves like
    ``queue.Queue.get``: it raises ``queue.Empty`` on timeout.
    """

    def __init__(self, maxsize: int):
        self.maxsize = maxsize
        self.dropped = 0
        self._q = queue.Queue(maxsize=maxsize)

    def put(self, item) -> None:
        try:
            self._q.put_nowait(item)
            return
        except queue.Full:
            pass
        try:
            self._q.get_nowait()
            # Keep the underlying queue's unfinished-tasks accounting
            # accurate for the evicted item.
            self._q.task_done()
        except (queue.Empty, ValueError):  # pragma: no cover - raced away
            pass
        self.dropped += 1
        try:
            self._q.put_nowait(item)
        except queue.Full:  # pragma: no cover - pathological race
            pass

    def get(self, timeout: float = None):
        return self._q.get(timeout=timeout)

    def task_done(self) -> None:
        self._q.task_done()


# --------------------------------------------------------------------------
# Rate limiting
# --------------------------------------------------------------------------

class MinIntervalGate:
    """Per-key minimum-interval gate driven by an injected clock."""

    def __init__(self, min_interval: float, clock):
        self.min_interval = min_interval
        self.clock = clock
        self.last = {}

    def allow(self, key: str) -> bool:
        now = self.clock()
        previous = self.last.get(key)
        if previous is not None and now - previous < self.min_interval:
            return False
        self.last[key] = now
        return True


class SpacingGate:
    """Global gate enforcing a minimum spacing between consecutive uses."""

    def __init__(self, min_interval: float, clock, sleep_fn=None):
        self.min_interval = min_interval
        self.clock = clock
        self.sleep_fn = sleep_fn or time.sleep
        self.last = None

    def wait_then_touch(self) -> None:
        if self.min_interval <= 0:
            self.last = self.clock()
            return
        now = self.clock()
        if self.last is not None:
            elapsed = now - self.last
            if elapsed < self.min_interval:
                self.sleep_fn(self.min_interval - elapsed)
                now = self.clock()
        self.last = now


# --------------------------------------------------------------------------
# Device registry
# --------------------------------------------------------------------------

class DeviceRegistry:
    """Tracks devices and groups known from retained bridge topics."""

    def __init__(self):
        self.devices = {}          # friendly_name -> info dict
        self.by_casefold = {}      # lowercased friendly_name -> info dict
        self.groups = set()
        self.groups_by_casefold = set()
        self.populated = False

    def set_groups(self, names) -> None:
        self.groups = {n for n in names if n}
        self.groups_by_casefold = {n.lower() for n in self.groups}

    def is_group(self, name: str) -> bool:
        return name in self.groups or name.lower() in self.groups_by_casefold

    def find(self, name: str):
        info = self.devices.get(name)
        if info is not None:
            return info
        return self.by_casefold.get(name.lower())

    def apply_devices(self, devices) -> "tuple[list, list]":
        """Reconcile a full device snapshot.

        Returns ``(created, removed)``. On the first snapshot of the
        process every device counts as created (initial population).
        """
        new_devices = {}
        new_casefold = {}
        taken = set()
        created_infos = []
        for info in devices:
            name = info["friendly_name"]
            slug = unique_slug(slugify(name), taken, info.get("ieee_address", ""))
            taken.add(slug)
            info = dict(info)
            info["slug"] = slug
            new_devices[name] = info
            new_casefold.setdefault(name.lower(), info)
            if not self.populated or name not in self.devices:
                created_infos.append(info)
        removed = [n for n in self.devices if n not in new_devices]
        self.devices = new_devices
        self.by_casefold = new_casefold
        self.populated = True
        return created_infos, removed


# --------------------------------------------------------------------------
# Default transport implementations (injectable for tests)
# --------------------------------------------------------------------------

def http_ping(url: str, body: str, timeout: float = 10.0,
              sleep_fn=time.sleep) -> bool:
    """POST one ping. Retries once on network errors and 5xx responses."""
    for attempt in (1, 2):
        try:
            request = Request(url, data=body.encode("utf-8"), method="POST",
                              headers={"Content-Type": "text/plain; charset=utf-8"})
            with urlopen(request, timeout=timeout) as response:
                response.read()
                return True
        except HTTPError as exc:
            retriable = exc.code >= 500
            LOG.warning("ping %s failed: HTTP %s (attempt %d)", url, exc.code, attempt)
            if not retriable or attempt == 2:
                return False
        except (URLError, OSError) as exc:
            LOG.warning("ping %s failed: %s (attempt %d)", url, exc, attempt)
            if attempt == 2:
                return False
        sleep_fn(PING_RETRY_SLEEP_SECONDS)
    return False


def discord_notify(webhook_url: str, content: str, timeout: float = 10.0) -> bool:
    """Best-effort Discord webhook post. Never raises."""
    if not webhook_url:
        LOG.debug("discord webhook not configured; message dropped: %s", content)
        return False
    try:
        request = Request(
            webhook_url,
            data=json.dumps({"content": content[:1900]}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=timeout) as response:
            response.read()
            return True
    except (HTTPError, URLError, OSError, ValueError) as exc:
        LOG.warning("discord notification failed: %s", exc)
        return False


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------

class MonitorService:
    """All decision logic. Transport-free and clock-injectable."""

    def __init__(self, config: Config, clock=None, wall_time=None,
                 ping_fn=None, notify_fn=None, sleep_fn=None):
        self.config = config
        self.clock = clock or time.monotonic
        self.wall_time = wall_time or (lambda: time.time())
        self.ping_fn = ping_fn or http_ping
        self.notify_fn = notify_fn or (
            lambda text: discord_notify(config.discord_webhook_url, text))

        self.device_gate = MinIntervalGate(config.device_ping_min_interval, self.clock)
        self.creation_gate = SpacingGate(config.creation_min_interval, self.clock,
                                         sleep_fn=sleep_fn)

        self.registry = DeviceRegistry()
        self.connected = False
        self.bridge_state = None
        self.pending = {}          # name -> bookkeeping dict
        self.unprovisioned = {}    # slug -> {"body", "info", "announce", "source"}
        self.notified = set()      # lowercased names already announced
        self.consecutive_failures = 0
        self.breaker_open_until = None   # monotonic-clock deadline or None
        self.counters = {
            "messages_seen": 0,
            "messages_matched": 0,
            "pings_sent": 0,
            "pings_failed": 0,
            "rate_limited_drops": 0,
            "groups_ignored": 0,
            "unprovisioned": 0,
            "breaker_skips": 0,
            "noise_dropped": 0,
        }
        self.last_message_at = None
        self.last_watchdog_ping_at = None
        self.last_error = None
        self.initial_populated_at = None
        self._lock = threading.RLock()

    # -- helpers -----------------------------------------------------------

    def _ping(self, slug: str, body: str, creation: bool = False) -> bool:
        """Send one ping through the circuit breaker.

        While the breaker is open every ping path (device messages,
        provision retries, watchdog) is skipped at zero cost instead of
        blocking the worker in network retries. Once the open window
        expires, the next call acts as a half-open probe: success closes
        the breaker, failure re-opens it.
        """
        now = self.clock()
        with self._lock:
            if self.breaker_open_until is not None:
                if now < self.breaker_open_until:
                    self.counters["breaker_skips"] += 1
                    LOG.debug("circuit breaker open for another %.0fs; skipping %s",
                              self.breaker_open_until - now, slug)
                    return False
                self.breaker_open_until = None  # half-open: allow one probe
        url = f"{self.config.ping_base}/{slug}"
        ok = self.ping_fn(url, body)
        with self._lock:
            if ok:
                self.counters["pings_sent"] += 1
                self.last_error = None
                if self.consecutive_failures:
                    LOG.info("circuit breaker closed; %s accepted again", slug)
                self.consecutive_failures = 0
            else:
                self.counters["pings_failed"] += 1
                self.consecutive_failures += 1
                self.last_error = url
                threshold = self.config.breaker_failure_threshold
                if (threshold > 0 and self.consecutive_failures >= threshold
                        and self.breaker_open_until is None):
                    self.breaker_open_until = (
                        now + self.config.breaker_open_seconds)
                    LOG.warning(
                        "circuit breaker opened after %d consecutive failures; "
                        "pausing all pings for %.0fs",
                        self.consecutive_failures,
                        self.config.breaker_open_seconds)
        if creation:
            self.creation_gate.wait_then_touch()
        return ok

    def _announce(self, info: dict, source: str) -> None:
        key = info["friendly_name"].lower()
        with self._lock:
            if key in self.notified:
                return
            self.notified.add(key)
        detail = ", ".join(part for part in (info.get("model"), info.get("power_source"))
                           if part)
        message = (f"New Zigbee2MQTT device: {info['friendly_name']}"
                   + (f" ({detail})" if detail else "")
                   + f" - Healthchecks check '{info['slug']}' created ({source})."
                     " Tune its timeout in the Healthchecks UI.")
        self.notify_fn(message)

    # -- MQTT event handling -------------------------------------------------

    def set_connected(self, connected: bool) -> None:
        with self._lock:
            self.connected = connected
        LOG.info("mqtt connection %s", "established" if connected else "lost")

    def process_message(self, topic: str, payload) -> None:
        """Synchronous handling of one MQTT message (worker or test)."""
        with self._lock:
            self.counters["messages_seen"] += 1
            self.last_message_at = self.clock()

        root = self.config.topic_root
        if topic == f"{root}/bridge/devices":
            devices = parse_device_list(payload)
            if devices is None:
                LOG.warning("ignoring unparseable %s payload", topic)
                return
            self._apply_devices(devices)
            return
        if topic == f"{root}/bridge/groups":
            names = parse_group_names(payload)
            if names is None:
                LOG.warning("ignoring unparseable %s payload", topic)
                return
            self.registry.set_groups(names)
            LOG.info("known groups: %d", len(names))
            return
        if topic == f"{root}/bridge/state":
            state = parse_bridge_state(payload)
            if state is None:
                LOG.debug("ignoring unparseable bridge state payload")
                return
            with self._lock:
                self.bridge_state = state
            LOG.info("bridge state: %s", state)
            return
        if topic == root or topic.startswith(root + "/bridge/"):
            return  # root announcements and other bridge internals

        remainder = topic[len(root) + 1:]
        name = remainder.split("/", 1)[0]
        if not name:
            return

        with self._lock:
            info = self.registry.find(name)
            is_group = self.registry.is_group(name)

        if is_group:
            with self._lock:
                self.counters["groups_ignored"] += 1
            LOG.debug("ignoring group topic %s", topic)
            return
        if info is not None:
            self._device_message(topic, payload, info)
            return
        self._unknown_name(name, topic, payload)

    def _device_message(self, topic: str, payload, info: dict) -> None:
        slug = info["slug"]
        allowed = self.device_gate.allow(slug)
        with self._lock:
            self.counters["messages_matched"] += 1
            if not allowed:
                self.counters["rate_limited_drops"] += 1
        if not allowed:
            LOG.debug("rate-limited ping suppressed for %s (%s)", slug, topic)
            return
        body = format_body([
            ("topic", topic),
            ("device", info["friendly_name"]),
            ("ieee", info.get("ieee_address", "")),
            ("at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.wall_time()))),
            ("payload", flatten_snippet(payload)),
        ])
        self._ping(slug, body)

    def _unknown_name(self, name: str, topic: str, payload) -> None:
        with self._lock:
            entry = self.pending.get(name)
            if entry is None:
                entry = {"first_seen": self.clock(), "last_seen": self.clock(),
                         "count": 0, "handed_off": False}
                self.pending[name] = entry
            entry["last_seen"] = self.clock()
            entry["count"] += 1

    def record_noise_drop(self) -> None:
        with self._lock:
            self.counters["noise_dropped"] += 1

    def _apply_devices(self, devices) -> None:
        created, removed = self.registry.apply_devices(devices)
        with self._lock:
            initial = self.initial_populated_at is None
            if initial:
                self.initial_populated_at = self.wall_time()
        for name in removed:
            LOG.warning("device left the bridge inventory (check kept): %s", name)
        if initial:
            LOG.info("initial population: creating %d checks", len(created))
            for info in sorted(created, key=lambda item: item["friendly_name"]):
                self._provision(info, "initial-population", announce=False)
            return
        LOG.info("device inventory updated: %d new, %d gone", len(created), len(removed))
        for info in sorted(created, key=lambda item: item["friendly_name"]):
            self._provision(info, "inventory-delta", announce=True)

    def _provision(self, info: dict, source: str, announce: bool) -> None:
        """Register a check creation and attempt it immediately.

        A failed attempt stays registered; ``tick`` retries it on every
        sweep until it succeeds, so a backend outage can never leave the
        inventory partially populated. Announcements for announced
        creations fire only once the check truly exists.
        """
        entry = {"body": self._creation_body(info, source), "info": info,
                 "announce": announce, "source": source}
        with self._lock:
            self.unprovisioned[info["slug"]] = entry
        self._attempt_provision(info["slug"], entry)

    def _attempt_provision(self, slug: str, entry: dict) -> bool:
        if not self._ping(slug, entry["body"], creation=True):
            return False
        with self._lock:
            self.unprovisioned.pop(slug, None)
        if entry["announce"] and entry["info"]:
            self._announce(entry["info"], entry["source"])
        return True

    @staticmethod
    def _creation_body(info: dict, source: str) -> str:
        return format_body([
            ("event", "check-created"),
            ("device", info.get("friendly_name", "")),
            ("ieee", info.get("ieee_address", "")),
            ("power_source", info.get("power_source", "")),
            ("model", info.get("model", "")),
            ("type", info.get("type", "")),
            ("interviewing", "yes" if info.get("interviewing") else ""),
            ("source", source),
        ])

    # -- periodic maintenance --------------------------------------------------

    def tick(self) -> None:
        """One maintenance pass.

        Hands grace-expired unknown names over to the provision manager,
        prunes provisions whose device left the inventory, retries every
        outstanding provision, then runs the watchdog.
        """
        now = self.clock()
        grace = self.config.unknown_grace_seconds
        with self._lock:
            for name, entry in self.pending.items():
                if entry.get("handed_off") or now - entry["first_seen"] < grace:
                    continue
                entry["handed_off"] = True
                slug = slugify(name) or "unnamed"
                body = format_body([
                    ("event", "check-created-unconfirmed"),
                    ("device", name),
                    ("note", "seen on MQTT but absent from bridge/devices; "
                            "verify this is a real device"),
                    ("messages", str(entry["count"])),
                ])
                LOG.info("provisioning unconfirmed name %s (%d messages seen)",
                         name, entry["count"])
                self.unprovisioned[slug] = {"body": body, "info": None,
                                            "announce": False, "source": ""}
                self.counters["unprovisioned"] += 1
            # A device that left the inventory before its first successful
            # creation ping no longer needs one.
            if self.registry.populated:
                known = {i["friendly_name"]
                         for i in self.registry.devices.values()}
                stale = [slug for slug, e in self.unprovisioned.items()
                         if e["info"]
                         and e["info"]["friendly_name"] not in known]
                for slug in stale:
                    del self.unprovisioned[slug]
            items = list(self.unprovisioned.items())
        for slug, entry in items:
            self._attempt_provision(slug, entry)

        self._watchdog(now)

    def _watchdog(self, now: float) -> None:
        interval = self.config.heartbeat_interval
        if interval <= 0:
            return
        if self.last_watchdog_ping_at is not None and \
                now - self.last_watchdog_ping_at < interval:
            return
        with self._lock:
            healthy = self.connected and self.bridge_state != "offline"
            bridge_state = self.bridge_state
            stats = dict(self.counters)
            stats.update({
                "devices_known": len(self.registry.devices),
                "groups_known": len(self.registry.groups),
                "pending": len(self.pending),
                "bridge_state": bridge_state or "unknown",
            })
        if not healthy:
            LOG.warning("watchdog ping skipped (connected=%s bridge_state=%s)",
                        self.connected, bridge_state)
            return
        body = format_body(
            [("event", "watchdog")]
            + [(key, str(value)) for key, value in sorted(stats.items())]
            + [("note", "zigbee-monitor alive; MQTT chain verified")]
        )
        if self._ping(self.config.watchdog_slug, body):
            self.last_watchdog_ping_at = now

    # -- health ---------------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            now = self.clock()
            age = None if self.last_message_at is None else round(now - self.last_message_at, 1)
            watchdog_age = (None if self.last_watchdog_ping_at is None
                            else round(now - self.last_watchdog_ping_at, 1))
            return {
                "status": "ok" if self.connected else "degraded",
                "mqtt_connected": self.connected,
                "bridge_state": self.bridge_state or "unknown",
                "initial_populated": self.initial_populated_at is not None,
                "devices_known": len(self.registry.devices),
                "groups_known": len(self.registry.groups),
                "pending_unconfirmed": len(self.pending),
                "provisions_pending": len(self.unprovisioned),
                "breaker_open": self.breaker_open_until is not None,
                "last_message_age_seconds": age,
                "last_watchdog_ping_age_seconds": watchdog_age,
                "last_error": self.last_error,
                "counters": dict(self.counters),
            }


# --------------------------------------------------------------------------
# HTTP health endpoint
# --------------------------------------------------------------------------

def make_handler(service: MonitorService):
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps(service.snapshot()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):  # route access logs through logger
            LOG.debug("http: " + fmt, *args)

    return HealthHandler


class HealthServer:
    def __init__(self, service: MonitorService, port: int):
        self.service = service
        self.port = port
        self.bound_port = None
        self._server = None

    def start(self) -> None:
        self._server = ThreadingHTTPServer(("0.0.0.0", self.port),
                                           make_handler(self.service))
        self._server.daemon_threads = True
        self.bound_port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever,
                         name="health-http", daemon=True).start()
        LOG.info("health endpoint listening on :%d (any path)", self.bound_port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


# --------------------------------------------------------------------------
# MQTT adapter (the only paho-dependent part)
# --------------------------------------------------------------------------

class MqttAdapter:
    """Bridges paho callbacks into the service via a bounded work queue.

    Message processing (including throttled initial-population bursts)
    runs on a dedicated worker thread so the paho network thread stays
    free for keepalives and reconnects.
    """

    def __init__(self, config: Config, service: MonitorService):
        self.config = config
        self.service = service
        self.work_queue = BoundedDropOldestQueue(config.work_queue_size)
        self._noise_logged = False
        self._stop_worker = threading.Event()
        self._worker = None
        client_id = f"zigbee-monitor-{os.getpid()}-{int(time.time())}"
        self.client = mqtt_module.Client(
            mqtt_module.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt_module.MQTTv311,
        )
        if config.mqtt_username:
            self.client.username_pw_set(config.mqtt_username, config.mqtt_password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        rc = getattr(reason_code, "value", reason_code)
        if rc not in (0, "Success"):
            LOG.error("broker refused connection: %s", rc)
            return
        topic = f"{self.config.topic_root}/#"
        client.subscribe(topic, qos=1)
        self.service.set_connected(True)
        LOG.info("subscribed to %s (qos 1)", topic)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self.service.set_connected(False)

    def _on_message(self, client, userdata, msg):
        if is_noise_topic(msg.topic, self.config.topic_root):
            self.service.record_noise_drop()
            if not self._noise_logged:
                self._noise_logged = True
                LOG.info("filtering high-volume bridge logging topics "
                         "(%s/bridge/%s) from the work queue",
                         self.config.topic_root, "/".join(NOISE_SUBTOPICS))
            return
        self.work_queue.put((msg.topic, msg.payload))

    def _worker_loop(self) -> None:
        while not self._stop_worker.is_set():
            try:
                topic, payload = self.work_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.service.process_message(topic, payload)
            except Exception:
                LOG.exception("error processing %s", topic)
            finally:
                self.work_queue.task_done()

    def start(self) -> None:
        self._worker = threading.Thread(target=self._worker_loop,
                                        name="mqtt-worker", daemon=True)
        self._worker.start()
        self.client.connect_async(self.config.mqtt_host, self.config.mqtt_port,
                                  keepalive=60)
        self.client.loop_start()

    def stop(self) -> None:
        self._stop_worker.set()
        try:
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:  # pragma: no cover
            pass


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def _background_loop(service: MonitorService, stop_event: threading.Event) -> None:
    interval = max(service.config.sweep_interval, 1.0)
    while not stop_event.is_set():
        try:
            service.tick()
        except Exception:
            LOG.exception("maintenance tick failed")
        stop_event.wait(interval)


def main(argv=None) -> int:
    config = Config()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    if not PAHO_AVAILABLE:
        LOG.error("paho-mqtt is not installed; cannot run")
        return 1

    service = MonitorService(config)
    adapter = MqttAdapter(config, service)
    health = HealthServer(service, config.http_port)

    stop_event = threading.Event()

    def handle_signal(signum, _frame):
        LOG.info("signal %d received; shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    health.start()
    adapter.start()
    threading.Thread(target=_background_loop, args=(service, stop_event),
                     name="maintenance", daemon=True).start()
    LOG.info("zigbee-monitor started (broker=%s:%s root=%s ping_base=%s)",
             config.mqtt_host, config.mqtt_port, config.topic_root, config.ping_base)

    while not stop_event.is_set():
        stop_event.wait(0.5)

    adapter.stop()
    health.stop()
    LOG.info("zigbee-monitor stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())