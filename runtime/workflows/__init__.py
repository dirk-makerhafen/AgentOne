"""Workflow layer — ``task.md`` / ``workflow.md`` execution on the task runtime.

The package deliberately contains no scheduler and no run store.  It parses and
validates definitions, resolves references, and compiles a workflow graph into
ordinary :class:`AgentTaskCall` trees that the existing scheduler executes.

Entry points:

* :func:`runtime.workflows.dispatch.invoke_task` — create and dispatch a root
  call for a definition id or path.
* :func:`runtime.workflows.execute.execute_definition` — the
  ``AgentTaskRun.apply()`` branch for the two workflow execution modes.
"""

from runtime.workflows.errors import DefinitionError, WorkflowValidationError

__all__ = ["DefinitionError", "WorkflowValidationError"]
