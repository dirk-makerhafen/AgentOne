from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

from server.tests.test_workflows_execution import _sync_celery
from server.tests.test_workflows_runs import HomeDefinitionFixture

_TOOL = Path(__file__).resolve().parents[2] / ".agentone" / "scripts" / "workflows" / "workflow.py"
_spec = importlib.util.spec_from_file_location("workflow_tool", _TOOL)
workflow_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow_tool)


class WorkflowToolTests(HomeDefinitionFixture):
    def call(self, *args, **kwargs):
        with mock.patch("server.tasks.task_dispatcher.celery_delay", _sync_celery), mock.patch(
            "server.models.tasks.agent_task_run.celery_delay", _sync_celery
        ):
            return workflow_tool.workflow(self.session, *args, **kwargs)

    def test_list_validate_start_result_and_stop(self):
        self.define_record()
        ok, payload = self.call("list")
        self.assertTrue(ok, payload)
        ids = {row["id"] for row in payload["definitions"]}
        self.assertIn("demo/record", ids)

        ok, payload = self.call("list", source="demo")
        self.assertTrue(ok, payload)
        self.assertIn("demo/record", {row["id"] for row in payload["definitions"]})

        ok, payload = self.call("validate", source="demo/record")
        self.assertTrue(ok, payload)
        self.assertTrue(payload["ok"], payload)

        ok, payload = self.call("start", source="demo/record")
        self.assertTrue(ok, payload)
        run_id = payload["run_id"]

        ok, payload = self.call("show", source="demo/record", run_id=run_id)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["run_id"], run_id)

        ok, payload = self.call("result", source="demo/record")
        self.assertTrue(ok, payload)
        self.assertTrue(payload["ok"], payload)

        self.define_review_then_record()
        ok, payload = self.call("start", source="demo/review_then_record")
        self.assertTrue(ok, payload)
        gate_run = payload["run_id"]

        ok, payload = self.call("start", source="demo/review_then_record")
        self.assertFalse(ok)
        self.assertIn("already active", payload["error"])

        ok, payload = self.call("result", source="demo/review_then_record")
        self.assertFalse(ok)
        self.assertIn("active", payload["error"])

        ok, payload = self.call("stop", source="demo/review_then_record", run_id=gate_run)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["stopped"][0]["run_id"], gate_run)

    def test_workflow_root_roundtrip(self):
        ok, payload = self.call("get_workflow_root")
        self.assertTrue(ok, payload)
        self.assertEqual(payload["workflow_root"], "")

        ok, payload = self.call(
            "set_workflow_root", directory="$WORKSPACE_ROOT/workflow"
        )
        self.assertTrue(ok, payload)
        self.assertEqual(payload["workflow_root"], "$WORKSPACE_ROOT/workflow")

        ok, payload = self.call("get_workflow_root")
        self.assertTrue(ok, payload)
        self.assertEqual(payload["workflow_root"], "$WORKSPACE_ROOT/workflow")
        self.assertTrue(payload["resolved"].endswith("/workflow"))

        ok, payload = self.call("set_workflow_root", directory="")
        self.assertTrue(ok, payload)
        self.assertEqual(payload["workflow_root"], "")
