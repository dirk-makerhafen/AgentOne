from __future__ import annotations
import secrets
import string
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from server.models.content import resolve_generic_content_refs
from server.models.tasks.agent_task_call import AgentTaskCall
from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail, TaskRunStatus
from runtime.tasks.call_fsm import TaskCallStateMachine
if TYPE_CHECKING:
    from server.models.tasks.agent_task_run import AgentTaskRun
    from server.models.tasks.task_instance import TaskInstance


def _merge_guardrail_verdicts(*verdicts: Any) -> Any:
    """Combine guardrail verdicts — ``deny`` wins, else ``ask``, else allow."""
    best = None
    for verdict in verdicts:
        if verdict is None:
            continue
        if verdict.action == "deny":
            return verdict
        if verdict.action == "ask" and (best is None or best.action == "allow"):
            best = verdict
    return best if best is not None else (verdicts[0] if verdicts else None)


AUTO_REVIEW_TOOL_NAMES = ("python", "shell", "terminal_exec", "terminal_send")


class _TaskUnavailable:
    """Sentinel: the call was picked up but no run could be created.

    ``_pick_up_and_create_run`` returns this (instead of ``None``, which means
    the pick-up race was lost) when :meth:`AgentTaskRun.create` cannot resolve
    the call's task in the session's agent scope even after falling back to the
    call's pinned task version.
    """

    def __init__(self, task_name: str) -> None:
        self.task_name = task_name



class CallScheduler:
    """
    Orchestrates the lifecycle of AgentTaskCall instances.

    Coordinates dependency resolution, approval gating, task-run dispatch,
    after-run hooks, and success/error callbacks.  All status changes are
    delegated to :class:`TaskCallStateMachine`.
    """

    @staticmethod
    def _apply_async(task_call_id: int) -> None:
        """
        Entry point for scheduling a task call.

        Transitions the call to ``WAITING_DEPENDENCY`` and, if no argument
        references are still running, immediately proceeds to
        :meth:`on_all_arg_reference_tasks_ended`.
        """
        tc = AgentTaskCall.objects.get(pk=task_call_id)
        if not TaskCallStateMachine.enter_dependency_wait(task_call_id):
            #print("not updated, skip")
            return

        tc = AgentTaskCall.objects.get(pk=task_call_id)
        if tc.taskcall_arg_references.exclude(status=TaskCallStatus.ENDED).exists():
            #print("required_calls unfinished")
            return
        CallScheduler.on_all_arg_reference_tasks_ended(task_call_id)

    # ------------------------------------------------------------------
    # Argument (dependency) task handling
    # ------------------------------------------------------------------

    @staticmethod
    def _ref_failure_policy(task_call_id: int) -> str:
        """How a call reacts when an argument reference does not succeed.

        ``cancel`` (default) — existing behaviour: stop/cancel the dependent.
        ``skip``   — end the dependent ``ENDED_SKIPPED`` (workflow parse stage).
        ``wait``   — ignore the failure and keep waiting; the call runs once
                     every reference ended (``workflow_collect`` with its
                     ``tolerate_missing_refs`` behaviour).

        The policy is read from the call arguments (``__on_ref_failure__``) so
        it travels with the call and survives restarts.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall

        args = (
            AgentTaskCall.objects.filter(pk=task_call_id)
            .values_list("carguments_json", flat=True)
            .first()
        )
        value = args.get("__on_ref_failure__") if isinstance(args, dict) else None
        return value if value in ("cancel", "skip", "wait") else "cancel"

    @staticmethod
    def _skip_dependent(
        task_call_id: int, last_taskrun_id: int, status_detail: TaskCallStatusDetail
    ) -> None:
        """End *task_call_id* ``ENDED_SKIPPED`` and propagate."""
        if TaskCallStateMachine.skip(task_call_id):
            CallScheduler._on_taskcall_ended(task_call_id, last_taskrun_id, status_detail)
            return
        CallScheduler._cancel_safe(task_call_id, last_taskrun_id, status_detail)

    @staticmethod
    def _transitive_refs_pending(tc: AgentTaskCall) -> bool:
        """True when a *transitive* argument reference is still running.

        Argument resolution at run time is recursive: resolving a direct
        reference's result dives into that result's own ``AgentTaskCall`` /
        ``AgentTaskRun`` references (e.g. a ``workflow_collect`` gathering a
        nested workflow run whose result lists its step calls).  The
        direct-only gate (``taskcall_arg_references``) can therefore pass
        while grandchildren are still running, and ``get_result(timeout=0)``
        then raises ``TimeoutError`` and fails the run.  This walk mirrors
        the resolver: from every direct reference's result run, follow refs
        in result_json layer by layer (one IN query per layer) and report
        pending if any referenced call is not ENDED or any referenced run
        is not terminal.  Bounded; exceeding the bounds falls back to
        "not pending" (the historical behaviour) rather than deadlocking.
        """
        from server.models.enums.task_enums import TaskRunStatus
        from server.models.tasks.agent_task_run import AgentTaskRun

        direct_pks = list(
            tc.taskcall_arg_references.values_list("pk", flat=True)
        )
        if not direct_pks:
            return False

        seen_calls: set[int] = set(direct_pks)
        seen_runs: set[int] = set()
        pending_call_pks = list(direct_pks)
        layers = 0
        while pending_call_pks and layers < 12:
            layers += 1
            # Result runs of the newly discovered calls.
            result_run_ids = {
                rid
                for rid in AgentTaskCall.objects.filter(
                    pk__in=pending_call_pks
                ).values_list("taskcall_result_run_id", flat=True)
                if rid and rid not in seen_runs
            }
            pending_call_pks = []
            payloads: list[Any] = []
            if result_run_ids:
                seen_runs.update(result_run_ids)
                payloads.extend(
                    AgentTaskRun.objects.filter(pk__in=result_run_ids).values_list(
                        "result_json", flat=True
                    )
                )
            # Walk payloads for nested refs.
            new_runs: set[int] = set()
            new_calls: set[int] = set()

            def _walk(data: Any) -> None:
                if isinstance(data, dict):
                    ref_type = data.get("_type")
                    ref_pk = data.get("pk")
                    if ref_type == "AgentTaskCall" and isinstance(ref_pk, int):
                        if ref_pk not in seen_calls:
                            seen_calls.add(ref_pk)
                            new_calls.add(ref_pk)
                        return
                    if ref_type == "AgentTaskRun" and isinstance(ref_pk, int):
                        if ref_pk not in seen_runs:
                            seen_runs.add(ref_pk)
                            new_runs.add(ref_pk)
                        return
                    for value in data.values():
                        _walk(value)
                elif isinstance(data, (list, tuple)):
                    for value in data:
                        _walk(value)

            for payload in payloads:
                _walk(payload)
            if len(seen_calls) + len(seen_runs) > 10000:
                return False  # bound exceeded: fall back to shallow gate
            # Referenced runs contribute their own result payloads next layer.
            if new_runs:
                payloads = list(
                    AgentTaskRun.objects.filter(pk__in=new_runs).values_list(
                        "result_json", flat=True
                    )
                )
                for payload in payloads:
                    _walk(payload)
            pending_call_pks = list(new_calls)

        if (
            AgentTaskCall.objects.filter(pk__in=seen_calls)
            .exclude(status=TaskCallStatus.ENDED)
            .exists()
        ):
            return True
        return bool(
            seen_runs
            and AgentTaskRun.objects.filter(pk__in=seen_runs)
            .exclude(
                status__in=[
                    TaskRunStatus.SUCCESS,
                    TaskRunStatus.FAILURE,
                    TaskRunStatus.RATE_LIMITED,
                ]
            )
            .exists()
        )

    @staticmethod
    def _wait_if_refs_pending(task_call_id: int) -> None:
        """Continue only when every argument reference has ended."""
        from server.models.tasks.agent_task_call import AgentTaskCall

        tc = AgentTaskCall.objects.get(pk=task_call_id)
        if tc.taskcall_arg_references.exclude(status=TaskCallStatus.ENDED).exists():
            return
        CallScheduler.on_all_arg_reference_tasks_ended(task_call_id)

    @staticmethod
    def on_arg_reference_task_ended(
        task_call_id: int,
        last_taskrun_id: int,
        related_call_status: TaskCallStatusDetail | str,
    ) -> None:
        """
        Called when one of the argument-reference tasks has finished.

        If the referenced task was stopped or failed, this call is also
        stopped/cancelled — unless its ``__on_ref_failure__`` policy says
        ``wait`` (gatherer) or ``skip`` (workflow parse stage).  A skipped
        prerequisite skips the dependent.  Otherwise, once **all** argument
        references have ended, :meth:`on_all_arg_reference_tasks_ended` is
        invoked.
        """
        #print("required_task_call_ended", task_call_id)
        policy = CallScheduler._ref_failure_policy(task_call_id)

        if related_call_status == TaskCallStatusDetail.ENDED_SKIPPED:
            if policy == "wait":
                CallScheduler._wait_if_refs_pending(task_call_id)
                return
            CallScheduler._skip_dependent(
                task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_SKIPPED
            )
            return

        if related_call_status == TaskCallStatusDetail.ENDED_STOPPED:
            if policy == "wait":
                CallScheduler._wait_if_refs_pending(task_call_id)
                return
            if TaskCallStateMachine.stop(task_call_id, TaskCallStatusDetail.WAITING_DEPENDENCY):
                CallScheduler._on_taskcall_ended(
                    task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_STOPPED
                )
                print("required_task_call.ENDED_STOPPED, TaskCallStatusDetail.ENDED_STOPPED")
            return

        if related_call_status != TaskCallStatusDetail.ENDED_SUCCESS:
            print(
                "required_task_call NOT ENDED_SUCCESS, TaskCallStatusDetail.ENDED_CANCELLED",
                related_call_status,
            )
            if policy == "wait":
                CallScheduler._wait_if_refs_pending(task_call_id)
                return
            if policy == "skip":
                CallScheduler._skip_dependent(
                    task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_SKIPPED
                )
                return
            if TaskCallStateMachine.cancel(task_call_id, TaskCallStatusDetail.WAITING_DEPENDENCY):
                CallScheduler._on_taskcall_ended(
                    task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_CANCELLED
                )
            else:
                # Dependent may have progressed past WAITING_DEPENDENCY
                # (e.g. WAITING_RETRY, WAITING_QUEUE, ACTIVE_QUEUED).
                CallScheduler._cancel_safe(task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_CANCELLED)
            return

        CallScheduler._wait_if_refs_pending(task_call_id)

    @staticmethod
    def on_all_arg_reference_tasks_ended(task_call_id: int) -> None:
        """
        All argument dependencies have resolved.

        If the call requires approval it is paused at ``HALTED_APPROVAL``;
        otherwise it is enqueued and a new task run is started.

        Guardrail check: for ``shell`` tool calls, run sh-guard on the
        command source.  If the verdict is ``ask`` (risky or blocked) the
        call is dynamically marked as requiring approval so the user can
        decide.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from server.models.enums.task_enums import TaskCallStatusDetail, TaskCallStatus

        #print("all_required_task_calls_ended", task_call_id)

        tc = AgentTaskCall.objects.get(pk=task_call_id)
        policy = CallScheduler._ref_failure_policy(task_call_id)

        # Deep gate: direct references may all have ended while refs nested
        # inside their results (e.g. a nested workflow's step calls) are
        # still running.  Resolution recurses into those, so dispatching now
        # would hit get_result(timeout=0) on a live call and fail the run.
        # Stay in WAITING_DEPENDENCY; the tick's dependency recheck resumes
        # this call once the transitive closure has ended.
        if CallScheduler._transitive_refs_pending(tc):
            return

        # A skipped dependency skips this call too (unless it is a gatherer).
        if policy != "wait" and tc.taskcall_arg_references.filter(
            status_detail=TaskCallStatusDetail.ENDED_SKIPPED
        ).exists():
            CallScheduler._skip_dependent(
                task_call_id, 0, TaskCallStatusDetail.ENDED_SKIPPED
            )
            return

        # Verify ALL arg references ended successfully.  If any dependency
        # failed, was cancelled, or stopped, this call must not proceed.
        # (The per-dependency callback in on_arg_reference_task_ended handles
        # the common case, but a race where a later dependency succeeds after
        # an earlier one failed can reach here with mixed outcomes.)
        if policy != "wait":
            failed_refs = tc.taskcall_arg_references.filter(
                status=TaskCallStatus.ENDED
            ).exclude(
                status_detail__in=[
                    TaskCallStatusDetail.ENDED_SUCCESS,
                    TaskCallStatusDetail.ENDED_SKIPPED,
                ]
            )
            if failed_refs.exists():
                print(
                    f"  # DEPENDENCY FAILED: call {task_call_id} has "
                    f"{failed_refs.count()} failed/cancelled arg refs"
                )
                if policy == "skip":
                    CallScheduler._skip_dependent(
                        task_call_id, 0, TaskCallStatusDetail.ENDED_SKIPPED
                    )
                else:
                    CallScheduler._cancel_safe(
                        task_call_id, 0, TaskCallStatusDetail.ENDED_CANCELLED
                    )
                return

        # --- Guardrail checks ---
        CallScheduler._guardrail_shell_check(task_call_id)
        CallScheduler._guardrail_python_check(task_call_id)
        CallScheduler._guardrail_terminal_check(task_call_id)
        CallScheduler._guardrail_filesystem_check(task_call_id)
        CallScheduler._guardrail_browser_check(task_call_id)
        CallScheduler._question_gate_check(task_call_id)

        if TaskCallStateMachine.request_approval(task_call_id):
            #print(" # WAIT FOR APPROVAL")
            CallScheduler._dispatch_auto_review(task_call_id)
            return  # WAIT FOR APPROVAL

        if not TaskCallStateMachine.enqueue_after_dependencies(task_call_id):
            #print("# was not queued, maybe some race condition")
            return  # was not queued, maybe some race condition

        CallScheduler.start_new_taskrun(task_call_id)

    @staticmethod
    def _guardrail_python_check(task_call_id: int) -> None:
        """Run guardrail on Python code and dynamically require approval if needed."""
        from server.models.tasks.agent_task_call import AgentTaskCall

        try:
            tc = AgentTaskCall.objects.get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        task_name = getattr(tc.task_definition, "name", "") if tc.task_definition else ""

        if task_name != "python":
            return

        source = tc.carguments_json.get("source", "")
        if not source:
            args = tc.carguments_json.get("*", [])
            source = args[0] if args else ""

        if not source:
            instance_args = getattr(tc.task_instance, "iarguments_json", {}).get("*", [])
            source = instance_args[0] if instance_args else ""

        source = str(source) if source else ""
        if not source:
            return

        from runtime.guardrails import check_python_command, check_python_paths
        from runtime.workspace_access import resolve_policy

        policy = resolve_policy(tc.session_version.get_runtime())
        verdict = _merge_guardrail_verdicts(
            check_python_command(source),
            check_python_paths(source, policy),
        )

        if verdict.action == "ask" and not tc.requires_approval:
            tc.atomic_update(
                requires_approval=True, guardrail_reason=verdict.reason
            )
            print(f"  # PYTHON GUARDRAIL: {verdict.level} ({verdict.score}) — {verdict.reason[:80]}")
        elif verdict.action == "ask" and not tc.guardrail_reason:
            # Already gated (e.g. by policy): don't escalate, but record why
            # for the approval card when no reason was stored yet.
            tc.atomic_update(
                guardrail_reason=verdict.reason
            )

    @staticmethod
    def _guardrail_shell_check(task_call_id: int) -> None:
        """Run guardrail on shell commands and dynamically require approval if needed."""
        from server.models.tasks.agent_task_call import AgentTaskCall

        try:
            tc = AgentTaskCall.objects.get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        task_name = getattr(tc.task_definition, "name", "") if tc.task_definition else ""

        if task_name != "shell":
            return

        # Extract the 'source' argument from call or instance defaults
        source = tc.carguments_json.get("source", "")
        if not source:
            args = tc.carguments_json.get("*", [])
            source = args[0] if args else ""

        if not source:
            instance_args = getattr(tc.task_instance, "iarguments_json", {}).get("*", [])
            source = instance_args[0] if instance_args else ""

        source = str(source) if source else ""
        if not source:
            return

        from runtime.guardrails import check_shell_command, check_shell_paths
        from runtime.workspace_access import resolve_policy

        policy = resolve_policy(tc.session_version.get_runtime())
        verdict = _merge_guardrail_verdicts(
            check_shell_command(source),
            check_shell_paths(source, policy),
        )

        if verdict.action == "ask" and not tc.requires_approval:
            tc.atomic_update(
                requires_approval=True, guardrail_reason=verdict.reason,
            )
            print(f"  # GUARDRAIL: {verdict.level} ({verdict.score}) — {verdict.reason[:80]}")
        elif verdict.action == "ask" and not tc.guardrail_reason:
            # Already gated (e.g. by policy): don't escalate or touch args,
            # but record why for the approval card when no reason was stored.
            tc.atomic_update(
                guardrail_reason=verdict.reason,
            )

    @staticmethod
    def _terminal_source_arg(tc: Any) -> str:
        """Extract the shell-text argument for terminal tools."""
        args = tc.carguments_json or {}
        for key in ("command", "text", "source"):
            value = args.get(key, "")
            if isinstance(value, str) and value.strip():
                return value
        star = args.get("*", [])
        if star and isinstance(star[0], str):
            return star[0]
        instance_args = getattr(tc.task_instance, "iarguments_json", {}).get("*", [])
        if instance_args and isinstance(instance_args[0], str):
            return instance_args[0]
        return ""

    @staticmethod
    def _guardrail_terminal_check(task_call_id: int) -> None:
        """Run shell guardrails on ``terminal_exec`` / ``terminal_send`` text.

        Two gates, in order:

        1. **Agent-CLI recognition** — a *recognized but unapproved* agent
           CLI (see ``runtime/terminal/allowlist.py``) parks the call for
           approval, no matter which tool invoked it.
        2. **Content** — same verdicts as the ``shell`` check: risky
           content (sh-guard) or an out-of-policy path parks the call.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall

        try:
            tc = AgentTaskCall.objects.get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        task_name = getattr(tc.task_definition, "name", "") if tc.task_definition else ""
        if task_name not in ("terminal_exec", "terminal_send"):
            return

        source = CallScheduler._terminal_source_arg(tc)
        if not source:
            return

        from runtime.terminal.allowlist import unapproved_agent_cli

        unapproved = unapproved_agent_cli(source)
        if unapproved and not tc.requires_approval:
            tc.atomic_update(
                requires_approval=True,
                guardrail_reason=(
                    f"External agent CLI '{unapproved}' is not on the terminal "
                    "allowlist — approval required."
                ),
            )
            print(f"  # TERMINAL GUARDRAIL: unapproved agent CLI '{unapproved}'")
            return

        from runtime.guardrails import check_shell_command, check_shell_paths
        from runtime.workspace_access import resolve_policy

        policy = resolve_policy(tc.session_version.get_runtime())
        verdict = _merge_guardrail_verdicts(
            check_shell_command(source),
            check_shell_paths(source, policy),
        )

        if verdict.action == "ask" and not tc.requires_approval:
            tc.atomic_update(
                requires_approval=True, guardrail_reason=verdict.reason,
            )
            print(f"  # TERMINAL GUARDRAIL: {verdict.level} ({verdict.score}) — {verdict.reason[:80]}")
        elif verdict.action == "ask" and not tc.guardrail_reason:
            tc.atomic_update(
                guardrail_reason=verdict.reason,
            )

    @staticmethod
    # pylint: disable=too-many-locals
    def _guardrail_filesystem_check(task_call_id: int) -> None:
        """Evaluate filesystem tool paths against the workspace access policy.

        Out-of-scope ``ask`` verdicts mark the call as requiring approval.
        ``deny`` verdicts are enforced at execution time in ``BoundTask.call``.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from runtime.workspace_access import (
            evaluate,
            extract_path_args,
            resolve_policy,
            task_access_posture,
        )

        try:
            tc = AgentTaskCall.objects.get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        task_definition = tc.task_definition
        if not task_definition:
            return
        task_name = task_definition.name
        posture = task_access_posture(task_definition)
        if posture is None:
            return

        args = dict(tc.carguments_json or {})
        if "*" in args:
            args.pop("*")

        policy = resolve_policy(tc.session_version.get_runtime())
        ask_reasons: list[str] = []
        for path, action in extract_path_args(task_name, posture, args):
            verdict = evaluate(policy, path, action)
            if verdict.action == "ask":
                ask_reasons.append(f"{path} ({action})")
            elif verdict.action == "deny":
                # deny is enforced at execution; no approval can override it.
                return

        if ask_reasons and not tc.requires_approval:
            tc.atomic_update(
                requires_approval=True,
                guardrail_reason="Filesystem access policy: " + "; ".join(ask_reasons),
            )
            print(f"  # FILESYSTEM GUARDRAIL: {'; '.join(ask_reasons)}")

    @staticmethod
    def _guardrail_browser_check(task_call_id: int) -> None:
        """Require approval for browser actions that change remote state.

        Read-only browser actions (snapshot/read/tabs/status/wait) run
        straight away; anything that navigates, submits, evaluates JS, or
        moves bytes in or out (open, navigate, click, type, back, evaluate,
        upload, download) parks for a human.  ``evaluate`` is included
        because page JS can do anything the page can — including submitting
        the form the agent was only asked to read.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall

        try:
            tc = AgentTaskCall.objects.get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        task_name = getattr(tc.task_definition, "name", "") if tc.task_definition else ""
        if task_name != "browser":
            return

        args = dict(tc.carguments_json or {})
        action = str(args.get("action") or "").strip()
        if not action:
            return

        from runtime.browser.actions import is_known, requires_approval

        if not is_known(action):
            if not tc.requires_approval:
                tc.atomic_update(
                    requires_approval=True,
                    guardrail_reason=f"Unknown browser action: {action}",
                )
            return

        if not requires_approval(action):
            return

        if not tc.requires_approval:
            detail = args.get("url") or args.get("ref") or args.get("selector") or ""
            reason = f"Browser action '{action}' interacts with a live website."
            if detail:
                reason += f" Target: {str(detail)[:120]}"
            tc.atomic_update(
                requires_approval=True,
                guardrail_reason=reason,
            )
            print(f"  # BROWSER GUARDRAIL: {action} requires approval")

    # ------------------------------------------------------------------
    # User questions (ask_user tool)
    #
    # An ``ask_user`` tool call never executes straight away: the gate below
    # validates the questions and parks the call at ``HALTED_APPROVAL`` so the
    # question card can collect the user's answers.  Answering (via
    # :meth:`answer_question_call`) merges the answers into the call arguments
    # and approves the call, at which point the tool runs and returns the
    # answers to the LLM.  Denying reuses the approval-denial feedback
    # (``deny_taskcall`` → ``catch_approval_denied``), i.e. "proceed with best
    # judgment".  Malformed questions are NOT halted — the tool runs
    # immediately and returns the validation error so the LLM can fix it.
    # ------------------------------------------------------------------

    @staticmethod
    def _question_gate_check(task_call_id: int) -> None:
        """Park valid ``ask_user``/``workflow_gate`` calls for the user."""
        from server.models.tasks.agent_task_call import AgentTaskCall
        from runtime.user_questions import (
            ASK_USER_TOOL_NAME,
            WORKFLOW_GATE_TASK_NAME,
            normalize_questions,
            validate_questions,
        )

        try:
            tc = AgentTaskCall.objects.get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        task_name = getattr(tc.task_definition, "name", "") if tc.task_definition else ""
        if task_name not in (ASK_USER_TOOL_NAME, WORKFLOW_GATE_TASK_NAME):
            return
        if tc.requires_approval:
            return

        is_gate = task_name == WORKFLOW_GATE_TASK_NAME
        args = dict(tc.carguments_json or {})
        # Resolve any GenericContent references in the stored arguments
        args = resolve_generic_content_refs(args)
        ok, reason = validate_questions(args.get("questions"), gate=is_gate)
        if not ok:
            print(f"  # ASK_USER: invalid questions, letting tool report: {reason[:80]}")
            return

        # Never trust LLM-supplied answers — the user answers via the card.
        args.pop("answers", None)
        count = len(normalize_questions(args.get("questions"), gate=is_gate))
        tc.atomic_update(
            carguments_json=args,
            requires_approval=True,
            guardrail_reason="Awaiting your answers to "
            f"{count} question{'s' if count != 1 else ''}.",
        )
        print(f"  # ASK_USER: halted call #{task_call_id} for user answers")

    @staticmethod
    def answer_question_call(
        task_call_id: int, answers: dict | None
    ) -> tuple[bool, str]:
        """Record user answers for a halted ``ask_user`` call.

        Merges *answers* (``{question: label | [labels]}``) into any answers
        recorded so far.  When every question is answered the call is
        approved and a new task run starts, so the tool result carries the
        answers back to the LLM.

        Returns:
            ``(True, "answered")`` when complete and approved,
            ``(True, "recorded")`` when partially answered (still halted),
            ``(False, reason)`` when the call cannot accept answers.
        """
        from server.models.enums.task_enums import TaskCallStatusDetail
        from server.models.tasks.agent_task_call import AgentTaskCall
        from runtime.user_questions import (
            ASK_USER_TOOL_NAME,
            WORKFLOW_GATE_TASK_NAME,
            all_answered,
            normalize_questions,
            validate_answers,
            validate_questions,
        )

        call = AgentTaskCall.objects.filter(pk=task_call_id).first()
        if call is None:
            return False, "Unknown question call."
        if call.status_detail != TaskCallStatusDetail.HALTED_APPROVAL:
            return False, "This question is no longer awaiting answers."
        task_name = call.task_definition.name if call.task_definition else ""
        if task_name not in (ASK_USER_TOOL_NAME, WORKFLOW_GATE_TASK_NAME):
            return False, "This call is not a user question."
        is_gate = task_name == WORKFLOW_GATE_TASK_NAME

        args = dict(call.carguments_json or {})
        # Resolve any GenericContent references in the stored arguments
        args = resolve_generic_content_refs(args)
        questions = normalize_questions(args.get("questions"), gate=is_gate)
        ok, reason = validate_questions(args.get("questions"), gate=is_gate)
        if not ok:
            return False, f"Invalid questions: {reason}"

        merged = dict(args.get("answers") or {})
        if isinstance(answers, dict):
            merged.update(answers)
        ok, reason, normalized = validate_answers(questions, merged)
        if not ok:
            return False, reason
        merged.update(normalized)

        args["answers"] = merged
        call.atomic_update(carguments_json=args)

        if all_answered(questions, merged):
            CallScheduler.approve_taskcall(call.pk)
            return True, "answered"
        return True, "recorded"

    # ------------------------------------------------------------------
    # Automated approval review (approval_decider agent)
    #
    # python/shell calls that trip a guardrail and halt for approval are
    # routed to a dedicated ``approval_decider`` subagent.  The decider
    # receives the command, the guardrail reason, the requesting agent's
    # allowed tools and its filesystem permissions, then renders an
    # ``approval_verdict``: ``allow`` (auto-approve), ``deny`` (auto-deny,
    # reason fed back via ``catch_approval_denied``) or ``ask_human``
    # (leaves the call halted for the human).  Opt out per agent with
    # ``extra_settings: {auto_review_approvals: false}``.
    # ------------------------------------------------------------------

    @staticmethod
    def _auto_review_enabled(parent_session: Any) -> bool:
        """Return whether auto-review is enabled for *parent_session*.

        Reads ``extra_settings.auto_review_approvals`` on the agent.  Omitting
        it (or ``true``) enables auto-review; ``false`` or an empty list
        disables it; a list restricts review to the named tools.
        """
        try:
            extra = parent_session.agent.get_agent_setting("extra_settings") or {}
        except Exception:  # pylint: disable=broad-exception-caught
            extra = {}
        setting = extra.get("auto_review_approvals", True)
        if setting is False:
            return False
        if setting is True or setting is None:
            return True
        if isinstance(setting, (list, tuple)):
            return bool(setting)
        return True

    @staticmethod
    def _dispatch_auto_review(task_call_id: int) -> None:
        """Mark a halted python/shell call for automated review and launch it.

        Only fires for python/shell calls that are not already under review.
        Marks the call ``auto_review_status="pending"`` and dispatches
        :meth:`auto_review_approval` to a worker.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall as _ATC

        call = _ATC.objects.filter(pk=task_call_id).first()
        if call is None:
            return
        tool_name = call.task_definition.name if call.task_definition else ""
        if tool_name not in AUTO_REVIEW_TOOL_NAMES:
            return
        if call.auto_review_status:
            return  # already pending or decided

        try:
            from runtime.session.session import Session
            parent_session = Session(
                session_model=call.session, pinned_session_version=call.session_version
            )
        except Exception:  # pylint: disable=broad-exception-caught
            parent_session = None
        if parent_session is None or not CallScheduler._auto_review_enabled(parent_session):
            return

        call.atomic_update(auto_review_status="pending")
        print(f"  # AUTO-REVIEW: reviewing {tool_name} call #{task_call_id}")
        from server.tasks.task_dispatcher import celery_delay
        celery_delay(CallScheduler.auto_review_approval, task_call_id)

    @staticmethod
    def auto_review_approval(task_call_id: int) -> None:
        """Launch an ``approval_decider`` subagent to review a halted call.

        Runs on a worker (dispatched via :meth:`_dispatch_auto_review`).
        Builds the review brief, spawns the decider session and sends the
        brief.  The decider's ``approval_verdict`` tool applies the result.
        Any failure escalates: the call stays ``HALTED_APPROVAL`` for a human.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall as _ATC
        from server.models.enums.task_enums import TaskCallStatusDetail

        call = _ATC.objects.filter(pk=task_call_id).first()
        if call is None:
            return
        if call.status_detail != TaskCallStatusDetail.HALTED_APPROVAL:
            return  # a human (or another process) already decided
        tool_name = call.task_definition.name if call.task_definition else ""
        if tool_name not in AUTO_REVIEW_TOOL_NAMES:
            return

        try:
            from runtime.session.session import Session
            parent_session = Session(
                session_model=call.session, pinned_session_version=call.session_version
            )
            brief = CallScheduler._build_review_brief(parent_session, call, tool_name)
            CallScheduler._launch_review_session(parent_session, call, brief)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            print(f"auto_review_approval: review of call #{task_call_id} failed -> escalate: {exc}")
            call.atomic_update(
                auto_review_status="escalated",
                auto_review_reason=f"Auto-review failed: {exc}",
            )

    @staticmethod
    def _build_review_brief(
        parent_session: Any, call: Any, tool_name: str
    ) -> str:
        """Compose the review brief handed to the approval decider.

        Includes the exact command, the guardrail reason, the requesting
        agent's allowed tools and its resolved filesystem permissions — the
        context the decider needs to judge whether the command grants the
        agent more power than it already has.
        """
        from runtime.workspace_access import resolve_policy

        source = call.carguments_json.get("source", "")
        if not source:
            args = call.carguments_json.get("*", [])
            source = args[0] if args else ""

        lines = [
            "Review the command below and render your approval verdict.",
            "",
            f"Tool: {tool_name}",
            f"task_call_id: {call.pk}  (copy this exact number verbatim into your approval_verdict call)",
            "",
            "Script source:",
            "```",
            str(source) if source else "(empty)",
            "```",
            "",
            f"Guardrail reason: {call.guardrail_reason or 'unspecified'}",
            "",
            f"Requesting agent: {parent_session.agent.name}",
            "Allowed tools: "
            + (", ".join(sorted(parent_session.allowedToolNames)) or "(none)"),
            "",
            "Filesystem permissions:",
            CallScheduler._render_policy(resolve_policy(parent_session)),
        ]
        return "\n".join(lines)

    @staticmethod
    def _render_policy(policy: Any) -> str:
        """Human-readable rendering of a workspace access policy."""

        def _fmt(action_policy: Any) -> str:
            return (
                f"default={action_policy.default or 'inherit'}; "
                f"allow={action_policy.allow or []}; "
                f"ask={action_policy.ask or []}; "
                f"deny={action_policy.deny or []}"
            )

        lines = [f"workspace root: {policy.workspace_root or 'none'}"]
        lines.append(f"  inside read:     {_fmt(policy.inside_read)}")
        lines.append(f"  inside write:    {_fmt(policy.inside_write)}")
        lines.append(f"  external read:   {_fmt(policy.external_read)}")
        lines.append(f"  external write:  {_fmt(policy.external_write)}")
        return "\n".join(lines)

    @staticmethod
    def _launch_review_session(
        parent_session: Any, call: Any, brief: str
    ) -> Any:
        """Spawn an ``approval_decider`` session to review *call*.

        Returns the child :class:`Session`.  The child session's settings
        declare ``review_task_call_id`` so the decider's ``approval_verdict``
        tool can validate the id it echoes back (never trust a hallucinated id).
        """
        from datetime import datetime
        from time import time_ns

        from server.models.agents.agent import AgentModel
        from server.models.enums.message_enums import MessageContentType, MessagePartType
        from server.models.enums.session_enums import SessionType
        from server.models.settings import SettingsModel

        decider = AgentModel.objects.filter(name="approval_decider").first()
        if decider is None:
            raise RuntimeError("approval_decider agent not loaded")

        # Declare the review target on the child session settings.
        settings = SettingsModel(extra_settings={"review_task_call_id": call.pk})
        settings.save()
        rnd = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))
        child_session = parent_session.spawn_subagent(
            "approval_decider",
            name=f"approval-review:{call.pk}:{datetime.now().strftime('%Y.%m.%d-%H:%M:%S.%f')[:-3]}-{rnd}",
            display_name=f"Approval review of {call.task_definition.name} call #{call.pk}",
            description=brief[:100],
            workspace=parent_session.workspace,
            session_type=SessionType.SUBTASK_HOOK,
            group_key="internal:approval-review",
            allow_internal=True,
            settings=settings,
        )
        if child_session is None:
            raise RuntimeError("approval_decider agent has no version")
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        working_dir = (
            child_session.workspace.path if child_session.workspace else "unknown"
        )
        parts = [
            f"It is now {now}, your working dir is '{working_dir}'.\n",
            "You are the Approval Decider reviewing a pending command. "
            "Analyse the brief, then call approval_verdict once with your "
            "decision. The verdict ends this review session — no final_result "
            "needed.\n\n",
            brief
        ]
        child_session.add_user_message(parts)
        return child_session

    # ------------------------------------------------------------------
    # Human approval
    # ------------------------------------------------------------------

    @staticmethod
    def approve_taskcall(task_call_id: int) -> None:
        """Approve a halted call and start a new task run."""
        if not TaskCallStateMachine.approve(task_call_id):
            print(f"# approve ignored for TaskCallId {task_call_id}: not HALTED_APPROVAL (already transitioned)")
            return
        CallScheduler.start_new_taskrun(task_call_id)

    @staticmethod
    def deny_taskcall(task_call_id: int, feedback: str = "") -> bool:
        """Deny a halted approval call, feeding the denial back to the LLM.

        Cancels the original call.  When the call is wired into a conversation
        (a ``MessagePart`` references it via ``tool_call`` — i.e. it was
        dispatched by ``ingest_assistant_message``), a ``catch_approval_denied``
        report call is dispatched in its place and the message part + waiting
        result references are re-pointed to it, so the tool-response slot the
        LLM sees on the next turn carries the denial reason and any user
        feedback instead of the chain dying silently.

        Returns:
            ``True`` if the call was cancelled (regardless of whether the
            report dispatch succeeded), ``False`` if it could not be denied.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from server.models.enums.task_enums import TaskCallStatusDetail

        call = AgentTaskCall.objects.filter(pk=task_call_id).first()
        if call is None:
            return False

        cancelled = TaskCallStateMachine.cancel(
            call.pk, TaskCallStatusDetail.HALTED_APPROVAL
        )
        if not cancelled:
            return False

        try:
            CallScheduler._report_approval_denial(call, feedback)
        except Exception as exc:  # pragma: no cover - defensive
            print(f"deny_taskcall: failed to report denial back to LLM: {exc}")
        return True

    @staticmethod
    def _report_approval_denial(call: AgentTaskCall, feedback: str) -> None:
        """Dispatch a ``catch_approval_denied`` report for a denied call.

        Re-points the conversation so the report call's result becomes the tool
        response for the denied call.  No-op when the call is not linked to a
        message part or the report tool is not registered for the session.
        """
        from server.models.message import MessagePart
        from server.models.tasks.agent_task_run import AgentTaskRun
        from server.models.enums.task_enums import TaskRunStatus

        part = MessagePart.objects.filter(tool_call_id=call.pk).first()
        if part is None:
            return  # not part of a conversation — nothing to re-feed

        rt = call.session_version.get_runtime()
        bound = rt.get_tool("catch_approval_denied") or rt.get_task("catch_approval_denied")
        if bound is None:
            return  # report tool not registered — fall back to plain cancel

        tool_name = call.task_definition.name if call.task_definition else "?"
        report_call = bound.delay(
            tool_name=tool_name,
            reason=call.guardrail_reason or "",
            feedback=feedback or "",
        )

        part.atomic_update(tool_call=report_call)

        for waiter in AgentTaskRun.objects.filter(
            taskrun_result_references__pk=call.pk,
            status=TaskRunStatus.WAITING_RESULTTASKS,
        ):
            waiter.taskrun_result_references.remove(call)
            waiter.taskrun_result_references.add(report_call)

    # ------------------------------------------------------------------
    # Task-run dispatch
    # ------------------------------------------------------------------

    @staticmethod
    def _ancestor_call_ids(task_call_id: int) -> list[int]:
        """Collect the ``agent_task_call`` ids of all ancestor runs of a call.

        Walks the ``parent_taskrun`` chain (the run that spawned this call, that
        run's own call, and so on up to the session root).  A call's ancestors
        on the same task_instance form a *same-turn continuation* chain (e.g.
        ``decide_next_step`` at the tail of a ``process_turn`` chain dispatching
        the next ``process_turn``); their runs must not count against the
        per-TaskInstance parallel limit or the continuation would deadlock
        against the very run that spawned it (E5).
        """
        from server.models.tasks.agent_task_call import AgentTaskCall as _ATC

        ancestor_ids: list[int] = []
        seen: set[int] = set()
        current = _ATC.objects.filter(pk=task_call_id).only(
            "pk", "parent_taskrun_id"
        ).first()
        while current and current.parent_taskrun_id and current.pk not in seen:
            seen.add(current.pk)
            parent = current.parent_taskrun
            if parent and parent.agent_task_call_id:
                ancestor_ids.append(parent.agent_task_call_id)
                current = _ATC.objects.filter(pk=parent.agent_task_call_id).only(
                    "pk", "parent_taskrun_id"
                ).first()
            else:
                break
        return ancestor_ids

    @staticmethod
    def _session_is_paused(session_id: int | None) -> bool:
        """Fresh-DB check whether *session_id* is soft-paused.

        Uses a narrow ``values_list`` read (no cached runtime model) so
        workers with stale ``Session`` objects still honour a pause set
        from the UI/API mid-turn.
        """
        if not session_id:
            return False
        try:
            from server.models.sessions.session import SessionModel as _SM

            return bool(
                _SM.objects.filter(pk=session_id)
                .values_list("is_paused", flat=True)
                .first()
            )
        except Exception:  # pylint: disable=broad-exception-caught
            return False

    @staticmethod
    def _is_llm_task(taskcall: AgentTaskCall) -> bool:
        """Whether *taskcall* is the regular LLM pipeline entry point.

        Only ``call_llm`` is gated here: ``call_llm_direct`` resolves its own
        ephemeral model from call arguments, so the caller's bound model is not
        a reliable pre-dispatch prediction.
        """
        name = getattr(getattr(taskcall, "task_definition", None), "name", None)
        if name:
            return name == "call_llm"
        if not taskcall.task_instance_id:
            return False
        try:
            return (
                taskcall.task_instance.task_definition_version.task_definition.name
                == "call_llm"
            )
        except Exception:  # pylint: disable=broad-exception-caught
            return False

    @staticmethod
    def _llm_route_has_capacity(
        taskcall: AgentTaskCall, *, _memo: dict | None = None
    ) -> bool:
        """Whether any candidate on the call's route has a free parallel slot.

        This is the pre-dispatch counterpart to the authoritative check inside
        ``call_llm``.  It only parks calls whose *entire* candidate chain is
        known to be parallel-capped; anything ambiguous (no candidates, route
        resolution errors, mixed failure reasons) is allowed through so the
        real error or failover still happens.

        ``_memo`` is an optional per-tick dict {(session_id, version_id): bool}
        supplied by the scheduler's release passes: calls sharing a session
        version in one tick share one route-chain rebuild instead of
        rebuilding it per parked call.  The capacity verdict is a preflight
        only (``call_llm`` re-checks authoritatively), so a verdict memoised
        moments earlier in the same tick is safe.
        """
        memo_key = (taskcall.session_id, taskcall.session_version_id)
        if _memo is not None and memo_key in _memo:
            return _memo[memo_key]
        result = True
        try:
            from runtime.rate_limiter import RateLimitChecker
            from runtime.routing import (
                PIN_OFFERING,
                PIN_OFFERING_KEY,
                build_chain,
                resolve_intent,
            )
            from runtime.session.session import Session as RuntimeSession

            session = RuntimeSession(
                session_model=taskcall.session,
                pinned_session_version=taskcall.session_version,
            )
            intent = resolve_intent(session)

            # Provider-pinned routes may carry an explicit key.  Checking the
            # current offering's aggregate capacity would let a busy sibling
            # key hide the pinned key's own cap, so go straight to the chain.
            result = False
            if intent.pin not in (PIN_OFFERING, PIN_OFFERING_KEY):
                current = session.aimodel
                if current is not None and RateLimitChecker.has_parallel_capacity(
                    current
                ):
                    result = True

            if not result:
                chain = list(build_chain(session, intent))
                if not chain:
                    result = True
                else:
                    result = any(
                        RateLimitChecker.has_parallel_capacity(
                            candidate.offering, api_key=candidate.api_key
                        )
                        for candidate in chain
                    )
        except Exception:  # pylint: disable=broad-exception-caught
            # Never turn a preflight bug into a stuck queue.
            result = True
        if _memo is not None:
            _memo[memo_key] = result
        return result

    @staticmethod
    def start_new_taskrun(
        task_call_id: int, *, _route_capacity_memo: dict | None = None
    ) -> None:
        """
        Transition the call to ``ACTIVE_QUEUED`` and create a new
        :class:`AgentTaskRun` for it.

        Soft-pause gate: when the owning session is paused, new runs are
        never created — the call stays parked in ``WAITING_QUEUE`` until
        resume.  Already-running taskruns are untouched (they finish).

        Parallel-cap gate: a ``call_llm`` call whose whole route is already at
        a known provider/model ``parallel_calls`` cap stays in
        ``WAITING_QUEUE`` instead of creating a run that would immediately be
        marked ``RATE_LIMITED``.  ``_release_queued_calls`` retries it on the
        next scheduler tick.
        """
        from server.models.tasks.agent_task_run import AgentTaskRun as _ATR
        from server.models.enums.task_enums import TaskRunStatus as _TRS
        from django.db import transaction

        taskcall = AgentTaskCall.objects.get(pk=task_call_id)

        if CallScheduler._session_is_paused(taskcall.session_id):
            return  # Stay in WAITING_QUEUE — resume releases later

        if CallScheduler._is_llm_task(taskcall) and not CallScheduler._llm_route_has_capacity(
            taskcall, _memo=_route_capacity_memo
        ):
            return  # Stay in WAITING_QUEUE — parallel capacity is exhausted

        # Enforce per-TaskInstance parallel run limit.
        limit = taskcall.limit_per_instance_parallel_runs
        if limit > 0:
            # I1 race: the count-then-create sequence is racy.  Two concurrent
            # dispatches for *different* calls on the same task_instance can
            # both read ``running < limit`` and both create runs, exceeding the
            # parallel limit.  Lock the task_instance row so admission control
            # (count + pick_up + run creation) is atomic.
            from server.models.tasks.task_instance import TaskInstance

            with transaction.atomic():
                TaskInstance.objects.select_for_update().get(pk=taskcall.task_instance_id)
                running = _ATR.objects.filter(
                    task_instance=taskcall.task_instance,
                ).exclude(
                    # RATE_LIMITED runs are terminal: they never resume (the
                    # run FSM has no transition out of RATE_LIMITED), and the
                    # call is re-dispatched as a brand-new run when capacity
                    # returns.  Counting the abandoned run here would let it
                    # permanently hold the parallel slot and deadlock the call
                    # in WAITING_QUEUE forever.
                    status__in=[_TRS.SUCCESS, _TRS.FAILURE, _TRS.RATE_LIMITED]
                ).exclude(
                    # A call that is a *descendant* of a running call on the
                    # same task_instance is a same-turn continuation (e.g.
                    # ``decide_next_step`` at the tail of a ``process_turn``
                    # chain dispatching the next ``process_turn``), not a
                    # concurrent turn.  Counting the ancestor's run here would
                    # block the continuation against the very run that spawned
                    # it — the E5 circular deadlock.  Exclude ancestors so the
                    # loop can proceed; genuinely independent calls (sibling
                    # turns, separate messages) are still serialized.
                    agent_task_call_id__in=CallScheduler._ancestor_call_ids(task_call_id),
                ).count()
                if running >= limit:
                    return  # Stay in WAITING_QUEUE — drain will pick up later

                taskrun = CallScheduler._pick_up_and_create_run(task_call_id)
        else:
            taskrun = CallScheduler._pick_up_and_create_run(task_call_id)

        if isinstance(taskrun, _TaskUnavailable):
            # The run could not be created because the session's agent no
            # longer exposes the task.  Fail the call (instead of cancelling
            # it silently) so the user sees an error and dependents unblock.
            CallScheduler._fail_unavailable_task(task_call_id, taskrun.task_name)
            return

        if taskrun:
            taskrun.apply_async()
            return

        # ``None`` means ``pick_up()`` lost the race — another dispatcher owns
        # the call now, so there is nothing to do.

    @staticmethod
    def _merged_call_kwargs(taskcall: Any) -> dict:
        """Instance defaults overlaid with call arguments for one run.

        Instance keys starting with ``__`` are identity/reserved scoping
        keys (workflow ``__run__`` / ``__workflow_map__``), stored on the
        instance only so dedupe and shared-instance limits can tell calls
        apart.  They are *not* execution defaults: merging them leaked
        ``__run__`` into strict-signature tasks such as ``call_llm_direct``
        (``TypeError: unexpected keyword argument '__run__'``).  Call-level
        arguments are kept verbatim — workflow wrappers accept and pop
        their own reserved keys.
        """
        kwargs: dict = {}
        for key, value in (taskcall.task_instance.iarguments_json or {}).items():
            if isinstance(key, str) and key.startswith("__"):
                continue
            kwargs[key] = value
        kwargs.update(taskcall.carguments_json or {})
        return kwargs

    @staticmethod
    def _pick_up_and_create_run(task_call_id: int) -> AgentTaskRun | _TaskUnavailable | None:
        """``pick_up()`` the call, merge its args, and create the run.

        Returns ``None`` if ``pick_up()`` lost the race (call no longer in
        ``WAITING_QUEUE``) and :class:`_TaskUnavailable` if the call was picked
        up but its task can no longer be resolved.  The run is dispatched by
        the caller after the admission-control transaction commits.
        """
        if not TaskCallStateMachine.pick_up(task_call_id):
            # Expected under concurrent dispatch (tick release vs drain vs
            # recovery): another dispatcher owns the call now — or it
            # already ended. Not an error, so no print (it spammed stdout
            # whenever ticks overlapped on a slow DB).
            return None

        taskcall = AgentTaskCall.objects.get(pk=task_call_id)

        # Merge positional args, deduplicating while preserving order.
        # iargs (instance defaults) come first; call-level overrides appended
        # only if not already present (handles dict/list args via equality).
        iargs = taskcall.task_instance.iarguments_json.get("*", [])
        cargs = taskcall.carguments_json.get("*", [])
        args = list(iargs)
        for x in cargs:
            if x not in iargs:
                args.append(x)

        kwargs = CallScheduler._merged_call_kwargs(taskcall)
        if args:
            kwargs["*"] = args

        from server.models.tasks.agent_task_run import AgentTaskRun

        taskrun = AgentTaskRun.create(
            agent_task_call=taskcall,
            args=args,
            kwargs=kwargs,
            # The call is the source of truth for scheduling options: a call
            # may override the definition's tolerance/limits (e.g. a workflow
            # step with ``on_error: continue`` sets ``max_subtask_errors=1``).
            time_limit=taskcall.time_limit,
            max_subtask_errors=taskcall.max_subtask_errors,
            max_subtask_error_rate=taskcall.max_subtask_error_rate,
            limit_subtask_parallel_runs=taskcall.limit_subtask_parallel_runs,
            limit_per_instance_parallel_runs=taskcall.limit_per_instance_parallel_runs,
        )
        if taskrun is None:
            task_name = (
                taskcall.task_definition.name
                if taskcall.task_definition is not None
                else f"#{taskcall.pk}"
            )
            return _TaskUnavailable(task_name)
        return taskrun

    @staticmethod
    def _fail_unavailable_task(task_call_id: int, task_name: str) -> None:
        """End a call whose task cannot be resolved with a visible error.

        Previously this path cancelled the call, so the user's turn vanished
        without an error.  Now the call ends ``ENDED_FAILURE_EXCEPTION``, any
        Query it belongs to is failed with an explanatory Response, and
        dependents are notified through the normal completion cascade.
        """
        from server.models.enums.task_enums import TaskCallStatusDetail as _TCD
        from runtime.tasks.call_fsm import TaskCallStateMachine as _TCSM

        try:
            tc = AgentTaskCall.objects.select_related(
                "task_definition", "session", "session_version"
            ).get(pk=task_call_id)
        except AgentTaskCall.DoesNotExist:
            return

        message = (
            f"task '{task_name}' is not available in this session's agent "
            "(the agent version no longer exposes it)"
        )
        CallScheduler._fail_query_for_unavailable_call(tc, message)

        if _TCSM.fail_unavailable(tc.pk):
            CallScheduler._on_taskcall_ended(
                tc.pk, 0, _TCD.ENDED_FAILURE_EXCEPTION,
            )
            print(f"[scheduler] failed ACTIVE_QUEUED call {tc.pk}: {message}")

    @staticmethod
    def _fail_query_for_unavailable_call(tc: AgentTaskCall, message: str) -> None:
        """Mark the Query referenced by *tc* as FAILURE so the UI shows *message*."""
        from server.models.queries.query import Query, QueryStatus
        from server.models.queries.response import Response, ResponseStatus

        query_pk = CallScheduler._referenced_query_pk(tc.carguments_json)
        if query_pk is None:
            return
        query = Query.objects.filter(pk=query_pk).first()
        if query is None or query.status == QueryStatus.SUCCESS:
            # The query already produced an answer — don't clobber it.
            return
        existing = Response.objects.filter(query=query).order_by("-pk").first()
        if existing is None:
            Response.objects.create(
                query=query,
                session=tc.session,
                session_version=tc.session_version,
                status=ResponseStatus.FAILURE,
                error_type="task_unavailable",
                error_message=message,
            )
        elif existing.status != ResponseStatus.SUCCESS:
            # Don't rewrite a successful retry as a failure.
            existing.atomic_update(
                status=ResponseStatus.FAILURE,
                error_type="task_unavailable",
                error_message=message,
            )
        # Write the reason first: a terminal query card is immutable, so a
        # later Response write would never reach the browser.
        query.atomic_update(
            expect={
                "status__in": [
                    QueryStatus.WAITING,
                    QueryStatus.ACTIVE,
                    QueryStatus.RATE_LIMITED,
                ]
            },
            status=QueryStatus.FAILURE,
        )

    @staticmethod
    def _referenced_query_pk(json_data: Any) -> int | None:
        """Return the first ``{"_type": "Query", "pk": ...}`` found anywhere."""
        if isinstance(json_data, dict):
            if json_data.get("_type") == "Query":
                try:
                    return int(json_data.get("pk"))
                except (TypeError, ValueError):
                    return None
            for value in json_data.values():
                found = CallScheduler._referenced_query_pk(value)
                if found is not None:
                    return found
        elif isinstance(json_data, (list, tuple)):
            for value in json_data:
                found = CallScheduler._referenced_query_pk(value)
                if found is not None:
                    return found
        return None

    @staticmethod
    def release_waiting_ratelimit_calls(
        session_model: Any, *, repoint: bool = True
    ) -> int:
        """Release this session's ``WAITING_RATELIMIT`` calls after a model or
        provider switch initiated from the UI (rate-limit card).

        When ``repoint`` is True each parked call is first re-pointed — together
        with its entire chain subtree — to the session's *latest* session
        version, so the re-dispatched run *and* every subsequent step of the
        chain (e.g. ``parse_llm_response`` → ``decide_next_step`` and the next
        ``process_turn`` it dispatches) use the newly selected model/key
        instead of the pinned version captured when the call was created.
        Capacity is re-checked with ``RateLimitChecker`` against the session's
        current aimodel in FIFO order; releases stop as soon as a call hits the
        limit again (mirrors ``_release_rate_limited_calls`` in
        ``server.tasks.tick_scheduler``).

        Returns the number of calls released.

        Paused sessions release nothing — the calls stay parked until resume.
        """
        if CallScheduler._session_is_paused(
            getattr(session_model, "pk", None) or getattr(session_model, "id", None)
        ):
            return 0
        from server.models.enums.task_enums import TaskCallStatusDetail
        from server.models.tasks.agent_task_call import AgentTaskCall
        from runtime.llm_errors import ModelUnavailableError
        from runtime.power import battery_gate_blocked
        from runtime.rate_limiter import RateLimitChecker, RateLimitError
        from runtime.session.session import Session
        from runtime.tasks.call_fsm import TaskCallStateMachine

        session = Session(session_model=session_model)
        aimodel = session.aimodel
        if aimodel is None:
            return 0
        latest = session_model.latest_session_version

        calls = list(
            AgentTaskCall.objects.filter(
                session=session_model,
                status_detail=TaskCallStatusDetail.WAITING_RATELIMIT,
            ).order_by("priority", "created_at")
        )
        if not calls:
            return 0

        released = 0
        for call in calls:
            try:
                if battery_gate_blocked(aimodel)[0]:
                    break
                try:
                    RateLimitChecker.check(aimodel, session=session)
                except ModelUnavailableError:
                    # The model is known-bad (404/revoked key).  Releasing lets
                    # the run fail with the recorded reason instead of staying
                    # parked forever.
                    pass
                except RateLimitError:
                    break
                if repoint and latest is not None and call.session_version_id != latest.pk:
                    CallScheduler._repoint_chain_to_latest(call, latest)
                if TaskCallStateMachine.release_rate_limit(call.pk):
                    CallScheduler.start_new_taskrun(call.pk)
                    released += 1
            except Exception as exc:  # pragma: no cover - defensive
                print(f"[scheduler] error releasing rate-limited call {call.pk}: {exc}")
        return released

    @staticmethod
    def _repoint_chain_to_latest(call: Any, latest: Any) -> None:
        """Re-point *call* and its whole chain subtree to *latest*.

        The parked call and its siblings (``parse_llm_response``,
        ``ingest_assistant_message``, ``decide_next_step``) were captured
        against the chain's original session version when the turn started.
        Re-pointing only the parked call fixes the immediate retry, but the
        ``decide_next_step`` tail would re-dispatch the next ``process_turn``
        against the *old* version — falling back to the pre-switch key (the
        reported bug).  Moving the entire subtree keeps the whole turn on the
        switched key.

        ``TaskInstance``/``AgentTaskCall`` ``save()`` forbid editing, so the
        re-point is done with ``QuerySet.update()`` (SQL-level).

        Dedupe-safe: ``TaskInstance`` is unique on
        (task_definition_version, session, session_version, dedupe_hash). When a
        session version changes, an equivalent instance may already exist at the
        target version; in that case the conflicting instance is merged by
        re-pointing its active calls to the canonical instance instead of
        moving the row.
        """
        from django.db import IntegrityError

        from server.models.enums.task_enums import TaskCallStatus
        from server.models.tasks.agent_task_call import AgentTaskCall
        from server.models.tasks.task_instance import TaskInstance

        if latest is None:
            return

        active_statuses = [
            TaskCallStatus.NEW,
            TaskCallStatus.WAITING,
            TaskCallStatus.HALTED,
        ]

        if call.task_instance_id is None:
            call.atomic_update(session_version=latest)
            return

        # Walk up to the chain root (parent chain TaskInstance).
        node = call.task_instance
        seen: set[int] = set()
        while node is not None and node.pk not in seen:
            seen.add(node.pk)
            parents = list(node.parent_instances.all())
            if not parents:
                break
            node = parents[0] if parents else node
        root = node

        # Collect the whole subtree (root + all descendant instances).
        subtree: set[int] = set()
        stack = [root]
        while stack:
            node = stack.pop()
            if node.pk in subtree:
                continue
            subtree.add(node.pk)
            stack.extend(node.child_instances.all())

        if not subtree:
            call.atomic_update(session_version=latest)
            return

        repointed_instances: set[int] = set()
        for _ti_pk in subtree:
            ti = TaskInstance.objects.filter(pk=_ti_pk).values(
                "pk",
                "task_definition_version_id",
                "session_id",
                "dedupe_hash",
                "session_version_id",
            ).first()
            if ti is None:
                continue
            if ti["session_version_id"] == latest.pk:
                repointed_instances.add(_ti_pk)
                continue
            try:
                TaskInstance.atomic_update_by_pk(_ti_pk, session_version=latest)
                repointed_instances.add(_ti_pk)
            except IntegrityError:
                canonical = (
                    TaskInstance.objects.filter(
                        task_definition_version_id=ti["task_definition_version_id"],
                        session_id=ti["session_id"],
                        session_version_id=latest.pk,
                        dedupe_hash=ti["dedupe_hash"],
                    )
                    .order_by("pk")
                    .first()
                )
                if canonical is None or canonical.pk == _ti_pk:
                    raise
                for _atc in AgentTaskCall.objects.filter(
                    task_instance_id=_ti_pk,
                    status__in=active_statuses,
                ):
                    _atc.atomic_update(
                        session_version=latest, task_instance_id=canonical.pk
                    )
                repointed_instances.add(canonical.pk)

        if repointed_instances:
            for _atc in AgentTaskCall.objects.filter(
                task_instance_id__in=repointed_instances,
                status__in=active_statuses,
            ):
                _atc.atomic_update(session_version=latest)

    @staticmethod
    def on_taskrun_ended(taskrun_id: int, taskrun_status: TaskRunStatus) -> None:
        """
        Handle the completion of a task run.

        - On ``FAILURE``: attempt retry via :meth:`TaskCallStateMachine.schedule_retry`;
          if the retry budget is exhausted, transition to failure.
          A run that failed while waiting on result references is only
          retried when none of its refs is still live — re-executing the
          function re-dispatches its sub-calls, so retrying with a live
          child would fork duplicates.  (A run that failed while ACTIVE
          has no result refs yet, so the check is a no-op there.)
        - On ``SUCCESS``: dispatch after-run hooks if any are registered,
          otherwise finalise immediately.
        """
        from server.models.tasks.agent_task_run import AgentTaskRun

        run = AgentTaskRun.objects.get(pk=taskrun_id)
        if not run:
            return
        call = run.agent_task_call
        #print("on_taskrun_ended", taskrun_status, run, call)

        if taskrun_status == TaskRunStatus.FAILURE:  # Handle retries
            refs_pending = AgentTaskCall.objects.filter(
                rev_taskrun_result_references=taskrun_id,
            ).exclude(status=TaskCallStatus.ENDED).exists()
            if not refs_pending and TaskCallStateMachine.schedule_retry(call.pk, call.retry_delay, call.max_retries):
                return
            if TaskCallStateMachine.fail(call.pk, result_run_id=taskrun_id):
                CallScheduler._on_taskcall_ended(
                    call.pk, taskrun_id, TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION
                )
            return

        if taskrun_status == TaskRunStatus.SUCCESS:
            after_hooks = list(
                run.task_instance.taskinstances_after_run_hooks.all().order_by('pk')
            )
            # Dynamic intercept hooks (``hooks: - after:`` entries on the
            # session agent). Inline entries join the after chain below
            # (blocking: the parent waits via WAITING_SUBTASKS_OR_HOOKS);
            # detached entries are dispatched fire-and-forget.
            try:
                from runtime import hooks as _hookmod

                entries = _hookmod.get_session_agent_hooks(call.session_version)
                ctx = _hookmod.call_match_context(run.task_instance)
                for intercept in _hookmod.matching_intercepts(entries, "after", ctx):
                    hook_ti = _hookmod.build_hook_task_instance(
                        call.session_version, intercept["after"]
                    )
                    if hook_ti is None:
                        continue
                    if intercept.get("mode") == "detached":
                        try:
                            hook_ti.create_call(kwargs=run).apply_async()
                        except Exception as e:  # pylint: disable=broad-exception-caught
                            print(f"[hooks] error dispatching detached after hook: {e}")
                    else:
                        after_hooks.append(hook_ti)
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"[hooks] error resolving intercept after hooks: {e}")
            if not after_hooks:
                CallScheduler.on_all_on_posthook_ended(call.pk, taskrun_id)
                return

            # --- AFTER_RUN Hooks Dispatch ---
            after_hook_calls = []
            #print(
            #    f"DEBUG: Dispatching AFTER_RUN hooks for "
            #    f"{run.task_definition_version.name}. {len(after_hooks)} hooks found."
            #)
            updated = TaskCallStateMachine.wait_for_hooks(call.pk, taskrun_id)
            if updated:
                hook_arguments = run
                for i, hook_instance in enumerate(after_hooks):
                    hook_instance: TaskInstance
                    if not hook_instance:
                        print(
                            f"  -> skipping missing after_run hook "
                            f"(step {i + 1}/{len(after_hooks)})"
                        )
                        continue
                    print(
                        f"  -> Launching after_run hook "
                        f"{hook_instance.task_definition_version.name} "
                        f"(step {i + 1}/{len(after_hooks)})"
                    )
                    result = hook_instance.create_call(kwargs=hook_arguments)
                    after_hook_calls.append(result)
                    hook_arguments = result
                call.taskcall_after_run_hooks.set(after_hook_calls)
                for after_hook_call in after_hook_calls:
                    after_hook_call.apply_async()

    @staticmethod
    def on_posthook_ended(
        task_call_id: int,
        last_taskrun_id: int,
        related_call_status: TaskCallStatusDetail | str,
    ) -> None:
        """
        Called when one of the after-run hook calls finishes.

        If the hook stopped/failed the parent call is stopped/cancelled.
        Once all hooks have ended :meth:`on_all_on_posthook_ended` fires.
        """
        print("on_posthook_ended", task_call_id, last_taskrun_id, related_call_status)

        if related_call_status == TaskCallStatusDetail.ENDED_STOPPED:
            if TaskCallStateMachine.stop(task_call_id, TaskCallStatusDetail.WAITING_SUBTASKS_OR_HOOKS):
                CallScheduler._on_taskcall_ended(
                    task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_STOPPED
                )
                print("required_task_call.ENDED_STOPPED, TaskCallStatusDetail.ENDED_STOPPED")
            return

        if related_call_status != TaskCallStatusDetail.ENDED_SUCCESS:
            print(
                "required_task_call NOT ENDED_SUCCESS, TaskCallStatusDetail.ENDED_CANCELLED",
                related_call_status,
            )
            # Intercept hooks with ``on_error: fail_open`` must not cancel
            # the parent: keep waiting for the rest, succeeding once only
            # fail-open failures remain.
            try:
                from runtime import hooks as _hookmod

                if _hookmod.after_hook_failed_open(task_call_id, last_taskrun_id):
                    tc = AgentTaskCall.objects.get(pk=task_call_id)
                    if tc.taskcall_after_run_hooks.exclude(status=TaskCallStatus.ENDED).exists():
                        print("fail_open hook failed, waiting for the rest")
                        return  # Still waiting for other hooks
                    CallScheduler.on_all_on_posthook_ended(task_call_id, last_taskrun_id)
                    return
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"[hooks] error checking fail_open policy: {e}")
            if TaskCallStateMachine.cancel(task_call_id, TaskCallStatusDetail.WAITING_SUBTASKS_OR_HOOKS):
                CallScheduler._on_taskcall_ended(
                    task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_CANCELLED
                )
            else:
                # Hook parent may have progressed past WAITING_SUBTASKS_OR_HOOKS
                # (e.g. WAITING_RETRY, WAITING_QUEUE, ACTIVE_QUEUED).
                CallScheduler._cancel_safe(task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_CANCELLED)
            return

        tc = AgentTaskCall.objects.get(pk=task_call_id)
        if tc.taskcall_after_run_hooks.exclude(status=TaskCallStatus.ENDED).exists():
            #print("Not all ended")
            return  # Still waiting for other arguments
        CallScheduler.on_all_on_posthook_ended(task_call_id, last_taskrun_id)

    @staticmethod
    def on_all_on_posthook_ended(task_call_id: int, last_taskrun_id: int) -> None:
        """
        All after-run hooks have finished.  Transition the call to
        ``ENDED_SUCCESS``.
        """
        #print("on_all_on_posthook_ended", task_call_id, last_taskrun_id)
        if TaskCallStateMachine.succeed(task_call_id, last_taskrun_id):
            CallScheduler._on_taskcall_ended(
                task_call_id, last_taskrun_id, TaskCallStatusDetail.ENDED_SUCCESS
            )

    # ------------------------------------------------------------------
    # Finalisation
    # ------------------------------------------------------------------

    @staticmethod
    def _on_taskcall_ended(
        task_call_id: int,
        last_taskrun_id: int,
        taskcall_status_detail: TaskCallStatusDetail,
    ) -> None:
        """
        Finalise a task call and propagate the result:

        1. Notify parent runs waiting for this call as a result reference.
        2. Notify dependent calls that listed this call as an argument.
        3. Notify parent calls that listed this as an after-run hook.
        4. Dispatch success/error callbacks.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from server.models.tasks.agent_task_run import AgentTaskRun
        from runtime.tasks.run_scheduler import RunScheduler

        call = AgentTaskCall.objects.get(pk=task_call_id)

        # Last compact_turn call (including retries) has resolved: reopen the
        # session *before* notifying waiting runs, so the resumed turn can
        # append its messages immediately.  Doing this here covers success,
        # failure, cancel, hook failure and recovery force-fail paths in one
        # place.  The call-id guard makes retry chains exact: an older attempt
        # ending after a retry was dispatched does not release the fence.
        try:
            from runtime.session.compaction_guard import end_compaction

            end_compaction(call.session_id, call_id=task_call_id)
        except Exception:  # pylint: disable=broad-exception-caught
            pass

        # I4 invariant: the call is ending — any run still non-terminal is
        # stranded.  A force-cancel (UI cancel, duplicate-query dedup, bulk
        # root cancel) can end an ACTIVE_RUNNING call while its worker is
        # mid-apply().  Fail the run so no ACTIVE run outlives its call; the
        # worker's later succeed()/fail() is a no-op because the run is
        # already FAILURE.  Mirrors the run sweep in _recover_stuck_calls
        # step 3.
        from django.utils import timezone
        for _run in AgentTaskRun.objects.filter(
            agent_task_call_id=task_call_id,
        ).exclude(
            status__in=[TaskRunStatus.SUCCESS, TaskRunStatus.FAILURE],
        ):
            _run.atomic_update(
                status=TaskRunStatus.FAILURE,
                ended_at=timezone.now(),
            )

        # In case We are a subtask of another task that waits for us to
        # finish for its results
        parent_run_ids = AgentTaskRun.objects.filter(
            taskrun_result_references__pk=task_call_id,
            status=TaskRunStatus.WAITING_RESULTTASKS,
        ).values_list('pk', flat=True)
        #print("parent_run_ids", parent_run_ids)
        for parent_run_id in parent_run_ids:
            RunScheduler.taskrun_result_reference_ended(
                parent_run_id, task_call_id, taskcall_status_detail
            )
        from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail

        # Call tasks that wait for us because their arguments need us
        dependent_ids = AgentTaskCall.objects.filter(
            taskcall_arg_references__pk=task_call_id,
            status_detail=TaskCallStatusDetail.WAITING_DEPENDENCY,
        ).values_list('pk', flat=True)
        for dependent_id in dependent_ids:
            from server.tasks.task_dispatcher import celery_delay
            celery_delay(
                CallScheduler.on_arg_reference_task_ended,
                dependent_id, last_taskrun_id, taskcall_status_detail,
            )

        # In case we are a run after hook, call our parent task
        after_run_hook_ids = AgentTaskCall.objects.filter(
            taskcall_after_run_hooks__pk=task_call_id,
            status_detail=TaskCallStatusDetail.WAITING_SUBTASKS_OR_HOOKS,
        ).values_list('pk', flat=True)
        #print("after_run_hook_ids", after_run_hook_ids)
        for after_run_hook_id in after_run_hook_ids:
            from server.tasks.task_dispatcher import celery_delay
            celery_delay(
                CallScheduler.on_posthook_ended,
                after_run_hook_id, last_taskrun_id, taskcall_status_detail,
            )

        # --- taskcall_on_success_callbacks Dispatch ---
        try:
            run = AgentTaskRun.objects.get(pk=last_taskrun_id)
        except AgentTaskRun.DoesNotExist:
            run = None

        if not run:
            pass  # no run to dispatch callbacks from
        elif taskcall_status_detail == TaskCallStatusDetail.ENDED_SUCCESS:
            #print("taskcall_on_success_callbacks")
            callback_instances = list(
                run.task_instance.taskinstances_on_success_callbacks.all().order_by('pk')
            )
            #print("callback_instances", callback_instances)
            if callback_instances:
                callbacks = []
                print(
                    f"DEBUG: Dispatching taskcall_on_success_callbacks for "
                    f"taskrun:#{last_taskrun_id}. {len(callback_instances)} found."
                )
                for i, callback_instance in enumerate(callback_instances):
                    callback_instance: TaskInstance
                    print(
                        f"  -> Launching taskcall_on_success_callback "
                        f"{callback_instance.task_definition_version.name} "
                        f"(step {i + 1}/{len(callback_instances)})"
                    )
                    callback = callback_instance.apply_async(kwargs=run)
                    callbacks.append(callback)
                call.taskcall_on_success_callbacks.set(callbacks)

        # --- taskcall_on_error_callbacks Dispatch ---
        elif taskcall_status_detail in (
            TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION,
            TaskCallStatusDetail.ENDED_FAILURE_LOGIC,
        ):
            callback_instances = list(
                run.task_instance.taskinstances_on_error_callbacks.all().order_by('pk')
            )
            if callback_instances:
                callbacks = []
                print(
                    f"DEBUG: Dispatching taskcall_on_error_callbacks for "
                    f"taskrun:#{last_taskrun_id}. {len(callback_instances)} found."
                )
                for i, callback_instance in enumerate(callback_instances):
                    callback_instance: TaskInstance
                    if not callback_instance:
                        continue
                    print(
                        f"  -> Launching taskcall_on_error_callback "
                        f"{callback_instance.task_definition_version.name} "
                        f"(step {i + 1}/{len(callback_instances)})"
                    )
                    callback = callback_instance.apply_async(kwargs=run)
                    callbacks.append(callback)
                call.taskcall_on_error_callbacks.set(callbacks)

        # --- Drain per-TaskInstance queue (release calls blocked by parallel limit) ---
        if call.limit_per_instance_parallel_runs > 0:
            from server.models.tasks.agent_task_call import AgentTaskCall as _ATC
            from server.models.enums.task_enums import TaskCallStatusDetail
            next_waiting = _ATC.objects.filter(
                task_instance=call.task_instance,
                status_detail=TaskCallStatusDetail.WAITING_QUEUE,
            ).order_by("created_at").first()
            if next_waiting:
                CallScheduler.start_new_taskrun(next_waiting.pk)

        # --- Drain session queue for ingest calls (per-session FIFO) ---
        if call.task_definition and call.task_definition.name in (
            "ingest_user_message", "ingest_slash_command",
            "ingest_subagent_result",
        ):
            CallScheduler._release_next_queued_call(call.session)

    @staticmethod
    def _cancel_safe(call_id: int, last_taskrun_id: int, status_detail: TaskCallStatusDetail) -> None:
        """Cancel a call in whatever state it is currently in, then propagate.

        Used as a fallback when :meth:`on_arg_reference_task_ended` or
        :meth:`on_posthook_ended` find the target call has progressed past
        the expected ``WAITING_DEPENDENCY`` / ``WAITING_SUBTASKS_OR_HOOKS`` state
        (e.g. into ``WAITING_RETRY``, ``WAITING_QUEUE``, or ``ACTIVE_QUEUED``).
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from runtime.tasks.call_fsm import _publish_call_event

        try:
            tc = AgentTaskCall.objects.get(pk=call_id)
        except AgentTaskCall.DoesNotExist:
            return

        if tc.status == TaskCallStatus.ENDED:
            return

        sd = TaskCallStatusDetail(tc.status_detail)

        # ACTIVE_RUNNING calls must go through fail() (no FSM path to ENDED_CANCELLED)
        if sd == TaskCallStatusDetail.ACTIVE_RUNNING:
            if TaskCallStateMachine.fail(call_id):
                CallScheduler._on_taskcall_ended(call_id, last_taskrun_id, status_detail)
                return True
            return False

        # Try FSM transition from the call's current state
        try:
            if TaskCallStateMachine.transition(
                call_id, sd, status_detail,
                extra={"ended_at": timezone.now()},
            ):
                CallScheduler._on_taskcall_ended(call_id, last_taskrun_id, status_detail)
                return True
        except Exception:  # pylint: disable=broad-exception-caught
            pass

        # Fallback for any state the FSM doesn't cover.
        updated = AgentTaskCall.atomic_update_by_pk(
            call_id,
            expect={"status__in": [
                TaskCallStatus.NEW, TaskCallStatus.WAITING, TaskCallStatus.HALTED, TaskCallStatus.ACTIVE,
            ]},
            publish=False,
            status=TaskCallStatus.ENDED,
            status_detail=status_detail,
            ended_at=timezone.now(),
        ) > 0
        if updated:
            _publish_call_event(call_id)
            CallScheduler._on_taskcall_ended(call_id, last_taskrun_id, status_detail)
            return True
        return False

    @staticmethod
    def cancel_root_tasktree(root_call_id: int) -> None:
        """Cancel an entire root task tree (root + all children).

        Traverses ``session_child_task_calls`` to find all non-ended
        children of *root_call_id* and cancels them deepest-first,
        then cancels the root itself.  Each cancellation cascades
        through the dependency graph via ``_on_taskcall_ended``.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall
        from server.models.enums.task_enums import TaskCallStatus

        root = AgentTaskCall.objects.filter(pk=root_call_id).first()
        if not root:
            return

        actual_root_id = root.session_root_task_id or root.pk

        # Cancel all non-ended children (deepest first via -pk ordering,
        # since children created later tend to be deeper in the tree).
        for child in AgentTaskCall.objects.filter(
            session_root_task_id=actual_root_id,
        ).exclude(status=TaskCallStatus.ENDED).order_by("-pk"):
            if child.pk == actual_root_id:
                continue  # skip root, we do it last
            CallScheduler._cancel_safe(child.pk, 0, TaskCallStatusDetail.ENDED_CANCELLED)

        # Finally cancel the root itself.
        if root.status != TaskCallStatus.ENDED:
            CallScheduler._cancel_safe(root.pk, 0, TaskCallStatusDetail.ENDED_CANCELLED)

    @staticmethod
    def _release_next_queued_call(session) -> None:
        """Dispatch the oldest WAITING_QUEUE call for *session*, if any.

        Honors the session FIFO gate: a parked ingest still waits when live
        work (turn or tool call) or an older parked message is ahead of it.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall as _ATC
        from server.models.enums.task_enums import TaskCallStatusDetail

        next_call = _ATC.objects.filter(
            session=session,
            status_detail=TaskCallStatusDetail.WAITING_QUEUE,
        ).order_by("created_at").first()
        if next_call and not CallScheduler._session_queue_blocked(next_call):
            CallScheduler.start_new_taskrun(next_call.pk)

    # Calls parked by the session "queue" strategy (or piled up while work
    # runs) must start strictly FIFO: one live unit of work per session —
    # a turn call or a still-running tool/subagent call from a previous
    # turn.  Releasing a parked ingest while anything is live lets the new
    # turn fire a second LLM query on top of running tool work (and turns
    # collide on the single per-session-version Query, which
    # ``build_llm_context`` refuses twice — the losing turn dies).
    # Non-ingest WAITING_QUEUE calls (parallel-limit overflow, retries) are
    # unaffected — only ingest-family admission is gated here.
    INGEST_TURN_TASK_NAMES = (
        "ingest_user_message",
        "ingest_slash_command",
        "process_turn",
        "compact_turn",
    )

    @staticmethod
    def background_waiter_qs():
        """Calls that only wait on argument dependencies in another session.

        Internal delivery/notification calls (subagent result ingestion,
        workflow completion notices) live in the caller's session, but their
        only dependency is a call in another session (the child subagent or
        the workflow run session).  They must not make the caller's chat look
        busy or block new user turns while that background work runs.

        Chain steps waiting on a same-session dependency still count as live
        work; calls with no argument references are not classified here.
        """
        from django.db.models import Exists, OuterRef

        referenced = AgentTaskCall.objects.filter(
            rev_taskcall_arg_references__pk=OuterRef("pk")
        )
        same_session_ref = referenced.filter(session_id=OuterRef("session_id"))
        return (
            AgentTaskCall.objects.filter(
                status_detail=TaskCallStatusDetail.WAITING_DEPENDENCY
            )
            .annotate(
                _has_arg_ref=Exists(referenced),
                _has_same_session_arg_ref=Exists(same_session_ref),
            )
            .filter(_has_arg_ref=True, _has_same_session_arg_ref=False)
            .values("pk")
        )

    @staticmethod
    def exclude_background_waiters(queryset):
        """Drop background waiters (see :meth:`background_waiter_qs`)."""
        return queryset.exclude(pk__in=CallScheduler.background_waiter_qs())

    @staticmethod
    def _session_queue_blocked(call: AgentTaskCall) -> bool:
        """True when a parked ingest-family call must keep waiting.

        Blocked when the session has (a) any other live work — a turn call
        or a still-running tool/subagent call from a previous turn (whose
        ``process_turn`` may already have ended), excluding calls parked at
        ``WAITING_QUEUE`` themselves and background waiters whose dependency
        lives in another session — or (b) an older parked ingest-family
        call (a previous message still waiting for its turn — FIFO).  The
        session drain in ``_on_taskcall_ended`` releases the head of the
        line when work ends; the tick retries admission for the head.

        Non-ingest calls (parallel-limit-parked tool calls, retries) are
        never turn-ordered — tool execution order is governed by parallel
        limits and dependencies, so they always return False here.
        """
        from server.models.tasks.agent_task_call import AgentTaskCall as _ATC
        from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail

        task_name = call.task_definition.name if call.task_definition_id else ""
        if task_name not in CallScheduler.INGEST_TURN_TASK_NAMES:
            return False
        others = (
            _ATC.objects.filter(
                session_id=call.session_id,
            )
            .exclude(status=TaskCallStatus.ENDED)
            .exclude(pk=call.pk)
        )
        if CallScheduler.exclude_background_waiters(others).exclude(
            status_detail=TaskCallStatusDetail.WAITING_QUEUE
        ).exists():
            return True
        return (
            others.filter(
                task_definition__name__in=CallScheduler.INGEST_TURN_TASK_NAMES,
                status_detail=TaskCallStatusDetail.WAITING_QUEUE,
                created_at__lt=call.created_at,
            ).exists()
            or others.filter(
                task_definition__name__in=CallScheduler.INGEST_TURN_TASK_NAMES,
                status_detail=TaskCallStatusDetail.WAITING_QUEUE,
                created_at=call.created_at,
                pk__lt=call.pk,
            ).exists()
        )
