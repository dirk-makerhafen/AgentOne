from __future__ import annotations

from typing import Any

from await_subtask import await_subtask  # type: ignore[import-not-found]

from runtime.session.session import Session


def await_subsession(_session: Session, sessionname: str) -> dict[str, Any] | Any:
    """Deprecated alias for ``await_subtask(sessionname=...)``."""
    return await_subtask(_session, sessionname=sessionname)
