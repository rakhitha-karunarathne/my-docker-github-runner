# Tests on an Android emulator (connectedAndroidTest and the like): the emulator and a ready
# virtual device for each of Android 10 (API 29), 14 (34), 15 (35) and 16 (36). In a job,
# "start-emulator 35" boots one and waits for it. Needs x64 and KVM, see README.md.
ARG BASE=gh-runner:latest
FROM ${BASE}
USER root
# The emulator loads some X11 libraries only when it runs, also without a window.
# kmod: the agent uses this image to load the host's KVM module.
RUN set -eux; \
    [ -d "$ANDROID_HOME/cmdline-tools" ] || { \
      echo "The standard image has no Android SDK (needs x64 and INSTALL_ANDROID=auto): take android-emulator out of RUNNER_IMAGES" >&2; exit 1; }; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      kmod libx11-xcb1 libpulse0 libnss3 libxcomposite1 libxcursor1 libxi6 libxtst6 libxkbfile1 libgl1; \
    rm -rf /var/lib/apt/lists/*
USER runner
RUN for try in 1 2 3 4 5; do \
      sdkmanager --install emulator "build-tools;34.0.0" "build-tools;35.0.0" "build-tools;36.0.0" && exit 0; \
      sleep $((try * 10)); \
    done; exit 1
# "default" (plain Android) or "google_apis" (with Google Play services)
ARG EMULATOR_TARGET=default
COPY --chmod=755 add-android-device.sh /usr/local/bin/add-android-device
# A layer per Android version, so adding one doesn't download the others again. About 2 GB each.
RUN add-android-device 34
RUN add-android-device 35
RUN add-android-device 29
RUN add-android-device 36
# ip: the agent uses this image to give the runner an IPv6 address, see connect_emulator_modem
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends iproute2 \
    && rm -rf /var/lib/apt/lists/*
USER runner
COPY --chmod=755 start-emulator.sh /usr/local/bin/start-emulator
# For the agent (see ImageNeeds in dispatcher.py): give the runner /dev/kvm, at least this much
# memory and CPU if runners are limited, and run only so many of these at a time on one host.
LABEL ldr.kvm="true" ldr.min-memory="8g" ldr.min-cpus="4" ldr.max-runners="1"
# The SDK is used straight from the image: a copy per repo and slot would be several GB each.
LABEL ldr.skip-caches="android-sdk"
# Android doesn't trust the caching proxy's certificate, so its traffic must not go through it.
# Tools in the job still use the proxy, through the proxy variables.
LABEL ldr.no-gateway="true"
