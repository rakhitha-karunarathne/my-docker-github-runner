#!/bin/bash
# start-emulator [api] [emulator options]: boot this image's virtual device for that API level
# (default 35) without a window, wait until Android is up, and leave it running for the next
# steps. GitHub's runner stops it when the job ends. Log: $EMULATOR_LOG.
set -euo pipefail
api=35
case "${1:-}" in [0-9]*) api="$1"; shift ;; esac
log="${EMULATOR_LOG:-${RUNNER_TEMP:-/tmp}/emulator-$api.log}"
limit="${EMULATOR_BOOT_SECONDS:-600}"

[ -d "$HOME/.android/avd/api$api.avd" ] || {
  echo "No virtual device for API $api. This image has: $(ls "$HOME/.android/avd" | sed -n 's/^api\(.*\)\.avd$/\1/p' | tr '\n' ' ')" >&2; exit 1; }
[ -r /dev/kvm ] && [ -w /dev/kvm ] || {
  echo "This container has no usable /dev/kvm: the job must run with the android-emulator label on a host with KVM." >&2; exit 1; }

# Without the proxy variables: the emulator would send Android's traffic through the caching
# proxy, whose certificate Android doesn't trust.
env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
  setsid "$ANDROID_HOME/emulator/emulator" -avd "api$api" -no-window -no-audio -no-boot-anim -no-snapshot \
  -gpu swiftshader_indirect -camera-back none -camera-front none "$@" > "$log" 2>&1 < /dev/null &
pid=$!
started=$SECONDS
# No "isn't responding" dialogs, which would cover the app under test. Android hides only later ones,
# and on a slow host they come while it boots, so this is tried from the start.
hide_dialogs() { timeout 10 adb -e shell settings put global hide_error_dialogs 1 >/dev/null 2>&1 || true; }
echo "Booting Android (API $api), log: $log"
until [ "$(timeout 10 adb -e shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ]; do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "The emulator stopped while booting. End of its log:" >&2; tail -n 40 "$log" >&2; exit 1
  fi
  if [ $((SECONDS - started)) -ge "$limit" ]; then
    echo "Android isn't up after $limit seconds. End of the emulator's log:" >&2; tail -n 40 "$log" >&2
    kill "$pid" 2>/dev/null || true; exit 1
  fi
  hide_dialogs
  sleep 2
done
hide_dialogs
# What UI tests need: no animations, screen unlocked, and nothing over the home screen
for s in window_animation_scale transition_animation_scale animator_duration_scale; do
  adb -e shell settings put global "$s" 0 || true
done
# Android says it is up before its home screen is. No key press to unlock: if the home screen takes
# more than 5 seconds to take the key, Android reports it as not responding.
home_limit=$((SECONDS + 120))
while :; do
  windows="$(timeout 10 adb -e shell dumpsys window 2>/dev/null | grep -E 'mCurrentFocus=|isKeyguardShowing=' || true)"
  case "$windows" in
    *"Not Responding"*) # one that came before hide_dialogs worked
      timeout 10 adb -e shell am broadcast -a android.intent.action.CLOSE_SYSTEM_DIALOGS >/dev/null 2>&1 || true ;;
    *isKeyguardShowing=true*) timeout 10 adb -e shell wm dismiss-keyguard || true ;;
    *mCurrentFocus=*[Ll]auncher*) break ;;
  esac
  if [ "$SECONDS" -ge "$home_limit" ]; then
    echo "Android's home screen isn't in front after 120 seconds; going on without it. In front:" >&2
    echo "$windows" >&2; break
  fi
  sleep 1
done
echo "Android $(adb -e shell getprop ro.build.version.release | tr -d '\r') is up after $((SECONDS - started)) seconds"
