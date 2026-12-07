# Official GitHub Actions runner image (includes docker CLI + buildx).
FROM ghcr.io/actions/actions-runner:latest

USER root
ARG COMPOSE_VERSION=latest
RUN set -eux; \
    arch="$(uname -m)"; \
    plugdir=/usr/local/lib/docker/cli-plugins; mkdir -p "$plugdir"; \
    if [ "$COMPOSE_VERSION" = "latest" ]; then \
      url="https://github.com/docker/compose/releases/latest/download/docker-compose-linux-${arch}"; \
    else \
      url="https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-${arch}"; \
    fi; \
    curl -fsSL "$url" -o "$plugdir/docker-compose"; \
    chmod +x "$plugdir/docker-compose"
COPY --chmod=755 entrypoint.sh /entrypoint.sh

USER runner
WORKDIR /home/runner
ENTRYPOINT ["/entrypoint.sh"]
