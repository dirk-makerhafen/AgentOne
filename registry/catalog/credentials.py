"""Resolve provider API credentials for catalog model-list discovery.

The catalog pipeline can ask each provider's own ``/models`` endpoint for the
models it actually serves.  Many endpoints only answer with an authenticated
request, so this module resolves one credential per generated provider without
ever writing it to the dataset or the fetch cache.

Resolution order (first hit wins) is:

1. an enabled ``ApiKey`` row for the matching DB provider (or that provider's
   ``default_api_key``),
2. an environment variable named by the provider record's ``env`` list
   (``OPENROUTER_API_KEY``, ``GROQ_API_KEY``, ``HF_TOKEN``, ...),
3. the curated ``default_api_key`` on the record itself (e.g. OpenCode Zen's
   public key).

The DB lookup is optional.  Catalog generation also runs against a fresh
checkout with no migrations applied, where the resolver silently falls back to
environment/default credentials.  This module never logs or returns a key in
an error message; callers get a :class:`Credential` and can record only its
``source`` label.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from registry.catalog.normalize import resolve_provider_slug

# Environment variables whose names look like credentials.  Provider records
# also list non-secret settings such as ``GOOGLE_VERTEX_PROJECT``,
# ``CLOUDFLARE_ACCOUNT_ID`` and ``PRIVATEMODE_ENDPOINT``; those must never be
# treated as bearer tokens.
_ENV_KEY_HINTS = ("KEY", "TOKEN", "PAT", "SECRET", "PASSWORD")
_ENV_NON_KEY_HINTS = (
    "_URL",
    "_URI",
    "_ENDPOINT",
    "_PROJECT",
    "_LOCATION",
    "_REGION",
    "_ACCOUNT_ID",
    "_API_BASE",
    "_BASE_URL",
)
_PLACEHOLDER_HINTS = ("your-", "your_", "<", ">", "changeme", "replace-me")


@dataclass(frozen=True)
class Credential:
    """One resolved provider credential.

    ``source`` is a safe label such as ``db``, ``db-default``,
    ``env:OPENROUTER_API_KEY`` or ``provider-default``.  It is recorded in the
    model-list cache manifest to explain how discovery authenticated; the key
    itself is never stored.
    """

    key: str
    source: str


def _looks_like_secret(value: str) -> bool:
    """Reject obvious placeholders and values that cannot be a token."""
    text = value.strip()
    if not text or any(char.isspace() for char in text):
        return False
    lowered = text.lower()
    return not any(hint in lowered for hint in _PLACEHOLDER_HINTS)


def _env_credential(record: Mapping[str, Any], environ: Mapping[str, str]) -> Credential | None:
    for name in record.get("env") or []:
        variable = str(name or "").strip()
        if not variable:
            continue
        upper = variable.upper()
        if any(hint in upper for hint in _ENV_NON_KEY_HINTS):
            continue
        if not any(hint in upper for hint in _ENV_KEY_HINTS):
            continue
        value = str(environ.get(variable) or "").strip()
        if _looks_like_secret(value):
            return Credential(value, f"env:{variable}")
    return None


def _match_db_credential(record: Mapping[str, Any], database: Mapping[str, Credential]) -> Credential | None:
    """Match the record's own slug before aliases, so aliases cannot steal a key."""
    values: list[Any] = [record.get("slug"), record.get("name"), record.get("catalog_name")]
    values.extend(record.get("aliases") or [])
    seen: set[str] = set()
    for value in values:
        if value in (None, ""):
            continue
        slug = resolve_provider_slug(value)
        if not slug or slug == "unknown" or slug in seen:
            continue
        seen.add(slug)
        if slug in database:
            return database[slug]
    return None


def _db_credentials() -> dict[str, Credential]:
    """Load enabled keys from the DB, if Django and the tables are available.

    Returns an empty mapping for a fresh checkout (no tables) or a run outside
    Django.  A provider contributes either its first enabled key or its
    keyless ``default_api_key``.
    """
    try:
        # Imported lazily: catalog generation must also run against a fresh
        # checkout with no Django app registry/migrations available.
        from server.models.providers.api_provider import ApiProvider  # pylint: disable=import-outside-toplevel
    except Exception:  # pylint: disable=broad-exception-caught
        return {}

    try:
        rows = ApiProvider.objects.filter(enabled=True).prefetch_related("api_keys")
        result: dict[str, Credential] = {}
        for provider in rows:
            keys = sorted(provider.api_keys.all(), key=lambda key: key.pk or 0)
            key = next((row.key for row in keys if row.enabled and row.key), "")
            source = "db"
            if not key and provider.default_api_key:
                key = provider.default_api_key
                source = "db-default"
            if key and _looks_like_secret(key):
                result[provider.slug] = Credential(key, source)
        return result
    except Exception:  # pylint: disable=broad-exception-caught
        # Missing migrations, a misconfigured DB or no Django settings: model
        # discovery still works, it just uses env/default credentials.
        return {}


def _normalize_db_keys(db_keys: Mapping[str, Any]) -> dict[str, Credential]:
    result: dict[str, Credential] = {}
    for slug, value in (db_keys or {}).items():
        if isinstance(value, Credential):
            credential = value
        else:
            credential = Credential(str(value), "db")
        if credential.key:
            result[str(slug)] = credential
    return result


def resolve_credentials(
    providers: Mapping[str, Mapping[str, Any]],
    *,
    db_keys: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Credential]:
    """Return ``provider_slug -> Credential`` for providers that have one.

    ``db_keys`` and ``environ`` are injectable so tests can exercise precedence
    without a database or a polluted process environment.  ``db_keys=None``
    loads the enabled DB keys; passing an explicit mapping (including ``{}``)
    skips the DB entirely.
    """
    database = _normalize_db_keys(db_keys) if db_keys is not None else _db_credentials()
    environment = os.environ if environ is None else environ
    resolved: dict[str, Credential] = {}

    for slug, record in providers.items():
        if not isinstance(record, Mapping):
            continue
        identities = {**record, "slug": slug}

        credential = _match_db_credential(identities, database)
        if credential is None:
            credential = _env_credential(record, environment)
        if credential is None:
            default = str(record.get("default_api_key") or "").strip()
            if _looks_like_secret(default) or default in ("local", "public"):
                credential = Credential(default, "provider-default")

        if credential is not None and credential.key:
            resolved[slug] = credential
    return resolved
