# DepGuard MCP design

This document holds the research, architecture, implementation plan and acceptance criteria. It was written before the code and is kept in step with it.

## 1. Research: what exists and the gap

| Tool | What it does well | What it does not do |
|---|---|---|
| `uv lock --upgrade-package`, `uv pip compile` | Fast, correct resolution, universal (cross-platform) locks, keeps existing pins as preferences | No explanation of *why* in structured form, no code impact, no test comparison |
| `pip install --dry-run`, `pip-tools` | Resolution against one environment | Slower, single platform, same gaps as above |
| `pipdeptree`, `uv tree` | Show the installed or locked tree | No "what if I upgrade X" |
| Dependabot, Renovate | Open one PR per bump, CI runs tests | Work after the fact in CI, no local preview, no reasoning about which code is affected, no conflict explanation |
| `pip-audit`, Safety | Vulnerabilities | Not upgrade planning |
| `deptry` | Unused or missing declared dependencies | Not upgrade planning |
| PyPI MCP servers (package lookup, version info) and `uv-mcp` (run uv commands) | Give an assistant package metadata or a uv shell | The assistant still guesses compatibility; nothing ties resolver output, API diffs and test results together |

**Gap DepGuard fills:** one MCP server that answers upgrade questions with resolver output, package metadata and static analysis of both the package and the user's code, simulates every change in a temporary copy, and runs regression tests only after explicit approval. It reuses uv for every resolution instead of writing a resolver.

## 2. Principles

1. **Evidence over guesses.** Every verdict carries evidence: the uv command and its output, the PyPI metadata field, the lockfile entry, the AST location or the test id.
2. **Reuse the resolver.** uv decides compatibility. DepGuard prepares inputs, reads outputs and explains them.
3. **Two kinds of compatibility, never merged.**
   - *Dependency compatibility*: the resolver finds a consistent set of versions for the target Python and platforms.
   - *Application compatibility*: the project's code still works. Static analysis can only raise risks; only `validate_upgrade` can say "tests passed".
4. **Read-only by default.** No tool writes to the project. Simulations run in a temporary copy holding only dependency files.
5. **Explicit approval for side effects.** Installing packages and running tests needs a one-time approval token bound to the exact action set.
6. **Least change.** Existing pins are passed to uv as preferences, so an upgrade moves only what it must. Plans report how many unrequested packages change.

## 3. Architecture

```mermaid
flowchart LR
    subgraph Client["AI coding assistant (Claude Code / Codex / Cursor)"]
    end
    Client -- MCP stdio --> Server

    subgraph Server["depguard.server (FastMCP tools)"]
      T1[scan_dependencies]
      T2[get_dependency_graph]
      T3[check_upgrade / simulate_upgrade]
      T4[find_compatible_versions / explain_conflict]
      T5[check_breaking_changes]
      T6[validate_upgrade]
      T7[generate_upgrade_plan]
    end

    Server --> SEC[security: allowed roots, redaction, env scrub]
    T1 --> PRJ[project: requirements.txt, pyproject.toml, uv.lock]
    T2 --> GR[graph: NetworkX]
    T3 --> RES[resolver: uv in temp dir]
    T4 --> CMP[compat: candidates + blockers]
    T5 --> BRK[breaking: wheel AST diff + usage scan + changelog]
    T6 --> VAL[validate: two venvs, pytest, junit diff]
    T7 --> PLN[planner]

    RES --> UV[(uv)]
    CMP --> PYPI[pypi client]
    BRK --> PYPI
    PYPI --> CACHE[(SQLite cache)]
    PYPI --> NET[(pypi.org JSON API)]
    VAL --> APR[approvals: HMAC tokens]
```

### Modules

| Module | Responsibility |
|---|---|
| `config` | Settings from env and CLI: allowed roots, cache dir, timeouts, PyPI URL |
| `security` | Path guard (resolved path must sit inside an allowed root), secret redaction, scrubbed subprocess env |
| `runner` | Subprocess with timeout, redacted output, clear errors when a tool is missing |
| `cache` | SQLite key/value store with TTL |
| `pypi` | PyPI JSON API client: releases, per-version metadata, wheel download; cached |
| `project` | Discovery: parse `requirements*.txt`, `pyproject.toml` (PEP 621 and dependency groups) and `uv.lock` into one `Project` model |
| `resolver` | Runs uv in a temp dir. `uv lock --upgrade-package` for uv projects, `uv pip compile` with the current pins as preferences for requirements projects. Returns a `Resolution` (pins + edges) or a `Conflict` (uv's derivation) |
| `graph` | NetworkX graph from a resolution; dependents, dependencies, paths, constraints parents put on a package |
| `compat` | Candidate versions, static pre-filter (requires-python, parent specifiers), resolver-verified search, conflict explanation and fixes |
| `planner` | Outdated direct deps, per-package latest compatible, combined set, ordering, risk |
| `breaking` | Usage scan of project code (AST), public API diff between two wheels (AST, never imported), deprecation markers, changelog mentions |
| `validate` | Approval-gated regression run: copy project, build baseline and upgraded envs with uv, run tests, compare per test |
| `approvals` | HMAC-signed, expiring tokens bound to the exact validate request |
| `server` | FastMCP tool definitions; converts errors into clear tool errors |

### Data flow for `check_upgrade("flask", "3.0.0")`

1. `security.resolve_project_path` checks the path.
2. `project.load` reads dependency files.
3. `resolver.resolve(project)` gives the baseline (cached by input hash).
4. `resolver.resolve(project, upgrades={"flask": "3.0.0"})` copies only dependency files to a temp dir and runs uv with the current pins as preferences. If a declared specifier excludes 3.0.0 (for example `flask<3`), the temp copy relaxes that one specifier and the result lists the manifest change required.
5. Diff of the two pin sets gives upgraded, downgraded, added and removed packages.
6. Response: dependency verdict, changes, required manifest edits, application verdict `untested`, evidence.

## 4. Security model

- **Allowed roots.** `DEPGUARD_ALLOWED_ROOTS` (path-separated) or `--root`. Default: the working directory the server starts in. Paths are resolved (symlinks followed) before the check.
- **No source leaves the machine.** Network calls carry only package names and versions (PyPI JSON, wheel downloads, changelog URLs from package metadata). Usage scans return symbol names and `file:line`, never file contents.
- **Credentials.** Index URLs with `user:password@` and known token env vars are redacted from every output. Subprocesses get a scrubbed env: `PATH`, locale, uv and pip index settings only. Cloud and app secrets are not passed.
- **Approval.** `validate_upgrade` without a token returns the exact actions (copy size, packages to install, command, timeout) and a token. Only a second call with the same arguments and that token executes. Tokens expire after 10 minutes and are signed with a per-process key.
- **Isolation.** Tests run in a temp copy with fresh venvs, or in Docker with `isolation="docker"`.

## 5. Implementation plan

| Phase | Scope | Exit check |
|---|---|---|
| 1 | Project discovery, uv resolver wrapper, graph, cache, PyPI client, security | Unit tests on fixtures; scan + graph on a real uv project |
| 2 | `check_upgrade`, `simulate_upgrade`, `find_compatible_versions`, `explain_conflict`, MCP server | Controlled conflict scenarios detected and explained |
| 3 | `generate_upgrade_plan` | Plan on fixture projects lists only resolvable steps |
| 4 | `check_breaking_changes` | Removed-API fixture flagged with file:line |
| 5 | `validate_upgrade` with approvals | Fixture with a regression shows newly failing test |
| 6 | Benchmarks, CI, docs, integration guides | CI green, benchmark report reproducible |

## 6. Acceptance criteria

| ID | Criterion |
|---|---|
| AC-01 | `scan_dependencies` reports direct and transitive packages, their versions, their source file and outdated status for requirements.txt, pyproject.toml and uv.lock projects |
| AC-02 | A path outside the allowed roots is refused with a clear error, including via symlink |
| AC-03 | No tool writes to the project directory (checked by hashing the tree before and after in tests) |
| AC-04 | `check_upgrade` on an impossible upgrade returns `dependency_compatible=false` with uv's derivation and the blocking packages named |
| AC-05 | `check_upgrade` on a possible upgrade lists every changed package; packages not forced to move stay at their pins |
| AC-06 | `find_compatible_versions` returns the newest resolver-verified version and why newer ones are blocked |
| AC-07 | `explain_conflict` names the blocking requirement (who requires what) and at least one fix when one exists |
| AC-08 | `get_dependency_graph` for a package lists dependents, dependencies and the specifiers parents place on it |
| AC-09 | `check_breaking_changes` flags project usages of APIs removed in the target version, with file:line and evidence |
| AC-10 | `validate_upgrade` refuses to install or run anything without a matching, unexpired approval token |
| AC-11 | `validate_upgrade` with approval reports per-test differences between baseline and upgraded runs |
| AC-12 | Every response separates dependency compatibility from application compatibility |
| AC-13 | Network or uv failures and timeouts return clear messages, not stack traces |
| AC-14 | Secrets in index URLs never appear in tool output |
| AC-15 | Repeated identical queries hit the cache |
| AC-16 | Benchmarks run with one command and write a report |

## 7. Evaluation metrics

Measured by `benchmarks/run.py` over controlled scenarios (`benchmarks/scenarios/`) and optional public repositories:

- **Conflict detection accuracy**: share of scenarios where `check_upgrade` agrees with the labelled expectation (conflict or not).
- **Recommendation accuracy**: share where `find_compatible_versions` returns the labelled newest compatible version.
- **Resolution time**: wall time per tool call, cold and warm cache.
- **Unnecessary changes avoided**: packages changed by a naive fresh resolve minus packages changed by DepGuard for the same upgrade.
- **Regression detection**: share of seeded regressions that `validate_upgrade` reports as newly failing.
