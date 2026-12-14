"""Result objects and final-result extraction.

A workflow task call always ends with a :class:`TaskResult` (JSON-safe).  The
helpers in this module build, serialise and inspect those dicts and pull text
out of LLM answers, script stdout and agent sessions.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

#: Sentinel keys understood by ``AgentTaskRun.apply()``.  A helper returns one
#: of these to end its call as skipped or failed while keeping a result body.
SKIP_SENTINEL = "__workflow_skip__"
FAIL_SENTINEL = "__workflow_fail__"
SKIP_REASON = "__workflow_skip_reason__"


@dataclass
class TaskResult:
    """The value a ``task.md`` or ``workflow.md`` call resolves to."""

    task: str
    type: str
    ok: bool
    outputs: dict[str, Any] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    failed_steps: list[str] = field(default_factory=list)
    step_counts: dict[str, int] = field(default_factory=dict)
    duration_s: float = 0.0

    @property
    def output(self) -> Any:
        """The single output value (``result`` key), or ``None``."""
        return self.outputs.get("result")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "type": self.type,
            "ok": bool(self.ok),
            # ``output`` mirrors ``outputs['result']`` so a reference path is
            # uniform for ``steps.x.output``; ``None`` for multi/named outputs.
            "output": _jsonable(self.outputs.get("result")),
            "outputs": _jsonable(self.outputs),
            "stdout": self.stdout or "",
            "stderr": self.stderr or "",
            "error": self.error,
            "failed_steps": list(self.failed_steps),
            "step_counts": dict(self.step_counts),
            "duration_s": round(float(self.duration_s or 0), 3),
        }

    @classmethod
    def failed(
        cls,
        task: str,
        type: str,
        error: str,
        *,
        stdout: str = "",
        stderr: str = "",
        duration_s: float = 0.0,
        outputs: dict[str, Any] | None = None,
        failed_steps: list[str] | None = None,
        step_counts: dict[str, int] | None = None,
    ) -> "TaskResult":
        return cls(
            task=task,
            type=type,
            ok=False,
            outputs=outputs or {},
            stdout=stdout,
            stderr=stderr,
            error=error,
            failed_steps=list(failed_steps or []),
            step_counts=dict(step_counts or {}),
            duration_s=duration_s,
        )


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def is_task_result(value: Any) -> bool:
    """Whether *value* looks like a serialised :class:`TaskResult`."""
    return (
        isinstance(value, dict)
        and "ok" in value
        and "outputs" in value
        and ("task" in value or "step_counts" in value or "type" in value)
    )


def skip_payload(reason: str = "") -> dict[str, Any]:
    """Sentinel result that ends a call ``ENDED_SKIPPED``."""
    return {SKIP_SENTINEL: True, SKIP_REASON: reason}


def fail_payload(result: TaskResult | dict[str, Any], message: str) -> dict[str, Any]:
    """Attach the failure sentinel to a result dict."""
    payload = result.to_dict() if isinstance(result, TaskResult) else dict(result)
    payload[FAIL_SENTINEL] = message or "failed"
    return payload


def clean_sentinels(value: Any) -> Any:
    """Remove the sentinel keys from a result before storing it."""
    if isinstance(value, dict):
        return {
            key: clean_sentinels(item)
            for key, item in value.items()
            if key not in (SKIP_SENTINEL, FAIL_SENTINEL, SKIP_REASON)
        }
    if isinstance(value, list):
        return [clean_sentinels(item) for item in value]
    return value


def failure_message(value: Any) -> str | None:
    """Return the failure message carried by a sentinel result, if any."""
    if isinstance(value, dict) and value.get(FAIL_SENTINEL):
        return str(value[FAIL_SENTINEL])
    return None


def is_skipped(value: Any) -> bool:
    return isinstance(value, dict) and bool(value.get(SKIP_SENTINEL))


def extract(value: Any, path: list[str] | None) -> Any:
    """Read ``path`` out of a resolved step value.

    A ``map`` step resolves to a list of step results, so the path is applied
    to every item and the result stays a list.
    """
    if not path:
        return value
    if isinstance(value, list):
        return [extract(item, path) for item in value]
    if not isinstance(value, dict):
        return None
    current: Any = value
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


_FAILED_DETAILS = (
    "ENDED_FAILURE_EXCEPTION",
    "ENDED_FAILURE_LOGIC",
)
_CANCELLED_DETAILS = (
    "ENDED_CANCELLED",
    "ENDED_STOPPED",
)


def classify_status(detail: Any) -> str:
    """Map a ``TaskCallStatusDetail`` value to a step outcome."""
    text = str(detail or "")
    if text == "ENDED_SUCCESS":
        return "succeeded"
    if text == "ENDED_SKIPPED":
        return "skipped"
    if text in _FAILED_DETAILS:
        return "failed"
    if text in _CANCELLED_DETAILS:
        return "cancelled"
    return "failed"



# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

def _template_data(part: Any) -> dict[str, Any]:
    template_data = getattr(part, "template_data", None)
    if template_data is None:
        return {}
    try:
        data = template_data.get()
    except Exception:  # pylint: disable=broad-exception-caught
        return {}
    return data if isinstance(data, dict) else {}


def message_final_text(message: Any) -> str:
    """Authoritative ``final_result`` text of a message, or ``""``."""
    if message is None or not hasattr(message, "parts"):
        return ""
    from server.models.enums.message_enums import MessagePartType

    text = ""
    for part in message.parts.order_by("pk"):
        if (
            part.type == MessagePartType.MESSAGE
            and _template_data(part).get("final_result") is True
        ):
            text += str(part.to_string())
    return text


def message_text(message: Any) -> str:
    """All MESSAGE text of a resolved agent result."""
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    if hasattr(message, "parts"):
        from server.models.enums.message_enums import MessagePartType

        return "".join(
            str(part.to_string())
            for part in message.parts.filter(type=MessagePartType.MESSAGE).order_by("pk")
        )
    return str(message)


def agent_text(message: Any) -> str:
    """Final result if the agent produced one, else its visible text."""
    return message_final_text(message) or message_text(message)


def raw_text(value: Any) -> str:
    """Best-effort text of a raw adapter result."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for key in ("content", "message", "result", "text", "output", "stdout"):
            if key in value and isinstance(value[key], str):
                return value[key]
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(raw_text(item) for item in value if raw_text(item))
    if hasattr(value, "parts"):
        return agent_text(value)
    return str(value)


def raw_error(value: Any) -> str | None:
    """Error string carried by a raw adapter result, if any."""
    if isinstance(value, dict):
        status = str(value.get("status") or "").upper()
        if status in ("FAILURE", "ERROR", "FAILED"):
            return str(value.get("error") or value.get("message") or status)
        if value.get("ok") is False:
            return str(value.get("error") or "task failed")
    return None


def session_end_reason(session_pk: int) -> str:
    """The ``reason`` of a session's most recent ``session_end``, or ``""``.

    ``session_end`` calls carry their reason (``final_result``,
    ``max_turns_reached``, ``allowlist_violation``, …) as the ``reason``
    argument, so a workflow parse can tell *why* an agent child produced
    no final text instead of lumping every empty result together.
    """
    from server.models.tasks.agent_task_call import AgentTaskCall

    call = (
        AgentTaskCall.objects.filter(
            session_id=session_pk, task_definition__name="session_end"
        )
        .order_by("-pk")
        .first()
    )
    if call is None:
        return ""
    args = call.carguments_json
    if isinstance(args, dict):
        return str(args.get("reason") or "")
    return ""


def latest_session_message(session_pk: int, *, assistant_only: bool = True) -> Any:
    """Return the newest message of a session, or ``None``.

    Agent steps read the *assistant* output, so the last assistant message is
    preferred; the plain last message is the fallback for sessions whose turn
    produced no assistant message at all.
    """
    from server.models.enums.message_enums import MessageRole
    from server.models.message import Message

    if assistant_only:
        message = (
            Message.objects.filter(session_id=session_pk, role=MessageRole.ASSISTANT)
            .order_by("-pk")
            .first()
        )
        if message is not None:
            return message
    return Message.objects.filter(session_id=session_pk).order_by("-pk").first()


def now() -> float:
    return time.time()
