"""Tool facade: run a ``task.md`` or ``workflow.md`` definition.

The only LLM-facing entry point of the workflow layer.  It passes the session
through to :func:`runtime.workflows.dispatch.invoke_task` and returns the
created :class:`AgentTaskCall`; auto-await resolves it like any framework task.
"""

from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.workflows.dispatch import invoke_task


def workflow_run(_session: Session, task: str, **inputs: Any) -> Any:
    """Run a workflow or task definition and return its call.

    Args:
        task: Definition id (``timeline/ingest_raw_files``) or path.
        inputs: The declared inputs of the definition as keyword arguments.
    """
    return invoke_task(task, session=_session, **inputs)
