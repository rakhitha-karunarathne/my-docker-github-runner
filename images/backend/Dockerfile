# Backend jobs: Maven and a C compiler, on top of the standard image's OpenJDK 21 and Docker.
ARG BASE=gh-runner:latest
FROM ${BASE}
USER root
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends maven build-essential; \
    rm -rf /var/lib/apt/lists/*
USER runner
# These jobs don't use the Android SDK, so their first start needn't copy it to a cache volume.
LABEL ldr.skip-caches="android-sdk"
