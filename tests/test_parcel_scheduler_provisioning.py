"""The cleanup job must be verifiable before its hourly trigger is enabled."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ops/apply_cloud_scheduler_jobs.sh"

pytestmark = pytest.mark.skipif(shutil.which("yq") is None, reason="yq is not installed")


def _provision(tmp_path, **scheduler):
    """Run the hook against the real manifest with a recording fake gcloud."""
    manifest = yaml.safe_load((ROOT / ".cloudrun.yml").read_text(encoding="utf-8"))
    manifest["scheduler"].update(scheduler)
    config = tmp_path / "cloudrun.yml"
    config.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    log = tmp_path / "gcloud.log"
    log.touch()
    fake = tmp_path / "gcloud"
    fake.write_text(
        '#!/usr/bin/env bash\necho "$1 $2 $3" >> "$GCLOUD_LOG"\n'
        '[[ "$1 $2 $3" == "run services describe" ]] && echo example/image\nexit 0\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    result = subprocess.run(
        ["bash", str(SCRIPT)], cwd=ROOT, capture_output=True, text=True, timeout=60,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "CLOUDRUN_CONFIG": str(config),
            "GCLOUD_LOG": str(log),
            "GCP_PROJECT_ID": "test-project",
            "GCP_REGION": "test-region",
        },
    )
    return result, log.read_text(encoding="utf-8").splitlines()


def test_shipped_manifest_provisions_nothing(tmp_path):
    result, calls = _provision(tmp_path)

    assert result.returncode == 0, result.stderr
    assert calls == []


def test_verification_switch_deploys_the_job_without_a_trigger(tmp_path):
    result, calls = _provision(tmp_path, deploy_job_for_verification=True)

    assert result.returncode == 0, result.stderr
    assert calls == ["run services describe", "run jobs deploy"]
    assert "gcloud run jobs execute" in result.stdout


def test_deprecated_stats_dsn_reaches_the_job_but_not_the_web_service():
    manifest = yaml.safe_load((ROOT / ".cloudrun.yml").read_text(encoding="utf-8"))
    assert "STATS_POSTGRES_DSN" not in manifest["secrets"]
    assert manifest["scheduler"]["job_secrets"]["STATS_POSTGRES_DSN"] == "LAND_REGISTRY_STATS_POSTGRES_DSN"


def test_trigger_still_requires_verified_backups(tmp_path):
    result, calls = _provision(tmp_path, enabled=True, deploy_job_for_verification=True)

    assert result.returncode != 0
    assert "not marked verified" in result.stderr
    assert calls == []
