from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

from server.models.enums.message_enums import MessageType
from server.models.enums.task_enums import TaskCallStatus
from server.models.message import Message
from server.models.tasks.agent_task_call import AgentTaskCall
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
        self.assertEqual(
            AgentTaskCall.objects.get(pk=run_id).session_id, self.session.model.pk
        )
        notice = AgentTaskCall.objects.get(pk=payload["notification_call_id"])
        self.assertEqual(notice.status, TaskCallStatus.ENDED, notice.status_detail)
        self.assertEqual(notice.taskcall_result_run.result_json["delivery"], "turn")
        notice_message = (
            Message.objects.filter(
                session_id=self.session.model.pk,
                message_type=MessageType.SYSTEM_NOTICE,
            )
            .order_by("-pk")
            .first()
        )
        self.assertIsNotNone(notice_message)
        self.assertIn(
            "has finished",
            "".join(part.to_string() for part in notice_message.parts.all()),
        )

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
        gate_notice_id = payload["notification_call_id"]

        ok, payload = self.call("start", source="demo/review_then_record")
        self.assertFalse(ok)
        self.assertIn("already active", payload["error"])

        ok, payload = self.call("result", source="demo/review_then_record")
        self.assertFalse(ok)
        self.assertIn("active", payload["error"])

        ok, payload = self.call("stop", source="demo/review_then_record", run_id=gate_run)
        self.assertTrue(ok, payload)
        self.assertEqual(payload["stopped"][0]["run_id"], gate_run)
        gate_notice = AgentTaskCall.objects.get(pk=gate_notice_id)
        self.assertEqual(
            gate_notice.status, TaskCallStatus.ENDED, gate_notice.status_detail
        )
        self.assertEqual(gate_notice.taskcall_result_run.result_json["status"], "stopped")

    def test_error_extraction_helpers(self):
        from runtime.workflows.inspect import _error_in, _reference_pks

        value = {"result": {"_type": "AgentTaskCall", "pk": 7}, "exception": "boom"}
        self.assertEqual(_error_in(value), "boom")
        self.assertEqual(_reference_pks(value), [7])
        self.assertIsNone(_error_in({"ok": False, "error": None}))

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
