# Benchmarks

## Run

```bash
uv run python benchmarks/run.py                       # controlled scenarios
uv run python benchmarks/run.py --repo https://github.com/pallets/flask --repo https://github.com/psf/requests
```

Output goes to `benchmarks/results/results.json` and `results.md`. The script exits non-zero if any labelled scenario is wrong, so CI can use it as a check. Python 3.11+ (it reads TOML with `tomllib`).

## Scenarios

Labelled in [`benchmarks/scenarios/scenarios.toml`](../benchmarks/scenarios/scenarios.toml), using the projects under `tests/fixtures/`:

| Scenario | What it tests | Label |
|---|---|---|
| flask3-needs-werkzeug3 | Pinned requirements, upgrade that forces a transitive pin to move | resolves |
| flask3-held-pins | Same, with every other pin held | conflict |
| urllib3-2-capped-by-requests-range | Parent constraint: `requests<2.30` caps `urllib3<1.27` | conflict |
| urllib3-patch-within-1.26 | Patch upgrade inside the cap | resolves |
| newest-urllib3-under-requests-cap | Recommendation under a parent cap | 1.26.x |
| uv-project-flask3 | uv.lock project, declared `flask<3` must be relaxed | resolves |
| uv-project-werkzeug-below-flask-floor | uv.lock project with other pins held, Flask 2.3 needs Werkzeug >= 2.3.7 | conflict |
| packaging22-drops-legacyversion | Removed class used by project code | `packaging.version.LegacyVersion` |
| werkzeug3-drops-url-quote | Removed function used by project code | `werkzeug.urls.url_quote` |

## Metrics

| Metric | How it is computed |
|---|---|
| Conflict detection accuracy | `check` scenarios where `compatibility.dependency == "conflict"` matches the label |
| Recommendation accuracy | `find` scenarios where `latest_compatible` starts with the labelled prefix |
| Breaking-change recall | `breaking` scenarios where the labelled symbol is among the findings |
| Resolution time | Wall time per scenario, first with an empty cache (cold), then warm |
| Unnecessary changes avoided | For resolvable upgrades of requirements projects: packages that change under a naive fresh resolve (all pins dropped, only the target pinned) minus packages DepGuard changes |

Regression detection is measured by `tests/test_validate_run.py`: upgrading `packaging` from 21.3 to 22.0 in `tests/fixtures/pkg_regression` must report `test_legacy` as newly failing and the other two tests as still passing.

## Adding a scenario

1. Put a small project under `tests/fixtures/<name>/` (pinned files, so the label stays true over time).
2. Add a `[[scenario]]` block with the expected outcome.
3. Run the benchmark and check the label holds today; labels that depend on "latest" releases should use version prefixes, not exact versions.
