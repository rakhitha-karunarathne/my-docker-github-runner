# Web jobs: the system libraries browsers need, so "npx playwright install --with-deps"
# has nothing left to install. The browser itself stays in the repo's ~/.cache volume,
# because its version belongs to the repo's Playwright version.
ARG BASE=gh-runner:latest
FROM ${BASE}
ARG PLAYWRIGHT_BROWSERS="chromium"
USER root
# The runner brings its own Node, used here only to ask Playwright for the package list.
RUN set -eux; \
    PATH="$(ls -d /home/runner/externals/node*/bin | grep -v alpine | tail -1):$PATH"; \
    export DEBIAN_FRONTEND=noninteractive HOME=/tmp/pw; mkdir -p "$HOME"; \
    npx --yes playwright install-deps $PLAYWRIGHT_BROWSERS; \
    rm -rf /tmp/pw /var/lib/apt/lists/*
USER runner
# These jobs don't use the Android SDK, so their first start needn't copy it to a cache volume.
LABEL ldr.skip-caches="android-sdk"
