#!/bin/bash
# add-android-device <api>: install that Android version's system image and platform, and make
# the virtual device "api<api>" for start-emulator. Used to build this image.
# EMULATOR_TARGET: "default" (plain Android) or "google_apis" (with Google Play services).
set -euo pipefail
api="${1:?usage: add-android-device <api>}"
image="system-images;android-$api;${EMULATOR_TARGET:-default};x86_64"
# These are large downloads, and one that breaks off isn't resumed: try again.
for try in 1 2 3 4 5; do
  sdkmanager --install "platforms;android-$api" "$image" && break
  [ "$try" -lt 5 ] || { echo "Could not install $image" >&2; exit 1; }
  echo "Download failed, trying again ($try)" >&2; sleep $((try * 10))
done
echo no | avdmanager create avd -n "api$api" -k "$image" -d pixel_5
printf '%s\n' hw.cpu.ncore=4 hw.ramSize=2048 hw.keyboard=yes hw.audioInput=no hw.audioOutput=no \
  >> "$HOME/.android/avd/api$api.avd/config.ini"
rm -rf "$HOME/.android/cache"
