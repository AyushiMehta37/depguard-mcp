# depguard-mcp

**Upgrade dependencies with confidence, not guesswork.**

DepGuard is an open-source [MCP](https://modelcontextprotocol.io) server that helps AI coding assistants (Claude Code, Codex, Cursor) upgrade Python dependencies. Every answer comes from real evidence: uv's resolver, PyPI metadata, static analysis of both package versions and your code, and your own test suite. No paid LLM API, no frontend.

```
You:     Can I upgrade flask to 3.0?
Claude:  (check_upgrade) Yes, dependency-wise. 3 packages change: flask 2.2.5 -> 3.0.0,
         werkzeug 2.2.3 -> 3.1.9 (forced: flask 3 needs werkzeug>=3), blinker added.
         Edit requirements.txt: flask==3.0.0, werkzeug==3.1.9.
         (check_breaking_changes) But app.py:2 imports werkzeug.urls.url_quote, removed in 3.0.
```

## What it does

| Tool | Answers | Side effects |
|---|---|---|
| `scan_dependencies` | What is installed, direct or transitive, from which file, and what is outdated? | none |
| `get_dependency_graph` | Who depends on X, what does X pull in, what constraints do parents put on X? | none |
| `check_upgrade` | Can I upgrade X (to version V)? What else changes? Which manifest lines must change? | none |
| `simulate_upgrade` | Same for several packages at once, optionally with the resulting pin list | none |
| `find_compatible_versions` | Newest version of X that resolves today, verified by uv, and why newer ones fail | none |
| `explain_conflict` | Why can't I upgrade X? Who requires what? A verified fix (e.g. "upgrade requests to 2.32.3 too") | none |
| `check_breaking_changes` | Which removed, renamed or changed APIs of X does *my code* use, with file:line? | downloads two distributions to a cache |
| `validate_upgrade` | Do my tests still pass after the upgrade? Per-test before/after diff | installs packages and runs tests in temp copies, **only after approval** |
| `generate_upgrade_plan` | Bring everything up to date in low-risk, resolver-verified steps | none |

Every response is structured (Pydantic), includes `evidence` (the uv command, PyPI field, lockfile entry, AST location or test id) and keeps two verdicts apart:

- **dependency compatibility**: does a consistent set of versions exist? (uv decides)
- **application compatibility**: does your code still work? (`untested` until static analysis or tests say otherwise)

## How it works

- **Reuses uv** for all resolution. uv projects use `uv lock --upgrade-package` on a temporary copy; requirements projects use `uv pip compile --universal`. Your pins are kept as hard pins, and only the pins uv names in a conflict are freed, so an upgrade moves the fewest packages possible.
- **Never writes to your project.** Simulations run in a temp directory holding only dependency files. Tests run in temp copies with fresh environments.
- **Static API diff, no imports.** `check_breaking_changes` downloads both releases (checksum-verified) and parses them with Python's `ast`, then intersects removed or changed APIs with what your code uses.
- **Caches** PyPI metadata and resolutions in SQLite (`~/.cache/depguard`).

See [docs/DESIGN.md](docs/DESIGN.md) for the research, architecture diagram, plan and acceptance criteria.

## Install

Requires [uv](https://docs.astral.sh/uv/) on PATH and Python 3.10+.

```bash
uvx --from git+https://github.com/AyushiMehta37/depguard-mcp depguard-mcp --help
```

Or from a local clone:

```bash
uv tool install /path/to/depguard-mcp
```

## Connect it to your assistant

`--root` limits which directories the server may read (repeatable; default: the directory it starts in).

**Claude Code**

```bash
claude mcp add depguard -- uvx --from git+https://github.com/AyushiMehta37/depguard-mcp depguard-mcp --root /path/to/projects
```

**Codex** (`~/.codex/config.toml`)

```toml
[mcp_servers.depguard]
command = "uvx"
args = ["--from", "git+https://github.com/AyushiMehta37/depguard-mcp", "depguard-mcp", "--root", "/path/to/projects"]
```

**Cursor** (`.cursor/mcp.json` in the project, or `~/.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "depguard": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/AyushiMehta37/depguard-mcp", "depguard-mcp", "--root", "${workspaceFolder}"]
    }
  }
}
```

**Docker**

```bash
docker build -t depguard-mcp .
docker run -i --rm -v "$PWD:/workspace" depguard-mcp
```

## Things to ask

- "Which dependencies can I safely upgrade?" → `generate_upgrade_plan`
- "Why can't I upgrade urllib3 to 2.x?" → `explain_conflict`
- "Which other packages will be affected if I upgrade flask?" → `get_dependency_graph`, `check_upgrade`
- "Find the latest compatible versions." → `find_compatible_versions`
- "Identify breaking changes affecting my code." → `check_breaking_changes`
- "Validate these upgrades without modifying my project." → `validate_upgrade`

## Approval for tests

`validate_upgrade` is the only tool with side effects. The first call returns the exact actions (copy size, number of packages to install, the test command, timeouts) and a one-time token:

```json
{"status": "approval_required", "approval_token": "1766...", "actions": ["Copy the project (42 files, 0.3 MB)...", "..."]}
```

The assistant must show these to you. Only a second call with the same arguments and that token runs anything. Tokens are HMAC-signed, bound to the exact request, single-use and expire after 10 minutes.

## Security

- Paths are resolved (symlinks followed) and must sit inside an allowed root.
- Only package names and versions go over the network (PyPI JSON API, distribution downloads, changelog URLs from package metadata). Source code is never sent anywhere; usage results contain symbol names and file:line only.
- Credentials in index URLs and common token formats are redacted from all output. Subprocesses get a scrubbed environment (PATH, locale, proxy, uv/pip index settings); cloud and app secrets are not passed through.
- Private indexes work through uv's normal configuration (`UV_INDEX_URL`, `[tool.uv.index]`).

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DEPGUARD_ALLOWED_ROOTS` | working directory | Allowed project roots, `:`-separated (`;` on Windows) |
| `DEPGUARD_CACHE_DIR` | `~/.cache/depguard` | SQLite cache and downloaded distributions |
| `DEPGUARD_PYPI_URL` | `https://pypi.org` | JSON API base for metadata |
| `DEPGUARD_RESOLVE_TIMEOUT` | 180 | Seconds per uv resolution |
| `DEPGUARD_TEST_TIMEOUT` | 900 | Seconds per test run |
| `DEPGUARD_HTTP_TIMEOUT` | 20 | Seconds per HTTP request |
| `DEPGUARD_METADATA_TTL` | 3600 | Cache lifetime for project metadata |

## Benchmarks

```bash
uv run python benchmarks/run.py
uv run python benchmarks/run.py --repo https://github.com/pallets/flask
```

Runs the labelled scenarios in [benchmarks/scenarios/scenarios.toml](benchmarks/scenarios/scenarios.toml) cold and warm and reports conflict detection accuracy, recommendation accuracy, breaking-change recall, resolution time and unnecessary changes avoided versus a naive fresh resolve. See [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

## Development

```bash
uv sync
uv run pytest -m "not network"   # offline unit tests
uv run pytest                    # plus scenarios against real PyPI + uv
uv run ruff check . && uv run ruff format --check .
```

## Limitations

See [docs/LIMITATIONS.md](docs/LIMITATIONS.md). In short: static analysis cannot see dynamic attribute access, C extensions or behaviour changes; Poetry and Pipenv lockfiles are not read yet; only the main requirements file is resolved.

## License

MIT
