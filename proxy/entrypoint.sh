#!/bin/bash
# Caching proxy: create its CA on first start, then run Squid in the foreground.
set -euo pipefail

CA=/var/lib/ldr-proxy/ca          # private key: stays in this container's volume
PUB=/var/lib/ldr-proxy/public     # CA certificate only: mounted read-only into runners
SPOOL=/var/spool/squid
STATE=/var/lib/ldr-proxy/state    # cache statistics and settings
API=/run/ldr-cache               # the cache manager's socket, shared with the dispatcher

if [ ! -s "$CA/ca.key" ] || [ ! -s "$CA/ca.crt" ]; then
  echo "creating the proxy's CA"
  openssl req -new -x509 -nodes -newkey rsa:2048 -sha256 -days 3650 \
    -subj "/CN=Local runner caching proxy CA" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout "$CA/ca.key" -out "$CA/ca.crt" 2>/dev/null
fi
chown -R proxy:proxy "$CA"
chmod 700 "$CA"
chmod 600 "$CA/ca.key"
install -m 644 "$CA/ca.crt" "$PUB/ca.crt.tmp"
mv -f "$PUB/ca.crt.tmp" "$PUB/ca.crt"

# Fill in the config. PROXY_NO_BUMP: extra hosts to pass through undecrypted
# (space separated, ".example.com" for a domain and its subdomains).
sed -e "s|__MEM_MB__|${PROXY_MEMORY_CACHE_MB:-256}|" \
    -e "s|__NO_BUMP__|${PROXY_NO_BUMP:-}|" \
    /etc/squid/squid.conf.template > /etc/squid/squid.conf

# Commands of the cache manager run as Squid's user, so it can signal Squid.
manager() { setpriv --reuid=proxy --regid=proxy --init-groups python3 /usr/local/lib/ldr/cache_manager.py "$@"; }
mkdir -p "$STATE" "$API"
chown proxy:proxy "$STATE" "$API"
chmod 700 "$STATE" "$API"
manager write-config

mkdir -p "$SPOOL/cache"
chown proxy:proxy "$SPOOL" "$SPOOL/cache"
# Generated host certificates are signed by the CA: start them over if it changed.
fp="$(openssl x509 -in "$CA/ca.crt" -noout -fingerprint -sha256)"
if [ ! -d "$SPOOL/ssl_db" ] || [ "$(cat "$SPOOL/ssl_db.ca" 2>/dev/null)" != "$fp" ]; then
  rm -rf "$SPOOL/ssl_db"
  /usr/lib/squid/security_file_certgen -c -s "$SPOOL/ssl_db" -M 16MB > /dev/null
  echo "$fp" > "$SPOOL/ssl_db.ca"
fi
chown -R proxy:proxy "$SPOOL/ssl_db"

# Squid writes its logs as the proxy user: let it write to the container's output.
# (exec keeps this PID, so /proc/1/fd/1 and 2 are those pipes.)
chown proxy:proxy /proc/self/fd/1 /proc/self/fd/2 2>/dev/null || true

# ---- gateway ------------------------------------------------------------------
# The dispatcher makes this container the runners' default gateway, so every
# connection a job makes passes through here, also from tools that ignore the
# proxy variables. Web traffic (TCP 80/443) is redirected into Squid's intercept
# ports and DNS (port 53) into dnsmasq, which Squid asks too (see squid.conf);
# everything else (ssh, databases, ...) is forwarded as it is. Needs
# NET_ADMIN and net.ipv4.ip_forward=1 (see docker-compose.yml). /run/ldr-gateway
# tells the dispatcher it's ready; without it runners keep their normal route.
# PROXY_GATEWAY=false turns it off.
GATEWAY_READY=/run/ldr-gateway
rm -f "$GATEWAY_READY"

setup_gateway() {
  local ipt=iptables dev gw
  if [ "$(cat /proc/sys/net/ipv4/ip_forward 2>/dev/null)" != 1 ]; then
    echo "gateway: IP forwarding is off (needs sysctl net.ipv4.ip_forward=1)" >&2; return 1
  fi
  # nftables first; the legacy backend for kernels without it
  if ! iptables -t nat -S > /dev/null 2>&1; then
    ipt=iptables-legacy
    $ipt -t nat -S > /dev/null 2>&1 || { echo "gateway: can't change firewall rules (needs NET_ADMIN)" >&2; return 1; }
  fi
  read -r gw dev < <(ip -4 route show default | awk '{print $3, $5; exit}') || true
  [ -n "$gw" ] && [ -n "$dev" ] || { echo "gateway: no default route" >&2; return 1; }

  # (set -e doesn't work inside an "if", so each rule stops the subshell itself.)
  r() { "$ipt" "$@" || { echo "gateway: failed: $ipt $*" >&2; exit 1; }; }
  # Own chains, emptied and refilled, so a restart doesn't add rules twice.
  chain() {  # chain <table> <name> <builtin>
    "$ipt" -t "$1" -N "$2" 2>/dev/null || r -t "$1" -F "$2"
    "$ipt" -t "$1" -C "$3" -j "$2" 2>/dev/null || r -t "$1" -A "$3" -j "$2"
  }
  chain nat LDR_PRE PREROUTING
  # Jobs (and some Testcontainers libraries) take their default gateway for the
  # Docker host and look for published ports there: pass those on to the real one.
  r -t nat -A LDR_PRE -i "$dev" -m addrtype --dst-type LOCAL -p tcp ! --dport 3128 -j DNAT --to-destination "$gw"
  r -t nat -A LDR_PRE -i "$dev" -m addrtype --dst-type LOCAL -j RETURN
  # Web traffic passing through goes into Squid.
  r -t nat -A LDR_PRE -i "$dev" -p tcp --dport 80 -j REDIRECT --to-ports 3129
  r -t nat -A LDR_PRE -i "$dev" -p tcp --dport 443 -j REDIRECT --to-ports 3130
  # DNS goes to the cache Squid uses, so that both get the same addresses.
  r -t nat -A LDR_PRE -i "$dev" -p udp --dport 53 -j REDIRECT --to-ports 53
  r -t nat -A LDR_PRE -i "$dev" -p tcp --dport 53 -j REDIRECT --to-ports 53
  # Everything else is forwarded under this container's address, so replies come
  # back through here rather than straight to the runner.
  chain nat LDR_POST POSTROUTING
  r -t nat -A LDR_POST -o "$dev" -m addrtype ! --src-type LOCAL -j MASQUERADE
  # HTTP/3 (QUIC, UDP 443) can't go through Squid: refuse it, clients fall back to TCP.
  chain filter LDR_FWD FORWARD
  r -A LDR_FWD -p udp --dport 443 -j REJECT
  # Forwarding out of the interface a packet came in on makes Linux tell the sender
  # to use the next hop directly (ICMP redirect), which would route around us.
  chain filter LDR_OUT OUTPUT
  r -A LDR_OUT -p icmp --icmp-type redirect -j DROP
  echo "gateway: on ($ipt, $dev); TCP 80/443 into Squid, DNS into dnsmasq, the rest forwarded"
}

# The DNS cache. It asks the server Docker gave this container. Addresses are kept
# for at least 5 minutes: each change is a moment in which a job may still use the
# old one.
(while true; do
   dnsmasq --keep-in-foreground --conf-file=/dev/null --no-hosts --cache-size=10000 \
           --min-cache-ttl=300 --dns-forward-max=1000 || true
   echo "dnsmasq stopped; starting it again" >&2; sleep 1
 done) &

case "${PROXY_GATEWAY:-true}" in
  0|false|no|off) echo "gateway: off (PROXY_GATEWAY)" ;;
  *) if (setup_gateway); then touch "$GATEWAY_READY"
     else echo "gateway: not set up; runners use the proxy only through its variables" >&2; fi ;;
esac

rm -f /run/squid.pid
squid -N -z -f /etc/squid/squid.conf      # create cache folders if missing
# Statistics, clean-up and the API. Caching goes on without it if it fails.
(while true; do manager serve || true; echo "cache manager stopped; starting it again" >&2; sleep 5; done) &
exec squid -N -d 1 -f /etc/squid/squid.conf
