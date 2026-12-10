"""Error types for the workflow layer.

Definition errors (missing file, broken schema, unknown references) are raised
*before* dispatch — they are authoring errors and must never be turned into a
successful-looking run.  Runtime errors (script exit code, unparsable LLM
answer) never raise out of the adapter; they become ``ok=False`` results so a
workflow can apply ``on_error``.
"""
from __future__ import annotations


class DefinitionError(Exception):
    """The definition file is missing, unreadable or has no valid shape."""


class WorkflowValidationError(DefinitionError):
    """The definition parsed but violates a schema or graph rule."""


class GatePending(Exception):
    """Reserved: a gate call is waiting for a human decision.

    Gates are implemented as halted calls, so this is currently only used to
    signal the state from helpers/tests.
    """
