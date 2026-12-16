"""RexInboxService: event inbox for the rex backend.

Follows the Rex server's event stream (`rex events --all --json`): delivers
inbox messages when an agent reports idle or done (OSC 7501, which Claude Code
sends on its own) or when the terminal's foreground program or title changes
(for agents that report nothing), records status transitions, tears down CAO
terminals whose program exited or whose block closed, and kills this server's
blocks that have no CAO row.

Only blocks whose label carries this server's ``cao:<home>:`` are ours; the
user's own sessions and other cao-servers' blocks are never touched.
"""

import asyncio
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from cli_agent_orchestrator.backends.rex_backend import REX_STATUS_TO_TERMINAL_STATUS
from cli_agent_orchestrator.models.terminal import TerminalStatus

# Seams to the rest of CAO, bound here so tests patch them on this module.
from cli_agent_orchestrator.services.event_inbox_common import note_activity as _note_activity
from cli_agent_orchestrator.services.event_inbox_common import note_dialog as _note_dialog
from cli_agent_orchestrator.services.event_inbox_common import record_status as _record_status
from cli_agent_orchestrator.services.event_inbox_common import row_ids as _row_ids
from cli_agent_orchestrator.services.event_inbox_common import teardown as _teardown
from cli_agent_orchestrator.services.pane_hold_checks import PaneHoldChecks

logger = logging.getLogger(__name__)

# Rex sends no heartbeat: a quiet stream is a quiet server. Waking this often
# only lets the loop notice a dead `rex events` child.
POLL_S = 15.0
BACKOFF_START_S = 1
BACKOFF_MAX_S = 30
# After a native idle/done, providers/base.py keeps reporting PROCESSING for a
# 10 s flush wait, so the delivery that event triggers finds the terminal busy.
# Deliver once more after that wait instead of leaving the message to the 30 s
# reconciliation sweep (same as herdr-app).
SETTLE_RETRY_S = 10.5
# Block events that mean "the program may be ready for input" for an agent
# that reports no OSC 7501 status; the provider reads the screen to decide.
_ACTIVITY_EVENTS = frozenset({"process_changed", "title_changed"})


class RexInboxService:
    def __init__(self, backend: Any, delivery_callback: Callable[[str], None]) -> None:
        self._backend = backend
        self._deliver = delivery_callback
        self._subscribe: Callable[[], Any] = backend.subscribe
        # terminal_service calls register/unregister from worker threads, so the
        # maps they share with the loop are guarded by this lock. Task state
        # below is touched only on the loop (``self._loop``, set by start()).
        self._state_lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # block id -> (terminal id, session id)
        self._by_block: Dict[str, Tuple[str, str]] = {}
        self._last_state: Dict[str, TerminalStatus] = {}
        # One delivery in flight per terminal, off the event stream.
        self._delivering: Dict[str, "asyncio.Task[None]"] = {}
        self._deliver_again: Set[str] = set()
        # Terminals whose program reports OSC 7501 status: their title and
        # process changes trigger nothing (Claude Code retitles its tab often).
        self._reports_status: Set[str] = set()
        # One pending post-flush-wait delivery per terminal (SETTLE_RETRY_S).
        self._settling: Dict[str, "asyncio.Task[None]"] = {}
        # Off the event stream too: a pane read can hang until its timeout.
        self._hold_checks = PaneHoldChecks()

    # Called by terminal_service, from any thread, after it creates a terminal.
    def register_terminal(self, terminal_id: str, pane_id: str, is_kiro: bool = False) -> None:
        # get_pane_id, which terminal_service calls just before this, left the
        # block's session with the backend. Should it be gone by now, the block's
        # own ``block_created`` or view change maps it.
        session_id = self._backend.session_of(pane_id)
        if session_id is None:
            return
        with self._state_lock:
            self._by_block[pane_id] = (terminal_id, session_id)

    def unregister_terminal(self, terminal_id: str) -> None:
        """Forget a terminal; callable from any thread.

        The mapping is gone when this returns, so the ``block_closed`` event of
        a kill that follows it is ignored (``dismantle_terminal_runtime``
        unregisters before ``kill_window``). A pending retry and a running
        clear-pane check are cancelled on the loop.
        """
        self._forget(terminal_id)
        self._hold_checks.forget(terminal_id)
        self._on_loop(self._cancel_settle, terminal_id)

    def _forget(self, terminal_id: str) -> None:
        with self._state_lock:
            for block in [b for b, (t, _) in self._by_block.items() if t == terminal_id]:
                del self._by_block[block]
            self._last_state.pop(terminal_id, None)
            self._reports_status.discard(terminal_id)

    def _on_loop(self, fn: Callable[[str], None], arg: str) -> None:
        """Run ``fn(arg)`` now when on the service's loop (or it never started), else on it."""
        loop = self._loop
        try:
            running: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or loop is running:
            fn(arg)
            return
        try:
            loop.call_soon_threadsafe(fn, arg)
        except RuntimeError:  # loop closed: its tasks are gone with it
            pass

    def _at(self, block_id: str) -> Optional[Tuple[str, str]]:
        with self._state_lock:
            return self._by_block.get(block_id)

    def mapped(self) -> Dict[str, str]:
        """block id -> terminal id (tests and diagnostics)."""
        with self._state_lock:
            return {b: t for b, (t, _) in self._by_block.items()}

    def load_records(self, records: List[Dict[str, Any]], session_id: Optional[str] = None) -> None:
        """Map blocks from ``RexBackend.list_managed`` records.

        Without ``session_id`` (a fresh read of the whole server) the map is
        replaced. With it (a view change in that session) blocks are only added
        or moved, never dropped: Rex reports a closed block's view change
        before its ``block_closed``, and a detached block runs on out of view.
        A block leaves the map on ``block_closed``, its session's end, or
        ``unregister_terminal``.
        """
        fresh = {str(r["block_id"]): (str(r["terminal_id"]), str(r["session_id"])) for r in records}
        with self._state_lock:
            if session_id is None:
                self._by_block = fresh
            else:
                self._by_block.update(fresh)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            await self._follow()
        except asyncio.CancelledError:
            # Cancelled anywhere: mid-stream, mid-subscribe, or in the backoff sleep.
            for task in [*self._delivering.values(), *self._settling.values()]:
                task.cancel()
            self._hold_checks.cancel_all()
            raise

    async def _follow(self) -> None:
        delay = BACKOFF_START_S
        while True:
            sub = None
            try:
                # Subscribe first, then read the state: an event between the two
                # is seen twice, never missed (Rex keeps no sequence to replay).
                sub = await asyncio.to_thread(self._subscribe)
                records = await asyncio.to_thread(self._backend.list_managed)
                self.load_records(records)
                await asyncio.to_thread(self._reconcile)
                while True:
                    event = await asyncio.to_thread(sub.next_event, POLL_S)
                    delay = BACKOFF_START_S  # the stream is alive again
                    if event is not None:
                        await self.handle(event)
            except EOFError as exc:
                logger.warning("rex event stream ended (%s); reconnecting", exc)
            except Exception as exc:  # noqa: BLE001 - keep delivering after any failure
                logger.warning("rex event stream failed: %s; reconnecting", exc)
            finally:
                if sub is not None:
                    try:
                        sub.close()
                    except Exception:  # noqa: BLE001 - already broken
                        pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)

    async def handle(self, event: Dict[str, Any]) -> None:
        etype = event.get("type")
        payload = event.get("payload") or {}
        if etype == "session_destroyed":
            session_id = str(payload.get("session_id", ""))
            with self._state_lock:
                gone = [b for b, (_, s) in self._by_block.items() if s == session_id]
            for block in gone:
                await self._left(block)
            return
        if etype != "session_event":
            return  # server and client events
        session_id = str(payload.get("session_id", ""))
        inner = payload.get("event") or {}
        itype, data = inner.get("type"), inner.get("payload") or {}
        if itype == "block_event":
            await self._on_block_event(session_id, data)
        elif itype == "block_closed":
            await self._left(str(data.get("block_id", "")))
        elif itype in ("block_created", "session_view_changed"):
            # A new or relabeled block (adopt_terminal_window), or one moved in.
            await asyncio.to_thread(self._refresh_session, session_id)

    async def _on_block_event(self, session_id: str, data: Dict[str, Any]) -> None:
        block_id = str(data.get("block_id", ""))
        at = self._at(block_id)
        if at is None:
            return
        tid = at[0]
        name = data.get("name")
        if name == "program_status_changed":
            with self._state_lock:
                self._reports_status.add(tid)
            await self._on_status(tid, session_id, block_id)
        elif name == "child_exited":
            # A program that fails at once leaves its block open (Rex keeps it
            # for its error), so the exit, not only the close, ends the terminal.
            await self._finished(block_id, "terminal_finished")
        elif name in _ACTIVITY_EVENTS:
            with self._state_lock:
                reports = tid in self._reports_status
            if not reports:
                self._schedule_delivery(tid)

    def _refresh_session(self, session_id: str) -> None:
        try:
            records = self._backend.managed_in(session_id)
        except Exception as exc:  # noqa: BLE001 - the next view change or reconnect retries
            logger.debug("rex: could not re-read session %s: %s", session_id, exc)
            return
        self.load_records(records, session_id=session_id)

    async def _left(self, block_id: str) -> None:
        """A block is gone from its session: closed, or its tab moved to another one.

        Rex reports a moved tab as ``block_closed`` in the session it left,
        before any event of the session it went to. Only a block no session
        shows any more is finished; one that could not be looked for is kept,
        and the cleanup service removes its row once it is proven gone. The
        session a moved tab left is removed when that leaves it empty.
        """
        at = self._at(block_id)
        if at is None:
            return
        try:
            holder = await asyncio.to_thread(self._backend.session_holding, block_id)
        except Exception as exc:  # noqa: BLE001 - unknown is not absence
            logger.warning(
                "rex: block %s left its session and could not be looked for (%s); "
                "terminal %s is kept",
                block_id,
                exc,
                at[0],
            )
            return
        if holder is None:
            await self._finished(block_id, "terminal_finished")
            return
        with self._state_lock:
            if block_id in self._by_block:
                self._by_block[block_id] = (at[0], str(holder))
        if str(holder) != at[1]:
            # Rex keeps a session with no windows: one this tab was the last of goes.
            try:
                await asyncio.to_thread(self._backend.drop_empty_session, at[1])
            except Exception as exc:  # noqa: BLE001
                logger.debug("rex: could not look at session %s: %s", at[1], exc)

    async def _finished(self, block_id: str, reason: str) -> None:
        at = self._at(block_id)
        if at is None:
            return
        tid, session_id = at
        self.unregister_terminal(tid)
        try:
            await asyncio.to_thread(_teardown, tid, reason)
        except Exception as exc:  # noqa: BLE001 - one failed teardown must not stop the stream
            logger.error("Teardown failed for terminal %s: %s", tid, exc)
        # The block may still be open (kept after a quick failure): close it.
        try:
            await asyncio.to_thread(self._backend.close_block, session_id, block_id)
            await asyncio.to_thread(self._backend.drop_empty_session, session_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rex: could not close block %s: %s", block_id, exc)

    async def _on_status(self, tid: str, session_id: str, block_id: str) -> None:
        try:
            state = await asyncio.to_thread(self._backend.program_state, session_id, block_id)
        except Exception as exc:  # noqa: BLE001 - a later event or the sweep catches up
            logger.debug("rex: could not read status of %s: %s", tid, exc)
            return
        if state in ("working", "blocked"):
            self._cancel_settle(tid)
            _note_activity(tid)
        if state == "blocked":
            _note_dialog(tid)  # for the terminal's pane-check hold (#2126)
        mapped = REX_STATUS_TO_TERMINAL_STATUS.get(state) if isinstance(state, str) else None
        if mapped is not None:
            with self._state_lock:
                changed = self._last_state.get(tid) != mapped
                self._last_state[tid] = mapped
            if changed:
                await asyncio.to_thread(_record_status, tid, mapped)
        if state == "working":
            # A turn shorter than one sweep is seen only here.
            self._hold_checks.schedule(tid)
        if state in ("idle", "done"):
            self._schedule_delivery(tid)
            self._cancel_settle(tid)
            self._settling[tid] = asyncio.create_task(self._settle_then_deliver(tid))

    def _cancel_settle(self, tid: str) -> None:
        task = self._settling.pop(tid, None)
        if task is not None:
            task.cancel()

    async def _settle_then_deliver(self, tid: str) -> None:
        await asyncio.sleep(SETTLE_RETRY_S)
        if self._settling.get(tid) is asyncio.current_task():
            del self._settling[tid]
        self._schedule_delivery(tid)

    def _schedule_delivery(self, tid: str) -> None:
        if tid in self._delivering:
            self._deliver_again.add(tid)  # rerun once the current one ends
            return
        self._delivering[tid] = asyncio.create_task(self._delivery(tid))

    async def _delivery(self, tid: str) -> None:
        try:
            while True:
                try:
                    await asyncio.to_thread(self._deliver, tid)
                except Exception as exc:  # noqa: BLE001 - one failed delivery must not stop others
                    logger.error("Delivery failed for terminal %s: %s", tid, exc)
                if tid not in self._deliver_again:
                    return
                self._deliver_again.discard(tid)
        finally:
            self._delivering.pop(tid, None)

    async def drain(self) -> None:
        """Wait for every delivery and clear-pane check in flight (tests; reruns included)."""
        await self._hold_checks.drain()
        while self._delivering:
            await asyncio.gather(*list(self._delivering.values()), return_exceptions=True)

    def _reconcile(self) -> None:
        """Kill this server's live blocks that have no CAO row.

        Rows are not dropped here: Rex keeps no record of a finished block, so
        a row with no block may as well belong to another backend. The cleanup
        service proves absence per row with ``cleanup_terminal_exact``.
        """
        from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock

        try:
            sessions = {r["session"] for r in self._backend.list_managed()}
        except Exception as exc:  # noqa: BLE001 - unknown is not absence
            logger.warning("rex reconcile skipped: %s", exc)
            return
        for session in sorted(s for s in sessions if s):
            # The lock keeps a terminal being created here, block before row, alive.
            with session_lifecycle_lock(session):
                try:
                    # Any row, not only this session's: a terminal whose names
                    # could not be read is listed under its Rex session's label.
                    row_ids = _row_ids()
                    live = [r for r in self._backend.list_managed() if r["session"] == session]
                except Exception as exc:  # noqa: BLE001
                    logger.warning("rex reconcile skipped %s: %s", session, exc)
                    continue
                for record in live:
                    if record["terminal_id"] in row_ids:
                        continue
                    try:
                        self._backend.close_block(record["session_id"], record["block_id"])
                        self._backend.drop_empty_session(record["session_id"])
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("rex: could not kill orphan %s: %s", record["block_id"], exc)
