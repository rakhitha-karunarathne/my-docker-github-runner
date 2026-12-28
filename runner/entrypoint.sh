#!/bin/bash
# Ephemeral JIT runner: registers for exactly one job in one repo, then exits.
set -euo pipefail
if [ -z "${JIT_CONFIG:-}" ]; then
  echo "JIT_CONFIG is not set; this container must be started by the dispatcher." >&2
  exit 1
fi

# ---- caching proxy -------------------------------------------------------------
# The dispatcher sets LDR_PROXY (http://<ip>:3128) and mounts the proxy's CA
# certificate when the caching proxy is running. Trust the CA everywhere tools
# look for one, and point HTTP clients at the proxy. If anything here fails, the
# job runs without the proxy rather than not at all.
use_proxy() {
  local ca=/etc/ldr-proxy/ca.crt i
  for i in $(seq 30); do [ -s "$ca" ] && break; sleep 1; done
  [ -s "$ca" ] || { echo "caching proxy: no CA certificate at $ca" >&2; return 1; }

  local hostport="${LDR_PROXY#*://}"; hostport="${hostport%%/*}"
  local host="${hostport%:*}" port="${hostport##*:}"

  # System store (curl, git, wget, apt, Python, Go, ...) and the system Java store.
  sudo -n install -m 644 "$ca" /usr/local/share/ca-certificates/ldr-proxy.crt || return 1
  sudo -n update-ca-certificates > /dev/null 2>&1 || return 1
  # apt runs under sudo, which drops the proxy variables
  printf 'Acquire::http::Proxy "%s";\nAcquire::https::Proxy "%s";\n' "$LDR_PROXY" "$LDR_PROXY" \
    | sudo -n tee /etc/apt/apt.conf.d/90ldr-proxy > /dev/null || return 1

  # GitHub's own services and local addresses go direct.
  local direct="localhost,127.0.0.1,::1,host.docker.internal,.local,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
  direct+=",github.com,.github.com,.actions.githubusercontent.com,.blob.core.windows.net,ghcr.io,pkg-containers.githubusercontent.com"
  export http_proxy="$LDR_PROXY" https_proxy="$LDR_PROXY" HTTP_PROXY="$LDR_PROXY" HTTPS_PROXY="$LDR_PROXY"
  export no_proxy="$direct" NO_PROXY="$direct"

  # Tools with their own CA lists
  export NODE_EXTRA_CA_CERTS="$ca"
  export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
  export REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt PIP_CERT=/etc/ssl/certs/ca-certificates.crt
  export CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

  # Java (Gradle, Maven wrapper, any JDK from setup-java) ignores the variables
  # above: give every JVM the system trust store and the proxy as properties.
  local java_direct="localhost|127.*|[::1]|host.docker.internal|*.local|10.*|172.*|192.168.*"
  java_direct+="|github.com|*.github.com|*.actions.githubusercontent.com|*.blob.core.windows.net|ghcr.io|pkg-containers.githubusercontent.com"
  export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Djavax.net.ssl.trustStore=/etc/ssl/certs/java/cacerts -Djavax.net.ssl.trustStorePassword=changeit -Dhttp.proxyHost=$host -Dhttp.proxyPort=$port -Dhttps.proxyHost=$host -Dhttps.proxyPort=$port -Dhttp.nonProxyHosts=$java_direct"
  echo "caching proxy: $LDR_PROXY"
}

# LDR_GATEWAY: the proxy's address, when it is also this container's gateway. The
# dispatcher sets the route right after this container starts (this container
# can't change it); wait for it, so web traffic from tools that ignore the proxy
# variables (Maven, ...) goes through the cache from the job's first step.
wait_gateway() {
  local a b c d want i
  IFS=. read -r a b c d <<< "$LDR_GATEWAY"
  want="$(printf '%02X%02X%02X%02X' "$d" "$c" "$b" "$a")"   # as /proc/net/route writes it
  for i in $(seq 30); do
    awk -v gw="$want" '$2 == "00000000" && $3 == gw { found = 1 } END { exit !found }' /proc/net/route && return 0
    sleep 1
  done
  return 1
}

if [ -n "${LDR_PROXY:-}" ]; then
  if ! use_proxy; then
    echo "caching proxy: could not set up, running this job without it" >&2
  fi
fi
if [ -n "${LDR_GATEWAY:-}" ]; then
  if wait_gateway; then
    echo "caching proxy: gateway $LDR_GATEWAY"
  else
    echo "caching proxy: not routed through $LDR_GATEWAY; tools that ignore the proxy variables connect directly" >&2
  fi
fi
unset LDR_PROXY LDR_GATEWAY

# Images that need KVM get the device (see ImageNeeds in dispatcher.py), but only root may open
# it. This changes the container's own device file, not the host's.
if [ -c /dev/kvm ]; then
  sudo -n chmod 666 /dev/kvm || echo "could not open up /dev/kvm; emulators won't work" >&2
fi

cfg="$JIT_CONFIG"
unset JIT_CONFIG   # don't leak it into job steps
exec /home/runner/run.sh --jitconfig "$cfg"
