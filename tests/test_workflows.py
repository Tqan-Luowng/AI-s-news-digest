from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW_PATH = Path(".github/workflows/daily.yml")
REQUIREMENTS_PATH = Path("requirements.txt")


def _load_workflow() -> dict[str, Any]:
    assert WORKFLOW_PATH.exists(), f"Missing {WORKFLOW_PATH}"
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _triggers(wf: dict[str, Any]) -> dict[str, Any]:
    raw = wf.get("on")
    if raw is None:
        raw = wf.get(True)
    assert isinstance(raw, dict)
    return raw


def _job(wf: dict[str, Any]) -> dict[str, Any]:
    jobs = wf["jobs"]
    assert len(jobs) == 1
    return next(iter(jobs.values()))


def _steps(wf: dict[str, Any]) -> list[dict[str, Any]]:
    return _job(wf)["steps"]


def _find_step(steps: list[dict[str, Any]], predicate) -> dict[str, Any]:
    matches = [s for s in steps if predicate(s)]
    assert len(matches) >= 1, "Expected matching workflow step not found"
    return matches[0]


def test_crons() -> None:
    wf = _load_workflow()
    schedule = _triggers(wf)["schedule"]
    crons = {entry["cron"] for entry in schedule}
    assert crons == {"17 22 * * *", "17 23 * * *"}


def test_permissions_concurrency_timeout() -> None:
    wf = _load_workflow()
    assert wf["permissions"] == {"contents": "write"}
    assert wf["concurrency"]["cancel-in-progress"] is False
    assert _job(wf)["timeout-minutes"] == 15


def test_checkout_uses_branch_not_sha() -> None:
    steps = _steps(_load_workflow())
    checkout = _find_step(steps, lambda s: str(s.get("uses", "")).startswith("actions/checkout@"))
    ref = str(checkout.get("with", {}).get("ref", ""))
    assert ref
    assert "sha" not in ref.lower()
    assert "default_branch" in ref or ref in {"main", "master"}


def test_dispatch_has_dry_run_input() -> None:
    dispatch = _triggers(_load_workflow())["workflow_dispatch"]
    dry_run = dispatch["inputs"]["dry_run"]
    assert dry_run["type"] == "boolean"
    assert dry_run["default"] is False


def test_build_step_receives_github_token() -> None:
    steps = _steps(_load_workflow())
    build = _find_step(steps, lambda s: s.get("id") == "build")
    assert "src.main build" in build["run"]
    assert build["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_no_llm_flag_removed() -> None:
    steps = _steps(_load_workflow())
    for step in steps:
        assert "--no-llm" not in str(step.get("run", ""))


def test_build_step_receives_gemini_key() -> None:
    steps = _steps(_load_workflow())
    build = _find_step(steps, lambda s: s.get("id") == "build")
    dry_run = _find_step(steps, lambda s: "--dry-run" in str(s.get("run", "")))
    for step in (build, dry_run):
        assert step["env"]["GEMINI_API_KEY"] == "${{ secrets.GEMINI_API_KEY }}"
        assert step["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_failure_alert_step_present_and_does_not_echo_secret() -> None:
    steps = _steps(_load_workflow())
    alert = _find_step(steps, lambda s: "failure()" in str(s.get("if", "")))
    run_script = alert["run"]
    assert "curl -fsS" in run_script
    assert "allowed_mentions" in run_script
    assert "secrets.DISCORD_WEBHOOK_URL" not in run_script
    assert alert["env"]["DISCORD_WEBHOOK_URL"] == "${{ secrets.DISCORD_WEBHOOK_URL }}"
    for line in run_script.splitlines():
        if "echo" in line.lower():
            assert "DISCORD_WEBHOOK_URL" not in line


def test_send_and_check_conditioned_on_did_work() -> None:
    steps = _steps(_load_workflow())
    send = _find_step(steps, lambda s: "src.main send" in s.get("run", ""))
    check = _find_step(steps, lambda s: "src.main check" in s.get("run", ""))
    for step in (send, check):
        cond = str(step.get("if", ""))
        assert "steps.build.outputs.did_work == 'true'" in cond
        assert "inputs.dry_run != true" in cond
    assert send["env"]["DISCORD_WEBHOOK_URL"] == "${{ secrets.DISCORD_WEBHOOK_URL }}"


def test_final_commit_runs_always() -> None:
    steps = _steps(_load_workflow())
    send_idx = next(i for i, s in enumerate(steps) if "src.main send" in s.get("run", ""))
    after_send = steps[send_idx + 1 :]
    final_commit = _find_step(after_send, lambda s: "git commit" in s.get("run", "") and "git push" in s.get("run", ""))
    cond = str(final_commit.get("if", ""))
    assert "always()" in cond
    assert "steps.build.outputs.did_work == 'true'" in cond
    assert "git pull --rebase" in final_commit["run"]


def test_dependencies_are_pinned() -> None:
    lines = [
        line.strip()
        for line in REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines
    for line in lines:
        assert "==" in line, f"Unpinned dependency: {line}"


def test_dispatch_has_mode_choice_input() -> None:
    dispatch = _triggers(_load_workflow())["workflow_dispatch"]
    mode = dispatch["inputs"]["mode"]
    assert mode["type"] == "choice"
    assert mode["options"] == ["daily", "rebuild", "more"]
    assert mode["default"] == "daily"


def test_build_and_dry_run_pass_run_mode_with_daily_default() -> None:
    steps = _steps(_load_workflow())
    build = _find_step(steps, lambda s: s.get("id") == "build")
    dry_run = _find_step(steps, lambda s: "--dry-run" in str(s.get("run", "")))
    for step in (build, dry_run):
        assert step["env"]["RUN_MODE"] == "${{ inputs.mode || 'daily' }}"
        assert '--mode "$RUN_MODE"' in step["run"]
