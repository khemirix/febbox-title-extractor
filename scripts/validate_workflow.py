"""Validate the extraction workflow structure.

Usage: python scripts/validate_workflow.py [path]
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

EXPECTED_CRON = "7,22,37,52 * * * *"
EXPECTED_STEPS = (
    "Checkout",
    "Set up Python",
    "Install dependencies",
    "Validate configuration",
    "Extract titles",
)
SECRET_RE = re.compile(r"sb_secret_[A-Za-z0-9_\-]+|eyJ[A-Za-z0-9_\-]{10,}\.")


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".github/workflows/extract.yml")
    raw = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)

    triggers = doc.get("on", doc.get(True))
    assert triggers is not None, "missing 'on:' section"
    assert "workflow_dispatch" in triggers, "missing workflow_dispatch"
    assert "schedule" in triggers, "missing schedule"
    assert triggers["schedule"][0]["cron"] == EXPECTED_CRON, "unexpected cron"

    # The workflow must never be auto-disabled or guarded by a condition that
    # could silently stop scheduled runs.
    assert "schedule" not in doc.get("concurrency", {}), "unexpected concurrency key"
    assert doc["concurrency"]["group"] == "febbox-title-extractor"
    assert doc["concurrency"]["cancel-in-progress"] is False
    assert doc["permissions"]["contents"] == "read"

    job = doc["jobs"]["extract"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] <= 15, "timeout must stay bounded"
    assert "if" not in job, "scheduled job must not be conditional"

    env = job["env"]
    expected = {
        "SUPABASE_URL": "secrets.SUPABASE_URL",
        "SUPABASE_SECRET_KEY": "secrets.SUPABASE_SECRET_KEY",
    }
    for name, secret_ref in expected.items():
        assert name in env, f"missing env {name}"
        assert secret_ref in env[name], f"{name} must come from {secret_ref}"

    steps = job["steps"]
    names = [step.get("name") for step in steps]
    for required in EXPECTED_STEPS:
        assert required in names, f"missing step: {required}"
    run_blocks = "\n".join(str(step.get("run", "")) for step in steps)
    assert "python -m febbox_extractor.main" in run_blocks
    assert "python -m pytest" not in run_blocks, "extraction job must not run tests"
    assert "continue-on-error" not in raw
    assert "pull_request_target" not in raw
    assert not SECRET_RE.search(raw), "workflow contains something that looks like a secret"

    dry_run = triggers["workflow_dispatch"]["inputs"]["dry_run"]
    assert dry_run["type"] == "boolean"
    assert dry_run["default"] is False

    print(
        json.dumps(
            {
                "yaml": "valid",
                "triggers": sorted(triggers.keys()),
                "cron": triggers["schedule"][0]["cron"],
                "timeout_minutes": job["timeout-minutes"],
                "concurrency": doc["concurrency"]["group"],
                "secrets": sorted(expected),
                "steps": names,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
