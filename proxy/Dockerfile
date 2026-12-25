# Caching HTTP/HTTPS proxy for the runners (Squid, built with OpenSSL so it can
# decrypt HTTPS and cache it). See squid.conf for what is cached and what isn't.
# It is also the runners' network gateway (iptables): web traffic from tools that
# ignore the proxy variables is redirected into Squid, everything else forwarded.
FROM ubuntu:24.04

RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        squid-openssl openssl ca-certificates iptables iproute2 dnsmasq-base python3-minimal libpython3-stdlib; \
    rm -rf /var/lib/apt/lists/*

COPY squid.conf /etc/squid/squid.conf.template
COPY --chmod=755 entrypoint.sh /entrypoint.sh
COPY --chmod=755 store-id.sh /usr/local/bin/ldr-store-id
COPY cache_manager.py /usr/local/lib/ldr/cache_manager.py

# cache, CA (private), CA certificate (public, mounted into runners), cache
# statistics and settings, and the cache manager's socket (shared with the dispatcher)
VOLUME ["/var/spool/squid", "/var/lib/ldr-proxy/ca", "/var/lib/ldr-proxy/public", "/var/lib/ldr-proxy/state", "/run/ldr-cache"]
# The agent's Docker clean-up keeps images with this label.
LABEL ldr.keep=true
# 3128: explicit proxy; 3129/3130: intercepted HTTP/HTTPS (gateway only)
EXPOSE 3128
ENTRYPOINT ["/entrypoint.sh"]
