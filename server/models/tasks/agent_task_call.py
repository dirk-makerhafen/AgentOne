"""AgentTaskCall model — represents a single invocation of a task definition."""
from __future__ import annotations

import json
import logging
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from runtime.context_manager import ContextTracker
from runtime.observable_keys import id_values, relation_key, row_key
from server.models.base_model import BaseModel
from server.models.content import GenericContent, pack_large_string
from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
from server.models.message import Message
from server.models.queries.query import Query
from server.models.queries.response import Response
from server.models.immutable_cache import (
    ImmutableModelMixin,
    TerminalImmutableManager,
    cache_terminal_instance,
    fetch_ref,
)

if TYPE_CHECKING:
    from server.models.tasks.task_instance import TaskInstance
    from server.models.tasks.agent_task_run import AgentTaskRun

log = logging.getLogger(__name__)

# Ancestor memo for observable_keys: the parent_taskrun chain is fixed at
# creation (calls are immutable; FSM transitions never re-point it), while
# every transition/streaming publish used to re-walk up to 20 ancestors at
# one query each.  Keyed by (call pk, parent_taskrun_id) so even a
# hypothetical re-point misses the stale entry.  Bounded LRU-style dict.
_ANCESTOR_CACHE: dict[tuple[int, int], tuple[tuple[int, ...], tuple[int, ...]]] = {}
_ANCESTOR_CACHE_MAX = 4096


def pending_rate_limit_call_ids(
    provider_id: int | None = None, model_id: int | None = None
) -> list[int]:
    """PKs of WAITING_RATELIMIT calls whose resolved model matches.

    ``provider_id`` and ``model_id`` are ANDed; pass ``None`` to skip a filter.
    Resolution goes through the session version's pinned settings (recursion-safe),
    since ``AgentTaskCall`` has no direct aimodel/provider join.
    """
    from server.models.enums.task_enums import TaskCallStatusDetail

    matching = []
    for call in AgentTaskCall.objects.filter(
        status_detail=TaskCallStatusDetail.WAITING_RATELIMIT,
    ).only("pk", "session_version").select_related("session_version").iterator():
        aimodel = call.session_version.unresolved_aimodel()
        if aimodel is None:
            continue
        if provider_id is not None and aimodel.api_provider_id != provider_id:
            continue
        if model_id is not None and aimodel.pk != model_id:
            continue
        matching.append(call.pk)
    return matching


class AgentTaskCall(ImmutableModelMixin, BaseModel):
    """Specific invocation of a task — equivalent to a Celery task message.

    Captures the call arguments, scheduling options, retry policy,
    hook references, and lifecycle status.
    """

    objects = TerminalImmutableManager()

    #: Terminal status — an ENDED call never changes afterwards, so its row
    #: may enter the per-process immutable cache (see immutable_cache.py).
    TERMINAL_STATUSES = frozenset({TaskCallStatus.ENDED})

    task_definition = models.ForeignKey( "server.TaskDefinition", on_delete=models.CASCADE, related_name="related_agent_task_calls", default=None, null=True, blank=True)
    task_definition_version = models.ForeignKey( "TaskDefinitionVersion", on_delete=models.CASCADE, related_name="related_agent_task_calls", default=None, null=True, blank=True)
    task_instance = models.ForeignKey( "TaskInstance", on_delete=models.CASCADE, related_name="related_agent_task_calls", default=None, null=True)
    session = models.ForeignKey( "SessionModel", on_delete=models.CASCADE, related_name="related_agent_task_calls")
    session_version = models.ForeignKey( "SessionVersionModel", on_delete=models.CASCADE, related_name="related_agent_task_calls")

    carguments_json = models.JSONField(default=dict, null=False)

    dont_start_before = models.DateTimeField(default=None, null=True, blank=True)
    dont_start_after = models.DateTimeField(default=None, null=True, blank=True)
    requires_approval = models.BooleanField(default=None, null=False)
    guardrail_reason = models.TextField(default=None, blank=True, null= True)

    auto_review_status = models.CharField(max_length=20, default=None, null=True, blank=True)
    auto_review_reason = models.TextField(default=None, blank=True, null=True)

    time_limit = models.IntegerField(default=None, null=True, blank=True)
    max_subtask_errors = models.IntegerField(default=None, null=False)
    max_subtask_error_rate = models.IntegerField(default=None, null=False)
    limit_subtask_parallel_runs = models.IntegerField(default=None, null=False)
    limit_per_instance_parallel_runs = models.IntegerField(default=None, null=False)
    priority = models.IntegerField(default=99)  # 0 = most urgent, 99 = lowest

    max_retries = models.IntegerField(default=None, null=False)
    retry_delay = models.IntegerField(default=None, null=False)
    retry_requires_approval = models.BooleanField(default=None, null=False)

    is_approved = models.BooleanField(default=None, null=True)
    retry_count = models.IntegerField(default=0)
    ended_at = models.DateTimeField(editable=False, null=True, default=None)

    cronjob = models.ForeignKey("server.Cronjob", blank=True, on_delete=models.SET_NULL, related_name="related_task_calls", default=None, null=True)
    parent_taskrun = models.ForeignKey( "server.AgentTaskRun", blank=True, on_delete=models.SET_NULL, related_name="child_taskcalls", default=None, null=True)

    taskcall_arg_references = models.ManyToManyField( "self", help_text="AgentTaskCalls used in call args/kwargs", symmetrical=False, blank=True, related_name="rev_taskcall_arg_references")

    taskcall_on_success_callbacks = models.ManyToManyField( "self", help_text="", symmetrical=False, blank=True, related_name="rev_taskcall_on_success_callbacks")
    taskcall_on_error_callbacks = models.ManyToManyField( "self", help_text="", symmetrical=False, blank=True, related_name="rev_taskcall_on_error_callbacks")
    taskcall_before_run_hooks = models.ManyToManyField( "self", help_text="", symmetrical=False, blank=True, related_name="rev_taskcall_before_run_hooks")
    taskcall_after_run_hooks = models.ManyToManyField( "self", help_text="", symmetrical=False, blank=True, related_name="rev_taskcall_after_run_hooks")

    status = models.CharField( choices=TaskCallStatus.choices, default=TaskCallStatus.NEW, max_length=61,db_index=True)
    status_detail = models.CharField( choices=TaskCallStatusDetail.choices, default=TaskCallStatusDetail.NEW, max_length=61,db_index=True)

    taskcall_result_run = models.ForeignKey( "server.AgentTaskRun", null=True, blank=True, default=None, on_delete=models.SET_DEFAULT, related_name="rev_taskcall_result_run")

    session_root_task = models.ForeignKey(
        "self", on_delete=models.CASCADE,
        related_name="session_child_task_calls",
        default=None, null=True, blank=True
    )

    def observable_keys(self, previous=None):
        keys = [row_key(self, self.pk)]
        for field in (
            "session",
            "session_version",
            "task_instance",
            "task_definition",
            "cronjob",
            "parent_taskrun",
        ):
            for value in id_values(self, previous, field):
                keys.append(relation_key(self, field, value))

        # A descendant's change must invalidate every ancestor's rendered
        # sub-call tree.  Cards subscribe to their own ``AgentTaskCall:<pk>``
        # trigger, and delegated sub-calls can live in another session, so
        # publishing only the descendant's own keys never reaches the parent
        # chat.
        if getattr(self, "parent_taskrun_id", None):
            try:
                ancestors, ancestor_session_ids = self._ancestor_call_and_session_pks()
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception(
                    "Could not resolve ancestor call keys for AgentTaskCall %s", self.pk
                )
                ancestors, ancestor_session_ids = (), ()
            keys.extend(f"AgentTaskCall:{pk}" for pk in ancestors)
            # The right-bar Calls panel subscribes per session, so a delegated
            # child session's calls must refresh the parent panel too.
            keys.extend(
                f"AgentTaskCall.session:{sid}" for sid in ancestor_session_ids if sid
            )
        return keys

    def _ancestor_call_and_session_pks(
        self,
    ) -> tuple[tuple[int, ...], tuple[int, ...]]:
        """(ancestor call pks, their distinct session ids), memoised.

        The walk and the session lookup happen once per (call, parent) pair
        and are then served from ``_ANCESTOR_CACHE``; see its definition for
        why the chain cannot change underneath the memo.
        """
        cache_key = (self.pk, self.parent_taskrun_id)
        hit = _ANCESTOR_CACHE.get(cache_key)
        if hit is not None:
            return hit
        walked, completed = self._walk_ancestor_call_pks()
        ancestors = tuple(walked)
        session_ids: tuple[int, ...] = ()
        if ancestors:
            session_ids = tuple(
                AgentTaskCall.objects.filter(pk__in=ancestors)
                .values_list("session_id", flat=True)
                .distinct()
            )
        result = (ancestors, session_ids)
        if completed:
            # Only memoise walks that ran to completion — a prefix cut short
            # by a transient DB error must be retried next publish.
            if len(_ANCESTOR_CACHE) >= _ANCESTOR_CACHE_MAX:
                _ANCESTOR_CACHE.pop(next(iter(_ANCESTOR_CACHE)))
            _ANCESTOR_CACHE[cache_key] = result
        return result

    @classmethod
    def create(
        cls,
        task_instance: TaskInstance,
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
        max_retries: Any = None,
        retry_delay: Any = None,
        retry_requires_approval: Any = None,
        priority: int | None = None,
        cronjob: Any = None,
    ) -> AgentTaskCall:
        """Create an AgentTaskCall for the given task instance.

        Merges call-level arguments with instance-level defaults,
        resolves before-run hooks, and serialises argument references.

        Returns:
            The newly created AgentTaskCall.
        """
        parent_run = ContextTracker.current

        args = args if args else []
        arguments = kwargs if kwargs else {}
        if not isinstance(args, (list, set, tuple)):
            args = [args]
        if args:
            arguments["*"] = args

        next_input = arguments

        before_hooks = list(
            task_instance.taskinstances_before_run_hooks.all().order_by("pk")
        )
        before_hook_calls: list[AgentTaskCall] = []
        if before_hooks:
            for i, hook_instance in enumerate(before_hooks):
                next_input = hook_instance.create_call(kwargs=next_input)
                before_hook_calls.append(next_input)

        # Dynamic intercept hooks (``hooks: - before:`` entries on the
        # session agent). Inline entries join the input-transform chain
        # above (blocking: the call waits on them via arg references);
        # detached entries get a snapshot of the *original* arguments and
        # are dispatched fire-and-forget in ``apply_async``.
        detached_before_calls: list[AgentTaskCall] = []
        try:
            from runtime import hooks as _hookmod

            entries = _hookmod.get_session_agent_hooks(task_instance.session_version)
            ctx = _hookmod.call_match_context(task_instance)
            for intercept in _hookmod.matching_intercepts(entries, "before", ctx):
                hook_ti = _hookmod.build_hook_task_instance(task_instance.session_version, intercept["before"])
                if hook_ti is None:
                    continue
                if intercept.get("mode") == "detached":
                    snapshot = dict(arguments) if isinstance(arguments, dict) else arguments
                    detached_before_calls.append(hook_ti.create_call(kwargs=snapshot))
                else:
                    next_input = hook_ti.create_call(kwargs=next_input)
                    before_hook_calls.append(next_input)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"[hooks] error resolving intercept before hooks: {e}")

        arguments_json, ref_pks = AgentTaskCall.create_call_arguments_json(
            arguments=next_input
        )

        # Determine session_root_task
        root = None
        if parent_run and parent_run.session_version.session_id == task_instance.session_id and parent_run.agent_task_call:
            root = parent_run.agent_task_call.session_root_task or parent_run.agent_task_call

        taskcall = AgentTaskCall.objects.create(
            task_instance=task_instance,
            task_definition=task_instance.task_definition_version.task_definition,
            task_definition_version=task_instance.task_definition_version,
            session=task_instance.session,
            session_version=task_instance.session_version,
            carguments_json=arguments_json,
            dont_start_before=dont_start_before if dont_start_before else None,
            dont_start_after=dont_start_after if dont_start_after else None,
            requires_approval=requires_approval if requires_approval is not None else task_instance.requires_approval,
            time_limit=time_limit if time_limit is not None else task_instance.time_limit,
            max_subtask_errors=max_subtask_errors if max_subtask_errors else task_instance.max_subtask_errors,
            max_subtask_error_rate=max_subtask_error_rate if max_subtask_error_rate else task_instance.max_subtask_error_rate,
            limit_subtask_parallel_runs=limit_subtask_parallel_runs
            if limit_subtask_parallel_runs is not None
            else task_instance.limit_subtask_parallel_runs,
            limit_per_instance_parallel_runs=limit_per_instance_parallel_runs
            if limit_per_instance_parallel_runs is not None
            else task_instance.limit_per_instance_parallel_runs,
            priority=priority if priority is not None else (task_instance.priority if task_instance.priority is not None else 99),
            max_retries=max_retries if max_retries else task_instance.max_retries,
            retry_delay=retry_delay if retry_delay else task_instance.retry_delay,
            retry_requires_approval=retry_requires_approval if retry_requires_approval else task_instance.retry_requires_approval,
            is_approved=None,
            parent_taskrun=parent_run,
            cronjob=cronjob,
            session_root_task=root,
        )
        taskcall.taskcall_before_run_hooks.set(before_hook_calls)
        # Transient (non-DB) carry-over for detached intercept calls —
        # dispatched fire-and-forget in ``apply_async`` below.
        taskcall._detached_intercept_calls = detached_before_calls

        if not root:
            taskcall.atomic_update(session_root_task=taskcall)
            taskcall.session_root_task = taskcall

        if ref_pks:
            taskcall.taskcall_arg_references.set(ref_pks)

        return taskcall


    def apply_async(self) -> AgentTaskCall:
        """Dispatch this call to the scheduler for execution."""
        if not self.pk:
            raise Exception("Must save first")
        for before_hook_call in self.taskcall_before_run_hooks.all():
            before_hook_call.apply_async()
        for detached_call in getattr(self, "_detached_intercept_calls", []) or []:
            try:
                detached_call.apply_async()
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"[hooks] error dispatching detached before hook: {e}")
        from runtime.tasks.call_scheduler import CallScheduler

        CallScheduler._apply_async(self.pk)
        return self

    @staticmethod
    def create_call_arguments_json(arguments: Any) -> tuple[dict[str, Any], list[int]]:
        """Serialise call arguments into JSON-safe dicts, extracting model references.

        Returns:
            A tuple ``(json_dict, ref_pks)`` where ``ref_pks`` are the primary
            keys of referenced ``AgentTaskCall`` instances.
        """
        from server.models.tasks.agent_task_run import AgentTaskRun

        allowed_objects: dict[str, type] = {
            "AgentTaskCall": AgentTaskCall,
            "AgentTaskRun": AgentTaskRun,
            "Message": Message,
            "GenericContent": GenericContent,
            "Query": Query,
            "Response": Response,
        }

        def _create_recursive(obj: Any, ref_pks: list[int]) -> Any:
            if isinstance(obj, (int, float, bool)) or obj is None:
                return obj
            if isinstance(obj, str):
                return pack_large_string(obj)
            if isinstance(obj, (list, set, tuple)):
                return [_create_recursive(item, ref_pks) for item in obj]
            if isinstance(obj, dict):
                if "_type" in obj and "pk" in obj and len(obj) == 2:
                    if obj["_type"] in allowed_objects:
                        # Only AgentTaskCall refs create arg dependencies;
                        # other model refs (incl. GenericContent, whose pk is
                        # a sha string) are passed through without tracking.
                        if obj["_type"] == "AgentTaskCall":
                            ref_pks.append(obj["pk"])
                        return obj
                    raise Exception(
                        f"This should not be here in AgentTaskCall.arguments_to_json {obj}"
                    )
                return {
                    k: _create_recursive(v, ref_pks) for k, v in obj.items()
                }
            if isinstance(obj, AgentTaskCall):
                ref_pks.append(obj.pk)
                return {"_type": "AgentTaskCall", "pk": obj.pk}
            try:
                if obj.__class__.__qualname__ in allowed_objects:
                    return {"_type": obj.__class__.__qualname__, "pk": obj.pk}
            except Exception:
                pass
            if isinstance(obj, Path):
                return obj.as_posix()
            raise Exception(f"Type {type(obj)} unknown")

        ref_pks: list[int] = []
        return _create_recursive(obj=arguments, ref_pks=ref_pks), ref_pks

    def _resolve_call_arguments(
        self,
        timeout: int = 0,
        recursive: bool = True,
        allow_partial_results: bool = False,
    ) -> Any:
        """Resolve the stored call arguments, recursively fetching referenced objects.

        GenericContent refs are unwrapped to plain strings so callers see
        the same types as if no dedup had happened.
        """
        from server.models.tasks.agent_task_run import AgentTaskRun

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

        return _get_recursive(
            data=self.carguments_json,
            timeout=timeout,
            recursive=recursive,
            allow_partial_results=allow_partial_results,
        )

    def get_result(
        self,
        timeout: int = 0,
        recursive: bool = True,
        allow_partial_results: bool = False,
    ) -> Any:
        """Block until the call's result is available, then return it.

        Args:
            timeout: Seconds to wait (0 = no wait, None = forever).
            recursive: If True, recursively resolve AgentTaskCall items in results.
            allow_partial_results: Return partial results if not fully resolved.

        Raises:
            TimeoutError: If the result is not ready within the timeout.
        """
        s = time.time()
        subtimeout = timeout
        while True:
            if self.status in [TaskCallStatus.ENDED]:
                result_run = self._state.fields_cache.get("taskcall_result_run")
                if result_run is None and self.taskcall_result_run_id:
                    # Terminal runs are immutable: serve from the per-process
                    # cache instead of a fresh FK fetch per get_result().
                    from server.models.tasks.agent_task_run import AgentTaskRun

                    result_run = AgentTaskRun.objects.cached_get(
                        self.taskcall_result_run_id
                    )
                if result_run is not None:
                    return result_run.get_result(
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

    def is_prompt_ready(self) -> bool:
        """Whether this call may be sent to the LLM as a tool call/response pair.

        Only successfully ended calls whose *entire* result chain has resolved
        qualify (exception failures are prompt-visible separately, see
        :meth:`exception_prompt_payload`).  Cancelled, stopped, logic-failed
        and still-running calls must be omitted from the prompt:
        :meth:`get_result` defaults to ``timeout=0``
        and no partial results, so a live cross-session result reference (e.g.
        a blocking ``delegate_task`` whose child outlives a cancelled parent
        turn) would raise ``TimeoutError`` during prompt serialisation.
        Substituting a partial result is not an option — the model would act
        on state that never completed.
        """
        if self.status != TaskCallStatus.ENDED:
            return False
        if self.status_detail != TaskCallStatusDetail.ENDED_SUCCESS:
            return False
        try:
            self.get_result(timeout=0, recursive=True, allow_partial_results=False)
        except TimeoutError:
            return False
        return True

    def exception_prompt_payload(self) -> dict[str, Any] | None:
        """Prompt-visible payload for a call that died with an exception.

        A tool that raised an unhandled exception is the one failure the
        model *should* see: unlike a cancelled/stopped/live call (which
        never produced an outcome and stays out of the prompt), an ended
        ``ENDED_FAILURE_EXCEPTION`` call has a recorded exception.  It is
        sent as the tool response, labelled with a framework-bug hint so
        the model reports it to the user instead of retrying blindly or
        setting off to fix framework code unasked.

        Returns ``None`` when the call did not end in an exception, or
        when its result chain has not fully resolved (same
        ``timeout=0`` rule as :meth:`is_prompt_ready` -- never a partial
        result).
        """
        if self.status != TaskCallStatus.ENDED:
            return None
        if self.status_detail != TaskCallStatusDetail.ENDED_FAILURE_EXCEPTION:
            return None
        try:
            result = self.get_result(timeout=0, recursive=True, allow_partial_results=False)
        except Exception:  # pylint: disable=broad-exception-caught
            return None
        exception, tb = self._extract_exception(result)
        payload: dict[str, Any] = {
            "error": True,
            "error_kind": "tool_exception",
            "exception": exception,
            "framework_bug_hint": (
                "This tool call raised an unhandled exception inside the "
                "tool/framework runtime. Treat this as a likely framework "
                "bug, not as a normal result or a problem with your "
                "arguments: report the failure to the user promptly "
                "(naming the tool and the exception above), and do not "
                "retry the same call repeatedly, silently work around it, "
                "or start fixing framework code on your own unless the "
                "user explicitly asks you to investigate or fix it."
            ),
        }
        if tb:
            payload["traceback"] = tb
        return payload

    def is_prompt_visible(self) -> bool:
        """Whether this call may appear in the prompt at all.

        Successful calls qualify via :meth:`is_prompt_ready`; exception
        failures qualify via :meth:`exception_prompt_payload` (rendered
        as an error tool response).  Everything else -- cancelled,
        stopped, logic failures, still running, unresolved chains --
        stays omitted.
        """
        return self.is_prompt_ready() or self.exception_prompt_payload() is not None

    @staticmethod
    def _extract_exception(result: Any) -> tuple[str, str | None]:
        """Pull ``(exception, traceback)`` out of a failed call's result.

        ``AgentTaskRun.apply`` stores exceptions as a JSON string
        ``{"exception": ..., "traceback": ...}``; wrapper/tool calls
        resolve (recursively) to that string, or carry the dict directly.
        """
        found = AgentTaskCall._find_exception(result)
        if found is not None:
            return found
        if result is None:
            return "Tool call ended in ENDED_FAILURE_EXCEPTION with no recorded exception detail.", None
        if isinstance(result, str):
            return result, None
        return repr(result)[:2000], None

    @staticmethod
    def _find_exception(obj: Any) -> tuple[str, str | None] | None:
        if isinstance(obj, str):
            try:
                parsed = json.loads(obj)
            except (TypeError, ValueError):
                return None
            return AgentTaskCall._find_exception(parsed) if isinstance(parsed, dict) else None
        if isinstance(obj, dict):
            if "exception" in obj:
                tb = obj.get("traceback")
                return str(obj["exception"]), str(tb) if tb else None
            for value in obj.values():
                hit = AgentTaskCall._find_exception(value)
                if hit is not None:
                    return hit
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                hit = AgentTaskCall._find_exception(value)
                if hit is not None:
                    return hit
        return None

    def get_direct_subcalls(self) -> models.QuerySet:
        """Return the task calls directly launched by this call's runs.

        A tool/task running inside :meth:`AgentTaskRun.apply` creates new
        calls via ``.delay()`` while ``ContextTracker`` points at its run,
        so those children carry ``parent_taskrun__agent_task_call_id`` equal
        to this call's pk — including cross-session children (e.g.
        ``delegate_task``), which share the parent run but live in another
        session.
        """
        return AgentTaskCall.objects.filter(
            parent_taskrun__agent_task_call_id=self.pk
        ).select_related("task_definition").order_by("pk")

    def get_subcall_tree(
        self, max_depth: int = 6, max_nodes: int = 200, active_only: bool = False
    ) -> list[dict[str, Any]]:
        """Return this call's descendant sub-calls as a flat depth-tagged list.

        Each entry is ``{"call": AgentTaskCall, "depth": int}`` in BFS
        order (direct children first), capped at *max_depth* levels below
        this call and *max_nodes* total entries. Never raises — returns ``[]``
        when the call is unsaved or the DB is unreachable (templates).

        With *active_only* finished (``ENDED``) branches are pruned at the
        DB level, so a long-finished tool costs a single cheap query instead
        of a full subtree walk — this is what the chat renders by default.
        """
        if not getattr(self, "pk", None):
            return []
        try:
            max_depth = max(0, int(max_depth))
            max_nodes = max(0, int(max_nodes))
        except (TypeError, ValueError):
            return []
        if max_nodes == 0:
            return []
        tree: list[dict[str, Any]] = []
        visited: set[int] = {self.pk}
        queue: list[tuple[int, int]] = [(self.pk, 0)]
        while queue and len(tree) < max_nodes:
            parent_pk, parent_depth = queue.pop(0)
            if parent_depth >= max_depth:
                continue
            try:
                qs = AgentTaskCall.objects.filter(
                    parent_taskrun__agent_task_call_id=parent_pk
                )
                if active_only:
                    qs = qs.exclude(status=TaskCallStatus.ENDED)
                children = list(
                    qs.select_related("task_definition", "parent_taskrun")
                    .order_by("created_at", "pk")[: max_nodes - len(tree)]
                )
            except Exception:
                return tree
            for child in children:
                if child.pk in visited:
                    continue
                visited.add(child.pk)
                entry = {"call": child, "depth": parent_depth + 1}
                tree.append(entry)
                if len(tree) >= max_nodes:
                    break
                queue.append((child.pk, parent_depth + 1))
        return tree

    def count_subcalls(  # pylint: disable=too-many-branches
        self, max_depth: int = 6, max_nodes: int = 200
    ) -> dict[str, Any]:
        """Return cheap descendant stats without loading full objects.

        Same BFS as :meth:`get_subcall_tree` but fetching only ``(pk,
        status, status_detail, retry_count, max_retries)`` tuples, so heavy
        payload columns (``carguments_json``) are not loaded.  Returns
        ``{"active": int, "finished": int, "failed": int, "retrying": int,
        "executing": [(pk, depth), ...], "retrying_calls": [(pk, depth,
        retry_count, max_retries), ...], "truncated": bool}`` where
        ``active`` means not ``ENDED``, ``failed`` counts descendants ended
        with a failure detail (they are part of ``finished``, not extra),
        ``executing`` lists the currently-executing (``ACTIVE`` status)
        descendants and ``retrying_calls`` those parked in ``WAITING_RETRY``
        — both capped at 10 — so the UI can pin the actually-running and
        the retrying calls to the top regardless of display caps.
        ``truncated`` is True when the walk hit its caps (counts understate
        the real tree). Never raises — returns zeros when unreachable.
        """
        counts: dict[str, Any] = {
            "active": 0,
            "finished": 0,
            "failed": 0,
            "retrying": 0,
            "executing": [],
            "retrying_calls": [],
        }
        if not getattr(self, "pk", None):
            return counts
        try:
            max_depth = max(0, int(max_depth))
            max_nodes = max(0, int(max_nodes))
        except (TypeError, ValueError):
            return counts
        if max_nodes == 0:
            return counts
        try:
            ended = TaskCallStatus.ENDED
        except Exception:
            ended = "ENDED"
        try:
            active_status = TaskCallStatus.ACTIVE
        except Exception:
            active_status = "ACTIVE"
        # Level-wise batched BFS: one ``(pk, status)`` query per depth level
        # for the whole frontier, instead of one query per tree node.  The
        # caps (depth, total nodes, executing list) and the ``truncated``
        # meaning are unchanged from the per-node walk.
        visited: set[int] = {self.pk}
        frontier: list[int] = [self.pk]
        seen_total = 0
        for depth in range(1, max_depth + 1):
            if not frontier:
                break
            remaining = max_nodes - seen_total
            if remaining <= 0:
                counts["truncated"] = True
                break
            try:
                rows = list(
                    AgentTaskCall.objects.filter(
                        parent_taskrun__agent_task_call_id__in=frontier
                    )
                    .order_by("parent_taskrun__agent_task_call_id", "pk")
                    .values_list(
                        "pk", "status", "status_detail", "retry_count", "max_retries"
                    )[: remaining + 1]
                )
            except Exception:
                return counts
            if len(rows) > remaining:
                counts["truncated"] = True
                rows = rows[:remaining]
            next_frontier: list[int] = []
            for child_pk, status, detail, retry_count, max_retries in rows:
                if child_pk in visited:
                    continue
                visited.add(child_pk)
                seen_total += 1
                detail = str(detail or "")
                if status == ended:
                    counts["finished"] += 1
                    if "FAILURE" in detail:
                        counts["failed"] += 1
                else:
                    counts["active"] += 1
                    if status == active_status and len(counts["executing"]) < 10:
                        counts["executing"].append((child_pk, depth))
                    if detail == "WAITING_RETRY":
                        counts["retrying"] += 1
                        if len(counts["retrying_calls"]) < 10:
                            counts["retrying_calls"].append(
                                (child_pk, depth, retry_count or 0, max_retries or 0)
                            )
                next_frontier.append(child_pk)
            frontier = next_frontier
        return counts

    def get_executing_subcalls(
        self,
        max_active_scan: int = 100,
        max_depth: int = 20,
        max_pins: int = 10,
    ) -> list[dict[str, Any]]:
        """Find currently-executing (``ACTIVE``) descendants by reverse lookup.

        The forward BFS (:meth:`get_subcall_tree` / :meth:`count_subcalls`)
        is oldest-first and capped, so on huge trees (thousands of finished
        calls) a lone executing call beyond the cap is never reached. The
        globally ``ACTIVE`` set, however, is tiny (bounded by worker
        concurrency), so walk *up* from each ACTIVE call via
        ``parent_taskrun`` and keep the ones descending from this call —
        crossing sessions (delegated subtasks) transparently.

        Returns ``[{"call": AgentTaskCall, "depth": int}]``. Never raises.
        """
        return self._descendant_pins(
            AgentTaskCall.objects.filter(status=TaskCallStatus.ACTIVE),
            max_scan=max_active_scan,
            max_depth=max_depth,
            max_pins=max_pins,
        )

    def get_retrying_subcalls(
        self,
        max_active_scan: int = 100,
        max_depth: int = 20,
        max_pins: int = 10,
    ) -> list[dict[str, Any]]:
        """Find descendants parked in ``WAITING_RETRY`` by reverse lookup.

        Same pinning rationale as :meth:`get_executing_subcalls`: a retrying
        leaf spends almost all of its time between attempts (``ACTIVE`` only
        for the attempt itself), so without this the forward BFS may never
        surface the one call that explains why the tree looks idle.
        """
        return self._descendant_pins(
            AgentTaskCall.objects.filter(
                status_detail=TaskCallStatusDetail.WAITING_RETRY
            ),
            max_scan=max_active_scan,
            max_depth=max_depth,
            max_pins=max_pins,
        )

    def _descendant_pins(
        self, pinned, *, max_scan: int, max_depth: int, max_pins: int
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if not getattr(self, "pk", None):
            return result
        try:
            max_scan = max(0, int(max_scan))
            max_depth = max(0, int(max_depth))
            max_pins = max(0, int(max_pins))
        except (TypeError, ValueError):
            return result
        if max_scan == 0 or max_pins == 0:
            return result
        try:
            active_pks = list(
                pinned.order_by("pk").values_list("pk", flat=True)[:max_scan]
            )
        except Exception:
            return result
        for apk in active_pks:
            if apk == self.pk or len(result) >= max_pins:
                continue
            try:
                call = AgentTaskCall.objects.select_related(
                    "task_definition", "parent_taskrun"
                ).get(pk=apk)
            except Exception:
                continue
            depth = 0
            seen: set[int] = set()
            current = call.parent_taskrun
            while current is not None and depth < max_depth:
                try:
                    parent_pk = current.agent_task_call_id
                except Exception:
                    break
                if not parent_pk or parent_pk in seen:
                    break
                seen.add(parent_pk)
                depth += 1
                if parent_pk == self.pk:
                    result.append({"call": call, "depth": depth})
                    break
                try:
                    parent_call = AgentTaskCall.objects.select_related(
                        "parent_taskrun"
                    ).get(pk=parent_pk)
                except Exception:
                    break
                current = parent_call.parent_taskrun
        return result

    def get_ancestor_call_pks(self, max_depth: int = 20) -> list[int]:
        """Return ancestor call pks via the ``parent_taskrun`` chain.

        Walks ``parent_taskrun -> agent_task_call`` upwards (crossing
        sessions for delegated subtasks). Never raises — returns whatever
        prefix was resolvable.
        """
        return self._walk_ancestor_call_pks(max_depth)[0]

    def _walk_ancestor_call_pks(self, max_depth: int = 20) -> tuple[list[int], bool]:
        """Walk the ancestor chain; also report whether it ran to completion.

        ``completed`` is False when a lookup failed mid-walk (the result is
        a prefix) — callers memoising the walk must not cache those.
        """
        ancestors: list[int] = []
        completed = True
        try:
            from server.models.tasks.agent_task_run import AgentTaskRun as _Run

            current = self.parent_taskrun
            if current is not None and getattr(current, "agent_task_call_id", None) is None:
                try:
                    current = _Run.objects.only("pk", "agent_task_call").get(pk=current.pk)
                except Exception:
                    return ancestors, False
        except Exception:
            return ancestors, False
        seen: set[int] = set()
        depth = 0
        while current is not None and depth < max_depth:
            try:
                parent_pk = getattr(current, "agent_task_call_id", None)
            except Exception:
                completed = False
                break
            if not parent_pk:
                break
            if parent_pk in seen:
                completed = False  # cycle: malformed chain, do not memoise
                break
            seen.add(parent_pk)
            ancestors.append(parent_pk)
            depth += 1
            try:
                parent_call = AgentTaskCall.objects.only(
                    "pk", "parent_taskrun"
                ).get(pk=parent_pk)
            except Exception:
                completed = False
                break
            try:
                current_run_id = parent_call.parent_taskrun_id
            except Exception:  # pylint: disable=broad-exception-caught
                completed = False
                break
            if current_run_id is None:
                break
            try:
                from server.models.tasks.agent_task_run import AgentTaskRun as _Run2

                current = _Run2.objects.only("pk", "agent_task_call").get(pk=current_run_id)
            except Exception:  # pylint: disable=broad-exception-caught
                completed = False
                break
        return ancestors, completed

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Prevent updates to existing AgentTaskCall instances."""
        if self.pk:
            raise ValidationError(f"You may not edit an existing {self._meta.model_name}")
        super().save(*args, **kwargs)
        cache_terminal_instance(self)

    def __str__(self) -> str:
        try:
            name = self.task_definition.name if self.task_definition else None
            return f"<AgentTaskCall[{self.pk}]# {name}>"
        except Exception:
            return f"AgentTaskRun[{self.pk}]#{self.pk}: {self.status}"
