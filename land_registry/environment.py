"""Load shared and Land Registry configuration for one runtime profile."""

from __future__ import annotations

import os
from pathlib import Path

from aecs4u_domain.config import load_environment_profile, normalize_environment

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_WORKSPACE_PREFIXES = (
    "LAND_REGISTRY_",
    "CADASTRAL_",
    "ANNCSU_",
    "ISTAT_",
    "OMI_",
    "PVP_",
    "MIGLIORIASTE_",
)
_EXTRA_APP_BASE_FILES = ("environments/shared.env",)
_EXTRA_APP_PROFILE_FILES = ("environments/{environment}.env",)
_APP_PROFILE_PATTERN = ".env.{environment}"
_DERIVED_APP_SETTINGS = {
    "development": {"LAND_REGISTRY_RELOAD": "true", "CADASTRAL_USE_LOCAL_FILES": "true"},
    "testing": {"LAND_REGISTRY_RELOAD": "false", "CADASTRAL_USE_LOCAL_FILES": "false"},
    "staging": {"LAND_REGISTRY_RELOAD": "false", "CADASTRAL_USE_LOCAL_FILES": "false"},
    "production": {"LAND_REGISTRY_RELOAD": "false", "CADASTRAL_USE_LOCAL_FILES": "false"},
}
_loaded_profile = None


def _load_profile(environ=None):
    return load_environment_profile(
        PROJECT_ROOT,
        workspace_prefixes=_WORKSPACE_PREFIXES,
        extra_app_base_files=_EXTRA_APP_BASE_FILES,
        app_profile_pattern=_APP_PROFILE_PATTERN,
        extra_app_profile_patterns=_EXTRA_APP_PROFILE_FILES,
        environ=environ,
    )


def load_environment() -> str:
    """Load the four dotenv layers and retain Land Registry's database rules.

    Staging intentionally uses the production database URL, selected from the
    production profile, while production prefers an explicit DATABASE_URL.
    """
    global _loaded_profile
    if _loaded_profile is not None:
        return _loaded_profile.environment

    profile = _load_profile()
    selected = profile.environment
    process_values = profile.process_values

    if selected == "production" and "DATABASE_URL" not in process_values:
        if not profile.values.get("DATABASE_URL"):
            production_dsn = profile.values.get("LAND_REGISTRY_POSTGRES_DSN") or profile.values.get(
                "LAND_REGISTRY_POSTGRES_DSN_PROD"
            )
            if production_dsn:
                os.environ["DATABASE_URL"] = production_dsn

    if selected == "staging" and "DATABASE_URL" not in process_values:
        os.environ.pop("DATABASE_URL", None)
        production_profile = _load_profile(environ={"ENVIRONMENT": "production"})
        production_database_url = (
            production_profile.values.get("DATABASE_URL")
            or production_profile.values.get("LAND_REGISTRY_POSTGRES_DSN")
            or production_profile.values.get("LAND_REGISTRY_POSTGRES_DSN_PROD")
        )
        if production_database_url:
            os.environ["DATABASE_URL"] = production_database_url

    # These are app-specific environment switches. Their profile-file values
    # remain valid overrides; otherwise derive them from ENVIRONMENT.
    for key, value in _DERIVED_APP_SETTINGS[selected].items():
        explicit_profile_value = any(
            str(layer.get(key, "")).strip() for layer in profile.layers[3:]
        )
        if key not in process_values and not explicit_profile_value:
            os.environ[key] = value

    dsn_suffix = {
        "development": "LOCALHOST",
        "testing": "TEST",
        "staging": "STAGING",
        "production": "PROD",
    }[selected]
    for database in os.environ.get("POSTGRES_DATABASES", "").split(","):
        name = database.strip().upper()
        dsn = os.environ.get(f"{name}_POSTGRES_DSN_{dsn_suffix}") if name else None
        if dsn and f"{name}_POSTGRES_DSN" not in os.environ:
            os.environ[f"{name}_POSTGRES_DSN"] = dsn

    # The installed shared auth package still reads the historical browser alias.
    if "CLERK_PUBLISHABLE_KEY" not in os.environ and "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY" in os.environ:
        os.environ["CLERK_PUBLISHABLE_KEY"] = os.environ["NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY"]
    if "CLERK_PUBLISHABLE_KEY" in os.environ:
        os.environ["NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY"] = os.environ["CLERK_PUBLISHABLE_KEY"]

    os.environ["ENVIRONMENT"] = selected
    _loaded_profile = profile
    return selected


CURRENT_ENVIRONMENT = load_environment()
