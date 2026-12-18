"""Reproducible benchmarks for DepGuard.

    uv run python benchmarks/run.py                      # controlled scenarios
    uv run python benchmarks/run.py --repo https://github.com/pallets/flask   # plus public repos

Writes results.json and results.md to --output (default benchmarks/results).

Metrics:
- conflict detection accuracy: check scenarios where the verdict matches the label
- recommendation accuracy: find scenarios where the newest compatible version matches the label
- breaking-change recall: breaking scenarios where the labelled symbol is reported
- resolution time: wall time per call, cold cache and warm cache
- unnecessary changes avoided: packages a naive fresh resolve changes minus those DepGuard changes
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from depguard import breaking, cache, compat, planner, project, pypi, resolver, scan
from depguard.config import Settings, set_settings

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parent / "tests" / "fixtures"


def configure(roots: list[Path], cache_dir: Path) -> None:
    set_settings(Settings(allowed_roots=[r.resolve() for r in roots], cache_dir=cache_dir))
    cache.reset_cache()
    pypi.reset_pypi()


def naive_changes(p: project.Project, package: str, version: str) -> int | None:
    """Changes made by dropping every pin and resolving fresh with only the target pinned."""
    if p.kind != "requirements":
        return None
    base = resolver.baseline(p)
    with tempfile.TemporaryDirectory() as tmp:
        names = sorted({d.name for d in p.direct} - {package})
        Path(tmp, "r.in").write_text("\n".join([*names, f"{package}=={version}"]) + "\n")
        out = subprocess.run(
            ["uv", "pip", "compile", "r.in", "--universal", "--no-header", "-q"],
            cwd=tmp,
            capture_output=True,
            text=True,
            check=False,
        )
    if out.returncode != 0:
        return None
    fresh = resolver.parse_compiled(out.stdout)
    return sum(1 for c in resolver.diff(base, fresh, {package}) if not c.requested)


def run_scenario(s: dict, client: pypi.PyPI) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / s["project"]
        shutil.copytree(FIXTURES / s["project"], root)
        p = project.load(root.resolve())
        start = time.perf_counter()
        row = {"id": s["id"], "kind": s["kind"]}
        if s["kind"] == "check":
            r = compat.simulate(
                p, {s["package"]: s["version"]}, client, s.get("hold_others", False)
            )
            got = r.compatibility.dependency == "conflict"
            row |= {
                "expected": s["expect_conflict"],
                "got": got,
                "correct": got == s["expect_conflict"],
                "unrequested_changes": r.unrequested_changes,
            }
            if not got and not s.get("hold_others"):
                row["naive_unrequested_changes"] = naive_changes(p, s["package"], s["version"])
        elif s["kind"] == "find":
            r = compat.find_compatible(p, s["package"], client)
            got = r.latest_compatible or ""
            row |= {
                "expected": s["expect_compatible_prefix"],
                "got": got,
                "correct": got.startswith(s["expect_compatible_prefix"]),
                "resolver_checks": len([c for c in r.checks if c.reason != ""]),
            }
        elif s["kind"] == "breaking":
            r = breaking.analyze(
                p, s["package"], s["version"], s["from_version"], client, s["from_version"]
            )
            got = [f.symbol for f in r.findings]
            row |= {
                "expected": s["expect_symbol"],
                "got": got[:5],
                "correct": s["expect_symbol"] in got,
            }
        row["seconds"] = round(time.perf_counter() - start, 3)
        return row


def run_repo(url: str, client: pypi.PyPI, workdir: Path) -> dict:
    dest = workdir / url.rstrip("/").split("/")[-1]
    subprocess.run(["git", "clone", "--depth", "1", "-q", url, str(dest)], check=True)
    row: dict = {"repo": url}
    try:
        p = project.load(dest.resolve())
        t = time.perf_counter()
        s = scan.scan(p, client)
        row |= {
            "kind": s.kind,
            "packages": len(s.packages),
            "outdated": s.outdated_count,
            "scan_seconds": round(time.perf_counter() - t, 2),
        }
        t = time.perf_counter()
        plan = planner.plan(p, client, max_packages=10)
        row |= {
            "plan_steps": len(plan.steps),
            "plan_skipped": len(plan.skipped),
            "plan_unrequested_changes": plan.unrequested_changes,
            "plan_seconds": round(time.perf_counter() - t, 2),
        }
    except Exception as exc:  # report and continue with other repos
        row["error"] = str(exc)[:300]
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=str(HERE / "results"))
    ap.add_argument("--repo", action="append", default=[], help="Public git repo to benchmark")
    args = ap.parse_args()
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    scenarios = tomllib.loads((HERE / "scenarios" / "scenarios.toml").read_text())["scenario"]

    results: dict = {"python": sys.version.split()[0]}
    with tempfile.TemporaryDirectory() as work:
        workdir = Path(work)
        for label in ("cold", "warm"):
            cache_dir = workdir / "cache"
            if label == "cold":
                shutil.rmtree(cache_dir, ignore_errors=True)
            configure([Path(tempfile.gettempdir()), workdir], cache_dir)
            client = pypi.get_pypi()
            results[label] = [run_scenario(s, client) for s in scenarios]
        results["repos"] = [run_repo(u, pypi.get_pypi(), workdir) for u in args.repo]

    rows = results["warm"]

    def acc(kind: str) -> str:
        sel = [r for r in rows if r["kind"] == kind]
        return f"{sum(r['correct'] for r in sel)}/{len(sel)}" if sel else "n/a"

    avoided = [
        r["naive_unrequested_changes"] - r["unrequested_changes"]
        for r in rows
        if r.get("naive_unrequested_changes") is not None
    ]
    cold = sum(r["seconds"] for r in results["cold"])
    warm = sum(r["seconds"] for r in rows)
    results["metrics"] = {
        "conflict_detection_accuracy": acc("check"),
        "recommendation_accuracy": acc("find"),
        "breaking_change_recall": acc("breaking"),
        "total_seconds_cold": round(cold, 2),
        "total_seconds_warm": round(warm, 2),
        "unnecessary_changes_avoided": sum(avoided),
    }
    (out / "results.json").write_text(json.dumps(results, indent=2))
    lines = [
        "# DepGuard benchmark results",
        "",
        f"Python {results['python']}",
        "",
        "| Metric | Value |",
        "|---|---|",
    ]
    lines += [f"| {k.replace('_', ' ')} | {v} |" for k, v in results["metrics"].items()]
    lines += [
        "",
        "| Scenario | Correct | Cold s | Warm s | Unrequested changes | Naive |",
        "|---|---|---|---|---|---|",
    ]
    for c, w in zip(results["cold"], rows, strict=True):
        lines.append(
            f"| {w['id']} | {'yes' if w['correct'] else 'NO'} | {c['seconds']} | "
            f"{w['seconds']} | {w.get('unrequested_changes', '')} | "
            f"{w.get('naive_unrequested_changes', '') or ''} |"
        )
    if results["repos"]:
        lines += [
            "",
            "## Public repositories",
            "",
            "```json",
            json.dumps(results["repos"], indent=2),
            "```",
        ]
    (out / "results.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if all(r["correct"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
