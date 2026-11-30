from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from runtime.session.session import Session
from runtime.subagent_delivery import (
    WAKE_CLAIMED,
    WAKE_LIVE,
    WAKE_NONE,
    WAKE_SCHEDULED,
    claim_delivery,
    claim_delivery_state,
    create_marker,
    deliver_result,
    get_delivery_marker,
    schedule_subagent_delivery,
)
from server.models.enums.message_enums import (
    MessageContentType,
    MessagePartType,
    MessageRole,
    MessageType,
)
from server.models.enums.task_enums import TaskCallStatus, TaskCallStatusDetail
from server.models.message import Message
from server.models.tasks.agent_task_call import AgentTaskCall
from server.tests.helpers import AgentMdTestMixin


REPO = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO / ".agentone" / "scripts" / "subagents"


def _load_script(name: str):
    spec = spec_from_file_location(f"test_{name}", SCRIPTS / f"{name}.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeTask:  # pylint: disable=too-few-public-methods
    def __init__(self, name):
        self.name = name
        self.calls = []

    def delay(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(pk=9001, session_id=kwargs.get("child_session_pk"), name=self.name)


class _FakePartQuery:  # pylint: disable=too-few-public-methods
    """Minimal QuerySet stand-in for MessagePart lookups in result resolution."""

    def __init__(self, parts):
        self.parts = list(parts)

    def filter(self, *, type=None):  # pylint: disable=redefined-builtin
        return _FakePartQuery(
            [part for part in self.parts if type is None or part.type == type]
        )

    def order_by(self, *_args):
        return self.parts


class _FakeCallQuery:  # pylint: disable=too-few-public-methods
    """Minimal QuerySet stand-in for parked-wake lookup."""

    def __init__(self, calls):
        self.calls = list(calls)

    @staticmethod
    def _matches(call, kwargs):
        return all(getattr(call, key, None) == value for key, value in kwargs.items())

    def filter(self, **kwargs):
        return _FakeCallQuery(
            [call for call in self.calls if self._matches(call, kwargs)]
        )

    def exclude(self, **kwargs):
        return _FakeCallQuery(
            [call for call in self.calls if not self._matches(call, kwargs)]
        )

    def exists(self):
        return bool(self.calls)

    def __iter__(self):
        return iter(self.calls)

    def first(self):
        return self.calls[0] if self.calls else None


class SubagentDeliveryTest(AgentMdTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.setup_global_tasks()
        cls.setup_install_repo()
        cls.agent, cls.av = cls.load_agent("base")

    @classmethod
    def tearDownClass(cls):
        cls.teardown_install_repo()
        super().tearDownClass()

    def setUp(self):
        self.parent_model = self.create_session(self.agent, self.av)
        self.child_model = self.create_session(self.agent, self.av)
        self.child_model.parent_session = self.parent_model
        self.child_model.save(update_fields=["parent_session"])
        self.parent = Session(session_model=self.parent_model)
        self.child = Session(session_model=self.child_model)
        self.delivery_id = 4242
        self.ingest = _load_script("ingest_subagent_result")

    def _result_message(self, text="the answer is 42"):
        msg = Message.objects.create(
            role=MessageRole.ASSISTANT,
            session=self.child_model,
            session_version=self.child_model.latest_session_version,
        )
        msg.add_part(
            type=MessagePartType.MESSAGE,
            content_type=MessageContentType.TEXT,
            content=text,
        )
        return msg

    def _final_result_message(self, content="authoritative answer"):
        """The persisted shape production creates for an authoritative result."""
        msg = Message.objects.create(
            role=MessageRole.ASSISTANT,
            session=self.child_model,
            session_version=self.child_model.latest_session_version,
        )
        msg.add_part(
            type=MessagePartType.MESSAGE,
            content_type=MessageContentType.TEXT,
            content="narration that must not win",
        )
        msg.add_part(
            type=MessagePartType.MESSAGE,
            content_type=MessageContentType.TEXT,
            content=content,
            template_data={"final_result": True},
        )
        return msg

    def _legacy_final_result_message(self, content="legacy authoritative answer"):
        """Older TOOLCALL-only shape, still accepted for compatibility."""
        return SimpleNamespace(
            parts=_FakePartQuery(
                [
                    SimpleNamespace(
                        type=MessagePartType.MESSAGE,
                        to_string=lambda: "narration that must not win",
                    ),
                    SimpleNamespace(
                        type=MessagePartType.TOOLCALL,
                        tool_call=SimpleNamespace(
                            task_definition=SimpleNamespace(name="final_result"),
                            carguments_json={"content": content},
                        ),
                    ),
                ]
            )
        )

    def _marker(self, start_turn=True, delivery_id=None):
        return create_marker(
            self.parent,
            self.delivery_id if delivery_id is None else delivery_id,
            self.child_model.pk,
            "did the thing",
            start_turn=start_turn,
            child_agent_name=self.agent.name,
        )

    def test_scheduled_delivery_admits_once_and_parks_one_turn(self):
        self._marker(start_turn=True)
        result = self._result_message()

        with patch.object(Session, "get_task", return_value=_FakeTask("process_turn")), patch.object(
            Session, "_park_call", return_value="parked"
        ) as park, patch.object(Session, "add_user_message") as add_user_message:
            returned = self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "did the thing",
                result,
                delivery_id=self.delivery_id,
                start_turn=True,
            )

        self.assertIs(returned, result)
        marker, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "delivered")
        self.assertEqual(data["result"], "the answer is 42")
        self.assertEqual(data["result_status"], "partial")
        self.assertEqual(Message.objects.filter(pk=marker.pk, hide_from_context=False).count(), 1)
        park.assert_called_once()
        self.assertEqual(park.call_args.args[1], {"message": marker})
        add_user_message.assert_not_called()

        # A second delivery (e.g. duplicate Celery run) is a no-op.
        with patch.object(Session, "_park_call") as park2:
            self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "did the thing",
                result,
                delivery_id=self.delivery_id,
                start_turn=True,
            )
        park2.assert_not_called()

    def test_final_result_is_authoritative(self):
        self._marker()
        with patch.object(Session, "get_task", return_value=None):
            self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "did the thing",
                self._final_result_message(),
                delivery_id=self.delivery_id,
                start_turn=False,
            )

        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["result"], "authoritative answer")
        self.assertEqual(data["result_status"], "completed")

    def test_legacy_final_result_toolcall_is_still_authoritative(self):
        self._marker()
        with patch.object(Session, "get_task", return_value=None):
            self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "did the thing",
                self._legacy_final_result_message(),
                delivery_id=self.delivery_id,
                start_turn=False,
            )

        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["result"], "legacy authoritative answer")
        self.assertEqual(data["result_status"], "completed")

    def test_legacy_ingest_without_delivery_id_does_not_create_marker(self):
        result = self._result_message("legacy result")

        with patch.object(Session, "add_user_message", return_value="legacy") as add:
            returned = self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "legacy task",
                result,
                start_turn=False,
            )

        self.assertEqual(returned, "legacy")
        add.assert_called_once()
        self.assertFalse(add.call_args.kwargs["execute_turn"])
        self.assertIsNone(get_delivery_marker(self.parent, result.pk))

    def test_passive_delivery_admits_without_starting_turn(self):
        self._marker(start_turn=False)

        with patch.object(Session, "_park_call") as park:
            self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "did the thing",
                self._result_message(),
                delivery_id=self.delivery_id,
                start_turn=False,
            )

        park.assert_not_called()
        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "delivered")
        self.assertFalse(data["start_turn"])

    def test_claim_suppresses_later_delivery_and_wake(self):
        self._marker(start_turn=True)
        claim_delivery(self.parent, self.delivery_id)

        with patch.object(Session, "_park_call") as park:
            payload = self.ingest.ingest_subagent_result(
                self.parent,
                self.child_model.pk,
                "did the thing",
                self._result_message(),
                delivery_id=self.delivery_id,
                start_turn=True,
                claim_only=True,
            )

        park.assert_not_called()
        self.assertEqual(payload["delivery_id"], self.delivery_id)
        self.assertEqual(payload["status"], "partial")
        marker, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "claimed")
        self.assertTrue(marker.hide_from_context)

        # Marker is visible to the idempotency query, not to the LLM context.
        self.assertEqual(
            Message.objects.filter(
                session=self.parent_model,
                message_type=MessageType.SUBAGENT_RESULT,
            ).count(),
            1,
        )

    def test_marker_lookup_requires_exact_delivery_id(self):
        create_marker(
            self.parent, 4242, self.child_model.pk, "other", start_turn=False
        )
        create_marker(
            self.parent, 42, self.child_model.pk, "target", start_turn=False
        )

        _, data = get_delivery_marker(self.parent, 42)
        self.assertEqual(data["delivery_id"], 42)
        self.assertEqual(data["task_summary"], "target")

    def test_await_subtask_is_scoped_to_parent(self):
        await_subtask = _load_script("await_subtask")
        foreign = self.create_session(self.agent, self.av)

        self.assertEqual(
            await_subtask.await_subtask(self.parent, subagent_id=foreign.pk),
            {"error": "Subsession not found"},
        )

        with patch.object(
            AgentTaskCall.objects,
            "filter",
            return_value=_FakeCallQuery([]),
        ):
            self.assertEqual(
                await_subtask.await_subtask(self.parent, delivery_id=foreign.pk),
                {"error": f"Delivery '{foreign.pk}' not found"},
            )

    def test_claim_after_delivery_cancels_parked_wake(self):
        self._marker(start_turn=True)
        with patch.object(Session, "get_task", return_value=None):
            deliver_result(
                self.parent,
                self.delivery_id,
                "late result",
                start_turn=True,
            )

        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "delivered")

        parked = SimpleNamespace(
            pk=5150,
            status=TaskCallStatus.WAITING,
            status_detail=TaskCallStatusDetail.WAITING_QUEUE,
        )
        def cancel_call(*_args, **_kwargs):
            parked.status = TaskCallStatus.ENDED
            return True

        with patch.object(
            AgentTaskCall.objects, "filter", return_value=_FakeCallQuery([parked])
        ), patch(
            "runtime.tasks.call_scheduler.CallScheduler._cancel_safe",
            side_effect=cancel_call,
        ) as cancel:
            _, wake_state = claim_delivery_state(self.parent, self.delivery_id)

        cancel.assert_called_once_with(
            parked.pk, 0, TaskCallStatusDetail.ENDED_CANCELLED
        )
        self.assertEqual(wake_state, WAKE_NONE)
        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "claimed")

    def test_claim_after_delivery_cancels_queued_wake(self):
        self._marker(start_turn=True)
        with patch.object(Session, "get_task", return_value=None):
            deliver_result(
                self.parent,
                self.delivery_id,
                "late result",
                start_turn=True,
            )

        queued = SimpleNamespace(
            pk=5252,
            status=TaskCallStatus.ACTIVE,
            status_detail=TaskCallStatusDetail.ACTIVE_QUEUED,
        )

        def cancel_call(*_args, **_kwargs):
            queued.status = TaskCallStatus.ENDED
            return True

        with patch.object(
            AgentTaskCall.objects, "filter", return_value=_FakeCallQuery([queued])
        ), patch(
            "runtime.tasks.call_scheduler.CallScheduler._cancel_safe",
            side_effect=cancel_call,
        ) as cancel:
            _, wake_state = claim_delivery_state(self.parent, self.delivery_id)

        cancel.assert_called_once_with(
            queued.pk, 0, TaskCallStatusDetail.ENDED_CANCELLED
        )
        self.assertEqual(wake_state, WAKE_NONE)

    def test_claim_with_uncancellable_queued_wake_does_not_redeliver(self):
        self._marker(start_turn=True)
        with patch.object(Session, "get_task", return_value=None):
            deliver_result(
                self.parent,
                self.delivery_id,
                "late result",
                start_turn=True,
            )

        queued = SimpleNamespace(
            pk=5353,
            status=TaskCallStatus.ACTIVE,
            status_detail=TaskCallStatusDetail.ACTIVE_QUEUED,
        )
        with patch.object(
            AgentTaskCall.objects, "filter", return_value=_FakeCallQuery([queued])
        ), patch("runtime.tasks.call_scheduler.CallScheduler._cancel_safe"):
            _, wake_state = claim_delivery_state(self.parent, self.delivery_id)

        self.assertEqual(wake_state, WAKE_SCHEDULED)

    def test_claim_after_live_wake_does_not_cancel_current_turn(self):
        self._marker(start_turn=True)
        with patch.object(Session, "get_task", return_value=None):
            deliver_result(
                self.parent,
                self.delivery_id,
                "late result",
                start_turn=True,
            )

        live = SimpleNamespace(
            pk=6161,
            status=TaskCallStatus.ACTIVE,
            status_detail=TaskCallStatusDetail.ACTIVE_RUNNING,
        )
        with patch.object(
            AgentTaskCall.objects, "filter", return_value=_FakeCallQuery([live])
        ), patch(
            "runtime.tasks.call_scheduler.CallScheduler._cancel_safe"
        ) as cancel:
            _, wake_state = claim_delivery_state(self.parent, self.delivery_id)

        self.assertEqual(wake_state, WAKE_LIVE)
        cancel.assert_not_called()
        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "claimed")

    def test_await_subtask_does_not_redeliver_after_live_wake(self):
        self._marker(start_turn=True)
        with patch.object(Session, "get_task", return_value=None):
            deliver_result(
                self.parent,
                self.delivery_id,
                "late result",
                start_turn=True,
            )

        await_subtask = _load_script("await_subtask")
        fake = _FakeTask("ingest_subagent_result")
        taskcall = SimpleNamespace(pk=self.delivery_id, session_id=self.child_model.pk)
        live = SimpleNamespace(
            pk=6161,
            status=TaskCallStatus.ACTIVE,
            status_detail=TaskCallStatusDetail.ACTIVE_RUNNING,
        )

        with patch.object(
            await_subtask, "_latest_delivery_call", return_value=taskcall
        ), patch.object(
            AgentTaskCall.objects, "filter", return_value=_FakeCallQuery([live])
        ), patch.object(Session, "get_task", return_value=fake):
            result = await_subtask.await_subtask(
                self.parent, subagent_id=self.child_model.pk
            )

        self.assertEqual(
            result,
            {
                "subagent_id": self.child_model.pk,
                "delivery_id": self.delivery_id,
                "result": "already delivered in the current turn",
            },
        )
        self.assertEqual(fake.calls, [])
        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "claimed")

    def test_schedule_delivery_creates_marker_and_internal_call(self):
        fake = _FakeTask("ingest_subagent_result")
        taskcall = SimpleNamespace(pk=777, session_id=self.child_model.pk)

        with patch.object(Session, "get_task", return_value=fake):
            delivery_id = schedule_subagent_delivery(
                self.parent, self.child, "do work", taskcall, start_turn=False
            )

        self.assertEqual(delivery_id, 777)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0]["delivery_id"], 777)
        self.assertFalse(fake.calls[0]["start_turn"])
        _, data = get_delivery_marker(self.parent, delivery_id)
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["subagent_id"], self.child_model.pk)

    def test_await_subtask_claims_before_waiting(self):
        self._marker(start_turn=True)
        await_subtask = _load_script("await_subtask")
        fake = _FakeTask("ingest_subagent_result")
        taskcall = SimpleNamespace(pk=self.delivery_id, session_id=self.child_model.pk)

        with patch.object(await_subtask, "_latest_delivery_call", return_value=taskcall), patch.object(
            Session, "get_task", return_value=fake
        ):
            result = await_subtask.await_subtask(self.parent, subagent_id=self.child_model.pk)

        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "claimed")
        self.assertEqual(len(fake.calls), 1)
        self.assertTrue(fake.calls[0]["claim_only"])
        self.assertFalse(fake.calls[0]["start_turn"])
        self.assertEqual(result["delivery_id"], self.delivery_id)
        self.assertEqual(result["subagent_id"], self.child_model.pk)

    def test_repeated_await_does_not_reclaim_or_redeliver(self):
        self._marker(start_turn=True)
        await_subtask = _load_script("await_subtask")
        fake = _FakeTask("ingest_subagent_result")
        taskcall = SimpleNamespace(pk=self.delivery_id, session_id=self.child_model.pk)

        with patch.object(await_subtask, "_latest_delivery_call", return_value=taskcall), patch.object(
            Session, "get_task", return_value=fake
        ):
            first = await_subtask.await_subtask(self.parent, subagent_id=self.child_model.pk)
            second = await_subtask.await_subtask(self.parent, subagent_id=self.child_model.pk)

        self.assertEqual(first["delivery_id"], self.delivery_id)
        self.assertEqual(second["result"], "already claimed")
        self.assertEqual(len(fake.calls), 1)
        _, state = claim_delivery_state(self.parent, self.delivery_id)
        self.assertEqual(state, WAKE_CLAIMED)

    def test_subagents_get_reports_requested_delivery(self):
        subagents = _load_script("subagents")
        create_marker(
            self.parent, 4242, self.child_model.pk, "other", start_turn=False
        )
        create_marker(
            self.parent, 42, self.child_model.pk, "target", start_turn=False
        )

        fake_call = SimpleNamespace(pk=42, session_id=self.child_model.pk)
        with patch.object(
            AgentTaskCall.objects,
            "filter",
            return_value=_FakeCallQuery([fake_call]),
        ):
            detail = subagents.subagents(
                self.parent,
                action="get",
                subagent_id=self.child_model.pk,
                delivery_id=42,
            )
        self.assertEqual(detail["delivery_id"], 42)
        self.assertEqual(detail["delivery_status"], "pending")

    def test_subagents_control_surface(self):
        subagents = _load_script("subagents")
        self._marker(start_turn=False)
        fake_call = SimpleNamespace(pk=self.delivery_id)

        with patch.object(subagents, "_latest_delivery_call", return_value=fake_call):
            listing = subagents.subagents(self.parent, action="list")
            self.assertEqual(len(listing["subagents"]), 1)
            self.assertEqual(listing["subagents"][0]["delivery_id"], self.delivery_id)
            self.assertEqual(listing["subagents"][0]["delivery_status"], "pending")

            detail = subagents.subagents(self.parent, action="get", subagent_id=self.child_model.pk)
            self.assertEqual(detail["subagent_id"], self.child_model.pk)
            self.assertEqual(detail["delivery_id"], self.delivery_id)

            stopped = subagents.subagents(
                self.parent, action="stop", subagent_id=self.child_model.pk
            )

        self.assertIn("ended", stopped["result"])
        self.child_model.refresh_from_db()
        self.assertFalse(self.child_model.is_active)
        _, data = get_delivery_marker(self.parent, self.delivery_id)
        self.assertEqual(data["status"], "claimed")
