import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SENSITIVE = re.compile(r"(SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE|CREDENTIAL|API_?KEY|_KEY$|^KEY$|DSN|DATABASE_URL|SALT)", re.I)


def _manifest() -> dict:
    return yaml.safe_load((ROOT / ".cloudrun.yml").read_text(encoding="utf-8"))


def test_deploy_calls_the_shared_cloud_run_workflow():
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["deploy"]
    assert job["uses"].startswith("aecs4u/aecs4u.github.io/.github/workflows/cloudrun-deploy.yml@")
    assert job["secrets"] == "inherit"
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    # The legacy per-repo deploy workflow must not return alongside it.
    assert not (ROOT / ".github/workflows/deploy-cloudrun.yml").exists()


def test_cloud_run_injects_the_canonical_map_database_from_secret_manager():
    manifest = _manifest()
    assert manifest["service"] == "land-registry-service"
    assert manifest["env"]["STATS_POSTGRES_ENABLE"] == "1"
    # Map layers must not fall back to Stats-side or shared source DSNs.
    assert "STATS_POSTGRES_SOURCE_FALLBACK_ENABLE" not in manifest["env"]
    assert "STATS_POSTGRES_DSN" not in manifest["secrets"]
    assert manifest["secrets"]["CADASTRAL_POSTGRES_DSN"] == "LAND_REGISTRY_CADASTRAL_POSTGRES_DSN"


def test_manifest_keeps_credentials_out_of_plain_env_vars():
    manifest = _manifest()
    assert manifest["env"]["ENVIRONMENT"] == "production"
    for name in manifest["env"]:
        assert not SENSITIVE.search(name), f"{name} looks sensitive: map it under secrets:"
    # Auth is configured from Secret Manager, not repository variables.
    for name in ("CLERK_PUBLISHABLE_KEY", "CLERK_SECRET_KEY", "CLERK_JWKS_URL", "SECRET_KEY", "SESSION_SECRET_KEY"):
        assert manifest["secrets"][name].startswith("LAND_REGISTRY_")


def test_manifest_probes_liveness_only_until_the_map_source_is_populated():
    # The shared workflow shifts traffic before probing, so /ready must stay
    # out of the manifest until the cadastral source serves cadastral-parcels.
    manifest = _manifest()
    assert manifest["health"] == "/health"
    assert "ready" not in manifest
