# zigbee-monitor

An MQTT-to-HTTP dead-man-switch consumer for Zigbee2MQTT. It subscribes to
a broker, watches every message under the Zigbee2MQTT topic root, and pings
a [Healthchecks](https://healthchecks.io)-compatible ping URL for each
device on **any** traffic it sees. A device that silently drops off the mesh
stops producing messages, stops being pinged, and its check times out.

No Zigbee2MQTT `availability` feature is required — any published message
counts as presence.

## Data flow

```
Zigbee2MQTT --(MQTT, retained topics + live state)--> Broker
                                                        |
                                          zigbee-monitor subscribes <root>/#
                                                        |
                          POST <ping-base>/<device-slug>  (one ping per message,
                                                        |  rate limited per device)
                                       reverse proxy rewrites to a project
                                       ping key + ?create=1 (optional layer)
                                                        |
                                               Healthchecks check per device
```

The service never needs credentials for brokers that allow anonymous
connections, and supports username/password when they do not.

## Behaviour

### Device inventory

The retained `<root>/bridge/devices` topic is the source of truth.

* **Initial population** — the first snapshot seen in a process lifetime
  creates one check per device, silently (no announcements), throttled by
  `CREATION_THROTTLE_PER_SECOND`. Each creation ping body records the
  device's IEEE address, power source, model, type, and interview state.
* **Later snapshots** — devices that appear are provisioned and announced
  once through the optional webhook (`DISCORD_WEBHOOK_URL`). Devices that
  disappear keep their existing checks; deletion is always manual. A
  device that leaves and returns is re-provisioned idempotently (the
  Healthchecks `?create=1` endpoint returns 200 for an existing slug) but
  is not re-announced within the same process lifetime.
* **Groups** — names from the retained `<root>/bridge/groups` topic never
  receive checks; their messages are ignored.
* **Unconfirmed names** — a name seen on MQTT that is neither a known
  device nor a group is buffered for `UNKNOWN_NAME_GRACE_SECONDS`, then
  provisioned once with an `event=check-created-unconfirmed` body so you
  can verify it is a real device. It is only announced if a later
  `bridge/devices` snapshot confirms it.

### Per-device pings

Every message from a known device pings its slug
(`<ping-base>/<sanitized-name>`), rate limited to one ping per
`DEVICE_PING_MIN_INTERVAL_SECONDS` (default 15 s; Healthchecks allows 5
pings/min/check). Suppressed messages are counted, never queued. The ping
body carries the topic, device name, IEEE address, timestamp, and a
flattened payload snippet (truncated at 512 characters). Failed pings are
retried once, then counted; the dead-man semantics survive because the
next message simply pings again.

### Watchdog

A single `WATCHDOG_SLUG` check proves the whole chain (broker → service →
reverse proxy → Healthchecks) is alive. It is pinged every
`HEARTBEAT_INTERVAL_SECONDS` while the MQTT client is connected **and**
`bridge/state` does not report `offline`. When either condition fails the
service deliberately stops pinging, so the watchdog trips instead of
masking the outage. Tighten the watchdog check's timeout well below the
heartbeat interval after first deployment.

### Resilience (since 0.1.1)

* **Circuit breaker** — after `BREAKER_FAILURE_THRESHOLD` consecutive
  ping failures (default 5), ALL outbound pings pause for
  `BREAKER_OPEN_SECONDS` (default 60 s) instead of blocking the worker in
  network retries. When the window expires, the next ping acts as a
  half-open probe: success closes the breaker, failure re-opens it. The
  watchdog obeys the breaker too — an unreachable Healthchecks stops
  generating traffic rather than hammering it.
* **Provision retries** — check creations that fail (initial population
  interrupted by an outage, new device added while Healthchecks is down)
  stay registered and are retried every sweep until they succeed.
  Announcements fire only once the check truly exists. Creations whose
  device leaves the inventory first are pruned automatically.
* **Noise filtering** — `<root>/bridge/logging` and `<root>/bridge/logger`
  messages are dropped before the work queue; they carry no presence data
  and dominated the incident queue overflow. Counted in
  `counters.noise_dropped`.
* **Bounded work queue** — fixed size (`WORK_QUEUE_SIZE`, default 5000);
  on overflow the OLDEST message is dropped so recent presence data
  survives storms.
* **Shorter retry pause** — between-attempts sleep reduced from 2 s to
  0.5 s.

### Restarts

On restart the service re-reads the retained inventory and re-pings every
device once. Checks persist in Healthchecks with whatever timeouts you set;
re-pinging only refreshes last-seen. An outage that began before a restart
is masked until the next timeout expiry.

## Timeout tuning

Auto-created Healthchecks checks default to a 1-day timeout with 1-hour
grace — too loose for most devices. After initial population, tighten each
check around its observed reporting cadence:

| Device class | Typical cadence | Suggested timeout |
| --- | --- | --- |
| Mains-powered switches/plugs with periodic reporting | minutes | 30–60 min |
| Battery sensors with scheduled reporting | ~1 h | 3–6 h |
| Passive battery end devices (contacts, remotes) | days, event-driven | 3–7 days, or exclude |

Passive devices that only publish on physical events will false-positive
until tuned or excluded; that trade-off is intentional.

## Configuration

All configuration is environment-driven. Defaults are placeholders safe
for a public repository; real endpoints belong in your orchestration
manifests.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MQTT_HOST` | `localhost` | Broker hostname |
| `MQTT_PORT` | `1883` | Broker port |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | *(empty)* | Optional broker credentials |
| `PING_BASE` | `http://localhost:8000/ping` | Healthchecks ping base URL |
| `TOPIC_ROOT` | `zigbee2mqtt` | Zigbee2MQTT topic root |
| `DISCORD_WEBHOOK_URL` | *(empty)* | Optional new-device announcement webhook |
| `WATCHDOG_SLUG` | `zigbee-monitor-watchdog` | Watchdog check slug |
| `HEARTBEAT_INTERVAL_SECONDS` | `300` | Watchdog ping interval |
| `CREATION_THROTTLE_PER_SECOND` | `2.0` | Max check-creation rate during bursts |
| `DEVICE_PING_MIN_INTERVAL_SECONDS` | `15` | Per-device ping floor |
| `UNKNOWN_NAME_GRACE_SECONDS` | `30` | Buffer before provisioning unknown names |
| `SWEEP_INTERVAL_SECONDS` | `5` | Maintenance loop period |
| `BREAKER_FAILURE_THRESHOLD` | `5` | Consecutive failures before pings pause |
| `BREAKER_OPEN_SECONDS` | `60` | Pause duration once the breaker opens |
| `WORK_QUEUE_SIZE` | `5000` | Bounded work queue (oldest dropped on overflow) |
| `HTTP_PORT` | `8080` | Health endpoint port |
| `LOG_LEVEL` | `INFO` | Standard log level |

Malformed numeric values fail fast at startup rather than guessing.

## Health endpoint

`GET http://<pod>:8080/healthz` returns JSON suitable for Kubernetes
liveness/readiness probes:

```json
{
  "status": "ok",
  "mqtt_connected": true,
  "bridge_state": "online",
  "initial_populated": true,
  "devices_known": 112,
  "groups_known": 9,
  "pending_unconfirmed": 0,
  "provisions_pending": 0,
  "breaker_open": false,
  "last_message_age_seconds": 3.2,
  "last_watchdog_ping_age_seconds": 41.0,
  "last_error": null,
  "counters": { "...": 0 }
}
```

`status` is `degraded` whenever the MQTT client is disconnected, so a
readiness probe failing keeps traffic away rather than hiding the fault.

## Development

Requirements: Python 3.9+ and nothing else (the MQTT dependency is guarded;
tests run without paho installed).

```sh
cd images/zigbee-monitor
python3 -m unittest discover -s test -t . -v
docker build -t zigbee-monitor:test .
```

The image build runs the same test suite and then removes the tests from
the final layer.