# The coordinator of the native worker end-to-end test: T3 0.1.11 and T3 Boat, mounted read-only, with no provider
# CLI and no provider login. Test harness only.
FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      python3 git ca-certificates curl procps libstdc++6 iproute2 \
    && rm -rf /var/lib/apt/lists/*
RUN ln -s /opt/t3/t3 /usr/local/bin/t3 && ln -s /opt/node/node /usr/local/bin/node \
    && ln -s /opt/nwt/harness/fake_boat.py /usr/local/bin/boat \
    && ln -s /opt/t3-boat/bin/boat-worker /usr/local/bin/boat-worker \
    && ln -s /opt/t3-boat/bin/t3-boat /usr/local/bin/t3-boat
USER 1000:1000
ENV HOME=/tmp/nwt-coord/home PYTHONDONTWRITEBYTECODE=1 T3CODE_TELEMETRY_ENABLED=false BOAT_NO_UPDATE=1
WORKDIR /tmp/nwt-coord/home
CMD ["/opt/nwt/harness/coordinator.sh"]
