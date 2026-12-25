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

# ---- Java and the Android SDK -----------------------------------------------
# Jobs run in a fresh container every time, so the SDK is baked in here
# instead of being downloaded by every Android job. A JDK is included because
# sdkmanager needs one; workflows can still pick their own with setup-java.
# The SDK folder belongs to the runner user and the licenses are accepted, so
# Gradle (AGP) can install any other SDK package a project asks for by itself.
# INSTALL_ANDROID: auto (only on x64: Google's Linux build tools are x64 programs),
# true or false. Without the SDK, its folder is there but empty, because the
# per-repo cache volume is mounted on it. Set these in .env, or with build args.
ARG INSTALL_ANDROID=auto
ARG ANDROID_CMDLINE_TOOLS=17093898
ARG ANDROID_PACKAGES="platform-tools platforms;android-37.0 build-tools;37.0.0"
ENV ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    JAVA_HOME=/usr/lib/jvm/java-21-openjdk
ENV PATH=$PATH:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$INSTALL_ANDROID:$arch" in \
      auto:amd64|true:amd64) android=1 ;; \
      auto:*|false:*) android= ;; \
      true:*) echo "INSTALL_ANDROID=true needs an x64 host: the Android build tools don't run on $arch" >&2; exit 1 ;; \
      *) echo "INSTALL_ANDROID must be auto, true or false, not '$INSTALL_ANDROID'" >&2; exit 1 ;; \
    esac; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openjdk-21-jdk-headless unzip; \
    rm -rf /var/lib/apt/lists/*; \
    ln -s "java-21-openjdk-$arch" /usr/lib/jvm/java-21-openjdk; \
    mkdir -p "$ANDROID_HOME"; \
    if [ -n "$android" ]; then \
      mkdir -p "$ANDROID_HOME/cmdline-tools"; \
      curl -fsSL "https://dl.google.com/android/repository/commandlinetools-linux-${ANDROID_CMDLINE_TOOLS}_latest.zip" -o /tmp/clt.zip; \
      unzip -q /tmp/clt.zip -d /tmp/clt; \
      mv /tmp/clt/cmdline-tools "$ANDROID_HOME/cmdline-tools/latest"; \
      rm -rf /tmp/clt /tmp/clt.zip; \
    fi; \
    chown -R runner:runner "$ANDROID_HOME"

USER runner
RUN set -eux; \
    [ -d "$ANDROID_HOME/cmdline-tools" ] || exit 0; \
    yes | sdkmanager --licenses > /dev/null; \
    if [ -n "$ANDROID_PACKAGES" ]; then sdkmanager --install $ANDROID_PACKAGES; fi; \
    rm -rf /home/runner/.android/cache
# The dispatcher mounts persistent per-repo cache volumes on these folders (and on
# $ANDROID_HOME). Docker copies a folder's owner and contents into a new, empty
# volume, so they must exist here, owned by runner, for jobs to write to them.
RUN mkdir -p /home/runner/.gradle /home/runner/_work/_tool /home/runner/.cache \
             /home/runner/.npm /home/runner/.m2
WORKDIR /home/runner
# The agent's Docker clean-up keeps images with this label.
LABEL ldr.keep=true
# Last, so changing them doesn't rebuild the layers above.
COPY --chmod=755 docker-label.sh /usr/local/bin/docker
COPY --chmod=755 entrypoint.sh /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
