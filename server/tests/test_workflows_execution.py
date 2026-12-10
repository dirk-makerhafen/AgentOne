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
from runtime.tasks.call_scheduler import CallScheduler
from runtime.workflows import dispatch, registry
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

    def test_reinvocation_reuses_the_existing_call(self):
        self.write_find()
        self.write_definition(
            "demo/simple",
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
        first = self.run_definition("demo/simple")
        second = self.run_definition("demo/simple")
        self.assertEqual(first.pk, second.pk)

        # The whole tree is reused, not recompiled.
        self.assertEqual(
            AgentTaskCall.objects.filter(
                session=self.session_model, task_definition__name="workflow_step"
            ).count(),
            1,
        )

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
