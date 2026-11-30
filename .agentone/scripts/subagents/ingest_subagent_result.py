from __future__ import annotations

from typing import Any

from runtime.session.session import Session
from runtime.subagent_delivery import (
    COMPLETED,
    PARTIAL,
    claim_delivery,
    deliver_result,
)
from server.models.content import GenericContent
from server.models.enums.message_enums import MessagePartType
from server.models.sessions.session import SessionModel


def _resolve_content_arg(value: Any) -> str:
    """Resolve a possibly content-addressed ``final_result`` argument."""
    if (
        isinstance(value, dict)
        and value.get("_type") == "GenericContent"
        and "pk" in value
    ):
        try:
            value = GenericContent.objects.get(pk=value["pk"]).get()
        except Exception:  # pylint: disable=broad-exception-caught
            value = ""
    return str(value or "")


def _template_data(part: Any) -> dict[str, Any]:
    """Read a part's template data without depending on its storage shape."""
    template_data = getattr(part, "template_data", None)
    if template_data is None:
        return {}
    try:
        data = template_data.get()
    except Exception:  # pylint: disable=broad-exception-caught
        return {}
    return data if isinstance(data, dict) else {}


def _final_result_text(result: Any) -> str:
    """Return only the authoritative ``final_result`` body, or an empty string.

    Production rewrites a successful ``final_result`` tool call into a
    ``MESSAGE`` part tagged with ``template_data={"final_result": True}``.
    The older ``TOOLCALL`` shape is still accepted for compatibility.
    Narration parts are never included in a completed result.
    """
    if result is None or not hasattr(result, "parts"):
        return ""
    text = ""
    for part in result.parts.order_by("pk"):
        if (
            part.type == MessagePartType.MESSAGE
            and _template_data(part).get("final_result") is True
        ):
            text += str(part.to_string())
        elif part.type == MessagePartType.TOOLCALL and part.tool_call is not None:
            task_definition = getattr(part.tool_call, "task_definition", None)
            if task_definition is None or task_definition.name != "final_result":
                continue
            text += _resolve_content_arg(
                (part.tool_call.carguments_json or {}).get("content", "")
            )
    return text


def _message_text(result: Any) -> str:
    """Render a resolved child result's MESSAGE parts to plain text."""
    if result is None or isinstance(result, str):
        return result or ""
    if hasattr(result, "parts"):
        return "".join(
            str(part.to_string())
            for part in result.parts.filter(type=MessagePartType.MESSAGE).order_by("pk")
        )
    return str(result)


def _resolve_result(result: Any) -> tuple[str, str]:
    """Return ``(text, status)`` for a resolved child result.

    ``final_result`` is authoritative.  A child that merely stops talking has
    a *partial* result: its last assistant text is kept, but it is explicitly
    not promoted to a completed result.
    """
    final_text = _final_result_text(result)
    if final_text:
        return final_text, COMPLETED
    text = _message_text(result)
    if text:
        return text, PARTIAL
    return "", PARTIAL


def ingest_subagent_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    _session: Session,
    child_session_pk: int,
    summary: str,
    result: Any,
    delivery_id: int | None = None,
    start_turn: bool = True,
    claim_only: bool = False,
) -> Any:
    """Framework-internal subagent result delivery.

    The task depends on the child's initial ``ingest_user_message`` call
    (``result``), so it runs only after that call has resolved.  The result is
    admitted through the durable ``subagent_result`` marker created at spawn:

    * scheduled delivery updates the marker to ``delivered`` and optionally
      parks one ``process_turn`` for the parent (``start_turn=True``);
    * ``await_subtask`` uses ``claim_only=True``, which hides the marker and
      leaves the result body to the current turn's tool output.

    Returns the resolved child result so a blocking await sees it directly.
    """
    text, result_status = _resolve_result(result)

    if delivery_id is not None:
        if claim_only:
            claim_delivery(_session, int(delivery_id))
            return {
                "delivery_id": int(delivery_id),
                "status": result_status,
                "result": result,
            }

        deliver_result(
            _session,
            int(delivery_id),
            text,
            summary=summary,
            start_turn=start_turn,
            result_status=result_status,
        )
        return result

    # Legacy calls without a delivery id: fall back to a plain result message
    # (no marker, no global delivery mode).
    child_session_model = SessionModel.objects.get(pk=child_session_pk)
    child_session = Session(session_model=child_session_model)
    from server.models.enums.message_enums import (  # pylint: disable=import-outside-toplevel
        MessageContentType,
        MessageRole,
        MessageType,
    )

    return _session.add_user_message(
        {
            "role": MessageRole.USER,
            "message_type": MessageType.SUBAGENT_RESULT,
            "parts": [
                {
                    "type": MessagePartType.MESSAGE,
                    "content_type": MessageContentType.TEMPLATE,
                    "content": (
                        "A task was finished by subagent '{{child_agent}}' "
                        "session #{{child_session_pk}}\nTask: {{task_summary}}\n"
                        "Result status: {{result_status}}\nResult: {{result}}"
                    ),
                    "template_data": {
                        "child_agent": child_session.agent.name,
                        "child_session_pk": child_session_pk,
                        "task_summary": summary,
                        "result_status": result_status,
                        "result": text,
                    },
                }
            ],
        },
        execute_turn=start_turn,
    )
