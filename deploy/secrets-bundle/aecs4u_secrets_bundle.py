"""Expand a Cloud Run secret bundle into environment variables at interpreter start.

Cloud Run maps one Secret Manager secret per project, a JSON object
``{"ENV_NAME": "value", ...}``, to the ``AECS4U_SECRETS_JSON`` environment variable.
``aecs4u_secrets_bundle.pth`` (installed next to this module in site-packages)
imports this module whenever Python starts, so every process in the image (the
web server, Alembic migrations, worker jobs) sees the individual variables before
any application code or settings class reads them.

Rules:
- A variable already set in the process environment wins over the bundle.
- ``AECS4U_BUNDLE_ALIASES="TARGET=SOURCE[,TARGET=SOURCE...]"`` sets TARGET from
  bundle key SOURCE, replacing the bundle's own TARGET. A migration job uses
  ``DATABASE_URL=DATABASE_URL_DIRECT`` to get the direct (non-pooled) DSN.
- Non-string JSON values are passed on JSON-encoded.
- ``AECS4U_SECRETS_JSON`` is removed from the environment after expansion.
- Without ``AECS4U_SECRETS_JSON`` (local development, tests) nothing happens.

Errors are reported on stderr and never print secret values. Python ignores an
exception raised from a .pth file, so a broken bundle cannot stop the
interpreter; the application then fails on its own missing-setting checks.

Canonical copy: aecs4u-github/architecture/configuration/secrets-bundle/.
Each repository vendors an identical copy under docker/secrets-bundle/.
"""

from __future__ import annotations

import json
import os
import sys

BUNDLE_VAR = "AECS4U_SECRETS_JSON"
ALIASES_VAR = "AECS4U_BUNDLE_ALIASES"


def _warn(message: str) -> None:
    sys.stderr.write(f"aecs4u_secrets_bundle: {message}\n")


def expand(environ: "os._Environ[str] | dict[str, str]" = os.environ) -> list[str]:
    """Expand the bundle into ``environ``; return the names that were set."""
    raw = environ.pop(BUNDLE_VAR, None)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError as exc:
        _warn(f"{BUNDLE_VAR} is not valid JSON ({exc.__class__.__name__} at position "
              f"{getattr(exc, 'pos', '?')}); no secrets were loaded")
        return []
    if not isinstance(data, dict):
        _warn(f"{BUNDLE_VAR} must be a JSON object; no secrets were loaded")
        return []

    values = {
        str(key): value if isinstance(value, str) else json.dumps(value)
        for key, value in data.items()
        if value is not None
    }
    for pair in environ.get(ALIASES_VAR, "").split(","):
        target, sep, source = (part.strip() for part in pair.partition("="))
        if not pair.strip():
            continue
        if not sep or not target or not source:
            _warn(f"ignoring malformed {ALIASES_VAR} entry {pair.strip()!r}")
        elif source not in values:
            _warn(f"{ALIASES_VAR}: bundle has no key {source!r} for {target!r}")
        else:
            values[target] = values[source]

    applied = []
    for key, value in values.items():
        if key not in environ:
            environ[key] = value
            applied.append(key)
    return applied


expand()
