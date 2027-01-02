"""RexInboxService: Rex server events drive delivery, status and teardown."""

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import rex_inbox_service as mod
from cli_agent_orchestrator.services.rex_inbox_service import RexInboxService

SID = "session:1"


def rec(block, tid, session="cao-a", session_id=SID, window="w1"):
    return {
        "session_id": session_id,
        "session": session,
        "window_id": "window:" + block,
        "window": window,
        "block_id": block,
        "terminal_id": tid,
    }


def block_ev(block, name, session_id=SID, **payload):
    return {
        "type": "session_event",
        "payload": {
            "session_id": session_id,
            "event": {
                "type": "block_event",
                "payload": {"block_id": block, "name": name, "payload": payload},
            },
        },
    }


def session_ev(etype, session_id=SID, **payload):
    return {
        "type": "session_event",
        "payload": {"session_id": session_id, "event": {"type": etype, "payload": payload}},
    }


def status(block, state, backend):
    """A program_status_changed event; the backend then reads ``state``."""
    backend.program_state.return_value = state
    return block_ev(block, "program_status_changed", id="", reason="report")


@pytest.fixture
def env(monkeypatch):
    backend = MagicMock()
    backend.list_managed.return_value = []
    backend.managed_in.return_value = []
    backend.session_of.return_value = None
    backend.session_holding.return_value = None  # a block that left its session is closed
    deliver = MagicMock()
    deleted = []
    monkeypatch.setattr(mod, "_teardown", lambda tid, reason: deleted.append((tid, reason)))
    recorded = []
    monkeypatch.setattr(mod, "_record_status", lambda tid, st: recorded.append((tid, st)))
    activity = []
    monkeypatch.setattr(mod, "_note_activity", lambda tid: activity.append(tid))
    svc = RexInboxService(backend, deliver)
    svc.load_records([rec("b1", "aaaa0001")])
    return svc, backend, deliver, deleted, recorded, activity


def run(svc, *events):
    async def go():
        for e in events:
            await svc.handle(e)
        await svc.drain()
        for task in list(svc._settling.values()):
            task.cancel()

    asyncio.run(go())


def test_idle_and_done_deliver_and_record(env):
    svc, backend, deliver, _, recorded, activity = env

    async def go():
        for state in ("working", "done", "idle"):
            await svc.handle(status("b1", state, backend))
            await svc.drain()
        for task in list(svc._settling.values()):
            task.cancel()

    asyncio.run(go())
    assert [c.args[0] for c in deliver.call_args_list] == ["aaaa0001", "aaaa0001"]
    assert recorded == [
        ("aaaa0001", TerminalStatus.PROCESSING),
        ("aaaa0001", TerminalStatus.COMPLETED),
        ("aaaa0001", TerminalStatus.IDLE),
    ]
    assert activity == ["aaaa0001"]
    backend.program_state.assert_called_with(SID, "b1")


def test_same_state_recorded_once(env):
    svc, backend, _, _, recorded, _ = env
    run(svc, status("b1", "working", backend), status("b1", "working", backend))
    assert recorded == [("aaaa0001", TerminalStatus.PROCESSING)]


def test_a_dialog_is_noted_and_new_work_checks_the_pane(env, monkeypatch):
    svc, backend, *_ = env
    noted, checked = [], []
    monkeypatch.setattr(mod, "_note_dialog", noted.append)
    monkeypatch.setattr(svc._hold_checks, "schedule", checked.append)
    run(svc, status("b1", "blocked", backend))
    assert (noted, checked) == (["aaaa0001"], [])
    run(svc, status("b1", "working", backend))
    assert (noted, checked) == (["aaaa0001"], ["aaaa0001"])


@pytest.mark.parametrize("state", ["error", None])
def test_error_or_cleared_status_neither_records_nor_delivers(env, state):
    svc, backend, deliver, _, recorded, _ = env
    run(svc, status("b1", state, backend))
    assert recorded == [] and deliver.call_count == 0


def test_status_read_failure_is_skipped(env):
    svc, backend, deliver, _, recorded, _ = env
    backend.program_state.side_effect = RuntimeError("gone")
    run(svc, block_ev("b1", "program_status_changed"))
    assert recorded == [] and deliver.call_count == 0


def test_unmapped_block_is_ignored(env):
    svc, backend, deliver, deleted, recorded, _ = env
    run(
        svc,
        status("users-block", "idle", backend),
        block_ev("users-block", "child_exited", exit_code=0),
        session_ev("block_closed", block_id="users-block"),
    )
    assert deliver.call_count == 0 and deleted == [] and recorded == []
    backend.close_block.assert_not_called()


def test_title_change_delivers_for_agents_without_native_status(env):
    svc, backend, deliver, *_ = env
    run(svc, block_ev("b1", "title_changed"), block_ev("b1", "process_changed"))
    assert deliver.call_count == 2


def test_title_change_is_ignored_once_the_agent_reports_status(env):
    svc, backend, deliver, *_ = env
    run(svc, status("b1", "working", backend), block_ev("b1", "title_changed"))
    assert deliver.call_count == 0


@pytest.mark.parametrize(
    "event",
    [
        block_ev("b1", "child_exited", exit_code=0),
        session_ev("block_closed", block_id="b1"),
        {"type": "session_destroyed", "payload": {"session_id": SID}},
    ],
)
def test_exit_close_or_destroy_tears_down(env, event):
    svc, backend, _, deleted, *_ = env
    run(svc, event)
    assert deleted == [("aaaa0001", "terminal_finished")]
    assert svc.mapped() == {}
    backend.close_block.assert_called_once_with(SID, "b1")
    backend.drop_empty_session.assert_called_once_with(SID)


def test_failed_teardown_does_not_stop_the_stream(env, monkeypatch):
    svc, backend, deliver, *_ = env
    svc.load_records([rec("b1", "aaaa0001"), rec("b2", "aaaa0002")])

    def boom(tid, reason):
        raise RuntimeError("db down")

    monkeypatch.setattr(mod, "_teardown", boom)
    backend.close_block.side_effect = RuntimeError("gone")
    run(svc, session_ev("block_closed", block_id="b1"), status("b2", "idle", backend))
    deliver.assert_called_with("aaaa0002")


def test_failed_delivery_does_not_stop_the_stream(env):
    svc, backend, deliver, *_ = env
    deliver.side_effect = [RuntimeError("x"), None]
    run(svc, status("b1", "idle", backend), status("b1", "done", backend))
    assert deliver.call_count == 2


def test_slow_delivery_coalesces_and_does_not_block_events(env):
    svc, backend, deliver, deleted, *_ = env
    svc.load_records([rec("b1", "aaaa0001"), rec("b2", "aaaa0002")])
    release = threading.Event()
    seen = []

    def slow(tid):
        seen.append(tid)
        assert release.wait(5)

    deliver.side_effect = slow

    async def go():
        await svc.handle(status("b1", "idle", backend))
        await svc.handle(session_ev("block_closed", block_id="b2"))
        assert deleted == [("aaaa0002", "terminal_finished")]
        await svc.handle(status("b1", "done", backend))
        await svc.handle(status("b1", "idle", backend))
        release.set()
        await svc.drain()
        for task in list(svc._settling.values()):
            task.cancel()

    asyncio.run(go())
    assert seen == ["aaaa0001", "aaaa0001"]


def test_view_change_rereads_only_that_session(env):
    svc, backend, *_ = env
    svc.load_records([rec("b1", "aaaa0001"), rec("x1", "bbbb0001", session_id="session:2")])
    backend.managed_in.return_value = [rec("b3", "aaaa0003")]
    run(svc, session_ev("session_view_changed", revision=7))
    backend.managed_in.assert_called_once_with(SID)
    # b1 is out of view but stays mapped until its block_closed.
    assert svc.mapped() == {"b1": "aaaa0001", "x1": "bbbb0001", "b3": "aaaa0003"}


def test_a_block_closed_from_outside_tears_down(env):
    """Rex's order for a closed tab: window_closed, the view change, then block_closed."""
    svc, backend, _, deleted, *_ = env
    backend.managed_in.return_value = []  # the view no longer holds b1
    run(
        svc,
        session_ev("window_closed", window_id="window:b1"),
        session_ev("session_view_changed", revision=19),
        session_ev("block_closed", block_id="b1"),
    )
    assert deleted == [("aaaa0001", "terminal_finished")]
    assert svc.mapped() == {}


def test_a_tab_moved_to_another_session_keeps_its_terminal(env):
    """Rex's order for a moved tab: closed in the session it left, then created in the other."""
    svc, backend, _, deleted, *_ = env
    backend.session_holding.return_value = "session:2"
    backend.managed_in.side_effect = lambda sid: (
        [rec("b1", "aaaa0001", session_id="session:2")] if sid == "session:2" else []
    )
    run(
        svc,
        session_ev("window_closed", window_id="window:b1"),
        session_ev("session_view_changed", revision=2),
        session_ev("block_closed", block_id="b1"),
    )
    assert deleted == []
    backend.close_block.assert_not_called()
    assert svc._at("b1") == ("aaaa0001", "session:2")
    backend.drop_empty_session.assert_called_once_with(SID)  # the session it left, if empty
    run(
        svc,
        session_ev("block_created", session_id="session:2", block_id="b1"),
        session_ev("session_view_changed", session_id="session:2", revision=4),
        status("b1", "idle", backend),
    )
    assert svc.mapped() == {"b1": "aaaa0001"}
    # Closed for good later, in the session it moved to.
    backend.session_holding.return_value = None
    run(svc, session_ev("block_closed", session_id="session:2", block_id="b1"))
    assert deleted == [("aaaa0001", "terminal_finished")]
    backend.close_block.assert_called_once_with("session:2", "b1")


def test_a_session_destroyed_after_its_tab_moved_out_keeps_the_terminal(env):
    svc, backend, _, deleted, *_ = env
    backend.session_holding.return_value = "session:2"
    run(svc, {"type": "session_destroyed", "payload": {"session_id": SID}})
    assert deleted == []
    assert svc._at("b1") == ("aaaa0001", "session:2")


def test_a_block_that_cannot_be_looked_for_is_kept(env, caplog):
    svc, backend, _, deleted, *_ = env
    backend.session_holding.side_effect = RuntimeError("server unreachable")
    with caplog.at_level("WARNING"):
        run(svc, session_ev("block_closed", block_id="b1"))
    assert deleted == []
    assert svc.mapped() == {"b1": "aaaa0001"}
    assert "terminal aaaa0001 is kept" in caplog.text


def test_block_created_maps_new_terminal(env):
    svc, backend, *_ = env
    backend.managed_in.return_value = [rec("b1", "aaaa0001"), rec("b2", "aaaa0002")]
    run(svc, session_ev("block_created", block_id="b2"))
    assert svc.mapped() == {"b1": "aaaa0001", "b2": "aaaa0002"}


def test_failed_view_reread_keeps_the_map(env):
    svc, backend, *_ = env
    backend.managed_in.side_effect = RuntimeError("down")
    run(svc, session_ev("session_view_changed", revision=7))
    assert svc.mapped() == {"b1": "aaaa0001"}


def test_server_and_client_events_are_ignored(env):
    svc, backend, deliver, *_ = env
    run(
        svc,
        {"type": "client_joined", "payload": {}},
        session_ev("client_connected", client_id="c"),
        {"type": "session_created", "payload": {"session": {}}},
    )
    assert deliver.call_count == 0
    backend.managed_in.assert_not_called()


def test_register_uses_the_backends_session_and_unregister_forgets(env):
    svc, backend, *_ = env
    backend.session_of.return_value = "session:9"
    svc.register_terminal("aaaa0005", "b5", is_kiro=True)
    assert svc._by_block["b5"] == ("aaaa0005", "session:9")
    svc.unregister_terminal("aaaa0005")
    assert "b5" not in svc.mapped()


def test_a_block_the_backend_lost_track_of_waits_for_its_view_change(env):
    svc, backend, _, deleted, *_ = env
    svc.register_terminal("aaaa0006", "b6")
    assert "b6" not in svc.mapped()
    backend.managed_in.return_value = [rec("b6", "aaaa0006", session_id="session:6")]
    run(
        svc,
        session_ev("block_created", session_id="session:6", block_id="b6"),
        block_ev("b6", "child_exited", session_id="session:6"),
    )
    assert deleted == [("aaaa0006", "terminal_finished")]
    backend.close_block.assert_called_once_with("session:6", "b6")


def test_unregister_before_kill_ignores_its_close(env):
    """dismantle_terminal_runtime unregisters before kill_window."""
    svc, backend, _, deleted, *_ = env
    svc.unregister_terminal("aaaa0001")
    run(svc, session_ev("block_closed", block_id="b1"))
    assert deleted == []


def test_settle_retry_outlasts_the_provider_flush_wait():
    # providers/base.py waits 10 s after native idle/done before COMPLETED.
    assert mod.SETTLE_RETRY_S > 10.0


class TestSettleRetry:
    @pytest.fixture(autouse=True)
    def fast(self, monkeypatch):
        monkeypatch.setattr(mod, "SETTLE_RETRY_S", 0.05)

    @staticmethod
    def run_and_wait(svc, *events):
        async def go():
            for e in events:
                await svc.handle(e)
            await asyncio.sleep(0.3)
            await svc.drain()

        asyncio.run(go())

    def test_delivers_again_after_the_flush_wait(self, env):
        svc, backend, deliver, *_ = env
        self.run_and_wait(svc, status("b1", "idle", backend))
        assert deliver.call_count == 2

    @pytest.mark.parametrize("state", ["working", "blocked"])
    def test_new_work_cancels_the_retry(self, env, state):
        svc, backend, deliver, *_ = env

        async def go():
            await svc.handle(status("b1", "idle", backend))
            await svc.handle(status("b1", state, backend))
            await asyncio.sleep(0.3)
            await svc.drain()

        asyncio.run(go())
        assert deliver.call_count == 1

    def test_close_cancels_the_retry(self, env):
        svc, backend, deliver, *_ = env

        async def go():
            await svc.handle(status("b1", "idle", backend))
            await svc.handle(session_ev("block_closed", block_id="b1"))
            await asyncio.sleep(0.3)
            await svc.drain()

        asyncio.run(go())
        assert deliver.call_count == 1


class TestCallsFromWorkerThreads:
    """terminal_service registers and unregisters from worker threads (the API
    runs delete_terminal in asyncio.to_thread) while the loop handles events."""

    def test_unregister_from_a_worker_thread_cancels_on_the_loop(self, env):
        svc, backend, deliver, *_ = env

        async def go():
            svc._loop = asyncio.get_running_loop()
            await svc.handle(status("b1", "idle", backend))
            await svc.drain()
            settle = svc._settling["aaaa0001"]
            worker = threading.Thread(target=svc.unregister_terminal, args=("aaaa0001",))
            worker.start()
            worker.join(5)
            assert svc.mapped() == {}
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(settle, 1)

        asyncio.run(go())
        assert deliver.call_count == 1


# --- the stream ---


class _Sub:
    def __init__(self, items):
        self.items = list(items)
        self.closed = False

    def next_event(self, timeout):
        if not self.items:
            raise EOFError("ended")
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        self.closed = True


def test_reconnect_backoff(env, monkeypatch):
    svc = env[0]
    sleeps = []
    subs = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 6:
            raise asyncio.CancelledError

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(svc, "_reconcile", lambda: None)

    def subscribe():
        subs.append(_Sub([]))
        return subs[-1]

    svc._subscribe = subscribe
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(svc.start())
    assert sleeps == [1, 2, 4, 8, 16, 30]
    assert all(s.closed for s in subs)


def test_backoff_resets_after_the_stream_answers(env, monkeypatch):
    svc = env[0]
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(svc, "_reconcile", lambda: None)
    batches = [[], [None], []]  # None: a quiet poll, the child is alive
    svc._subscribe = lambda: _Sub(batches.pop(0))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(svc.start())
    assert sleeps == [1, 1, 2]


def test_failed_subscribe_backs_off(env, monkeypatch):
    svc = env[0]
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)

    def subscribe():
        raise RuntimeError("no server")

    svc._subscribe = subscribe
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(svc.start())
    assert sleeps == [1, 2]


def test_connect_subscribes_then_loads_and_reconciles(env, monkeypatch):
    svc, backend, deliver, *_ = env
    order = []
    reconciled = []

    async def fake_sleep(s):
        await asyncio.shield(svc.drain())
        raise asyncio.CancelledError

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(svc, "_reconcile", lambda: reconciled.append(dict(svc.mapped())))

    def list_managed():
        order.append("list")
        return [rec("b6", "aaaa0006")]

    backend.list_managed.side_effect = list_managed
    backend.program_state.return_value = "working"

    def subscribe():
        order.append("subscribe")
        return _Sub([block_ev("b6", "program_status_changed")])

    svc._subscribe = subscribe
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(svc.start())
    assert order == ["subscribe", "list"]
    assert reconciled == [{"b6": "aaaa0006"}]


def test_cancel_during_backoff_cancels_pending_tasks(env, monkeypatch):
    svc = env[0]

    async def cancelled_sleep(s):
        raise asyncio.CancelledError

    def subscribe():
        raise RuntimeError("down")

    svc._subscribe = subscribe

    async def go():
        delivery = asyncio.create_task(asyncio.Event().wait())
        settle = asyncio.create_task(asyncio.Event().wait())
        svc._delivering["aaaa0001"] = delivery
        svc._settling["aaaa0001"] = settle
        monkeypatch.setattr(mod.asyncio, "sleep", cancelled_sleep)
        with pytest.raises(asyncio.CancelledError):
            await svc.start()
        for task in (delivery, settle):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)

    asyncio.run(go())


# --- reconcile ---


class TestReconcile:
    @pytest.fixture
    def rows(self, monkeypatch):
        table = {}
        monkeypatch.setattr(mod, "_row_ids", lambda: {t for ids in table.values() for t in ids})
        return table

    def test_kills_live_blocks_without_rows_only(self, env, rows):
        svc, backend, *_ = env
        rows["cao-a"] = ["aaaa0001"]
        backend.list_managed.return_value = [
            rec("b1", "aaaa0001"),
            rec("b2", "aaaa0002"),
            rec("b3", "aaaa0003", session="cao-b", session_id="session:2"),
        ]
        svc._reconcile()
        killed = sorted(c.args for c in backend.close_block.call_args_list)
        assert killed == [(SID, "b2"), ("session:2", "b3")]

    def test_a_tab_moved_to_another_session_keeps_its_terminal(self, env, rows):
        """The row keeps the session CAO made it in; the block is wherever the user put it."""
        svc, backend, *_ = env
        rows["cao-a"] = ["aaaa0001"]
        backend.list_managed.return_value = [
            rec("b1", "aaaa0001", session="mine", session_id="session:9")
        ]
        svc._reconcile()
        backend.close_block.assert_not_called()

    def test_listing_failure_kills_nothing(self, env, rows):
        svc, backend, *_ = env
        backend.list_managed.side_effect = RuntimeError("down")
        svc._reconcile()
        backend.close_block.assert_not_called()

    def test_rows_without_blocks_are_left_to_cleanup(self, env, rows, monkeypatch):
        svc, backend, _, deleted, *_ = env
        rows["cao-a"] = ["aaaa0001", "aaaa0009"]
        backend.list_managed.return_value = [rec("b1", "aaaa0001")]
        svc._reconcile()
        assert deleted == []
        backend.close_block.assert_not_called()
