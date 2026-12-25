# Plan: runner images per job type and per repo

**Status: built (sections 1 to 4 and 6), not rolled out.** How to use it:
[README](../README.md#runner-images). Built differently from the plan below:

- The label `ldr.skip-caches` in an image names caches it doesn't need. The `frontend` and
  `backend` images skip the Android SDK's, so their first start doesn't copy it.
- That solves most of what section 5 is for, so the standard image keeps the SDK for now. Images
  other than the standard one have their own `android-sdk` volume.
- `images/android` adds nothing and only checks that the SDK is there. If the standard image
  loses the SDK later, `images/android` must install it.
- Section 8 was decided from what the repos' workflows install: Chromium's system libraries in
  `frontend`; Maven and a C compiler in `backend`. No repo needs its own image yet.

## 1. Goal

Today every job runs in the same image (`gh-runner:latest`, 3.5 GB on x64), which holds the
Android SDK whether the job needs it or not. Let jobs use different images:

- **per job type**: frontend, backend and Android jobs each get what they need, also when they
  are jobs of one workflow;
- **per repo**: a repo that needs more tools has them ready, without making other runners bigger.

A job that asks for nothing special keeps using the standard image, so existing workflows work
unchanged.

## 2. How a job gets its image

A job type is a label in `runs-on`:

```yaml
jobs:
  web:
    runs-on: [self-hosted, local-docker, frontend]
  api:
    runs-on: [self-hosted, local-docker, backend]
  app:
    runs-on: [self-hosted, local-docker, android]
```

A repo can have its own image without any change to its workflows. The first match wins:

1. this repo's image for the job's type,
2. the job type's image,
3. this repo's image for jobs without a type,
4. the standard image.

The repo rules are set on the dispatcher, in the dashboard, for example:

| Repo | Job type | Image |
|---|---|---|
| `me/shop` | `backend` | `shop-backend` |
| `me/shop` | (none) | `shop` |

A job may have at most one job type label.

## 3. Defining images

One folder per image in this project. The folder's name is the image's name, and also the
job type if it is used as a label:

```
images/
  android/Dockerfile
  frontend/Dockerfile
  backend/Dockerfile
  shop-backend/Dockerfile
```

Each builds on the standard image, so the runner, entrypoint and caching proxy keep working,
and the shared part is stored only once per host:

```dockerfile
FROM gh-runner:latest
USER root
RUN apt-get update && apt-get install -y --no-install-recommends maven && rm -rf /var/lib/apt/lists/*
USER runner
```

The images live here and not in the job repos on purpose. Building one runs its commands on
the Docker host, outside the checks that jobs get, so only someone who manages the runners
should be able to change it.

`RUNNER_IMAGES` in each host's `.env` lists the images it builds, for example
`RUNNER_IMAGES=frontend,backend` on the Orange Pis and `RUNNER_IMAGES=android,frontend,backend`
on Windows. The deploy scripts build the standard image first, then these. ARM64 hosts build
their own ARM64 versions from the same files.

## 4. What changes in the dispatcher and agent

- **Agent**: reports the names of the images it has. A start names an image, and the agent
  only accepts one from its own list, never an arbitrary image reference.
- **Which jobs are taken**: a job type label is accepted if at least one host has its image.
  If none has, the dashboard says so; otherwise the job would wait with no explanation.
- **Choosing a host**: only hosts that have the image. Then as today.
- **Labels of a runner**: a runner registers with the usual labels plus only its own job type.
  Today every runner has every label, so GitHub could give an Android job to a backend runner.
- **Counting runners**: free runners are matched to waiting jobs by label. Today only their
  number is compared, so a free backend runner would hide a waiting Android job.
- **Cache volumes**: the `android-sdk` cache is filled from the image that uses it first. A
  backend image without the SDK would leave it empty for the Android jobs of the same repo.
  It becomes a cache of the Android image only. The download caches (Gradle, Maven, npm,
  tools) stay shared between the images of a repo.
- **Clean-up**: keeps all images in `RUNNER_IMAGES`, using the existing `ldr.keep` label.
- **Dashboard**: the image of each runner, the images on each host with their build date, and
  the repo rules.

GitHub may still give a job *without* a type to a free typed runner, because its labels
match. The job runs, since every image contains the standard one, but it may miss the tools of
that repo's own image. Repos with their own image should therefore give all their jobs a type,
or none of them.

## 5. Making the standard image small

Removing the Android SDK from the standard image is what speeds up the other jobs' first
start: Docker no longer has to copy the SDK into a new cache volume. But an Android job without
the `android` label would then fail. So:

1. Build the `android` image with the standard image unchanged.
2. Add the `android` label to the Android jobs.
3. Set `INSTALL_ANDROID=false`, and have `images/android` install the SDK itself.

## 6. Two dispatchers

Nothing special is needed. The Orange Pi dispatcher has no `android` image, so it leaves
Android jobs to Windows. With `CLAIM_NOW_LABELS=android`, Windows starts them without the
delay that lets the Orange Pis go first. Backend and frontend jobs run on either side.

## 7. Order of work

1. Images folder, `RUNNER_IMAGES`, and building them in both deploy scripts.
2. Agent reports its images; starts name one; hosts chosen by image.
3. Labels per runner, matching free runners by label, the SDK cache change.
4. Repo rules and the dashboard.
5. `android`, `frontend` and `backend` images; docs; the prompt for migrating a repo.
6. Shrink the standard image (section 5), after the Android jobs have their label.

**Update every dispatcher before adding a job type label to a workflow.** The version without
this feature ignores jobs with labels it doesn't know, so they would wait forever.

## 8. Decisions needed

- What goes into the `frontend` and `backend` images, for example Node, a browser for UI tests,
  Maven, or a fixed JDK.
- Which repos need an image of their own.
