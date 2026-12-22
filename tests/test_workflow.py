from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def load(name: str) -> dict:
    with (ROOT / ".github" / "workflows" / name).open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def test_extract_workflow_schedule_and_dispatch() -> None:
    doc = load("extract.yml")
    triggers = doc.get("on", doc.get(True))
    assert triggers["schedule"][0]["cron"] == "7,22,37,52 * * * *"
    assert triggers["workflow_dispatch"]["inputs"]["dry_run"]["default"] is False


def test_extract_workflow_is_bounded_and_serialized() -> None:
    doc = load("extract.yml")
    assert doc["concurrency"]["group"] == "febbox-title-extractor"
    assert doc["concurrency"]["cancel-in-progress"] is False
    assert doc["permissions"]["contents"] == "read"
    job = doc["jobs"]["extract"]
    assert 1 <= job["timeout-minutes"] <= 360
    assert "if" not in job


def test_extract_workflow_uses_actions_secrets_only() -> None:
    doc = load("extract.yml")
    env = doc["jobs"]["extract"]["env"]
    assert env["SUPABASE_URL"] == "${{ secrets.SUPABASE_URL }}"
    assert env["SUPABASE_SECRET_KEY"] == "${{ secrets.SUPABASE_SECRET_KEY }}"
    assert env["MAX_URLS_PER_RUN"] == "5000"
    assert env["MAX_ATTEMPTS_PER_RUN"] == "5000"
    assert env["MAX_RUN_SECONDS"] == "17400"
    assert env["MIN_REQUEST_INTERVAL"] == "1.0"
    assert env["MAX_RETRIES"] == "3"
    assert int(env["MAX_RUN_SECONDS"]) < doc["jobs"]["extract"]["timeout-minutes"] * 60


def test_extract_workflow_runs_only_the_extractor() -> None:
    doc = load("extract.yml")
    steps = doc["jobs"]["extract"]["steps"]
    run_blocks = "\n".join(str(step.get("run", "")) for step in steps)
    assert "python -m febbox_extractor.main" in run_blocks
    assert "python -m pytest" not in run_blocks
    names = [step.get("name") for step in steps]
    assert names[0] == "Checkout"
    assert "Validate configuration" in names


def test_tests_workflow_runs_on_push_and_pull_request() -> None:
    doc = load("tests.yml")
    triggers = doc.get("on", doc.get(True))
    assert "push" in triggers
    assert "pull_request" in triggers
    run_blocks = "\n".join(
        str(step.get("run", "")) for step in doc["jobs"]["test"]["steps"]
    )
    assert "python -m pytest" in run_blocks
    assert "python scripts/validate_workflow.py" in run_blocks


def test_no_workflow_contains_a_literal_secret() -> None:
    for name in ("extract.yml", "tests.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert "sb_secret_" not in text
        assert "eyJ" not in text
