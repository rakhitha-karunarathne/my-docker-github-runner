# Android jobs. The standard image has the Android SDK on x64, so this adds nothing: it makes
# "android" a job type, which only the hosts that list it in RUNNER_IMAGES take.
ARG BASE=gh-runner:latest
FROM ${BASE}
RUN [ -d "$ANDROID_HOME/cmdline-tools" ] || { \
      echo "The standard image has no Android SDK (needs x64 and INSTALL_ANDROID=auto): take android out of RUNNER_IMAGES" >&2; exit 1; }
