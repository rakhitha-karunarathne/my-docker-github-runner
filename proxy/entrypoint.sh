#!/bin/bash
# Caching proxy: create its CA on first start, then run Squid in the foreground.
set -euo pipefail

CA=/var/lib/ldr-proxy/ca          # private key: stays in this container's volume
PUB=/var/lib/ldr-proxy/public     # CA certificate only: mounted read-only into runners
SPOOL=/var/spool/squid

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
sed -e "s|__CACHE_MB__|${PROXY_CACHE_MB:-50000}|" \
    -e "s|__MEM_MB__|${PROXY_MEMORY_CACHE_MB:-256}|" \
    -e "s|__NO_BUMP__|${PROXY_NO_BUMP:-}|" \
    /etc/squid/squid.conf.template > /etc/squid/squid.conf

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

rm -f /run/squid.pid
squid -N -z -f /etc/squid/squid.conf      # create cache folders if missing
exec squid -N -d 1 -f /etc/squid/squid.conf
