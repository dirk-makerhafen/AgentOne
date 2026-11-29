"""Tests for the one-time session bootstrap (``runtime/session_bootstrap.py``)."""
from __future__ import annotations

import os
import sys
import tempfile

from django.test import TestCase

from runtime import guidance_files
from runtime.session_bootstrap import (
    COMPACTION_BOOTSTRAP_SENTINEL,
    bootstrap_context,
    ensure_session_bootstrap,
)
from server.models.content import GenericContent
from server.models.enums.message_enums import (
    MessageContentType,
    MessagePartType,
    MessageRole,
    MessageType,
)
from server.models.enums.session_enums import SessionType
from server.models.message import Message, MessagePart

COMPACT_SCRIPTS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", ".agentone", "agents", "internal", "compaction-mixin", "scripts",
)


def _write(root: str, rel: str, content: str = "x") -> str:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return path


class SessionBootstrapTest(TestCase):
    def setUp(self):
        from server.models.agents.agent import AgentModel
        from server.models.agents.agent_version import AgentVersionModel
        from server.models.settings import SettingsModel
        from server.models.sessions.session import SessionModel
        from server.models.sessions.session_version import SessionVersionModel
        from server.models.workspace import WorkspaceModel

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        _write(self.tmp.name, "AGENTS.md", "root rules")

        settings = SettingsModel.objects.create(
            autoload={
                "files": ["AGENTS.md"],
                "maxFiles": 10,
                "maxChars": 32768,
                "maxCharsPerFile": 8192,
            },
            session_bootstrap=GenericContent.from_text(
                "Workspace: {{workspace_dir}}\n"
                "Session: {{session_dir}}\n"
                "Project: {{project_dir}}"
            ),
        )
        self.agent = AgentModel.objects.create(name="bootstrap-agent")
        self.av = AgentVersionModel.objects.create(
            agent=self.agent, agent_settings=settings
        )
        AgentModel.objects.filter(pk=self.agent.pk).update(
            latest_agent_version=self.av
        )
        self.workspace = WorkspaceModel.objects.create(
            name="bootstrap-ws", path=self.tmp.name
        )
        self.session_model = SessionModel.objects.create(name="bootstrap-session")
        self.sv = SessionVersionModel.objects.create(
            session=self.session_model,
            agent=self.agent,
            pinned_agent_version=self.av,
            workspace=self.workspace,
            version_number=1,
        )
        SessionModel.objects.filter(pk=self.session_model.pk).update(
            latest_session_version=self.sv
        )
        self.session_model.refresh_from_db()
        from runtime.session.session import Session

        self.runtime = Session(session_model=self.session_model)
        guidance_files.clear_guidance_cache(self.session_model.pk)
        self.addCleanup(
            guidance_files.clear_guidance_cache, self.session_model.pk
        )

    def _user_message(self, text, prev=None):
        msg = Message.objects.create(
            session=self.sv.session,
            session_version=self.sv,
            role=MessageRole.USER,
            prev_message=prev,
        )
        MessagePart.objects.create(
            message=msg,
            type=MessagePartType.MESSAGE,
            content=GenericContent.from_text(text),
            content_type=MessageContentType.TEXT,
        )
        return msg

    def test_first_call_creates_agent_and_guidance_messages(self):
        trigger = self._user_message("hello")
        created = ensure_session_bootstrap(self.runtime, trigger)
        self.assertEqual(len(created), 2)
        self.assertEqual(created[0].role, MessageRole.USER)
        self.assertEqual(created[1].role, MessageRole.USER)
        for message in created:
            self.assertEqual(message.message_type, MessageType.BOOTSTRAP)
            self.assertFalse(message.pin_to_context)
        # Chain order: agent bootstrap, guidance, trigger.
        trigger.refresh_from_db()
        self.assertEqual(trigger.prev_message.pk, created[1].pk)
        created[1].refresh_from_db()
        self.assertEqual(created[1].prev_message.pk, created[0].pk)
        bodies = "\n".join(
            str(part.content.get())
            for message in created
            for part in message.parts.order_by("pk")
        )
        self.assertIn("## AGENTS.md\nroot rules", bodies)
        self.assertIn(f"Workspace: {self.tmp.name}", bodies)
        self.assertIn("Session: ", bodies)
        self.assertIn("Project: null", bodies)

    def test_bootstrap_context_contains_session_values(self):
        context = bootstrap_context(self.runtime)
        self.assertEqual(context["workspace_dir"], self.tmp.name)
        self.assertEqual(
            context["workspace_agentone_dir"],
            self.workspace.get_agentone_dir().as_posix(),
        )
        self.assertEqual(context["project_dir"], None)
        self.assertEqual(context["project_agentone_dir"], None)
        self.assertTrue(str(context["session_dir"]).endswith(str(self.session_model.pk)))
        self.assertIsInstance(context["unix_timestamp"], int)
        self.assertEqual(len(context["date"]), 10)
        self.assertEqual(len(context["datetime"]), 19)

    def test_session_bootstrap_chain_is_parent_first(self):
        from server.models.agents.agent import AgentModel
        from server.models.agents.agent_version import AgentVersionModel
        from server.models.settings import SettingsModel

        parent = AgentModel.objects.create(name="bootstrap-parent")
        parent_av = AgentVersionModel.objects.create(
            agent=parent,
            agent_settings=SettingsModel.objects.create(
                session_bootstrap=GenericContent.from_text("parent")
            ),
        )
        child = AgentModel.objects.create(name="bootstrap-child")
        child_av = AgentVersionModel.objects.create(
            agent=child,
            agent_settings=SettingsModel.objects.create(
                session_bootstrap=GenericContent.from_text("child")
            ),
        )
        child_av.extends_agent_versions.set([parent_av])
        self.assertEqual(child_av.collect_session_bootstraps(), ["parent", "child"])

    def test_second_call_is_noop(self):
        trigger = self._user_message("hello")
        ensure_session_bootstrap(self.runtime, trigger)
        count = Message.objects.filter(session=self.sv.session).count()
        again = ensure_session_bootstrap(self.runtime, trigger)
        self.assertEqual(len(again), 2)  # existing bootstraps returned
        self.assertEqual(
            Message.objects.filter(session=self.sv.session).count(), count
        )

    def test_compaction_repins_bootstrap_as_standalone_messages(self):
        sys.path.insert(0, COMPACT_SCRIPTS)
        try:
            from ingest_compaction import _build_compaction_message
        finally:
            sys.path.remove(COMPACT_SCRIPTS)

        trigger = self._user_message("hello")
        marker = _build_compaction_message(
            self.runtime, newest_compacted=trigger, summary_text="did stuff"
        )
        marker_bodies = "\n".join(
            str(part.content.get())
            for part in marker.parts.order_by("pk")
            if part.content
        )
        self.assertIn("did stuff", marker_bodies)
        self.assertNotIn(COMPACTION_BOOTSTRAP_SENTINEL, marker_bodies)
        self.assertNotIn("## AGENTS.md", marker_bodies)

        bootstraps = list(
            Message.objects.filter(
                session=self.sv.session, message_type=MessageType.BOOTSTRAP
            ).order_by("pk")
        )
        self.assertEqual(len(bootstraps), 2)
        for bootstrap in bootstraps:
            self.assertEqual(bootstrap.role, MessageRole.USER)
        bootstrap_bodies = "\n".join(
            str(part.content.get())
            for message in bootstraps
            for part in message.parts.order_by("pk")
            if part.content
        )
        self.assertIn("## AGENTS.md\nroot rules", bootstrap_bodies)
        self.assertIn(f"Workspace: {self.tmp.name}", bootstrap_bodies)

        # Chain order: trigger -> marker -> agent bootstrap -> guidance.
        self.assertEqual(marker.prev_message_id, trigger.pk)
        self.assertEqual(bootstraps[0].prev_message_id, marker.pk)
        self.assertEqual(bootstraps[1].prev_message_id, bootstraps[0].pk)

        # A post-compaction turn finds the repinned messages and creates no
        # duplicates.
        after = self._user_message("next", prev=bootstraps[-1])
        count = Message.objects.filter(
            session=self.sv.session, message_type=MessageType.BOOTSTRAP
        ).count()
        created = ensure_session_bootstrap(self.runtime, after)
        self.assertEqual(
            {message.pk for message in created},
            {message.pk for message in bootstraps},
        )
        self.assertEqual(
            Message.objects.filter(
                session=self.sv.session, message_type=MessageType.BOOTSTRAP
            ).count(),
            count,
        )

        # A retried compaction continuation can resume with the marker itself
        # as trigger.  The repinned run sits after the marker, so the backward
        # walk alone would miss it and duplicate the messages.
        from_marker = ensure_session_bootstrap(self.runtime, marker)
        self.assertEqual(
            {message.pk for message in from_marker},
            {message.pk for message in bootstraps},
        )
        self.assertEqual(
            Message.objects.filter(
                session=self.sv.session, message_type=MessageType.BOOTSTRAP
            ).count(),
            count,
        )

    def test_compaction_splices_repinned_bootstrap_before_kept_message(self):
        sys.path.insert(0, COMPACT_SCRIPTS)
        try:
            from ingest_compaction import _build_compaction_message
        finally:
            sys.path.remove(COMPACT_SCRIPTS)

        trigger = self._user_message("old")
        kept = self._user_message("kept", prev=trigger)
        marker = _build_compaction_message(
            self.runtime, newest_compacted=trigger, summary_text="did stuff"
        )
        bootstraps = list(
            Message.objects.filter(
                session=self.sv.session, message_type=MessageType.BOOTSTRAP
            ).order_by("pk")
        )

        # One linear chain: trigger -> marker -> bootstraps -> kept.
        kept.refresh_from_db()
        self.assertEqual(marker.prev_message_id, trigger.pk)
        self.assertEqual(bootstraps[0].prev_message_id, marker.pk)
        self.assertEqual(bootstraps[1].prev_message_id, bootstraps[0].pk)
        self.assertEqual(kept.prev_message_id, bootstraps[1].pk)
        self.assertEqual(
            Message.objects.filter(
                session=self.sv.session,
                message_type=MessageType.BOOTSTRAP,
                prev_message=trigger,
            ).count(),
            0,
        )

    def _make_fork_session(self, session_type: str, anchor=None):
        """Create a child session with the given session_type, linked to parent."""
        from server.models.agents.agent_version import AgentVersionModel
        from server.models.sessions.session import SessionModel
        from server.models.sessions.session_version import SessionVersionModel

        child_session_model = SessionModel.objects.create(
            name=f"fork-{session_type}",
            parent_session=self.session_model,
            session_type=session_type,
        )
        child_sv = SessionVersionModel.objects.create(
            session=child_session_model,
            agent=self.agent,
            pinned_agent_version=self.av,
            workspace=self.workspace,
            parent_session=self.session_model,
            version_number=1,
        )
        SessionModel.objects.filter(pk=child_session_model.pk).update(
            latest_session_version=child_sv
        )
        child_session_model.refresh_from_db()
        from runtime.session.session import Session

        child_runtime = Session(session_model=child_session_model)
        if anchor is not None:
            # Create a hidden anchor message in child session pointing to parent
            child_runtime._persist_message(
                role="info",
                message_type="info",
                content=f"Forked from session #{self.session_model.pk}.",
                hide_from_context=True,
                prev_message=anchor,
            )
        return child_runtime

    def test_link_history_to_is_idempotent(self):
        """A reused child session keeps one fork anchor, however many callers graft it."""
        anchor = self._user_message("parent message")
        child_runtime = self._make_fork_session(SessionType.SUBTASK_FORK.value)

        first = child_runtime.link_history_to(self.runtime, anchor=anchor)
        second = child_runtime.link_history_to(self.runtime, anchor=anchor)
        other_anchor = self._user_message("later parent message")
        third = child_runtime.link_history_to(self.runtime, anchor=other_anchor)

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.pk, third.pk)
        self.assertEqual(first.prev_message_id, anchor.pk)
        self.assertEqual(
            Message.objects.filter(
                session=child_runtime.model,
                role=MessageRole.INFO,
                message_type=MessageType.INFO,
            ).count(),
            1,
        )

    def test_subtask_fork_no_bootstrap(self):
        """SUBTASK_FORK sessions inherit history via anchor and should not create bootstrap."""
        anchor = self._user_message("parent message")
        child_runtime = self._make_fork_session(SessionType.SUBTASK_FORK.value, anchor=anchor)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(created, [], "SUBTASK_FORK should not create bootstrap messages")

    def test_subtask_hook_no_bootstrap(self):
        """SUBTASK_HOOK sessions inherit history via anchor and should not create bootstrap."""
        anchor = self._user_message("parent message")
        child_runtime = self._make_fork_session(SessionType.SUBTASK_HOOK.value, anchor=anchor)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(created, [], "SUBTASK_HOOK should not create bootstrap messages")

    def test_subtask_compaction_no_bootstrap(self):
        """SUBTASK_COMPACT sessions inherit history via anchor and should not create bootstrap."""
        anchor = self._user_message("parent message")
        child_runtime = self._make_fork_session(SessionType.SUBTASK_COMPACT.value, anchor=anchor)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(created, [], "SUBTASK_COMPACT should not create bootstrap messages")

    def test_subtask_delegate_gets_bootstrap(self):
        """SUBTASK_DELEGATE sessions have fresh history (no anchor) and SHOULD get bootstrap."""
        child_runtime = self._make_fork_session(SessionType.SUBTASK_DELEGATE.value)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(len(created), 2, "SUBTASK_DELEGATE should create bootstrap messages")

    def test_subsession_gets_bootstrap(self):
        """SUBSESSION (named background session) has fresh history and SHOULD get bootstrap."""
        child_runtime = self._make_fork_session(SessionType.SUBSESSION.value)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(len(created), 2, "SUBSESSION should create bootstrap messages")

    def test_regular_session_gets_bootstrap(self):
        """SESSION (user-facing) has fresh history and SHOULD get bootstrap."""
        child_runtime = self._make_fork_session(SessionType.SESSION.value)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(len(created), 2, "SESSION should create bootstrap messages")

    def test_cronjob_gets_bootstrap(self):
        """CRONJOB sessions have fresh history and SHOULD get bootstrap."""
        child_runtime = self._make_fork_session(SessionType.CRONJOB.value)

        trigger = self._user_message("child trigger", prev=child_runtime.get_last_message())
        created = ensure_session_bootstrap(child_runtime, trigger)
        self.assertEqual(len(created), 2, "CRONJOB should create bootstrap messages")
