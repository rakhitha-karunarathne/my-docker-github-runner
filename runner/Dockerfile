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

# ---- Android SDK ----------------------------------------------------------
# Jobs run in a fresh container every time, so the SDK is baked in here
# instead of being downloaded by every Android job. A JDK is included because
# sdkmanager needs one; workflows can still pick their own with setup-java.
# The SDK folder belongs to the runner user and the licenses are accepted, so
# Gradle (AGP) can install any other SDK package a project asks for by itself.
# Change the versions with build args, e.g.
#   docker compose --profile build-only build --build-arg ANDROID_PACKAGES="platform-tools platforms;android-36"
ARG ANDROID_CMDLINE_TOOLS=17093898
ARG ANDROID_PACKAGES="platform-tools platforms;android-37.0 build-tools;37.0.0"
ENV ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
ENV PATH=$PATH:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openjdk-21-jdk-headless unzip; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p "$ANDROID_HOME/cmdline-tools"; \
    curl -fsSL "https://dl.google.com/android/repository/commandlinetools-linux-${ANDROID_CMDLINE_TOOLS}_latest.zip" -o /tmp/clt.zip; \
    unzip -q /tmp/clt.zip -d /tmp/clt; \
    mv /tmp/clt/cmdline-tools "$ANDROID_HOME/cmdline-tools/latest"; \
    rm -rf /tmp/clt /tmp/clt.zip; \
    chown -R runner:runner "$ANDROID_HOME"

USER runner
RUN set -eux; \
    yes | sdkmanager --licenses > /dev/null; \
    if [ -n "$ANDROID_PACKAGES" ]; then sdkmanager --install $ANDROID_PACKAGES; fi; \
    rm -rf /home/runner/.android/cache
# The dispatcher mounts persistent per-repo cache volumes on these folders (and on
# $ANDROID_HOME). Docker copies a folder's owner and contents into a new, empty
# volume, so they must exist here, owned by runner, for jobs to write to them.
RUN mkdir -p /home/runner/.gradle /home/runner/_work/_tool /home/runner/.cache \
             /home/runner/.npm /home/runner/.m2
WORKDIR /home/runner
# Last, so changing it doesn't rebuild the layers above.
COPY --chmod=755 entrypoint.sh /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
