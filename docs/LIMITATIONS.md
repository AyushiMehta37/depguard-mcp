# Limitations

What DepGuard does not do, or does only partly. Each item says what happens instead.

## Project formats

- **Supported:** `requirements*.txt` (with `-r` includes inside the project), `pyproject.toml` (PEP 621 dependencies, optional dependencies, PEP 735 dependency groups, `tool.uv.dev-dependencies`) and `uv.lock`.
- **Not read yet:** `poetry.lock`, `Pipfile.lock`, `pdm.lock`, `pylock.toml`, conda environment files. A Poetry project with PEP 621 metadata is resolved from `pyproject.toml` as if it had no lock.
- **One requirements file.** The first of `requirements.txt`, `requirements/base.txt`, `requirements/main.txt`, else the first `requirements*.txt` alphabetically. Other files are resolved only if it includes them with `-r`.
- **Freeze-style files** (every package pinned, as `pip freeze` writes) cannot say which packages you chose and which came along, so every pinned line counts as direct.
- **Constraint files** (`-c`) are applied: their pins hold like other pins, can be freed when uv names them in a conflict, and edits to them are reported against the constraint file.
- **Ignored lines:** `-e` editable installs and direct URL requirements are reported as warnings and left out of resolution.
- **When both pyproject.toml and requirements.txt exist without uv.lock**, requirements.txt drives resolution.
- **uv workspaces and path sources** are resolved from a filtered copy of the whole project tree. Path dependencies that point outside the project fail to resolve.

## Resolution

- Resolution is universal (all platforms) and uses the lowest Python allowed by `requires-python`. A result can differ from a single-platform `pip install` on your machine.
- In requirements mode, pins that conflict with an upgrade are freed only when uv names them in its explanation, up to five rounds. A pin uv does not name stays fixed, which can report a conflict where freeing more pins would have worked. `hold_others=true` turns freeing off.
- `find_compatible_versions` uses a binary search over releases, assuming that if version N resolves, older versions mostly do too. Versions listed in `checks` are verified; versions between them are inferred. The number of resolver calls is capped (default 8).
- Resolutions are cached for an hour. A release published within that hour is not seen until the cache expires.

## Breaking-change analysis

- **Static only.** Both releases are parsed, never imported. Not covered: C extensions and stub-less compiled modules, names created at runtime, `__getattr__` modules (reported with low confidence), behaviour changes with the same signature, changed defaults, changed return types.
- **Your code:** usages are found through imports and attribute chains on imported names. Methods called on instances (`client.close()` where `client = Client()`) are not tracked without type inference. Only `.py` files under the project root are scanned (up to 5,000 files, skipping venvs, build output and dot-directories).
- **Deprecations** count only when the new version warns unconditionally at the top of the function, and only if the old version did not already. Warnings inside an `if` (one deprecated parameter) are not reported.
- **Inherited members:** a member missing from a class that has base classes is not reported, because it may be inherited.
- **Changelogs:** read only when package metadata links one. When the changelog has version headings, only releases after the current version up to the target are searched; otherwise the whole text is searched and a warning says so. Lines are matched by keyword and symbol name (the package's own name is ignored), so they are hints, not proof. GitHub release pages rendered by JavaScript may return little text.

## Validation

- Needs network access to install packages, and the project's tests must run with pytest (or the `test_command` you give). Without a pytest JUnit report, only exit codes are compared.
- The project is copied to a temp directory. Tests that depend on absolute paths, services (databases, queues) or files excluded from the copy (`.env`, `.venv`, `build`) may fail in both runs.
- `isolation="venv"` runs tests on the host as your user. `isolation="docker"` runs them in a container, but the container still has network access for installation.
- A green run proves only what the tests cover.

## Security

- The allowed-roots check is the main access control. Anything inside an allowed root can be read by the server.
- Redaction covers URL credentials, common token prefixes (GitHub, PyPI, AWS, Slack, OpenAI-style) and values of environment variables whose names contain TOKEN, PASSWORD, SECRET, API_KEY or AUTH. Other secrets printed by test output may still appear in `output_tail`.
- The approval token stops an assistant from running tests without a second, explicit call. It cannot verify that a human saw the actions; most MCP clients also ask the user before each tool call.
