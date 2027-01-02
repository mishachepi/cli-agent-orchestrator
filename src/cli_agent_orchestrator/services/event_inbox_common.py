"""Seams from an event-inbox service (herdr-app, rex) to the rest of CAO.

Each service imports these under its own module-level names, so its tests can
patch them there. Imports are local to avoid import cycles.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from cli_agent_orchestrator.models.terminal import TerminalStatus


def teardown(terminal_id: str, end_reason: str) -> None:
    """Tear down a CAO terminal whose program finished, unless CAO is already doing so.

    CAO's own deletes end in the same ``finished`` event. A single-terminal
    delete unregisters the terminal before killing it, so its event is never
    mapped. Session teardown kills first, but holds the session's lifecycle
    lock from ``kill_session`` until its rows are gone: taking that lock and
    finding the row still there means no CAO delete owns this terminal.
    """
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.services.herdr_inbox_service import (
        _retain_deferred_failure_tombstone,
    )
    from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock

    # This holds session_lifecycle_lock, which is not reentrant, so it calls
    # the unlocked inner teardown rather than the locked delete_terminal (#1468).
    from cli_agent_orchestrator.services.terminal_service import (
        _delete_terminal_locked as delete_terminal,
    )

    if not database.terminal_exists(terminal_id):
        return
    row = database.get_terminal_metadata(terminal_id)
    if row is None:
        return
    with session_lifecycle_lock(str(row["tmux_session"])):
        if not database.terminal_exists(terminal_id):
            return  # a session teardown deleted it while this waited
        if _retain_deferred_failure_tombstone(terminal_id):
            return
        delete_terminal(terminal_id, end_reason=end_reason)


def drop_ghost_row(terminal_id: str) -> None:
    from cli_agent_orchestrator.services.herdr_inbox_service import (
        _delete_ghost_terminal_row,
        _retain_deferred_failure_tombstone,
    )

    if not _retain_deferred_failure_tombstone(terminal_id):
        _delete_ghost_terminal_row(terminal_id)


def record_status(terminal_id: str, status: TerminalStatus, at: Optional[datetime] = None) -> None:
    """Record a status transition at ``at`` (now, by default)."""
    from cli_agent_orchestrator.clients.database import record_launch_status_event

    record_launch_status_event(terminal_id, status.value, at or datetime.now(timezone.utc))


def note_activity(terminal_id: str) -> None:
    from cli_agent_orchestrator.services.status_monitor import status_monitor

    status_monitor.note_native_activity(terminal_id)


def note_dialog(terminal_id: str) -> None:
    from cli_agent_orchestrator.services.terminal_service import note_dialog_sighting

    note_dialog_sighting(terminal_id)


def rows_by_session() -> Dict[str, List[Dict[str, Any]]]:
    from cli_agent_orchestrator.clients.database import list_all_terminals

    sessions: Dict[str, List[Dict[str, Any]]] = {}
    for row in list_all_terminals():
        sessions.setdefault(str(row["tmux_session"]), []).append(row)
    return sessions


def row_ids() -> Set[str]:
    from cli_agent_orchestrator.clients.database import list_all_terminals

    return {str(row["id"]) for row in list_all_terminals()}


def rows_for(session_name: str) -> List[Dict[str, Any]]:
    from cli_agent_orchestrator.clients.database import list_terminals_by_session

    return list_terminals_by_session(session_name)
