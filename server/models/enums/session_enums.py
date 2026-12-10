from __future__ import annotations

from django.db import models


class SessionType(models.TextChoices):
    """Classification of a session's purpose and lifetime.

    - ``SESSION``: a user-facing conversation (permanent, e.g. main chat).
    - ``SUBSESSION``: a named, reusable background session created via
      ``start_subsession`` (permanent).
    - ``SUBTASK_DELEGATE``: a one-off task sent to another agent via
      ``delegate_task`` (single-use).
    - ``SUBTASK_FORK``: a forked child session via ``spawn_subtask``
      (single-use).
    - ``SUBTASK_COMPACT``: a one-off compaction summarizer fork via
      ``compact_turn`` (single-use).
    - ``SUBTASK_HOOK``: a one-off session-hook worker fork (single-use;
      see ``docs/session-hooks.md``). Never fires hooks itself.
    """

    SESSION = "session", "Session"
    SUBSESSION = "subsession", "Subsession"
    CRONJOB = "cronjob", "Cronjob"
    SUBTASK_DELEGATE = "subtask_delegate", "Subtask (delegate)"
    SUBTASK_FORK = "subtask_fork", "Subtask (fork)"
    SUBTASK_COMPACT = "subtask_compaction", "Subtask (session compaction)"
    SUBTASK_HOOK = "subtask_hook", "Subtask (hook)"
    TEST = "test", "Test (provider/model smoke test)"
    #: One workflow run (``runtime.workflows.runs``).  Owns its run's calls, so
    #: pausing the run is a pause of this session.  Never listed as a chat.
    WORKFLOW_RUN = "workflow_run", "Workflow run"


