# zigbee-monitor: MQTT-to-Healthchecks dead-man-switch consumer for
# Zigbee2MQTT. Subscribes to a broker, pings a Healthchecks ping URL on
# ANY message from each device, and announces devices that appear in the
# bridge inventory after startup. See README.md.
#
# Build (the build context is this directory, as the pipeline does):
#   docker build -t zigbee-monitor:test images/zigbee-monitor
# Run (endpoints come from the environment, never argv):
#   docker run --rm -e MQTT_HOST -e PING_BASE ghcr.io/ryanbtv/zigbee-monitor:v0.1.0
# Kubernetes probes use GET /healthz on HTTP_PORT; no Docker HEALTHCHECK.

# renovate: datasource=docker depName=python versioning=docker
ARG PYTHON_VERSION=3.12-alpine

FROM python:${PYTHON_VERSION}

# Pick up base-image fixes published after the tag was cut, then install
# the single runtime dependency pinned below.
RUN apk upgrade --no-cache \
 && adduser -D -H -u 10001 -s /sbin/nologin monitor \
 && pip install --no-cache-dir paho-mqtt==2.2.0

WORKDIR /app

# The build context is this directory, so these are directory-relative.
COPY VERSION zigbee_monitor.py /app/
COPY test/ /app/test/

# Tests are standard-library only and need no network or broker; they run
# at build time and do not ship in the final layer.
RUN python -m unittest discover -s test -t . \
 && rm -rf /app/test

ENV PYTHONUNBUFFERED=1

USER 10001

ENTRYPOINT ["python", "/app/zigbee_monitor.py"]