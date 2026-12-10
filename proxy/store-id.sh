#!/bin/bash
# Squid store-ID helper. GitHub release downloads (JDKs from setup-java, Gradle
# toolchains, many CLI tools) redirect to a signed URL whose query string changes
# on every request, so they would never be found in the cache. The path holds the
# asset's own ID and an asset never changes, so cache them by URL without the query.
while read -r url _; do
  case "$url" in
    https://release-assets.githubusercontent.com/*|https://objects.githubusercontent.com/github-production-release-asset*)
      echo "OK store-id=${url%%\?*}" ;;
    *)
      echo "ERR" ;;
  esac
done
