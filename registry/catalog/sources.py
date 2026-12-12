"""Fetch and cache the three upstream catalog sources.

The cache is re-syncable state, so it lives in the research var tree inside
the checkout (``docs/free-tier-verification/var/provider-catalog``, via
``runtime.paths.provider_catalog_cache_dir()``) where agents can inspect it.
Every fetch is written atomically and checked before a rebuild starts: a
failed download never leaves a half-updated source file behind.
"""

from __future__ import annotations

import base64
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

import requests

from registry.catalog.credentials import Credential
from runtime.paths import provider_catalog_cache_dir

try:  # optional: only needed to verify the signed FreeLLMAPI feed
    from cryptography.hazmat.primitives import serialization
except ImportError:  # pragma: no cover - depends on the environment
    serialization = None

AWESOME_URL = (
    "https://raw.githubusercontent.com/mnfst/awesome-free-llm-apis/"
    "refs/heads/main/data.json"
)
FREELLMAPI_URL = "https://api.freellmapi.co/v1/latest"
OPENCODE_FIXTURE_URL = (
    "https://raw.githubusercontent.com/anomalyco/opencode/2.0/"
    "packages/opencode/test/tool/fixtures/models-api.json"
)
OPENCODE_LIVE_URL = "https://opencode.ai/zen/v1/models"

AWESOME_FILE = "awesome-free-llm-apis.json"
FREELLMAPI_FILE = "freellmapi-catalog.json"
OPENCODE_FILE = "opencode-models-api.json"
OPENCODE_LIVE_FILE = "opencode-live-models.json"
MANIFEST_FILE = "sources.json"
MODEL_LIST_DIR = "model-lists"
MODEL_LIST_MANIFEST_FILE = "manifest.json"
MODEL_LIST_TIMEOUT = 8

# Providers whose model-list path is not ``{api_base}/models`` even when the
# base already ends in a version segment.  The value is appended verbatim when
# the base carries no version yet; when it does, only ``/models`` is appended.
MODEL_LIST_PATH_OVERRIDES: dict[str, str] = {
    "google-gemini": "/v1beta/models",
}

# A path that already looks versioned (``/v1``, ``/v1beta``, ``/v4``,
# ``/api/v1``) means the model list lives at ``{base}/models``.
_VERSIONED_PATH = re.compile(r"/(?:v\d+(?:beta|alpha)?|api/v\d+(?:beta|alpha)?)/?$", re.I)

_GOOGLE_HOSTS = ("generativelanguage.googleapis.com",)
_GOOGLE_PREFIXES = ("gemini", "google", "google_ai_studio")
_ANTHROPIC_HOSTS = ("api.anthropic.com",)
_ANTHROPIC_PREFIXES = ("anthropic", "anthropic_messages")

# Pinned public key from docs/en/architecture/05-catalog-sync.md in the
# freellmapi repository.  A mismatch means the response was tampered with or
# routed from the wrong feed, so we refuse to write it.
PINNED_CATALOG_PUBKEY = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAq9yv4+3EeyMHKsfVYBhkcz1lYgIXSUeHNnN6tNgYX3k=
-----END PUBLIC KEY-----"""


@dataclass
class SourceBundle:
    """Parsed payloads plus provenance for one rebuild."""

    awesome: dict[str, Any] = field(default_factory=dict)
    freellmapi: dict[str, Any] = field(default_factory=dict)
    opencode: dict[str, Any] = field(default_factory=dict)
    opencode_live: dict[str, Any] = field(default_factory=dict)
    provider_models: dict[str, Any] = field(default_factory=dict)
    manifest: dict[str, Any] = field(default_factory=dict)

    def available(self) -> list[str]:
        """Names of the sources that actually carry data."""
        return [
            name
            for name, payload in (
                ("awesome-free-llm-apis", self.awesome),
                ("freellmapi-catalog", self.freellmapi),
                ("opencode-models-api", self.opencode),
            )
            if payload
        ]


def cache_dir() -> Path:
    """Directory holding the raw upstream payloads."""
    return provider_catalog_cache_dir()


def write_json(path: Path, data: Any) -> None:
    """Write UTF-8 JSON with a stable format, atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default: Any = None) -> Any:
    """Read a cached JSON file, returning *default* when absent/corrupt."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def verify_catalog_signature(body: bytes, signature: str | None) -> str:
    """Verify the FreeLLMAPI Ed25519 signature when cryptography is present."""
    if not signature:
        return "missing"
    if serialization is None:
        return "unverified (cryptography not installed)"

    try:
        public_key = serialization.load_pem_public_key(PINNED_CATALOG_PUBKEY.encode())
        public_key.verify(base64.b64decode(signature), body)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise RuntimeError(
            "FreeLLMAPI catalog signature verification FAILED; refusing to write raw data"
        ) from exc
    return "verified"


def _get_json(url: str, *, headers: dict[str, str] | None = None) -> tuple[Any, bytes, str | None]:
    response = requests.get(url, timeout=60, headers=headers or {"Accept": "application/json"})
    response.raise_for_status()
    return response.json(), response.content, response.headers.get("x-catalog-signature")


def fetch_sources(
    target_dir: Path | None = None,
    *,
    offline: bool = False,
) -> SourceBundle:
    # pylint: disable=too-many-locals
    """Download (or load from cache) all upstream sources.

    ``offline=True`` only reads the cache; it is used by tests and by rebuilds
    that must not touch the network.  A source whose download fails in an
    online run is left at its last cached payload and recorded in the manifest
    as ``stale`` so the rebuild can report it instead of silently using old
    data.
    """
    target_dir = Path(target_dir) if target_dir is not None else cache_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest = read_json(target_dir / MANIFEST_FILE, {}) or {}
    if not isinstance(manifest, dict):
        manifest = {}
    entries: dict[str, Any] = dict(manifest.get("sources") or {})
    errors: list[str] = []

    awesome_url = os.environ.get("AWESOME_FREE_LLMS_URL", AWESOME_URL)
    freellmapi_url = os.environ.get("FREELLMAPI_CATALOG_URL", FREELLMAPI_URL)
    opencode_url = os.environ.get("OPENCODE_MODELS_FIXTURE_URL", OPENCODE_FIXTURE_URL)
    live_url = os.environ.get("OPENCODE_MODELS_LIVE_URL", OPENCODE_LIVE_URL)

    tasks = (
        ("awesome-free-llm-apis", awesome_url, AWESOME_FILE, None),
        ("freellmapi-catalog", freellmapi_url, FREELLMAPI_FILE, "freellmapi"),
        ("opencode-models-api", opencode_url, OPENCODE_FILE, None),
        ("opencode-live-models", live_url, OPENCODE_LIVE_FILE, None),
    )

    for name, url, filename, verify in tasks:
        path = target_dir / filename
        if offline:
            entries.setdefault(name, {"url": url, "status": "cached"})
            continue
        try:
            payload, body, signature = _get_json(url)
            if verify == "freellmapi":
                status = verify_catalog_signature(body, signature)
                tier = payload.get("tier")
                if tier != "monthly" and os.environ.get("FREELLMAPI_ALLOW_LIVE_CATALOG") != "1":
                    raise RuntimeError(
                        f"Expected the public monthly catalog, got tier={tier!r}; "
                        "refusing to ingest a live/Premium feed"
                    )
            else:
                status = "ok"
            write_json(path, payload)
            entries[name] = {
                "url": url,
                "file": filename,
                "status": status,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as exc:  # pylint: disable=broad-exception-caught
            message = f"{name}: {exc}"
            errors.append(message)
            entries[name] = {
                "url": url,
                "file": filename,
                "status": "stale" if path.exists() else "missing",
                "error": str(exc),
            }

    payload_manifest = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "offline": offline,
        "sources": entries,
        "errors": errors,
    }
    if not offline:
        write_json(target_dir / MANIFEST_FILE, payload_manifest)
    else:
        payload_manifest["fetched_at"] = manifest.get("fetched_at", "")
        payload_manifest["errors"] = manifest.get("errors", [])

    awesome = read_json(target_dir / AWESOME_FILE, {}) or {}
    catalog = read_json(target_dir / FREELLMAPI_FILE, {}) or {}
    opencode = read_json(target_dir / OPENCODE_FILE, {}) or {}
    live = read_json(target_dir / OPENCODE_LIVE_FILE, {}) or {}

    return SourceBundle(
        awesome=awesome if isinstance(awesome, dict) else {},
        freellmapi=catalog if isinstance(catalog, dict) else {},
        opencode=opencode if isinstance(opencode, dict) else {},
        opencode_live=live if isinstance(live, dict) else {},
        manifest=payload_manifest,
    )


def model_list_url(slug: str, api_base: Any) -> str:
    # pylint: disable=too-many-return-statements
    """Best-effort URL for a provider's model-list endpoint.

    Returns an empty string when the base URL is account-specific (contains a
    placeholder) or not HTTP(S), because guessing there would be unsafe.
    A base that already ends in a version path (``/v1``, ``/v1beta``,
    ``/api/v1``, ``/v4``) gets ``/models`` appended; a bare host gets the
    provider-specific or OpenAI ``/v1/models`` convention.
    """
    base = str(api_base or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")) or "{" in base or "}" in base:
        return ""
    hostname = (urlparse(base).hostname or "").lower()
    if hostname in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return ""
    override = MODEL_LIST_PATH_OVERRIDES.get(slug)
    if override:
        if base.endswith(override):
            return base
        if _VERSIONED_PATH.search(base):
            return base + "/" + override.rsplit("/", 1)[-1]
        return base + override
    if _VERSIONED_PATH.search(base):
        return base + "/models"
    return base + "/v1/models"


def auth_headers(slug: str, provider: Mapping[str, Any], key: str) -> dict[str, str]:
    """Return the headers a provider expects for an authenticated request.

    The default is ``Authorization: Bearer`` (OpenAI-compatible gateways).
    Google's Generative Language API expects ``x-goog-api-key`` and Anthropic
    expects ``x-api-key`` plus a dated ``anthropic-version``.
    """
    if not key or key in ("local", "public"):
        return {}
    base = str(provider.get("api_base") or "")
    hostname = (urlparse(base).hostname or "").lower()
    prefix = str(provider.get("litellm_prefix") or "").strip().lower()
    if slug == "google-gemini" or hostname in _GOOGLE_HOSTS or prefix in _GOOGLE_PREFIXES:
        return {"x-goog-api-key": key}
    anthropic_wire = "/anthropic/" in f"{base.rstrip('/')}/"
    if (
        hostname in _ANTHROPIC_HOSTS
        or prefix in _ANTHROPIC_PREFIXES
        or anthropic_wire
    ):
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}
    return {"Authorization": f"Bearer {key}"}


def model_list_items(payload: Any) -> list[dict[str, Any]]:
    # pylint: disable=too-many-return-statements
    """Normalize the common provider ``/models`` response shapes."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []

    data = payload.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict) and isinstance(data.get("models"), list):
        return [item for item in data["models"] if isinstance(item, dict)]

    models = payload.get("models")
    if isinstance(models, list):
        return [item for item in models if isinstance(item, dict)]
    if isinstance(models, dict):
        return [
            {**value, "id": key} if isinstance(value, dict) else {"id": key}
            for key, value in models.items()
        ]

    items: list[dict[str, Any]] = []
    for key, value in payload.items():
        if key.startswith("_"):
            continue
        items.append({**value, "id": key} if isinstance(value, dict) else {"id": key})
    return items


def model_item_id(item: dict[str, Any]) -> str:
    """Best-effort raw model ID from an arbitrary provider model item."""
    for key in ("id", "model", "model_id", "name", "slug"):
        value = item.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def _fetch_one_model_list(
    slug: str,
    url: str,
    target_dir: Path,
    *,
    headers: Mapping[str, str] | None = None,
    auth: str = "none",
) -> dict[str, Any]:
    path = target_dir / slug
    request_headers = {"Accept": "application/json", **(headers or {})}
    try:
        response = requests.get(url, timeout=MODEL_LIST_TIMEOUT, headers=request_headers)
        auth_used = auth
        if headers and response.status_code in (401, 403):
            # Several gateways expose ``/models`` publicly even when chat
            # completions need a key.  Retry anonymously before recording a
            # failure, so a stale key never hides a public model list.
            response = requests.get(
                url,
                timeout=MODEL_LIST_TIMEOUT,
                headers={"Accept": "application/json"},
            )
            auth_used = "anonymous-fallback" if response.ok else "rejected"
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, (dict, list)):
            raise ValueError(f"expected a JSON object/list, got {type(payload).__name__}")
        cached = {
            "_meta": {
                "provider": slug,
                "url": url,
                "status": "ok",
                "auth": auth_used,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            },
            "data": payload,
        }
        write_json(path.with_suffix(".json"), cached)
        return {"url": url, "status": "ok", "file": f"{slug}.json", "auth": auth_used}
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return {"url": url, "status": "unavailable", "error": str(exc), "auth": auth}


def _credential_parts(value: Any) -> tuple[str, str]:
    """Return ``(key, source)`` for a credential mapping value."""
    if value is None:
        return "", "none"
    if isinstance(value, Credential):
        return value.key, value.source
    if isinstance(value, str):
        return value, "explicit"
    key = getattr(value, "key", "")
    source = getattr(value, "source", "explicit")
    return str(key or ""), str(source or "explicit")


def fetch_provider_model_lists(
    providers: dict[str, dict],
    target_dir: Path | None = None,
    *,
    offline: bool = False,
    workers: int = 8,
    credentials: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    # pylint: disable=too-many-locals
    """Fetch/cache each provider's ``/models`` payload.

    This is a best-effort discovery source, not a source of truth: failures are
    recorded in the manifest and never abort a rebuild.  In offline mode only
    cached payloads are returned, so extraction stays reproducible.

    ``credentials`` maps a provider slug to a :class:`Credential` (or a bare
    key string).  Authenticated requests use the provider's expected header;
    on 401/403 the probe retries anonymously so public model lists are still
    discovered.  Keys are never written to the cache — only the credential
    source label is recorded for auditability.
    """
    target = (Path(target_dir) if target_dir is not None else cache_dir()) / MODEL_LIST_DIR
    target.mkdir(parents=True, exist_ok=True)
    manifest_path = target / MODEL_LIST_MANIFEST_FILE
    previous = read_json(manifest_path, {}) or {}
    entries: dict[str, Any] = dict(previous.get("providers") or {}) if isinstance(previous, dict) else {}
    errors: list[str] = []
    credentials = credentials or {}

    if not offline:
        tasks: list[tuple[str, str, dict[str, str], str]] = []
        for slug, provider in sorted(providers.items()):
            url = model_list_url(slug, provider.get("api_base"))
            if not url:
                continue
            key, source = _credential_parts(credentials.get(slug))
            headers = auth_headers(slug, provider, key)
            tasks.append((slug, url, headers, source if headers else "none"))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _fetch_one_model_list,
                    slug,
                    url,
                    target,
                    headers=headers,
                    auth=auth_label,
                ): slug
                for slug, url, headers, auth_label in tasks
            }
            for future in as_completed(futures):
                slug = futures[future]
                result = future.result()
                entries[slug] = result
                if result["status"] != "ok":
                    errors.append(f"{slug}: {result.get('error', 'unavailable')}")

        manifest = {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "offline": False,
            "providers": entries,
            "errors": errors,
        }
        write_json(manifest_path, manifest)
    else:
        errors = list(previous.get("errors") or []) if isinstance(previous, dict) else []

    result: dict[str, dict[str, Any]] = {}
    for slug in sorted(entries):
        payload = read_json(target / f"{slug}.json", {})
        if isinstance(payload, dict) and "data" in payload:
            result[slug] = payload
    return result
