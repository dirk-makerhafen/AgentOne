"""Run controls for the Flows UI: start, pause, resume, stop, re-run, gates.

Definitions live in the AgentOne home scope (the scope runs use), and Celery
dispatch is synchronous, as in ``test_workflows_execution``.
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest import mock

from server.models.enums.session_enums import SessionType
from server.models.enums.task_enums import TaskCallStatusDetail
from server.models.tasks.agent_task_call import AgentTaskCall
from server.tests.test_workflows_execution import WorkflowExecutionFixture, _sync_celery
from runtime.observable_queries.flows import FlowObservables
from runtime.workflows import inspect as flow_inspect
from runtime.workflows import runs
from server.models.agents.agent import AgentModel


class HomeDefinitionFixture(WorkflowExecutionFixture):
    """Definitions in the AgentOne home scope, where Flows runs resolve them."""

    def write_definition(self, definition_id, kind, frontmatter, body=""):
        folder = Path(os.environ["AGENTONE_HOME"]) / "workflows" / definition_id
        folder.mkdir(parents=True, exist_ok=True)
        name = "task.md" if kind == "task" else "workflow.md"
        (folder / name).write_text(f"---\n{frontmatter.strip()}\n---\n{body}\n", encoding="utf-8")
        return folder

    def setUp(self):
        super().setUp()
        AgentModel.objects.filter(pk=self.agent.pk).update(latest_agent_version=self.agent_version)

    def start(self, definition_id, **inputs):
        with mock.patch("server.tasks.task_dispatcher.celery_delay", _sync_celery), mock.patch(
            "server.models.tasks.agent_task_run.celery_delay", _sync_celery
        ):
            return runs.start_run(definition_id, inputs)

    def under_dispatch(self, func, *args, **kwargs):
        with mock.patch("server.tasks.task_dispatcher.celery_delay", _sync_celery), mock.patch(
            "server.models.tasks.agent_task_run.celery_delay", _sync_celery
        ):
            return func(*args, **kwargs)

    def define_record(self):
        self.write_definition(
            "demo/record",
            "task",
            "type: script\noutput:\n  type: str\n  description: text",
            "printf 'recorded\\n'",
        )

    def define_review_then_record(self):
        self.define_record()
        self.write_definition(
            "demo/review_then_record",
            "workflow",
            """type: workflow
outputs:
  text:
    type: str
    description: text
    from: "{{ steps.record.output }}"
""",
            """```yaml
steps:
  - id: review
    gate:
      title: Review
      instructions: Decide how to continue.
      actions:
        - id: approve
          label: Approve
        - id: reject
          label: Reject
  - id: record
    task: demo/record
    needs: [review]
```
""",
        )

    def gate_call(self, root):
        return AgentTaskCall.objects.get(
            session=root.session, task_definition__name="workflow_gate"
        )



class RunControlTests(HomeDefinitionFixture):
    """Pause, resume, stop, re-run and gate answers on real runs."""

    def test_run_lives_in_its_own_workflow_session(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        self.assertEqual(root.session.session_type, SessionType.WORKFLOW_RUN)
        other = self.start("demo/review_then_record")
        self.assertNotEqual(root.session_id, other.session_id)

    def test_pause_holds_downstream_steps_until_resume(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        gate = self.gate_call(root)
        self.assertEqual(gate.status_detail, TaskCallStatusDetail.HALTED_APPROVAL)

        runs.pause_run(root)
        ok, reason = runs.answer_gate(gate.pk, label="Approve")
        self.assertTrue(ok, reason)

        view = flow_inspect.load_run(root.pk)
        self.assertTrue(view.paused)
        self.assertEqual(view.status, "paused")
        steps = {step.id: step for step in view.steps}
        self.assertEqual(steps["record"].status, "pending")
        self.assertFalse(
            AgentTaskCall.objects.filter(
                session=root.session, task_definition__name="demo/record"
            ).exists()
        )
        root.refresh_from_db()
        self.assertFalse(root.status_detail.startswith("ENDED"))

        self.under_dispatch(runs.resume_run, root)

        root.refresh_from_db()
        result = self.result_of(root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["text"], "recorded")
        view = flow_inspect.load_run(root.pk)
        self.assertFalse(view.paused)
        self.assertEqual(view.status, "done")

    def test_stop_cancels_the_run(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        gate = self.gate_call(root)

        stopped = runs.stop_run(root)
        self.assertGreaterEqual(stopped, 1)

        root.refresh_from_db()
        gate.refresh_from_db()
        self.assertTrue(root.status_detail.startswith("ENDED"))
        self.assertTrue(gate.status_detail.startswith("ENDED"))
        self.assertEqual(flow_inspect.load_run(root.pk).status, "stopped")

    def test_rerun_starts_a_new_run_with_the_same_inputs(self):
        self.write_definition(
            "demo/echo",
            "task",
            "type: script\ninputs:\n  word:\n    type: str\n    description: word\noutput:\n  type: str\n  description: text",
            "printf '%s\\n' \"$TASK_INPUT_WORD\"",
        )
        first = self.start("demo/echo", word="hello")
        first.refresh_from_db()
        self.assertEqual(flow_inspect.load_run(first.pk).inputs, {"word": "hello"})

        second = self.under_dispatch(runs.rerun, first)
        self.assertNotEqual(first.pk, second.pk)
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertEqual(flow_inspect.load_run(second.pk).inputs, {"word": "hello"})
        second.refresh_from_db()
        self.assertEqual(self.result_of(second)["outputs"]["result"], "hello")

    def test_load_run_reports_map_items_and_progress(self):
        self.write_definition(
            "demo/find",
            "task",
            "type: script\noutput:\n  type: list[path]\n  description: files",
            "printf '[\"a.md\", \"b.md\"]\\n'",
        )
        self.write_definition(
            "demo/make",
            "task",
            "type: script\ninputs:\n  raw:\n    type: path\n    description: raw\noutput:\n  type: str\n  description: made",
            "printf 'made-%s\\n' \"$TASK_INPUT_RAW\"",
        )
        self.write_definition(
            "demo/pipeline",
            "workflow",
            """type: workflow
outputs:
  made:
    type: list[str]
    description: made
    from: "{{ steps.make.output }}"
""",
            """```yaml
steps:
  - id: find
    task: demo/find
  - id: make
    task: demo/make
    map: "{{ steps.find.output }}"
    as: raw
    inputs:
      raw: "{{ raw }}"
```
""",
        )
        root = self.start("demo/pipeline")
        view = flow_inspect.load_run(root.pk)

        self.assertEqual(view.status, "done")
        self.assertEqual((view.done, view.total), (2, 2))
        self.assertEqual(view.layers, [["find"], ["make"]])
        make = {step.id: step for step in view.steps}["make"]
        self.assertTrue(make.is_map)
        self.assertEqual([item.status for item in make.items], ["done", "done"])
        self.assertEqual(view.result["outputs"]["made"], ["made-a.md", "made-b.md"])

    def test_gate_answer_by_label_finishes_the_run(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        ok, reason = self.under_dispatch(runs.answer_gate, self.gate_call(root).pk, label="Approve")
        self.assertTrue(ok, reason)
        root.refresh_from_db()
        self.assertEqual(flow_inspect.load_run(root.pk).status, "done")

    def test_gate_answer_rejects_empty_and_non_gate_calls(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        ok, _ = runs.answer_gate(self.gate_call(root).pk, label="", text="  ")
        self.assertFalse(ok)
        ok, _ = runs.answer_gate(root.pk, label="Approve")
        self.assertFalse(ok)

    def test_observable_run_list_contains_only_workflow_roots(self):
        self.define_review_then_record()
        root = self.start("demo/review_then_record")
        rows = FlowObservables().runs().rows
        pks = [call.pk for call in rows]
        self.assertIn(root.pk, pks)
        self.assertTrue(all(call.parent_taskrun_id is None for call in rows))
        self.assertIn("AgentTaskCall", FlowObservables().runs().keys)
