# CLAUDE.md

Local Docker-based GitHub Actions runner system for private repos: a Python dispatcher
(`dispatcher/dispatcher.py`, tests in `dispatcher/tests/`) that has an agent on each Docker host
(`dispatcher.py agent`) start ephemeral JIT runner containers (`runner/`), a Squid caching proxy (`proxy/`), a Docker Hub registry mirror,
`docker-compose.yml` (profiles `dispatcher` and `agent`), `deploy.cmd` and `deploy.sh`, and docs in `README.md` and `docs/`.

## graphify

This project has a knowledge graph at `graphify-out/` covering the code, the docs and how they relate.

- **Use it in every session.** If the `graphify` command is missing, tell the user and install it: the
  package is `graphifyy` (two y's), for example `uv tool install graphifyy` or
  `python -m pip install graphifyy` (Python 3.11.5 to 3.14), then `graphify install` for the `/graphify` skill.
- If `graphify-out/graph.json` is missing, as on a fresh clone, build it with `/graphify .` before
  answering broader questions about the code. Until then, `graphify update .` gives a code-only graph for free.
- When `graphify-out/graph.json` exists, start codebase questions (architecture, file relationships, "how does X work") with `graphify query "<question>"`, then read the source lines it points to. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for a single concept.
- If the output says TRUNCATED, raise `--budget N` (default 2000 tokens) or narrow the question.
- Read `graphify-out/GRAPH_REPORT.md` for broad architecture review.
- The graph can be stale or incomplete. Confirm against the source before relying on a relationship or editing code.

Keeping it current:

- After changing code, run `graphify update .` (no LLM cost).
- After changing docs or dashboard HTML (`README.md`, `docs/`, `prompts/`, `dispatcher/web/`), run `/graphify . --update` (uses tokens).
- If graphify refuses to shrink the graph after code was deleted, run `graphify update . --force`.
- `graphify-out/` is git-ignored because it holds machine-specific paths. On a fresh clone, build it with `/graphify .`.
