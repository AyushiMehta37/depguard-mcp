"""Approval-gated regression testing.

Both the baseline and the upgraded environment are built from temporary copies of the project,
so the original directory, its virtualenv and its lockfile are never touched.
"""

from __future__ import annotations

import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from packaging.utils import canonicalize_name

from . import approvals, resolver
from .config import get_settings
from .errors import ApprovalRequired, DepGuardError
from .models import (
    Compatibility,
    Evidence,
    RunSummary,
    TestOutcomeChange,
    ValidationResult,
)
from .project import Project
from .resolver import SKIP_DIRS, Conflict, Resolution
from .runner import CommandResult, require_tool, run
from .security import scrubbed_env

_JUNIT = ".depguard-junit.xml"
_DOCKER_IMAGE = "ghcr.io/astral-sh/uv:python{py}-bookworm-slim"


def _tree_size(root: Path) -> tuple[int, int]:
    files = size = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            try:
                size += (Path(dirpath) / f).stat().st_size
                files += 1
            except OSError:
                pass
    return files, size


def _request(project: Project, upgrades, test_command, isolation, python) -> dict:
    return {
        "root": str(project.root),
        "upgrades": sorted(upgrades.items()),
        "test_command": test_command,
        "isolation": isolation,
        "python": python,
    }


def validate(
    project: Project,
    upgrades: dict[str, str | None],
    test_command: list[str] | None,
    approval_token: str | None,
    isolation: str = "venv",
    python: str | None = None,
) -> ValidationResult:
    upgrades = {canonicalize_name(k): v for k, v in upgrades.items()}
    if not upgrades:
        raise DepGuardError("Give at least one package to upgrade.")
    if isolation not in {"venv", "docker"}:
        raise DepGuardError("isolation must be 'venv' or 'docker'.")
    request = _request(project, upgrades, test_command, isolation, python)

    base = resolver.baseline(project)
    after = resolver.resolve(project, upgrades)
    if isinstance(base, Conflict):
        raise DepGuardError("The current dependencies do not resolve; fix that before validating.")
    if isinstance(after, Conflict):
        return ValidationResult(
            summary="Not run: the upgrade does not resolve, so there is nothing to test.",
            status="conflict",
            compatibility=Compatibility(dependency="conflict", application="untested"),
            evidence=[Evidence(source="uv", detail=after.derivation[:800], ref=after.command)],
        )
    changes = resolver.diff(base, after, set(upgrades))

    if not approval_token:
        files, size = _tree_size(project.root)
        cmd = " ".join(test_command) if test_command else "python -m pytest -q"
        actions = [
            f"Copy the project ({files} files, {size / 1e6:.1f} MB, excluding .git, venvs and "
            "build output) into two temporary directories; the original is not modified.",
            f"Create two isolated environments ({isolation}) and install "
            f"{len(base.pins)} baseline and {len(after.pins)} upgraded packages with uv from your "
            "configured index.",
            "Install pytest into each environment if it is missing.",
            f"Run `{cmd}` in each (timeout {get_settings().test_timeout:.0f}s each). This "
            "executes the project's test code.",
            "Delete the temporary directories afterwards.",
        ]
        token, expires = approvals.issue(request)
        return ValidationResult(
            summary="Approval required. Show these actions to the user; if they agree, call "
            "validate_upgrade again with the same arguments and approval_token.",
            status="approval_required",
            approval_token=token,
            approval_expires_at=expires,
            actions=actions,
            changes=changes,
            compatibility=Compatibility(dependency="compatible", application="untested"),
        )

    approvals.verify(request, approval_token)
    if isolation == "docker":
        require_tool("docker")
    return _execute(project, upgrades, base, after, changes, test_command, isolation, python)


def _execute(project, upgrades, base, after, changes, test_command, isolation, python):
    settings = get_settings()
    evidence: list[Evidence] = []
    warnings: list[str] = []
    with tempfile.TemporaryDirectory(prefix="depguard-validate-") as tmp:
        work = Path(tmp)
        home = work / "home"
        home.mkdir()
        runs: dict[str, tuple[RunSummary, dict[str, str]]] = {}
        for label, resolution in (("baseline", base), ("upgraded", after)):
            copy = work / label
            resolver._copy_tree(project.root, copy)
            install = _prepare(project, copy, label, resolution, upgrades, python, isolation, home)
            evidence.append(
                Evidence(
                    source="uv",
                    detail=f"{label} environment: "
                    f"{'ok' if install.ok else 'failed'} in {install.seconds}s",
                    ref=install.command,
                )
            )
            if not install.ok:
                tail = "\n".join((install.stderr or install.stdout).strip().splitlines()[-20:])
                status = "install_failed"
                verdict = "install_failed" if label == "upgraded" else "unknown"
                return ValidationResult(
                    summary=f"The {label} environment could not be installed; tests did not run.",
                    status=status,
                    compatibility=Compatibility(
                        dependency="compatible",
                        application=verdict,
                        note="Resolution succeeded but installation failed (for example a "
                        "source build failed on this platform).",
                    ),
                    changes=changes,
                    evidence=[*evidence, Evidence(source="uv", detail=tail)],
                )
            result = _run_tests(copy, test_command, isolation, python, home, settings.test_timeout)
            outcomes = _junit(copy / _JUNIT)
            runs[label] = (_summary(result, outcomes), outcomes)
            evidence.append(
                Evidence(
                    source="pytest",
                    detail=f"{label}: exit {result.returncode}, {len(outcomes)} tests",
                    ref=result.command,
                )
            )
            if not outcomes:
                warnings.append(
                    f"No per-test results for {label} (no pytest JUnit report); "
                    "comparison uses the exit code only."
                )

    (b_sum, b_out), (u_sum, u_out) = runs["baseline"], runs["upgraded"]
    bad = {"failed", "error"}
    newly_failing = [
        TestOutcomeChange(test=t, before=b_out.get(t, "absent"), after=o)
        for t, o in u_out.items()
        if o in bad and b_out.get(t) not in bad
    ]
    newly_passing = [
        TestOutcomeChange(test=t, before=b_out[t], after=o)
        for t, o in u_out.items()
        if o == "passed" and b_out.get(t) in bad
    ]
    still_failing = sorted(t for t, o in u_out.items() if o in bad and b_out.get(t) in bad)
    missing = sorted(set(b_out) - set(u_out))
    if missing:
        warnings.append(
            f"{len(missing)} test(s) ran before but not after (collection errors?): "
            + ", ".join(missing[:5])
        )

    if newly_failing or (u_sum.returncode not in (0, 5) and b_sum.returncode in (0, 5)):
        verdict = "regressions"
        summary = (
            f"Regression: {len(newly_failing)} test(s) pass before the upgrade and fail after."
            if newly_failing
            else f"Regression: the test command fails after the upgrade (exit {u_sum.returncode}) "
            "but passed before."
        )
    elif b_sum.returncode not in (0, 5):
        verdict = "baseline_failing"
        summary = (
            f"Tests already fail before the upgrade ({b_sum.failed + b_sum.errors} failing);"
            f" no new failures after it ({len(still_failing)} still failing)."
        )
    else:
        verdict = "tests_passed"
        summary = f"No regressions: {u_sum.passed} test(s) pass after the upgrade, as before."
    if b_sum.returncode == 5:
        warnings.append("pytest collected no tests; passing tests prove little here.")
    return ValidationResult(
        summary=summary,
        status="completed",
        compatibility=Compatibility(
            dependency="compatible",
            application=verdict,
            note="Measured by running the project's tests before and after in isolated "
            "environments. Untested code paths are not covered.",
        ),
        baseline=b_sum,
        upgraded=u_sum,
        newly_failing=newly_failing,
        newly_passing=newly_passing,
        still_failing=still_failing[:50],
        changes=changes,
        evidence=evidence,
        warnings=warnings,
    )


def _venv_python(copy: Path) -> Path:
    sub = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return copy / ".venv" / sub


def _env(copy: Path, home: Path) -> dict[str, str]:
    venv_bin = _venv_python(copy).parent
    return scrubbed_env(
        {
            "VIRTUAL_ENV": str(copy / ".venv"),
            "UV_PROJECT_ENVIRONMENT": str(copy / ".venv"),
            "PATH": f"{venv_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        home=str(home),
    )


def _prepare(project, copy, label, resolution: Resolution, upgrades, python, isolation, home):
    settings = get_settings()
    uv = settings.uv_bin
    timeout = settings.resolve_timeout * 3
    env = _env(copy, home)
    if project.kind == "uv" and label == "upgraded":
        relock = resolver._resolve_uv(project, copy, upgrades, {}, settings.resolve_timeout)
        if isinstance(relock, Conflict):
            raise DepGuardError("The upgrade stopped resolving while preparing the test copy.")
    if project.kind != "uv":
        (copy / "depguard-resolved.txt").write_text(resolution.preview + "\n", encoding="utf-8")
    if isolation == "docker":
        # Installation happens inside the container together with the test run.
        return CommandResult(args=["docker"], returncode=0, stdout="", stderr="", seconds=0.0)

    if project.kind == "uv":
        args = [uv, "sync", "--frozen", "--all-groups", "--no-progress"]
        if python:
            args += ["--python", python]
        result = run(args, cwd=copy, timeout=timeout, env=env)
    else:
        args = [uv, "venv", ".venv", "--no-progress"] + (["--python", python] if python else [])
        result = run(args, cwd=copy, timeout=timeout, env=env)
        if not result.ok:
            return result
        py = str(_venv_python(copy))
        result = run(
            [uv, "pip", "install", "--python", py, "-r", "depguard-resolved.txt", "--no-progress"],
            cwd=copy,
            timeout=timeout,
            env=env,
        )
        data = project.pyproject or {}
        if result.ok and data.get("project") and data.get("build-system"):
            result = run(
                [uv, "pip", "install", "--python", py, "--no-deps", "-e", ".", "--no-progress"],
                cwd=copy,
                timeout=timeout,
                env=env,
            )
    if not result.ok:
        return result
    py = str(_venv_python(copy))
    pins_file = copy / ".depguard-pins.txt"
    pins_file.write_text(
        "".join(f"{n}=={v}\n" for n, v in sorted(resolution.pins.items())), encoding="utf-8"
    )
    check = run([py, "-c", "import pytest"], cwd=copy, timeout=60, env=env)
    if not check.ok:
        # Constrained to the resolved pins, so adding pytest cannot move the packages under test.
        result = run(
            [uv, "pip", "install", "--python", py, "pytest", "-c", pins_file.name, "--no-progress"],
            cwd=copy,
            timeout=timeout,
            env=env,
        )
        if not result.ok:
            return result
    return _verify_installed(copy, py, resolution, env)


def _verify_installed(copy: Path, py: str, resolution: Resolution, env) -> CommandResult:
    """Fail if the environment does not hold exactly the resolved versions."""
    settings = get_settings()
    freeze = run([settings.uv_bin, "pip", "freeze", "--python", py], cwd=copy, timeout=60, env=env)
    if not freeze.ok:
        return freeze
    installed = {}
    for line in freeze.stdout.splitlines():
        if "==" in line:
            name, version = line.split("==", 1)
            installed[canonicalize_name(name)] = version.strip()
    wrong = [
        f"{n}: resolved {v}, installed {installed[n]}"
        for n, v in resolution.pins.items()
        if n in installed and installed[n] != v
    ]
    if wrong:
        return CommandResult(
            args=freeze.args,
            returncode=1,
            stdout="",
            stderr="Environment does not match the resolution: " + "; ".join(wrong[:10]),
            seconds=freeze.seconds,
        )
    return freeze


def _test_args(test_command: list[str] | None, python_bin: str) -> list[str]:
    cmd = list(test_command or ["python", "-m", "pytest", "-q"])
    if cmd[0] in {"python", "python3"}:
        cmd[0] = python_bin
    elif cmd[0] == "pytest":
        cmd = [python_bin, "-m", "pytest", *cmd[1:]]
    if "pytest" in " ".join(cmd):
        cmd += ["-p", "no:cacheprovider", f"--junitxml={_JUNIT}"]
    return cmd


def _run_tests(copy, test_command, isolation, python, home, timeout) -> CommandResult:
    if isolation == "docker":
        return _run_docker(copy, test_command, python, timeout)
    env = _env(copy, home)
    return run(
        _test_args(test_command, str(_venv_python(copy))), cwd=copy, timeout=timeout, env=env
    )


def _run_docker(copy: Path, test_command, python, timeout) -> CommandResult:
    py = python or "3.12"
    tests = " ".join(_test_args(test_command, "/opt/venv/bin/python"))
    if (copy / "uv.lock").exists():
        setup = (
            "UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --frozen --all-groups && "
            "(/opt/venv/bin/python -c 'import pytest' || "
            "uv pip install --python /opt/venv/bin/python pytest)"
        )
    else:
        setup = (
            "uv venv /opt/venv && uv pip install --python /opt/venv/bin/python "
            "-r depguard-resolved.txt pytest"
        )
    env_args: list[str] = []
    for key in scrubbed_env():
        if key.startswith(("UV_INDEX", "UV_EXTRA_INDEX", "PIP_INDEX", "PIP_EXTRA_INDEX")):
            env_args += ["-e", key]
    args = [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{copy}:/work",
        "-w",
        "/work",
        *env_args,
        _DOCKER_IMAGE.format(py=py),
        "sh",
        "-c",
        f"{setup} && {tests}",
    ]
    return run(args, cwd=copy, timeout=timeout, env=scrubbed_env())


def _junit(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return {}
    out: dict[str, str] = {}
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        tags = {child.tag for child in case}
        if "failure" in tags:
            out[name] = "failed"
        elif "error" in tags:
            out[name] = "error"
        elif "skipped" in tags:
            out[name] = "skipped"
        else:
            out[name] = "passed"
    return out


def _summary(result: CommandResult, outcomes: dict[str, str]) -> RunSummary:
    values = list(outcomes.values())
    return RunSummary(
        returncode=result.returncode,
        passed=values.count("passed"),
        failed=values.count("failed"),
        errors=values.count("error"),
        skipped=values.count("skipped"),
        seconds=result.seconds,
        output_tail="\n".join((result.stdout + result.stderr).strip().splitlines()[-15:]),
    )


__all__ = ["ApprovalRequired", "validate"]
