"""Deterministic provider/model catalog generation.

This package turns three curated upstream JSON sources into the canonical
JSON dataset under ``.agentone/providers/`` and ``.agentone/models/``:

* ``awesome-free-llm-apis`` — free-tier providers with base URLs and models
* ``freellmapi-catalog``    — signed monthly catalog of free platform/models
* ``opencode-models-api``   — detailed model metadata (capabilities, costs,
  release/update dates, reasoning options)

A fourth, additive pass asks each generated provider's own ``/models``
endpoint (authenticated when a credential is available) for models the curated
feeds miss.

Raw downloads are cached in
``docs/free-tier-verification/var/provider-catalog/`` so rebuilds are fast,
reproducible and visible to agents working in the checkout; use ``--offline``
to rebuild from cache.
The generated dataset is loaded into the DB by
:mod:`registry.loader.load_providers_json` (called from ``reload_all``).
"""
