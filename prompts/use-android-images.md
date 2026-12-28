# Task: run this repo's Android builds and emulator tests on my local runner

You are a coding agent working in a single git repository with an Android project. Change its
GitHub Actions workflows so that builds and unit tests run in my `android` runner image, and
tests on a device run in my `android-emulator` image. Keep the change minimal and reviewable.

If this repo's other CI isn't on my local runner yet, `migrate-ci-to-local-runner.md` covers that.
This prompt is only about the Android jobs.

## Hard rules (stop if any fail)
1. **Private repos only.** Run `gh repo view --json visibility -q .visibility`. If the result isn't
   `PRIVATE`, stop and change nothing: my runner refuses public repos. If you can't run it, ask me.
2. Ask me whether the `android` and `android-emulator` images are built on my runners. A job whose label
   has no image is never picked up.
3. Don't change triggers, secrets, permissions, signing or deploy targets.
4. Only touch files under `.github/workflows/` and `.github/actions/`, and the CI policy in `AGENTS.md`
   if it says emulators can't run locally. If tests fail for a reason in the app or
   its Gradle files, tell me instead of changing those.
5. Don't commit or push unless I ask. Show me the diff and a summary.

## The two images

| Label in `runs-on` | Use it for | Has |
|---|---|---|
| `android` | builds, lint, unit tests (`assemble*`, `bundle*`, `test*`, `lint*`) | JDK 21, Android SDK: platform 37.0, build tools 37.0.0 |
| `android-emulator` | only tests on a device (`connected*AndroidTest`, Maestro, Appium, ...) | the same, plus the emulator, platforms 29, 34, 35 and 36, build tools 34.0.0, 35.0.0 and 36.0.0, and virtual devices for **Android 10 (API 29), 14 (34), 15 (35) and 16 (36)** |

- A job takes at most one of these labels. Neither needs `x64` as well.
- `ANDROID_HOME` is set and the licenses are accepted, so leave out `android-actions/setup-android`.
  Gradle installs any other platform or build tools by itself.
- Each job gets a fresh Ubuntu 24.04 container with user `runner` and passwordless `sudo`.
- `~/.gradle` and the JDKs from `setup-java` are kept between jobs, so don't restore
  them from GitHub's cache.
- **Only one `android-emulator` job runs at a time on each machine**; others wait. So keep long builds
  and unit tests out of those jobs, and don't make a big matrix.
- An emulator job has at least 8 GB of memory and 4 CPUs. The emulator itself uses about 3 GB.

## `start-emulator`
A command in the `android-emulator` image:

```
start-emulator [29|34|35|36] [extra emulator options]
```

It boots the virtual device without a window, waits until Android and its home screen are up (usually 1 to 2
minutes), turns off animations and the "isn't responding" dialogs, and unlocks the screen. The emulator then stays up for the job's next steps and stops with the
job. If it can't boot, the step fails and prints the end of the log. The whole log is
`$RUNNER_TEMP/emulator-<api>.log`. `EMULATOR_BOOT_SECONDS` changes the time limit (600).

It replaces these, which must not run locally:
- `reactivecircus/android-emulator-runner`
- the step that writes udev rules for KVM (`99-kvm4all.rules`, `udevadm ...`): it fails in the container
- steps that install system images, create AVDs, or cache AVDs

## Workflow to aim for
Adapt the names, Gradle tasks, module paths and Java version to this repo:

```yaml
jobs:
  build:
    runs-on: ${{ vars.USE_GITHUB_RUNNER == 'true' && 'ubuntu-latest' || fromJSON('["self-hosted","local-docker","android"]') }}
    timeout-minutes: 45
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with: { distribution: temurin, java-version: '21' }   # what the project needs; no `cache: gradle`
      - uses: gradle/actions/setup-gradle@v4
        with:
          cache-disabled: ${{ runner.environment == 'self-hosted' }}
      - run: ./gradlew lintDebug testDebugUnitTest assembleDebug

  device-tests:
    needs: build
    runs-on: ${{ vars.USE_GITHUB_RUNNER == 'true' && 'ubuntu-latest' || fromJSON('["self-hosted","local-docker","android-emulator"]') }}
    timeout-minutes: 45
    strategy:
      fail-fast: false
      matrix:
        api: [34, 35]
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-java@v4
        with: { distribution: temurin, java-version: '21' }
      - uses: gradle/actions/setup-gradle@v4
        with:
          cache-disabled: ${{ runner.environment == 'self-hosted' }}

      # Local runner
      - name: Start the emulator
        if: runner.environment == 'self-hosted'
        run: start-emulator ${{ matrix.api }}
      - name: Device tests
        if: runner.environment == 'self-hosted'
        run: ./gradlew connectedDebugAndroidTest

      # GitHub-hosted runner, only with USE_GITHUB_RUNNER=true
      - name: Let the emulator use KVM
        if: runner.environment == 'github-hosted'
        run: |
          echo 'KERNEL=="kvm", GROUP="kvm", MODE="0666", OPTIONS+="static_node=kvm"' | sudo tee /etc/udev/rules.d/99-kvm4all.rules
          sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=kvm
      - name: Device tests (GitHub-hosted)
        if: runner.environment == 'github-hosted'
        uses: reactivecircus/android-emulator-runner@v2
        with:
          api-level: ${{ matrix.api }}
          arch: x86_64
          script: ./gradlew connectedDebugAndroidTest

      - name: Keep the reports of a failed run
        if: failure()
        uses: actions/upload-artifact@v4
        with:
          name: device-tests-${{ matrix.api }}
          path: |
            **/build/reports/androidTests/
            **/build/outputs/androidTest-results/
            ${{ runner.temp }}/emulator-*.log
```

- If the workflow already pins other versions of these actions, keep those.
- Choose the API levels with me. Every one adds a whole job to the queue for the emulator, so two are
  usually enough: the oldest that matters to the app (`29`, if `minSdk` is 29 or lower) and the one it targets
  (`targetSdk`). If the repo tests on one level now, keep one and suggest the second to me.
- If the repo has no GitHub-hosted fallback and I don't want one, leave out the two GitHub-hosted steps
  and use `runs-on: [self-hosted, local-docker, android-emulator]`.
- If memory gets tight, keep `org.gradle.jvmargs` at `-Xmx3g` or less in CI.

## What won't work here
Keep such jobs on GitHub-hosted runners, marked `# runner: github-hosted (<reason>)`, and tell me:
- **Google Play services** (Maps, Firebase Cloud Messaging, Google sign-in, ...): the devices have plain Android
  without them. Check the dependencies for `play-services` and `firebase`, and tell me which *tests*
  really need them. I can build the image with Google's version instead.
- **Another Android version** than 10, 14, 15 or 16. I can add it to the image.
- **Real hardware**, such as Bluetooth or NFC, and tests that check graphics speed: graphics are drawn in software.
- **ARM-only native code:** the devices are x86_64. If the app has `.so` files, check that it builds for `x86_64`.

## Details that matter
- From inside the emulator, `10.0.2.2` is the job's own container: a test server started in a step
  (`./server &`) is there. For a server in a Docker container that the job started, don't
  assume an address: containers run on the host's Docker, not inside the job. Point it out to me
  if tests need it.
- The emulator has a simulated SIM and mobile network, but they can come up some seconds after Android has
  booted. A test that needs them should wait for `adb shell getprop gsm.sim.state` to be `LOADED` first.
- The emulator connects to the internet directly, so HTTPS works in the app without extra certificates.
- If a test is flaky only on the emulator, give it a longer timeout rather than a retry loop
  around the whole job.

## Check your work
1. Validate the YAML, with `actionlint` if you have it.
2. No local step uses `android-emulator-runner`, `udevadm`, `avdmanager` or `setup-android`.
3. Every Android job has exactly one of the two labels and a `timeout-minutes`.
4. Tell me: which jobs changed, which label each has, which stay on GitHub-hosted runners and why,
   and which tests may need Google Play services.
5. You can't prove that it works without a run. After I push, check the first one with
   `gh run view <id> --log-failed`, and for a boot problem read the uploaded emulator log.
