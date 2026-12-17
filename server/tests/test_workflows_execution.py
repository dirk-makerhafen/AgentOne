"""End-to-end tests for the workflow layer on the real task runtime.

Celery dispatch is made synchronous, so ``invoke_task`` drives the whole graph
inside the test: root run → step wrappers → body calls → parse → collect.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase

from registry.install_repo import InstallRepo
from registry.loader.load_scripts_manifest import load_scripts_manifest
from runtime.session.messages import normalize_messages
from runtime.tasks.call_scheduler import CallScheduler
from runtime.workflows import adapters, dispatch, registry
from runtime.workflows.errors import WorkflowValidationError
from runtime.workflows.parser import load_definition
from runtime.workflows.templating import render_body as workflow_render_body
from server.models.content import render_template_string
from server.models.agents.agent import AgentModel
from server.models.agents.agent_version import AgentVersionModel
from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
from server.models.sessions.session import SessionModel
from server.models.sessions.session_version import SessionVersionModel
from server.models.settings import SettingsModel
from server.models.tasks.agent_task_call import AgentTaskCall
from server.models.tasks.task_definition import TaskDefinition
from server.models.tasks.task_definition_version import TaskDefinitionVersion
from server.models.workspace import WorkspaceModel

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_SCRIPTS = REPO_ROOT / ".agentone" / "scripts" / "workflows"


def _sync_celery(func, *args, **kwargs):
    return func(*args, **kwargs)


class WorkflowExecutionFixture(TestCase):
    """A workspace with ``workflows/`` definitions and the helper tasks loaded."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = Path(tempfile.mkdtemp(prefix="agentone-wf-"))
        cls._old_home = os.environ.get("AGENTONE_HOME")
        os.environ["AGENTONE_HOME"] = str(cls._tmp / "home")

        agentone_dir = cls._tmp / "workspace" / ".agentone"
        scripts_dir = agentone_dir / "scripts" / "workflows"
        scripts_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(HELPER_SCRIPTS, scripts_dir)
        repo = InstallRepo(repo_path=cls._tmp / "install", source_root=agentone_dir)
        repo.sync()
        load_scripts_manifest(scripts_dir, repo)

    @classmethod
    def tearDownClass(cls):
        if cls._old_home is None:
            os.environ.pop("AGENTONE_HOME", None)
        else:
            os.environ["AGENTONE_HOME"] = cls._old_home
        shutil.rmtree(cls._tmp, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.workspace = WorkspaceModel.objects.create(
            name=f"wf-{self._testMethodName}",
            path=str(self._tmp / "vault"),
            # A fresh manifest tree per test: TDV pks are reused after a
            # rollback, and runtime folders are keyed by pk, so a shared tree
            # would serve one test's extracted snapshot to another.
            agentone_dir=str(self._tmp / "ws" / self._testMethodName / ".agentone"),
        )
        (self._tmp / "vault").mkdir(parents=True, exist_ok=True)
        self.agent = AgentModel.objects.create(name=f"wf-agent-{self._testMethodName}")
        self.agent_version = AgentVersionModel.objects.create(
            agent=self.agent, agent_settings=SettingsModel.objects.create()
        )
        self.session_model = SessionModel.objects.create(
            name=f"wf-session-{self._testMethodName}"
        )
        self.session_version = SessionVersionModel.objects.create(
            session=self.session_model,
            agent=self.agent,
            pinned_agent_version=self.agent_version,
            workspace=self.workspace,
            version_number=1,
        )
        SessionModel.objects.filter(pk=self.session_model.pk).update(
            latest_session_version=self.session_version
        )
        self.session_model.refresh_from_db()
        self.session = self.session_model.get_runtime()

    # -- helpers -------------------------------------------------------

    def write_definition(self, definition_id: str, kind: str, frontmatter: str, body: str = "") -> Path:
        folder = (
            Path(self.workspace.agentone_dir) / "workflows" / definition_id
        )
        folder.mkdir(parents=True, exist_ok=True)
        name = "task.md" if kind == "task" else "workflow.md"
        (folder / name).write_text(
            f"---\n{frontmatter.strip()}\n---\n{body}\n", encoding="utf-8"
        )
        return folder

    def run_definition(self, definition_id: str, **inputs):
        with mock.patch("server.tasks.task_dispatcher.celery_delay", _sync_celery), mock.patch(
            "server.models.tasks.agent_task_run.celery_delay", _sync_celery
        ):
            return dispatch.invoke_task(
                definition_id,
                session=self.session,
                workspace_root=self._tmp / "vault",
                **inputs,
            )

    def result_of(self, call):
        call.refresh_from_db()
        return call.get_result(timeout=0, recursive=True, allow_partial_results=True)

    def write_find(self):
        self.write_definition(
            "demo/find",
            "task",
            """
type: script
output:
  type: list[path]
  description: files
""",
            'printf \'["a.md", "b.md"]\\n\'',
        )

    def write_create(self):
        self.write_definition(
            "demo/create",
            "task",
            """
type: script
inputs:
  raw_file:
    type: path
    description: raw file
output:
  type: path
  description: created file
""",
            'printf \'created-%s\\n\' "$TASK_INPUT_RAW_FILE"',
        )


class AgentCorrectionTests(WorkflowExecutionFixture):
    """workflow_parse asks the same agent session to correct an unparsable
    final_result (``corrections:`` on agent tasks) and re-parses its reply."""

    OUTPUTS = {
        "status": {"type": "str", "values": ["erledigt", "klaeren"]},
        "reason": "str",
        "files": "list[path]",
    }

    def _load_parse(self):
        import importlib.util

        path = HELPER_SCRIPTS / "workflow_parse.py"
        spec = importlib.util.spec_from_file_location("_wf_parse_correction", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _child_with_answer(self, text):
        from server.models.content import GenericContent
        from server.models.enums.message_enums import (
            MessageContentType,
            MessagePartType,
            MessageRole,
        )
        from server.models.message import Message, MessagePart

        child = SessionModel.objects.create(name=f"wf-child-{self._testMethodName}")
        child_sv = SessionVersionModel.objects.create(
            session=child,
            agent=self.agent,
            pinned_agent_version=self.agent_version,
            version_number=1,
        )
        SessionModel.objects.filter(pk=child.pk).update(
            latest_session_version=child_sv
        )

        def answer(reply):
            message = Message.objects.create(
                session=child,
                session_version=child_sv,
                role=MessageRole.ASSISTANT,
            )
            MessagePart.objects.create(
                message=message,
                type=MessagePartType.MESSAGE,
                content=GenericContent.from_text(reply),
                content_type=MessageContentType.TEXT,
            )
            return message

        return child, answer

    def test_correction_round_trip_in_same_child_session(self):
        parse_mod = self._load_parse()
        child, answer = self._child_with_answer(
            "done\nGrund.\nbuchhaltung/01_Stammdaten/x.md"
        )
        bad_message = answer("done\nGrund.\nbuchhaltung/01_Stammdaten/x.md")

        # No corrections left: the parse failure stands as before.
        payload = parse_mod.workflow_parse(
            None, task="demo/x", type="agent", parser="lines",
            outputs=self.OUTPUTS, source={}, child_session_pk=child.pk,
            corrections=0,
        )
        self.assertFalse(payload["ok"])
        self.assertIn("expected one of erledigt, klaeren", payload["error"])

        sent = {}

        class FakeRuntime:
            def add_user_message(self, text):
                sent["text"] = text
                answer("erledigt\nGrund.\nbuchhaltung/01_Stammdaten/x.md")
                return "correction-call"

        captured = {}

        def fake_dispatch_helper(name, *, session, task_id, inputs):
            captured["name"] = name
            captured["inputs"] = inputs
            return "parse2-call"

        with mock.patch.object(
            SessionModel, "get_runtime", lambda _self: FakeRuntime()
        ), mock.patch.object(
            parse_mod.workflow_steps, "dispatch_helper", fake_dispatch_helper
        ):
            result = parse_mod.workflow_parse(
                None, task="demo/x", type="agent", parser="lines",
                outputs=self.OUTPUTS, source={}, child_session_pk=child.pk,
                corrections=1,
            )

        self.assertEqual(result, "parse2-call")
        self.assertIn("expected one of erledigt, klaeren", sent["text"])
        self.assertIn("Do not repeat file writes", sent["text"])
        self.assertIn("Line 1: status (str)", sent["text"])
        inputs = captured["inputs"]
        self.assertEqual(inputs["source"], "correction-call")
        self.assertEqual(inputs["corrections"], 0)
        self.assertEqual(inputs["attempt"], 1)
        self.assertEqual(inputs["min_message_pk"], bad_message.pk)
        self.assertEqual(inputs["child_session_pk"], child.pk)

        # The follow-up parse reads the child's new answer and succeeds.
        payload = parse_mod.workflow_parse(
            None, task="demo/x", type="agent", parser="lines",
            outputs=self.OUTPUTS, source="correction-call",
            child_session_pk=child.pk, corrections=0, attempt=1,
            min_message_pk=bad_message.pk,
        )
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(
            payload["outputs"],
            {
                "status": "erledigt",
                "reason": "Grund.",
                "files": ["buchhaltung/01_Stammdaten/x.md"],
            },
        )

        # A follow-up parse whose child produced no new message fails with
        # the guard message instead of re-reading the corrected answer.
        payload = parse_mod.workflow_parse(
            None, task="demo/x", type="agent", parser="lines",
            outputs=self.OUTPUTS, source="correction-call",
            child_session_pk=child.pk, corrections=0, attempt=1,
            min_message_pk=10**9,
        )
        self.assertFalse(payload["ok"])
        self.assertIn("produced no new answer", payload["error"])


class ScriptWorkflowTests(WorkflowExecutionFixture):
    def test_find_map_report_end_to_end(self):
        self.write_find()
        self.write_create()
        self.write_definition(
            "demo/report",
            "task",
            """
type: script
inputs:
  results:
    type: list[path]
    description: created files
output:
  type: str
  description: report
""",
            'printf "count=%s\\n" "$(printf \'%s\\n\' "$TASK_INPUT_RESULTS" | wc -l | tr -d \' \')"',
        )
        self.write_definition(
            "demo/ingest",
            "workflow",
            """
type: workflow
outputs:
  summaries:
    type: list[path]
    description: created files
    from: "{{ steps.create.output }}"
  report:
    type: str
    description: report text
    from: "{{ steps.report.output }}"
""",
            """
```yaml
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
  - id: report
    task: demo/report
    inputs:
      results: "{{ steps.create.output }}"
```
""",
        )

        call = self.run_definition("demo/ingest")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)

        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["summaries"], ["created-a.md", "created-b.md"])
        self.assertEqual(result["outputs"]["report"], "count=2")
        self.assertEqual(result["failed_steps"], [])
        self.assertEqual(
            result["step_counts"],
            {"succeeded": 3, "failed": 0, "skipped": 0, "cancelled": 0},
        )

    def test_registration_resyncs_stale_time_limit(self):
        """A TDV minted under the old engine default (300/1800) is resynced
        to the definition's timeout (default 0) on re-register, because the
        version commit only hashes the definition files."""
        self.write_definition(
            "demo/timed",
            "task",
            """
type: script
output:
  type: str
  description: greeting
""",
            'printf "hi\\n"',
        )
        call = self.run_definition("demo/timed")
        tdv_pk = call.task_definition_version_id
        limit = TaskDefinitionVersion.objects.filter(pk=tdv_pk).values_list(
            "time_limit", flat=True
        ).first()
        self.assertEqual(limit, 0)

        # Simulate a version minted when the default was still 1800.
        TaskDefinitionVersion.objects.get(pk=tdv_pk).atomic_update(time_limit=1800)
        limit = TaskDefinitionVersion.objects.filter(pk=tdv_pk).values_list(
            "time_limit", flat=True
        ).first()
        self.assertEqual(limit, 1800)

        second = self.run_definition("demo/timed")
        self.assertEqual(second.task_definition_version_id, tdv_pk)
        limit = TaskDefinitionVersion.objects.filter(pk=tdv_pk).values_list(
            "time_limit", flat=True
        ).first()
        self.assertEqual(limit, 0)

    def test_map_items_share_one_instance_so_concurrency_applies(self):
        self.write_find()
        self.write_create()
        self.write_definition(
            "demo/sequential",
            "workflow",
            """
type: workflow
outputs:
  files:
    type: list[path]
    description: created files
    from: "{{ steps.create.output }}"
""",
            """
```yaml
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/create
    map: "{{ steps.find.output }}"
    as: raw_file
    concurrency: 1
    inputs:
      raw_file: "{{ raw_file }}"
```
""",
        )

        call = self.run_definition("demo/sequential")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)

        item_calls = AgentTaskCall.objects.filter(task_definition__name="demo/create")
        self.assertEqual(item_calls.count(), 2)
        # A map step's items must be calls on one shared TaskInstance; that is
        # what makes ``limit_per_instance_parallel_runs`` (= concurrency) bind.
        self.assertEqual(
            item_calls.values("task_instance_id").distinct().count(), 1
        )
        self.assertEqual(
            set(item_calls.values_list("limit_per_instance_parallel_runs", flat=True)),
            {1},
        )

    def test_map_items_resolve_non_source_step_references(self):
        """Map inputs may reference ``steps.*`` outputs other than the map
        source itself (e.g. a ``since`` stamp from the build step).  Those
        resolve from the wrapper's refs, not from the per-item element —
        regression: items were rendered with empty refs, so every such
        reference arrived as None."""
        self.write_definition(
            "demo/build_files",
            "task",
            """
type: script
outputs:
  files:
    type: list[path]
    description: files to process
  since:
    type: str
    description: provenance stamp
""",
            'printf \'{"files": ["a.md", "b.md"], "since": "abc123"}\\n\'',
        )
        self.write_definition(
            "demo/use_file",
            "task",
            """
type: script
inputs:
  f:
    type: path
    description: the file
  since:
    type: str
    description: provenance stamp
output:
  type: str
  description: report
""",
            'printf \'used-%s-%s\\n\' "$TASK_INPUT_F" "$TASK_INPUT_SINCE"',
        )
        self.write_definition(
            "demo/map_refs",
            "workflow",
            """
type: workflow
outputs:
  results:
    type: list[str]
    description: per-file reports
    from: "{{ steps.use.output }}"
""",
            """
```yaml
steps:
  - id: build
    task: demo/build_files
  - id: use
    task: demo/use_file
    map: "{{ steps.build.outputs.files }}"
    as: f
    inputs:
      f: "{{ f }}"
      since: "{{ steps.build.outputs.since }}"
```
""",
        )

        call = self.run_definition("demo/map_refs")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)

        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            result["outputs"]["results"],
            ["used-a.md-abc123", "used-b.md-abc123"],
        )

    def test_when_false_skips_step_and_dependents(self):
        self.write_find()
        self.write_create()
        self.write_definition(
            "demo/maybe",
            "task",
            """
type: script
output:
  type: str
  description: text
""",
            "printf 'ran\\n'",
        )
        self.write_definition(
            "demo/dependent",
            "task",
            """
type: script
inputs:
  text:
    type: str
    description: text
output:
  type: str
  description: text
""",
            'printf "%s!" "$TASK_INPUT_TEXT"',
        )
        self.write_definition(
            "demo/gated",
            "workflow",
            """
type: workflow
inputs:
  limit:
    type: int
    description: limit
    default: 1
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.dependent.output }}"
""",
            """
```yaml
steps:
  - id: maybe
    task: demo/maybe
    when: "{{ inputs.limit > 5 }}"
  - id: dependent
    task: demo/dependent
    inputs:
      text: "{{ steps.maybe.output }}"
```
""",
        )

        call = self.run_definition("demo/gated", limit=1)
        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(result["outputs"]["text"])
        self.assertEqual(result["step_counts"]["skipped"], 2)
        self.assertEqual(result["failed_steps"], [])

        maybe = AgentTaskCall.objects.filter(
            session=self.session_model,
            task_definition__name="workflow_step",
        ).order_by("pk")
        skipped = [
            c for c in maybe
            if c.status_detail == TaskCallStatusDetail.ENDED_SKIPPED
        ]
        self.assertEqual(len(skipped), 2)

    def test_when_uses_python_truthiness(self):
        self.write_definition(
            "demo/maybe",
            "task",
            """
type: script
output:
  type: str
  description: text
""",
            "printf 'ran\\n'",
        )
        self.write_definition(
            "demo/conditional",
            "workflow",
            """
type: workflow
inputs:
  note:
    type: str
    description: optional note
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.maybe.output }}"
""",
            """
```yaml
steps:
  - id: maybe
    task: demo/maybe
    when: "{{ inputs.note }}"
```
""",
        )

        skipped = self.run_definition("demo/conditional", note="")
        skipped_result = self.result_of(skipped)
        self.assertTrue(skipped_result["ok"], skipped_result)
        self.assertIsNone(skipped_result["outputs"]["text"])
        self.assertEqual(skipped_result["step_counts"]["skipped"], 1)

        ran = self.run_definition("demo/conditional", note="x")
        ran_result = self.result_of(ran)
        self.assertTrue(ran_result["ok"], ran_result)
        self.assertEqual(ran_result["outputs"]["text"], "ran")
        self.assertEqual(ran_result["step_counts"]["succeeded"], 1)

    def test_on_error_continue_keeps_run_green(self):
        self.write_definition(
            "demo/boom",
            "task",
            """
type: script
output:
  type: str
  description: text
""",
            "echo 'kaboom' >&2\nexit 3",
        )
        self.write_definition(
            "demo/other",
            "task",
            """
type: script
output:
  type: str
  description: text
""",
            "printf 'fine\\n'",
        )
        self.write_definition(
            "demo/tolerant",
            "workflow",
            """
type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.other.output }}"
""",
            """
```yaml
steps:
  - id: boom
    task: demo/boom
    on_error: continue
  - id: other
    task: demo/other
```
""",
        )

        call = self.run_definition("demo/tolerant")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)
        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["failed_steps"], ["boom"])
        self.assertEqual(result["outputs"]["text"], "fine")

    def test_failed_step_fails_run(self):
        self.write_definition(
            "demo/boom",
            "task",
            """
type: script
output:
  type: str
  description: text
""",
            "exit 1",
        )
        self.write_definition(
            "demo/strict",
            "workflow",
            """
type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.boom.output }}"
""",
            """
```yaml
steps:
  - id: boom
    task: demo/boom
```
""",
        )
        call = self.run_definition("demo/strict")
        result = self.result_of(call)
        self.assertFalse(result["ok"], result)
        self.assertIn("boom", result["failed_steps"])
        self.assertIsNone(result["outputs"]["text"])

    def test_empty_map_is_success_with_empty_list(self):
        self.write_definition(
            "demo/find_none",
            "task",
            """
type: script
output:
  type: list[path]
  description: files
""",
            'printf \'[]\\n\'',
        )
        self.write_create()
        self.write_definition(
            "demo/empty_map",
            "workflow",
            """
type: workflow
outputs:
  summaries:
    type: list[path]
    description: created files
    from: "{{ steps.create.output }}"
""",
            """
```yaml
steps:
  - id: find
    task: demo/find_none
  - id: create
    task: demo/create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
```
""",
        )
        call = self.run_definition("demo/empty_map")
        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["summaries"], [])
        self.assertEqual(
            AgentTaskCall.objects.filter(
                session=self.session_model, task_definition__name="demo/create"
            ).count(),
            0,
        )

    def test_one_failed_map_item_fails_the_step(self):
        self.write_find()
        self.write_definition(
            "demo/picky",
            "task",
            """
type: script
inputs:
  raw_file:
    type: path
    description: raw file
output:
  type: path
  description: created file
""",
            'if [ "$TASK_INPUT_RAW_FILE" = "b.md" ]; then echo nope >&2; exit 4; fi\nprintf \'ok-%s\\n\' "$TASK_INPUT_RAW_FILE"',
        )
        self.write_definition(
            "demo/picky_wf",
            "workflow",
            """
type: workflow
outputs:
  summaries:
    type: list[path]
    description: created files
    from: "{{ steps.create.output }}"
""",
            """
```yaml
steps:
  - id: find
    task: demo/find
  - id: create
    task: demo/picky
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
```
""",
        )
        call = self.run_definition("demo/picky_wf")
        result = self.result_of(call)
        self.assertFalse(result["ok"], result)
        self.assertIsNone(result["outputs"]["summaries"])
        self.assertEqual(result["failed_steps"], ["create"])
        self.assertEqual(result["step_counts"]["failed"], 1)

    def test_task_definition_can_be_invoked_directly(self):
        self.write_find()
        call = self.run_definition("demo/find")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)
        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["result"], ["a.md", "b.md"])

    def test_missing_and_unknown_inputs_are_rejected(self):
        self.write_create()
        with self.assertRaises(Exception):
            self.run_definition("demo/create")
        with self.assertRaises(Exception):
            self.run_definition("demo/create", raw_file="a.md", nope=1)

    def _write_simple_workflow(self, find_id="demo/find", workflow_id="demo/simple"):
        self.write_definition(
            workflow_id,
            "workflow",
            """
type: workflow
outputs:
  files:
    type: list[path]
    description: files
    from: "{{ steps.find.output }}"
""",
            f"""
```yaml
steps:
  - id: find
    task: {find_id}
```
""",
        )

    def test_reinvocation_after_success_runs_fresh(self):
        """A second explicit invocation in the same session re-executes.

        Regression: ``invoke_task`` used to hand back the ended-success
        call for identical arguments, so "run it again" in a chat
        returned the previous run's result without running anything.
        """
        self.write_definition(
            "demo/count",
            "task",
            """
type: script
output:
  type: list[path]
  description: files
""",
            'printf \'x\\n\' >> "$WORKSPACE_ROOT/count.txt"\n'
            'printf \'["a.md", "b.md"]\\n\'',
        )
        self._write_simple_workflow(find_id="demo/count", workflow_id="demo/counted")
        first = self.run_definition("demo/counted")
        second = self.run_definition("demo/counted")
        self.assertNotEqual(first.pk, second.pk)
        for call in (first, second):
            result = self.result_of(call)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["outputs"]["files"], ["a.md", "b.md"])

        # The script body really ran twice, with a fresh step tree.
        count_file = Path(self._tmp / "vault" / "count.txt")
        self.assertEqual(count_file.read_text(encoding="utf-8").splitlines(), ["x", "x"])
        self.assertEqual(
            AgentTaskCall.objects.filter(
                session=self.session_model, task_definition__name="workflow_step"
            ).count(),
            2,
        )

    def test_active_call_is_reused_on_double_dispatch(self):
        """Re-invoking while the previous call is still active is idempotent."""
        self.write_find()
        self._write_simple_workflow()

        def _noop(func, *args, **kwargs):
            return None

        with mock.patch("server.tasks.task_dispatcher.celery_delay", _noop), mock.patch(
            "server.models.tasks.agent_task_run.celery_delay", _noop
        ):
            first = dispatch.invoke_task(
                "demo/simple", session=self.session, workspace_root=self._tmp / "vault"
            )
            second = dispatch.invoke_task(
                "demo/simple", session=self.session, workspace_root=self._tmp / "vault"
            )
        self.assertEqual(first.pk, second.pk)
        first.refresh_from_db()
        self.assertNotEqual(first.status, TaskCallStatus.ENDED)

    def test_editing_a_definition_mints_a_new_version(self):
        self.write_find()
        self.write_definition(
            "demo/versioned",
            "workflow",
            """
type: workflow
outputs:
  files:
    type: list[path]
    description: files
    from: "{{ steps.find.output }}"
""",
            """
```yaml
steps:
  - id: find
    task: demo/find
```
""",
        )
        first = self.run_definition("demo/versioned")
        tdv_pk = first.task_definition_version_id

        definition_file = (
            Path(self.workspace.agentone_dir) / "workflows" / "demo" / "versioned" / "workflow.md"
        )
        definition_file.write_text(
            definition_file.read_text(encoding="utf-8").replace(
                "description: files", "description: files changed"
            ),
            encoding="utf-8",
        )
        second = self.run_definition("demo/versioned")
        self.assertNotEqual(first.task_definition_version_id, second.task_definition_version_id)
        self.assertEqual(
            TaskDefinitionVersion.objects.get(pk=tdv_pk).task_definition.name,
            "demo/versioned",
        )

    def test_definition_id_is_stored_with_domain(self):
        self.write_find()
        self.write_definition(
            "demo/ids",
            "workflow",
            """
type: workflow
""",
            """
```yaml
steps:
  - id: find
    task: demo/find
```
""",
        )
        self.run_definition("demo/ids")
        definition = TaskDefinition.objects.get(
            name="demo/ids", parent_workspace=self.workspace
        )
        self.assertEqual(definition.group_name, "demo")

    def test_custom_workflow_dir_definition_runs(self):
        # A workspace ``workflow_dir`` override puts definitions outside the
        # manifest tree (``<workspace>/workflows`` instead of
        # ``<workspace>/.agentone/workflows``), so no install-repo tree SHA
        # exists and RuntimeFolder must fall back to the on-disk source
        # folder under ``workflows_dir() / <full definition id>``.
        WorkspaceModel.objects.filter(pk=self.workspace.pk).update(workflow_dir="workflows")
        self.workspace.refresh_from_db()
        folder = Path(self.workspace.path) / "workflows" / "demo" / "custom"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "task.md").write_text(
            "---\n"
            "type: script\n"
            "output:\n"
            "  type: str\n"
            "  description: text\n"
            "---\n"
            "printf 'custom-ok\\n'\n"
        )
        call = self.run_definition("demo/custom")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)
        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["result"], "custom-ok")

    def test_nested_workflow_with_relative_step_target_runs(self):
        # demo/outer -> demo/inner (nested workflow step) -> sibling task
        # referenced by bare name.  Regression: pinning used to cover only
        # the top workflow's steps, so the nested run failed validation
        # with "step ... cannot resolve ...".
        self.write_definition(
            "demo/inner/find",
            "task",
            """
type: script
output:
  type: str
  description: text
""",
            "printf 'hello\\n'",
        )
        self.write_definition(
            "demo/inner",
            "workflow",
            """
type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.findstage.output }}"
""",
            """
```yaml
steps:
  - id: findstage
    task: find
```
""",
        )
        self.write_definition(
            "demo/outer",
            "workflow",
            """
type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.inner.output }}"
""",
            """
```yaml
steps:
  - id: inner
    workflow: demo/inner
```
""",
        )
        call = self.run_definition("demo/outer")
        call.refresh_from_db()
        self.assertEqual(call.status_detail, TaskCallStatusDetail.ENDED_SUCCESS)
        result = self.result_of(call)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["text"], "hello")


class GateWorkflowTests(WorkflowExecutionFixture):
    def test_gate_halts_and_answer_resumes(self):
        self.write_definition(
            "demo/record",
            "task",
            """
type: script
inputs:
  decision:
    type: str
    description: decision
output:
  type: str
  description: decision
""",
            'printf "%s\\n" "$TASK_INPUT_DECISION"',
        )
        self.write_definition(
            "demo/review",
            "workflow",
            """
type: workflow
outputs:
  decision:
    type: str
    description: decision
    from: "{{ steps.acted.output }}"
""",
            """
```yaml
steps:
  - id: approve
    gate:
      title: "Approve the receipt"
      instructions: "Check amount and partner."
      actions:
        - id: approve
          label: "Approve"
          description: "Books it."
        - id: reject
          label: "Reject"
          description: "Returns it."
  - id: acted
    task: demo/record
    needs: [approve]
    when: "{{ steps.approve.outputs.decision == 'approve' }}"
    inputs:
      decision: "{{ steps.approve.outputs.decision }}"
```
""",
        )

        with mock.patch("server.tasks.task_dispatcher.celery_delay", _sync_celery), mock.patch(
            "server.models.tasks.agent_task_run.celery_delay", _sync_celery
        ):
            root = dispatch.invoke_task(
                "demo/review",
                session=self.session,
                workspace_root=self._tmp / "vault",
            )
            halted = AgentTaskCall.objects.filter(
                session=self.session_model,
                task_definition__name="workflow_gate",
            ).get()
            self.assertEqual(halted.status_detail, TaskCallStatusDetail.HALTED_APPROVAL)

            questions = halted.carguments_json["questions"]
            ok, reason = CallScheduler.answer_question_call(
                halted.pk, {questions[0]["question"]: "Approve"}
            )
            self.assertTrue(ok, reason)

        result = self.result_of(root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["decision"], "approve")


class TemplateBodyDispatchTests(WorkflowExecutionFixture):
    """Prompt/agent bodies dispatch as TEMPLATE parts, not rendered text."""

    BODY = "Hi {{ name }} flag={{ flag }} files={{ files }} none={{ nothing }}{% for f in files %} {{ f }}{% endfor %}"
    VALUES = {"name": "Ada", "flag": True, "files": ["a.md"], "nothing": None}
    RENDERED = 'Hi Ada flag=true files=["a.md"] none= a.md'

    def _load_task(self, definition_id, kind_frontmatter, body):
        folder = self.write_definition(definition_id, "task", kind_frontmatter, body)
        definition = load_definition(folder)
        definition.id = definition_id
        return definition

    def test_prompt_dispatch_passes_raw_body_and_template_data(self):
        task = self._load_task("demo/greet", "type: prompt", self.BODY)
        with mock.patch.object(adapters.registry, "internal_task_version", return_value=object()), \
                mock.patch.object(adapters.dispatch, "dispatch_pinned", return_value="body-call") as pinned:
            result = adapters.dispatch_prompt(
                self.session, task, dict(self.VALUES), run_owner=42
            )
        self.assertEqual(result, "body-call")
        inputs = pinned.call_args.kwargs["inputs"]
        # Background wait budget: provider cooldowns park the prompt call
        # instead of failing it into the workflow retry delay.
        self.assertEqual(inputs["wait_seconds"], 120)
        message = inputs["messages"][0]
        # Raw body + data, not a rendered string: downstream GenericContent
        # storage dedups both across executions.
        self.assertEqual(message["content"], self.BODY)
        self.assertEqual(message["template_data"], self.VALUES)
        self.assertEqual(
            render_template_string(message["content"], message["template_data"]),
            self.RENDERED,
        )
        self.assertEqual(
            workflow_render_body(self.BODY, self.VALUES), self.RENDERED
        )

    def test_prompt_dispatch_missing_variable_fails_before_dispatch(self):
        task = self._load_task("demo/greet", "type: prompt", self.BODY)
        with mock.patch.object(adapters.registry, "internal_task_version", return_value=object()), \
                mock.patch.object(adapters.dispatch, "dispatch_pinned") as pinned:
            with self.assertRaises(WorkflowValidationError):
                adapters.dispatch_prompt(self.session, task, {"name": "Ada"})
        pinned.assert_not_called()

    def test_agent_dispatch_sends_template_part(self):
        from types import SimpleNamespace

        task = self._load_task("demo/doer", "type: agent", self.BODY)
        sent = {}

        class FakeChild:
            model = SimpleNamespace(pk=999)

            def add_user_message(self, spec):
                sent["spec"] = spec
                return "child-call"

        fake_session = SimpleNamespace(
            agent=SimpleNamespace(name="wf-agent"),
            workspace=self.workspace,
            spawn_subagent=lambda *args, **kwargs: FakeChild(),
        )
        info = adapters.dispatch_agent(
            fake_session,
            task,
            {**self.VALUES, "raw_path": Path("/tmp/a.md")},
            folder=Path("/tmp/taskdir"),
            workspace_root=Path("/tmp/ws"),
            workflow_id="demo/wf",
        )
        self.assertEqual(info, {"call": "child-call", "child_session_pk": 999})
        part = sent["spec"][2]
        self.assertEqual(part["content"], self.BODY)
        self.assertEqual(part["content_type"], "template")
        self.assertEqual(part["template_data"]["name"], "Ada")
        self.assertEqual(part["template_data"]["task_dir"], "/tmp/taskdir")
        # Non-JSON-safe values are normalised for GenericContent storage.
        self.assertEqual(part["template_data"]["raw_path"], "/tmp/a.md")
        messages = normalize_messages(sent["spec"])
        normalized = messages[0]["parts"][2]
        self.assertEqual(normalized["content_type"], "template")
        self.assertEqual(
            render_template_string(normalized["content"], normalized["template_data"]),
            self.RENDERED,
        )

    def _capture_agent_spawn(self, definition_id, frontmatter, settings_values):
        from types import SimpleNamespace

        task = self._load_task(definition_id, frontmatter, self.BODY)
        captured = {}

        class FakeChild:
            model = SimpleNamespace(pk=999)

            def add_user_message(self, spec):
                return "child-call"

        def spawn(*args, **kwargs):
            captured.update(kwargs)
            return FakeChild()

        fake_session = SimpleNamespace(
            agent=SimpleNamespace(name="wf-agent"),
            workspace=self.workspace,
            _get_session_setting=lambda name: settings_values.get(name),
            spawn_subagent=spawn,
        )
        adapters.dispatch_agent(
            fake_session,
            task,
            dict(self.VALUES),
            folder=Path("/tmp/taskdir"),
            workspace_root=Path("/tmp/ws"),
            workflow_id="demo/wf",
        )
        return captured["settings"]

    def test_agent_dispatch_inherits_session_model_and_routing(self):
        from server.models.providers.ai_model import AiModel
        from server.models.providers.ai_model_offering import AiModelOffering
        from server.models.providers.api_provider import ApiProvider

        provider = ApiProvider.objects.create(name="wf-provider", slug="wf-provider")
        model = AiModel.objects.create(name="wf-model")
        offering = AiModelOffering.objects.create(
            api_provider=provider, model=model, name="wf-model", provider_model_id="wf-model"
        )
        settings = self._capture_agent_spawn(
            "demo/doer",
            """
type: agent
max_steps: 3
tools: []
""",
            {
                "aimodel": offering,
                "route_pin": "model",
                "route_failover": "providers",
                "route_target": "auto:balanced",
                "route_wait_seconds": 7,
                "route_constraints": {"min_tier": 2},
                "local_only": False,
                "reasoning_effort": "high",
                "precision": 0.2,
            },
        )
        # The step's agent runs on the run session's model and routing policy.
        self.assertEqual(settings.aimodel_id, offering.pk)
        self.assertEqual(settings.route_pin, "model")
        self.assertEqual(settings.route_failover, "providers")
        self.assertEqual(settings.route_target, "auto:balanced")
        self.assertEqual(settings.route_wait_seconds, 7)
        self.assertEqual(settings.route_constraints, {"min_tier": 2})
        self.assertIs(settings.local_only, False)
        self.assertEqual(settings.reasoning_effort, "high")
        self.assertEqual(settings.precision, 0.2)
        # Task-level limits/tools apply on top of the inherited model settings.
        self.assertEqual(settings.max_turns, 3)
        self.assertEqual(settings.toolNames, [])

    def test_agent_dispatch_without_inheritable_settings_stays_blank(self):
        settings = self._capture_agent_spawn(
            "demo/plain-doer", "type: agent", {}
        )
        self.assertIsNone(settings)


class TemplatePartRenderTests(WorkflowExecutionFixture):
    """TEMPLATE parts render with workflow semantics in both render paths."""

    def test_message_and_query_parts_render_workflow_style(self):
        from server.models.enums.message_enums import MessageContentType
        from server.models.queries.query import QueryStatus

        body = "flag={{ flag }} files={{ files }} none={{ nothing }}"
        data = {"flag": True, "files": ["a.md"], "nothing": None}
        expected = 'flag=true files=["a.md"] none='

        message = self.session._persist_message(  # pylint: disable=protected-access
            role="user",
            parts=[{
                "type": "message",
                "content_type": MessageContentType.TEMPLATE,
                "content": body,
                "template_data": data,
            }],
        )
        part = message.parts.first()
        self.assertEqual(part.to_string(), expected)

        from server.models.queries.query import Query

        query = Query.objects.create(
            session=self.session_model,
            session_version=self.session_model.latest_session_version,
            status=QueryStatus.WAITING,
        )
        query_message = query.add_message(
            role="user",
            content_type=MessageContentType.TEMPLATE,
            content=body,
            template_data=data,
        )
        query_part = query_message.query_message_parts.first()
        self.assertEqual(query_part.to_content_blocks()[0]["text"], expected)
