"""Workflow runs as sessions: start, pause, resume, stop, re-run, gate answers.

Every run gets its own ``WORKFLOW_RUN`` session on the AgentOne home workspace.
That makes the existing controls apply to exactly one run:

* pause/resume  → ``Session.pause()`` / ``resume()`` (no new task runs start,
  running steps finish, agent subsessions pause too);
* stop          → ``stop_generation()`` on the run and its subsessions;
* re-run        → a new session, so nothing is reused from the old run.
"""
from __future__ import annotations

import uuid
from typing import Any

from runtime.workflows import dispatch
from runtime.workflows.errors import DefinitionError

#: Argument keys the engine adds itself; they are not user inputs.
RESERVED_ARGUMENTS = (dispatch.WORKSPACE_ROOT_KEY, dispatch.STEP_TDV_KEY)


class RunError(Exception):
    """A run could not be started or controlled (shown to the user)."""


def _run_agent():
    from server.models.agents.agent import AgentModel

    candidates = AgentModel.objects.filter(
        is_archived=False,
        parent_agent__isnull=True,
        parent_skill__isnull=True,
        latest_agent_version__isnull=False,
    )
    agent = candidates.filter(name="AgentOne").first() or candidates.first()
    if agent is None:
        raise RunError("no agent is available to run a workflow")
    return agent


def start_run(definition_id: str, inputs: dict[str, Any] | None = None):
    """Start *definition_id* in a fresh run session; return its root call."""
    from server.models.enums.session_enums import SessionType
    from server.models.sessions.session import SessionModel
    from runtime.workspace.workspaces import Workspaces

    agent = _run_agent()
    workspace = Workspaces.agentone_home_workspace()
    name = f"flow:{definition_id}:{uuid.uuid4().hex[:8]}"
    session_version = agent.latest_agent_version.get_or_create_session(
        name=name,
        display_name=f"Run · {definition_id}",
        description=f"Workflow run of {definition_id}",
        workspace=workspace,
        session_type=SessionType.WORKFLOW_RUN,
    )
    session_model = SessionModel.objects.get(pk=session_version.session_id)
    try:
        return dispatch.invoke_task(
            definition_id,
            session=session_model.get_runtime(),
            **(inputs or {}),
        )
    except Exception:
        session_model.delete()
        raise


def run_session(root_call):
    """The run's session model (the root call always belongs to it)."""
    return root_call.session


def pause_run(root_call) -> None:
    run_session(root_call).get_runtime().pause()


def resume_run(root_call) -> None:
    run_session(root_call).get_runtime().resume()


def stop_run(root_call) -> int:
    """Stop the run: its root ends ``ENDED_STOPPED`` and its live calls are cancelled.

    The root is ended first.  Cancelling the steps alone would fail the root
    through its collect step before the root's own turn, and a user stop would
    then read as a failed run.  Returns the number of calls that were stopped.
    """
    from django.utils import timezone

    from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
    from server.models.sessions.session import SessionModel
    from server.models.tasks.agent_task_call import AgentTaskCall

    AgentTaskCall.atomic_update_by_pk(
        root_call.pk,
        expect={"status__in": [TaskCallStatus.NEW, TaskCallStatus.WAITING, TaskCallStatus.ACTIVE]},
        status=TaskCallStatus.ENDED,
        status_detail=TaskCallStatusDetail.ENDED_STOPPED,
        ended_at=timezone.now(),
    )
    session = run_session(root_call)
    sessions = [session, *SessionModel.objects.filter(parent_session=session)]
    stopped = 0
    for model in sessions:
        stopped += model.get_runtime().stop_generation()
    return stopped


def rerun(root_call):
    """Start the same definition again with the same inputs (a new run)."""
    definition_id = root_call.task_definition.name
    arguments = root_call.carguments_json or {}
    inputs = {key: value for key, value in arguments.items() if key not in RESERVED_ARGUMENTS}
    try:
        return start_run(definition_id, inputs)
    except DefinitionError as exc:
        raise RunError(str(exc)) from exc


def answer_gate(call_id: int, *, label: str = "", text: str = "") -> tuple[bool, str]:
    """Answer a workflow gate with one action label or a free-text comment."""
    from runtime.tasks.call_scheduler import CallScheduler
    from runtime.user_questions import normalize_questions
    from server.models.tasks.agent_task_call import AgentTaskCall

    call = AgentTaskCall.objects.filter(pk=call_id).first()
    if call is None:
        return False, "This decision no longer exists."
    questions = normalize_questions((call.carguments_json or {}).get("questions"), gate=True)
    if not questions:
        return False, "This call is not a workflow decision."
    value = (text or "").strip() or (label or "").strip()
    if not value:
        return False, "Choose an action or write a comment."
    return CallScheduler.answer_question_call(call.pk, {questions[0]["question"]: value})
