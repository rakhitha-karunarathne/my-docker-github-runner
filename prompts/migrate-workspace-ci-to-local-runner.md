# Task: move CI in every repo of this workspace onto my local Docker runner

<!-- Works with any coding agent (Claude Code, Grok Build, etc.).
     Open the agent at the WORKSPACE ROOT (the folder containing several repos)
     and paste everything below this comment. -->

You are a coding agent working in a workspace folder that contains several git
repositories. Apply the same CI migration to every eligible repo, safely and
one repo at a time. If you can run shell commands, use them. If you can't,
ask me to run them and paste the output; never guess.

## The per-repo rules
The per-repo rules are in my single-repo prompt:
`D:\dev\local_docker_github_runner\prompts\migrate-ci-to-local-runner.md`

Read that file first; it's the **rulebook for every repo**. It covers the
private-only check, the `runs-on` switch, toolchain setup, `services:` and
`container:` replacements, Android, the `AGENTS.md` policy, the
`runner-policy.yml` guard, and runner images (job type labels, and an image for one repo). If you can't read that path, stop and ask me to
paste it. Don't improvise the rules. Where this workspace prompt says something
different (git handling, approval, output), this prompt wins.

## Hard rules (in addition to the rulebook)
1. **Private repos only.** Check each repo's visibility on GitHub
   (`gh repo view <owner>/<name> --json visibility -q .visibility`). Anything
   other than `PRIVATE`, or any error, means **skip that repo and change nothing in it**.
2. **Only owners my runner serves:** `rakhitha-karunarathne`, `enhancer-labs`.
   A repo owned by anyone else (forks, collaborator repos, third-party clones) is
   skipped, because jobs there would wait forever.
3. **Never lose my work.** If a repo has uncommitted changes, an in-progress
   merge/rebase, or a detached HEAD, **skip it** and report it. Don't stash,
   reset, or switch branches in it.
4. **No commits, no pushes, no PRs** unless I approve them in phase 3.
5. Don't touch anything outside the repos' `.github/` folders and agent
   instruction files (`AGENTS.md`, `CLAUDE.md`, and similar), except as the
   rulebook allows.

## Phase 1: discover and plan (no changes yet)
1. Find git repos under the workspace root: directories containing `.git`, up to
   4 levels deep. Skip `node_modules`, `vendor`, `build`, `.gradle`, `Pods` and
   other dependency or build folders. Treat **git submodules** as part of their
   parent unless they are themselves eligible repos (then list them separately and
   note the submodule relationship).
2. For each repo collect:
   - path, `origin` URL → GitHub `owner/name` (non-GitHub or missing remote → skip)
   - visibility (rule 1) and owner (rule 2)
   - working-tree state (rule 3), current branch, default branch
   - workflows: each job's current `runs-on`, and whether it uses `services:`,
     `container:`, an Android emulator (local only in the `android-emulator` image, rulebook section 3b), or macOS/Windows
   - **cross-repo links:** reusable workflows (`uses: owner/repo/.github/workflows/x.yml@ref`)
     and composite actions (`uses: owner/repo/path@ref`) pointing at other repos in
     this workspace
   - existing agent instruction files (`AGENTS.md`, `CLAUDE.md`, `GROK.md`,
     `.github/copilot-instructions.md`, `.cursor/rules`, …)
3. Show me a **plan table**, then **stop and wait for my OK**:

   | # | Path | GitHub repo | Visibility | State | Workflows / jobs | Planned action |
   |---|------|-------------|-----------|-------|------------------|----------------|

   Planned action is one of: `migrate`, `update` (migrated before, but not up to date with the
   rulebook, for example no job type labels yet), `none: up to date`, `policy-only` (no workflows yet: add only
   `AGENTS.md` + guard so future CI defaults to local), `skip: public`,
   `skip: owner`, `skip: dirty`, `skip: no GitHub remote`, `skip: error <msg>`.
   List the jobs that will stay GitHub-hosted, with the reason (macOS, Windows,
   ARM, emulator, …).

   Also list, per repo, the job type label each job would get (rulebook section 6), and ask me
   once which of those images are built on my runners. Name the repos that may be worth an
   image of their own, with the step times that show it.

   Also list the order you'll process repos in. **Callee repos (reusable
   workflows, shared actions) go before their callers**, and note that callers
   only benefit after the callee change is merged and the `@ref` they use
   points at it. Don't change `@ref`s yourself; list them for me.

## Phase 2: apply (after my OK)
For each repo marked `migrate`, `update` or `policy-only`, in the planned order:
1. Re-check rules 1–3 right before touching it (state may have changed).
2. Create a branch `ci/local-runner` from the repo's **default branch**. If the
   tree is clean and you're on another branch, switch to the default branch
   first and pull only if it's fast-forward. If the branch already exists, stop
   for this repo and report it.
3. Apply the rulebook to this repo. For `policy-only` repos, do only rulebook
   section 5: the `AGENTS.md` policy, the `CLAUDE.md` import and pointers, and
   `runner-policy.yml`.
4. Run the rulebook's policy `grep` check in this repo and record the result.
5. Leave the changes **uncommitted** on that branch and move to the next repo.
   If anything fails, note it, undo nothing silently, and continue with the
   next repo.

Also write a short `AGENTS.md` at the **workspace root**, only if the root is not
itself a repo and doesn't already have one, containing:
`CI runner policy: every repo here follows the "CI runner policy" in its own AGENTS.md (Linux jobs run on my local runner by default).`

## Phase 3: report, then ask
1. **Summary table:** repo → final status → jobs moved local / kept on GitHub
   (with reasons) → branch → policy check result.
2. Per repo: changed files and a short diff summary. Show the full diff only
   when I ask for a specific repo.
3. **Cross-repo follow-ups:** callee repos to merge first, `@ref`s to update.
4. **Runner images:** for each repo worth its own image, the Dockerfile and the three steps from
   rulebook section 6. Then one combined `RUNNER_IMAGES` line. Don't write the Dockerfiles to
   any folder unless I ask.
5. **Capacity note:** all repos share one Docker host (8 CPUs, ~13.6 GB RAM,
   up to 4 concurrent jobs). Flag repos with heavy jobs (Android/Gradle, large
   Docker builds, long test suites) that might compete.
6. Then ask me, as one question: commit on these branches? push? open PRs?
   Do only what I approve, per repo. Use commit message
   `ci: run Linux jobs on local self-hosted runner by default` and add the
   rulebook's test plan to each PR description.
