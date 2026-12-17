"""AgentTaskRun model — a single execution attempt of a task call."""
from __future__ import annotations

import copy
import json
import time
import traceback
from pathlib import Path
from types import GeneratorType
from typing import TYPE_CHECKING, Any, Optional

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from runtime.context_manager import ContextTracker
from runtime.rate_limiter import RateLimitError
from runtime.workflows.results import (
    FAIL_SENTINEL as _FAIL_SENTINEL,
    SKIP_SENTINEL as _SKIP_SENTINEL,
    clean_sentinels as _clean_sentinels,
)
from server.models.base_model import BaseModel
from server.models.content import GenericContent, pack_large_string
from server.models.enums.task_enums import TaskExecutionMode, TaskRunStatus, TaskType
from server.models.message import Message
from server.models.queries.query import Query
from server.models.queries.response import Response
from server.models.tasks.agent_task_call import AgentTaskCall
from server.models.immutable_cache import (
    ImmutableModelMixin,
    TerminalImmutableManager,
    cache_terminal_instance,
    fetch_ref,
)
from server.tasks.task_dispatcher import celery_delay
from runtime.observable_keys import id_values, relation_key, row_key

if TYPE_CHECKING:
    from runtime.session.session import Session



class AgentTaskRun(ImmutableModelMixin, BaseModel):
    """Single execution attempt of an AgentTaskCall.

    Captures resolved arguments, the runtime result, status transitions,
    and references to other runs/calls used in arguments or results.
    """

    objects = TerminalImmutableManager()

    #: Terminal statuses — a SUCCESS/FAILURE run never changes afterwards,
    #: so its row may enter the per-process immutable cache (see
    #: immutable_cache.py).
    TERMINAL_STATUSES = frozenset({TaskRunStatus.SUCCESS, TaskRunStatus.FAILURE})

    agent_task_call = models.ForeignKey("AgentTaskCall",on_delete=models.CASCADE,related_name="related_agent_task_runs",)
    task_instance = models.ForeignKey("TaskInstance",on_delete=models.CASCADE,related_name="related_agent_task_runs",default=None,null=True,)

    task_definition_version = models.ForeignKey("TaskDefinitionVersion",on_delete=models.CASCADE,related_name="related_agent_task_runs",default=None,null=True,blank=True,)
    session = models.ForeignKey("SessionModel",on_delete=models.CASCADE,related_name="related_task_runs")
    session_version = models.ForeignKey("SessionVersionModel",on_delete=models.CASCADE,related_name="related_agent_task_runs",)

    arguments_json = models.JSONField(default=dict, null=False)

    dont_start_before = models.DateTimeField(default=None, null=True, blank=True)
    dont_start_after = models.DateTimeField(default=None, null=True, blank=True)
    requires_approval = models.BooleanField(default=None, null=False)
    priority = models.IntegerField(default=99)  # 0 = most urgent, 99 = lowest

    time_limit = models.IntegerField(default=None, null=True, blank=True)
    max_subtask_errors = models.IntegerField(default=None, null=False)
    max_subtask_error_rate = models.IntegerField(default=None, null=False)
    limit_subtask_parallel_runs = models.IntegerField(default=None, null=False)
    limit_per_instance_parallel_runs = models.IntegerField(default=None, null=False)

    is_approved = models.BooleanField(default=False)
    ended_at = models.DateTimeField(editable=False, null=True, default=None)

    taskrun_arg_references = models.ManyToManyField("server.AgentTaskRun",help_text="AgentTaskRuns used in args/kwargs",symmetrical=False,blank=True,related_name="rev_taskrun_arg_references",)
    taskrun_result_references = models.ManyToManyField("server.AgentTaskCall",help_text="AgentTaskCalls returned in results",symmetrical=False,blank=True,related_name="rev_taskrun_result_references",)

    status = models.CharField(choices=TaskRunStatus.choices, default=TaskRunStatus.NEW, max_length=61,db_index=True)
    result_json = models.JSONField(default=None, null=True)

    # Census stamp for parallel-call accounting: the offering/provider this
    # run's session resolved to at creation (``unresolved_aimodel``).
    # ``active_call_count`` used to re-resolve this for *every* ACTIVE run on
    # every admission check (~4 queries × all ACTIVE runs); the stamp turns
    # it into one indexed COUNT.  Null on runs created before the stamp
    # existed or via bulk_create — ``census_active_count`` resolves and
    # stamps those lazily.
    census_aimodel = models.ForeignKey(
        "server.AiModelOffering", null=True, blank=True, default=None,
        on_delete=models.SET_NULL, related_name="census_runs",
    )
    census_api_provider = models.ForeignKey(
        "server.ApiProvider", null=True, blank=True, default=None,
        on_delete=models.SET_NULL, related_name="census_runs",
    )

    class Meta:
        indexes = [
            models.Index(fields=["status", "census_aimodel"], name="run_census_aimodel_idx"),
            models.Index(fields=["status", "census_api_provider"], name="run_census_provider_idx"),
        ]

    def _stamp_census(self) -> None:
        """Fill the census stamp from this run's session version (best effort)."""
        if self.census_aimodel_id is not None or self.session_version_id is None:
            return
        try:
            aimodel = self.session_version.unresolved_aimodel()
        except Exception:  # pylint: disable=broad-exception-caught
            aimodel = None
        if aimodel is not None:
            self.census_aimodel_id = aimodel.pk
            self.census_api_provider_id = aimodel.api_provider_id

    @classmethod
    def census_active_count(cls, *, aimodel=None, api_provider=None, exclude_taskrun_id=None) -> int:
        """ACTIVE runs stamped for *aimodel* or *api_provider* (one indexed COUNT).

        Unstamped ACTIVE runs (pre-stamp legacy rows, bulk_create) are
        resolved the old way and stamped in place, so the fallback drains
        to zero instead of scanning on every call forever.
        """
        stamped_filter = (
            {"census_aimodel": aimodel} if aimodel is not None
            else {"census_api_provider": api_provider}
        )
        qs = cls.objects.filter(status=TaskRunStatus.ACTIVE, **stamped_filter)
        if exclude_taskrun_id is not None:
            qs = qs.exclude(pk=exclude_taskrun_id)
        count = qs.count()

        legacy = cls.objects.filter(status=TaskRunStatus.ACTIVE, census_api_provider__isnull=True)
        if exclude_taskrun_id is not None:
            legacy = legacy.exclude(pk=exclude_taskrun_id)
        for run in legacy.select_related("session_version"):
            resolved = run.session_version.unresolved_aimodel()
            if resolved is None:
                continue
            cls.objects.filter(pk=run.pk).update(
                census_aimodel_id=resolved.pk,
                census_api_provider_id=resolved.api_provider_id,
            )
            if aimodel is not None and resolved.pk == aimodel.pk:
                count += 1
            elif api_provider is not None and resolved.api_provider_id == api_provider.pk:
                count += 1
        return count

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in ("agent_task_call", "task_instance", "session", "session_version"):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))
        return keys
    @classmethod
    def create(
        cls,
        agent_task_call: AgentTaskCall,
        args: Any = None,
        kwargs: Any = None,
        dont_start_before: Any = None,
        dont_start_after: Any = None,
        requires_approval: Any = None,
        time_limit: Any = None,
        max_subtask_errors: Any = None,
        max_subtask_error_rate: Any = None,
        limit_subtask_parallel_runs: Any = None,
        limit_per_instance_parallel_runs: Any = None,
    ) -> AgentTaskRun:
        """Create an AgentTaskRun from the given call, resolving the task version.

        Dynamically resolves the task definition version from the session's
        current agent version scope, so retries pick up updated versions.
        """
        if (
            agent_task_call.task_definition_version_id is None
            or agent_task_call.task_definition_id is None
        ):
            # Cannot resolve or run anything — let the scheduler surface a
            # visible failure instead of raising an AttributeError.
            return None

        session: Session = agent_task_call.session.latest_session_version.get_runtime()

        task_type = agent_task_call.task_definition_version.task_type
        task_name = agent_task_call.task_definition.name

        if task_type == TaskType.TASK:
            t = session.get_task(task_name)
        elif task_type == TaskType.TOOL:
            t = session.get_tool(task_name)
        elif task_type == TaskType.COMMAND:
            t = session.get_command(task_name)
        else:
            t = None

        if task_type in (TaskType.TASK, TaskType.TOOL, TaskType.COMMAND):
            if t:
                # Re-resolve against the live session scope so retries pick up
                # updated versions.
                task_definition_version = t.task_definition_version
            elif agent_task_call.task_definition_version_id:
                # The live scope no longer exposes the task (e.g. a
                # version-pinned session created before the agent's toolset
                # changed).  Run the version that was pinned on the call
                # instead of silently dropping the turn.
                task_definition_version = agent_task_call.task_definition_version
            else:
                return None
        else:
            task_definition_version = agent_task_call.task_definition_version

        args = args if args else []
        kwargs = kwargs if kwargs else {}

        arguments_json, ref_pks = AgentTaskRun._create_run_arguments_json(
            args=args, kwargs=kwargs
        )
        sv = agent_task_call.session_version
        taskrun = AgentTaskRun.objects.create(
            agent_task_call=agent_task_call,
            task_instance=agent_task_call.task_instance,
            task_definition_version=task_definition_version,
            session_version=sv,
            session = sv.session,
            arguments_json=arguments_json,
            dont_start_before=dont_start_before if dont_start_before else None,
            dont_start_after=dont_start_after if dont_start_after else None,
            requires_approval=requires_approval
            if requires_approval is not None
            else task_definition_version.requires_approval,
            time_limit=time_limit if time_limit is not None else task_definition_version.time_limit,
            max_subtask_errors=max_subtask_errors
            if max_subtask_errors
            else task_definition_version.max_subtask_errors,
            max_subtask_error_rate=max_subtask_error_rate
            if max_subtask_error_rate
            else task_definition_version.max_subtask_error_rate,
            limit_subtask_parallel_runs=limit_subtask_parallel_runs
            if limit_subtask_parallel_runs is not None
            else task_definition_version.limit_subtask_parallel_runs,
            limit_per_instance_parallel_runs=limit_per_instance_parallel_runs
            if limit_per_instance_parallel_runs is not None
            else task_definition_version.limit_per_instance_parallel_runs,
        )
        if ref_pks:
            taskrun.taskrun_arg_references.set(ref_pks)

        return taskrun


    def apply_async(self) -> None:
        """Dispatch this run asynchronously via Celery."""
        updated = self.atomic_update(
            expect={"status": TaskRunStatus.NEW},
            status=TaskRunStatus.QUEUED,
        )
        if 0 == updated:
            return
        from runtime.tasks.run_scheduler import RunScheduler

        celery_delay(RunScheduler._apply_async, self.pk)

    def apply(self) -> tuple[Any, Any] | None:
        """Execute this run synchronously.

        Handles CHAIN, GROUP, and normal (FUNCTION/SCRIPT) execution modes.
        Updates status to SUCCESS, FAILURE, or RATE_LIMITED and saves atomically.
        """
        if not self.task_definition_version:
            return None
        task_definition = self.task_definition_version.task_definition
        new_sub_task_calls: list[Any] = []
        result = None
        is_function_step = False
        with ContextTracker(self):
            try:
                session = self.session_version.get_runtime()
                session._current_taskrun = self

                mode = self.task_definition_version.task_execution_mode
                if mode in (
                    TaskExecutionMode.WORKFLOW,
                    TaskExecutionMode.WORKFLOW_TASK,
                ):
                    # Workflow definitions are their own authorization unit:
                    # the run reads the pinned definition and compiles it.  No
                    # session task-allowlist lookup, no BoundTask.call().
                    from runtime.workflows.execute import execute_definition

                    result = execute_definition(self)

                elif mode == TaskExecutionMode.CHAIN:
                    next_step_arguments = self.arguments_json
                    for sub_task_instance in self.task_instance.child_instances.all():
                        next_step_arguments = sub_task_instance.apply_async(
                            kwargs=next_step_arguments
                        )
                        new_sub_task_calls.append(next_step_arguments)
                    result = new_sub_task_calls[-1]

                elif mode == TaskExecutionMode.GROUP:
                    for sub_task_instance in self.task_instance.child_instances.all():
                        call = sub_task_instance.apply_async(kwargs=self.arguments_json)
                        new_sub_task_calls.append(call)
                    result = new_sub_task_calls

                else:
                    is_function_step = True
                    bound_task = None
                    if self.task_definition_version.task_type == TaskType.TASK:
                        bound_task = session.get_task(task_definition.name)
                    elif self.task_definition_version.task_type == TaskType.TOOL:
                        bound_task = session.get_tool(task_definition.name)
                    elif self.task_definition_version.task_type == TaskType.COMMAND:
                        bound_task = session.get_command(task_definition.name)
                    if not bound_task:
                        # ``create()`` already resolved the version (live scope
                        # or the call's pinned version).  Run that version
                        # directly instead of failing: pinned/internal calls
                        # (workflow helpers, version-pinned sessions) are
                        # legitimately absent from the allowlist.
                        from runtime.tasks.bound_task import BoundTask

                        bound_task = BoundTask(
                            session=session,
                            task_definition_version=self.task_definition_version,
                        )

                    args, kwargs = self._resolve_run_arguments(timeout=0)
                    result = bound_task.call(*args, **kwargs)

                if isinstance(result, dict) and (
                    result.get(_SKIP_SENTINEL) or result.get(_FAIL_SENTINEL)
                ):
                    self._finish_sentinel(result)
                    return

                self.result_json, ref_pks = self._create_result_json(result=result)
                self.taskrun_result_references.set(ref_pks)

                from runtime.tasks.run_fsm import TaskRunStateMachine
                if ref_pks and is_function_step and self._try_continuation_repoint(ref_pks):
                    return

                if ref_pks:
                    self.status = TaskRunStatus.WAITING_RESULTTASKS
                    TaskRunStateMachine.wait_for_results(
                        self.pk, extra={"result_json": self.result_json}
                    )
                else:
                    self.status = TaskRunStatus.SUCCESS
                    TaskRunStateMachine.succeed(
                        self.pk, extra={"result_json": self.result_json}
                    )

            except RateLimitError:
                self.status = TaskRunStatus.RATE_LIMITED
                from runtime.tasks.run_fsm import TaskRunStateMachine
                TaskRunStateMachine.rate_limit(self.pk)

            except Exception as e:
                self.status = TaskRunStatus.FAILURE
                exception_json = json.dumps(
                    {"exception": f"{e}", "traceback": traceback.format_exc()}
                )
                from runtime.tasks.run_fsm import TaskRunStateMachine
                TaskRunStateMachine.fail(
                    self.pk, extra={"result_json": exception_json}
                ) 

    def _finish_sentinel(self, result: dict[str, Any]) -> None:
        """Finalise a helper run that asked for ``skipped`` or ``failed``.

        Workflow helpers cannot decide a call's status directly (they only
        return a value), so they return a sentinel.  The sentinel keys are
        stripped before the value is stored; the run then ends ``SUCCESS`` +
        call ``ENDED_SKIPPED`` or ``FAILURE`` with the full result body kept in
        ``result_json``.
        """
        from runtime.tasks.call_fsm import TaskCallStateMachine
        from runtime.tasks.call_scheduler import CallScheduler
        from runtime.tasks.run_fsm import TaskRunStateMachine
        from server.models.enums.task_enums import TaskCallStatusDetail

        cleaned = _clean_sentinels(result)
        self.result_json, ref_pks = self._create_result_json(result=cleaned)
        self.taskrun_result_references.set(ref_pks)

        if result.get(_SKIP_SENTINEL):
            self.status = TaskRunStatus.SUCCESS
            TaskRunStateMachine.succeed(self.pk, extra={"result_json": self.result_json})
            if TaskCallStateMachine.skip(self.agent_task_call_id):
                CallScheduler._on_taskcall_ended(
                    self.agent_task_call_id, self.pk, TaskCallStatusDetail.ENDED_SKIPPED
                )
            return

        self.status = TaskRunStatus.FAILURE
        TaskRunStateMachine.fail(self.pk, extra={"result_json": self.result_json})
        CallScheduler.on_taskrun_ended(self.pk, TaskRunStatus.FAILURE)

    def _try_continuation_repoint(self, ref_pks: list[int]) -> bool:
        """Flatten a chain whose awaited tail step returned a continuation call.

        When this FUNCTION run is the tail step a CHAIN-mode run is currently
        waiting on, and its result references exactly one AgentTaskCall (a
        continuation), the chain's result reference is re-pointed to that
        continuation instead of this run entering ``WAITING_RESULTTASKS`` and
        nesting the wait graph one level deeper (Celery ``Task.replace()``
        semantics — the replacement call takes the replaced step's place in
        the chain).

        The re-point target is found structurally, never by name:

        - If some other ``WAITING_RESULTTASKS`` run awaits this chain run's
          call (its "result parent"), that run adopts the continuation and
          this chain run + this step resolve immediately.  Tail-recursive
          chains (e.g. a turn loop) therefore keep a constant wait depth
          regardless of how many times they re-enter.
        - If nothing awaits this chain run's call (the chain is the top of
          its wait graph), the chain run itself adopts the continuation and
          stays waiting on it.

        Returns ``True`` when the continuation was flattened (this run was
        already transitioned to ``SUCCESS``), ``False`` to fall back to the
        normal auto-await behavior.
        """
        if len(ref_pks) != 1:
            return False
        if not self.agent_task_call_id:
            return False
        parent_run = self.agent_task_call.parent_taskrun
        if not parent_run or parent_run.status != TaskRunStatus.WAITING_RESULTTASKS:
            return False
        if parent_run.task_definition_version.task_execution_mode != TaskExecutionMode.CHAIN:
            return False
        if not parent_run.taskrun_result_references.filter(pk=self.agent_task_call_id).exists():
            return False

        from runtime.tasks.run_fsm import TaskRunStateMachine

        chain_call_id = parent_run.agent_task_call_id
        waiters = list(AgentTaskRun.objects.filter(
            status=TaskRunStatus.WAITING_RESULTTASKS,
            taskrun_result_references__pk=chain_call_id,
        ).exclude(pk=parent_run.pk))
        if len(waiters) == 1:
            # The chain is itself awaited by another run — bubble the
            # continuation up to that run and let this chain resolve.
            self._repoint_result_references(
                waiters[0], chain_call_id, self.result_json, ref_pks
            )
        elif len(waiters) == 0:
            # Top of the wait graph — the chain run adopts the continuation.
            self._repoint_result_references(
                parent_run, self.agent_task_call_id, self.result_json, ref_pks
            )
        else:
            # Ambiguous waiters — keep the current auto-await behavior.
            return False

        self.status = TaskRunStatus.SUCCESS
        TaskRunStateMachine.succeed(self.pk, extra={"result_json": self.result_json})
        return True

    @staticmethod
    def _repoint_result_references(
        waiter: "AgentTaskRun",
        old_call_id: int,
        result_json: Any,
        new_ref_pks: list[int],
    ) -> None:
        """Transfer a waiting run's result reference to a continuation call.

        Removes *old_call_id* from *waiter*'s result references, adds the
        continuation call(s), and replaces *waiter*'s ``result_json`` with the
        continuation's result (the value the old call would ultimately resolve
        to).  The waiter stays in ``WAITING_RESULTTASKS``.
        """
        waiter.taskrun_result_references.remove(old_call_id)
        waiter.taskrun_result_references.add(*new_ref_pks)
        waiter.atomic_update(
            expect={"status": TaskRunStatus.WAITING_RESULTTASKS},
            result_json=result_json,
        )

    @staticmethod
    def _create_run_arguments_json(
        args: Any, kwargs: Any
    ) -> tuple[dict[str, Any], list[int]]:
        """Serialise run arguments, resolving AgentTaskCall references to their result runs."""

        def _create_recursive(obj: Any, ref_pks: list[int]) -> Any:
            if isinstance(obj, (int, float, bool)) or obj is None:
                return obj
            if isinstance(obj, str):
                return pack_large_string(obj)
            if isinstance(obj, (list, set, tuple)):
                return obj.__class__(_create_recursive(item, ref_pks) for item in obj)
            if isinstance(obj, (AgentTaskRun, Message, GenericContent, Query, Response)):
                return {"_type": obj.__class__.__qualname__, "pk": obj.pk}
            if isinstance(obj, dict):
                if "_type" in obj and "pk" in obj and len(obj) == 2:
                    if obj["_type"] == "AgentTaskRun":
                        ref_pks.append(obj["pk"])
                        return obj
                    if obj["_type"] in ("Message", "Query", "Response", "GenericContent"):
                        return obj
                    if obj["_type"] == "AgentTaskCall":
                        a = AgentTaskCall.objects.cached_get(obj["pk"])
                        if not a.taskcall_result_run_id:
                            from server.models.enums.task_enums import TaskCallStatus

                            if str(a.status) == str(TaskCallStatus.ENDED):
                                # The referenced call ended without a result
                                # (skipped/cancelled).  A tolerant dependent
                                # still runs and receives ``null``.
                                return None
                            raise ValueError(
                                f"Dispatcher Error: AgentTaskRun attempted to be created with "
                                f"AgentTaskCall {a.pk} as an argument, but its result_run is "
                                f"not set (status: {a.status_detail})."
                            )
                        ref_pks.append(a.taskcall_result_run_id)
                        return {
                            "_type": "AgentTaskRun",
                            "pk": a.taskcall_result_run_id,
                        }
                    raise Exception(
                        f"Type {obj['_type']} not allowed in AgentTaskRun.resolve_calls_to_runs"
                    )
                return {
                    k: _create_recursive(v, ref_pks) for k, v in obj.items()
                }
            if isinstance(obj, Path):
                return obj.as_posix()
            raise Exception(f"Type {type(obj)} unknown")

        arguments = copy.copy(kwargs)
        if isinstance(args, GeneratorType):
            args = list(args)
        if not isinstance(args, (list, set, tuple)):
            args = [args]
        if args:
            arguments["*"] = args

        ref_pks: list[int] = []
        return _create_recursive(obj=arguments, ref_pks=ref_pks), ref_pks

    def _resolve_run_arguments(
        self,
        timeout: int = 0,
        recursive: bool = True,
        allow_partial_results: bool = False,
    ) -> tuple[list[Any], dict[str, Any]]:
        """Resolve stored run arguments, splitting into positional args and kwargs.

        GenericContent refs are unwrapped to plain strings/dicts so tool
        code sees the same types as if no dedup had happened.
        """

        def _get_recursive(
            data: Any,
            timeout: int,
            recursive: bool,
            allow_partial_results: bool,
        ) -> Any:
            if isinstance(data, dict):
                if "_type" in data and "pk" in data:
                    try:
                        model_instance = fetch_ref(
                            apps.get_model("server", data["_type"]), data["pk"]
                        )
                    except Exception:
                        return None
                    if isinstance(model_instance, GenericContent):
                        try:
                            return model_instance.get()
                        except Exception:
                            return None
                    if recursive and (
                        isinstance(model_instance, AgentTaskRun)
                        or isinstance(model_instance, AgentTaskCall)
                    ):
                        return model_instance.get_result(
                            recursive=recursive,
                            timeout=timeout,
                            allow_partial_results=allow_partial_results,
                        )
                    return model_instance
                return {
                    k: _get_recursive(
                        v, timeout=timeout, recursive=recursive, allow_partial_results=allow_partial_results
                    )
                    for k, v in data.items()
                }
            elif isinstance(data, list):
                return [
                    _get_recursive(
                        item,
                        timeout=timeout,
                        recursive=recursive,
                        allow_partial_results=allow_partial_results,
                    )
                    for item in data
                ]
            elif isinstance(data, (AgentTaskCall, AgentTaskRun)):
                if recursive:
                    return data.get_result(
                        timeout=timeout,
                        recursive=recursive,
                        allow_partial_results=allow_partial_results,
                    )
            return data

        arguments = _get_recursive(
            data=self.arguments_json,
            timeout=timeout,
            recursive=recursive,
            allow_partial_results=allow_partial_results,
        )

        kwargs: dict[str, Any] = {}
        if isinstance(arguments, dict):
            args = arguments.pop("*", [])
            kwargs = arguments
        elif not isinstance(arguments, (list, set, tuple)):
            args = [arguments]
        else:
            args = list(arguments)

        return args, kwargs

    @staticmethod
    def _create_result_json(result: Any) -> tuple[Any, list[int]]:
        """Serialise a result into JSON-safe form, extracting model references.

        Long strings (>= GENERIC_CONTENT_DEDUP_THRESHOLD) are stored
        content-addressed as GenericContent refs so result_json stays small
        for all tools/tasks/commands.  Resolvers unwrap them back to plain
        strings (see _resolve_run_arguments / get_result).
        """

        def _create_recursive(obj: Any, ref_pks: list[int]) -> Any:
            if isinstance(obj, (int, float, bool)) or obj is None:
                return obj
            if isinstance(obj, str):
                return pack_large_string(obj)
            if isinstance(obj, dict):
                return {k: _create_recursive(v, ref_pks) for k, v in obj.items()}
            if isinstance(obj, (list, set, tuple)):
                return obj.__class__(_create_recursive(item, ref_pks) for item in obj)
            if isinstance(obj, (AgentTaskCall, Message, Query, Response, GenericContent)):
                if isinstance(obj, AgentTaskCall):
                    ref_pks.append(obj.pk)
                return {"_type": obj.__class__.__qualname__, "pk": obj.pk}
            if isinstance(obj, Path):
                return obj.as_posix()
            raise Exception(f"Type {type(obj)} unknown")

        ref_pks: list[int] = []
        return _create_recursive(obj=result, ref_pks=ref_pks), ref_pks

    def get_result(
        self,
        timeout: int = 0,
        recursive: bool = False,
        allow_partial_results: bool = False,
    ) -> Any:
        """Block until the run's result is available, then return it.

        Args:
            timeout: Seconds to wait (0 = no wait, None = forever).
            recursive: If True, recursively resolve AgentTaskCall items in results.
            allow_partial_results: Return partial results if not fully resolved.

        Raises:
            TimeoutError: If the result is not ready within the timeout.
        """

        def _get_recursive(
            data: Any,
            timeout: int,
            recursive: bool,
            allow_partial_results: bool,
        ) -> Any:
            if isinstance(data, dict):
                if "_type" in data and "pk" in data:
                    try:
                        model_instance = fetch_ref(
                            apps.get_model("server", data["_type"]), data["pk"]
                        )
                    except Exception:
                        return None
                    if isinstance(model_instance, GenericContent):
                        try:
                            return model_instance.get()
                        except Exception:
                            return None
                    if recursive and (
                        isinstance(model_instance, AgentTaskRun)
                        or isinstance(model_instance, AgentTaskCall)
                    ):
                        return model_instance.get_result(
                            recursive=recursive,
                            timeout=timeout,
                            allow_partial_results=allow_partial_results,
                        )
                    return model_instance
                return {
                    k: _get_recursive(
                        v, timeout=timeout, recursive=recursive, allow_partial_results=allow_partial_results
                    )
                    for k, v in data.items()
                }
            elif isinstance(data, list):
                return [
                    _get_recursive(
                        item,
                        timeout=timeout,
                        recursive=recursive,
                        allow_partial_results=allow_partial_results,
                    )
                    for item in data
                ]
            elif isinstance(data, (AgentTaskCall, AgentTaskRun)):
                if recursive:
                    return data.get_result(
                        timeout=timeout,
                        recursive=recursive,
                        allow_partial_results=allow_partial_results,
                    )
                return data
            return data

        s = time.time()
        subtimeout = timeout
        while True:
            if self.status in [TaskRunStatus.SUCCESS, TaskRunStatus.FAILURE]:
                if self.result_json is not None:
                    return _get_recursive(
                        data=self.result_json,
                        timeout=subtimeout,
                        recursive=recursive,
                        allow_partial_results=allow_partial_results,
                    )
                return None
            if timeout is not None:
                if time.time() - s >= timeout:
                    if allow_partial_results:
                        return None
                    raise TimeoutError("TaskRunResult not ready")
                if subtimeout > 0:
                    subtimeout -= 1
            time.sleep(1)

    def save(self, *args: Any, allow: bool = False, **kwargs: Any) -> None:
        """Save the run. By default, prevents updates to existing instances.

        Pass ``allow=True`` to override the immutability check.
        """
        if not allow and self.pk:
            raise ValidationError(f"You may not edit an existing {self._meta.model_name}")
        if not self.pk:
            self._stamp_census()
        super().save(*args, **kwargs)
        cache_terminal_instance(self)

    def __str__(self) -> str:
        try:
            tdv = self.task_definition_version
            name = tdv.task_definition.name if tdv and tdv.task_definition else None
            return f"AgentTaskRun[{name}]#{self.pk}: {self.status}"
        except Exception:
            return f"AgentTaskRun[{self}]#{self.pk}: {self.status}"
