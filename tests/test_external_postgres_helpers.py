"""Regression tests for the optional OpenData/PVP/SISTER source helpers.

Both helpers were once deleted while still being called, which made every
parcel-details request fail with a NameError.
"""

import subprocess
from types import SimpleNamespace

import pytest

from land_registry import stats_service


def test_external_dsn_uses_first_postgres_value(monkeypatch):
    monkeypatch.setenv("FIRST_DSN", "sqlite:///ignored")
    monkeypatch.setenv("SECOND_DSN", "postgresql://db.test/example")
    assert stats_service._external_postgres_dsn("FIRST_DSN", "SECOND_DSN") == "postgresql://db.test/example"


def test_external_dsn_reads_only_the_named_sibling_variable(monkeypatch, tmp_path):
    monkeypatch.delenv("MISSING_DSN", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_URL=postgresql://db.test/app\nSOURCE_URL=postgresql://db.test/source\n")
    lookup = stats_service._external_postgres_dsn
    assert lookup("MISSING_DSN", sibling_env=(env_file, "SOURCE_URL")) == "postgresql://db.test/source"
    assert lookup("MISSING_DSN", sibling_env=(env_file, "OTHER_URL")) is None


def test_parcel_enrichment_fingerprint_is_computed(monkeypatch):
    monkeypatch.setenv("AECS4U_OPENDATA_POSTGRES_DSN", "postgresql://db.test/opendata")
    monkeypatch.setenv("AECS4U_PVP_MODELVIEW_POSTGRES_DSN", "postgresql://db.test/pvp")
    assert len(stats_service._parcel_enrichment_fingerprint()) == 64


@pytest.mark.parametrize(
    "outcome, available",
    [
        (SimpleNamespace(returncode=0, stdout='{"records": [], "available": true}'), True),
        (SimpleNamespace(returncode=-11, stdout=""), False),
        (SimpleNamespace(returncode=0, stdout="not json"), False),
        (subprocess.TimeoutExpired("worker", 12), False),
    ],
)
def test_isolated_lookup_degrades_when_the_worker_fails(monkeypatch, outcome, available):
    def run(*_args, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(stats_service.subprocess, "run", run)
    result = stats_service._external_postgres_lookup_isolated("PVP", "postgresql://db.test/pvp", "A062_000500.100", None)
    assert result["available"] is available
