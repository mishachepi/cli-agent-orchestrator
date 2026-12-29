import shutil
import stat
import tempfile
import threading
from pathlib import Path
from test.backends.fake_rex import FakeRex
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cli_agent_orchestrator.backends import rex_backend
from cli_agent_orchestrator.backends.app_common import cao_home_label
from cli_agent_orchestrator.backends.base import (
    InputNotSentError,
    TerminalBackendError,
    TerminalCleanupOutcome,
    TerminalNotFoundError,
)
from cli_agent_orchestrator.backends.factory import ConfigurationError
from cli_agent_orchestrator.backends.rex_backend import (
    FLAVOR,
    SOCKET_PATH_MAX_BYTES,
    RexBackend,
    aggregate_program_status,
    block_label,
    shell_in_front,
    socket_address,
    terminal_id_from_label,
)
from cli_agent_orchestrator.clients import rex_cli
from cli_agent_orchestrator.clients.rex_cli import TESTED_API_REVISION, RexApiError
from cli_agent_orchestrator.models.terminal import TerminalStatus

# A server the user named in terminal.rex_server: CAO uses it and never starts it.
SERVER = "unix:///named/rex.sock"


@pytest.fixture
def rex():
    return FakeRex()


@pytest.fixture
def rows(monkeypatch):
    """CAO's terminal rows: terminal id -> (session name, window name)."""
    known = {}
    monkeypatch.setattr(rex_backend, "row_names", lambda: dict(known))
    return known


@pytest.fixture
def backend(rex, rows, monkeypatch):
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.mcp_resolution.cao_server_env",
        lambda: {"CAO_API": "http://x"},
    )
    monkeypatch.setattr(rex_backend, "RESUME_WAIT_S", 0)  # one look at a restored terminal
    return RexBackend(client=rex, server=SERVER)


@pytest.fixture
def home(monkeypatch):
    """A CAO home short enough to hold a socket (pytest's tmp_path is not, on macOS)."""
    path = Path(tempfile.mkdtemp(prefix="cao"))
    monkeypatch.setattr("cli_agent_orchestrator.constants.CAO_HOME_DIR", path)
    yield path
    shutil.rmtree(path, ignore_errors=True)


def label(tid):
    return block_label(cao_home_label(), tid)


AGENT = {"foreground": {"pid": 200, "name": "2.1.348", "cwd": "/tmp"}}


def _blob_reads(rex):
    return [p for m, p in rex.calls if m == "block.method" and p["method"] == "blob_read"]


class TestServerIdentity:
    """Block labels carry this server's identity."""

    def test_block_label_round_trips_and_rejects_other_homes(self):
        assert block_label("h1", "aaaa0001") == "cao:h1:aaaa0001"
        assert terminal_id_from_label("cao:h1:aaaa0001", "h1") == "aaaa0001"
        assert terminal_id_from_label("cao:h2:aaaa0001", "h1") is None
        for other in (None, 7, "shell", "cao:h1:", "cao:h1:a:b", "x:h1:aaaa0001"):
            assert terminal_id_from_label(other, "h1") is None


class TestOwnServer:
    """The server CAO runs for itself: starting it, what it restored, its API revision."""

    def test_cao_uses_its_own_server_by_default(self, rex, home):
        backend = RexBackend(client=rex)
        assert backend.server == f"unix://{home}/rex/cao.sock"
        assert rex.started_state_dir is None  # it answered: nothing to start

    def test_its_own_server_is_started_when_none_answers(self, rex, home, caplog):
        rex.down = True
        with caplog.at_level("INFO", logger="cli_agent_orchestrator.backends.rex_backend"):
            backend = RexBackend(client=rex)
        assert rex.started_state_dir == str(home / "rex" / "state")
        assert stat.S_IMODE((home / "rex").stat().st_mode) == 0o700
        drop = rex.started_with_env
        assert drop is not None
        # The same keys herdr-app keeps out of its core; CAO_* settings stay.
        assert drop("CLAUDECODE") and drop("CODEX_HOME")
        assert not drop("PATH") and not drop("HOME") and not drop("CAO_LOG_LEVEL")
        assert f"rex: started CAO's server at {backend.server}" in caplog.messages

    def test_its_own_server_that_does_not_come_up_is_a_configuration_error(self, rex, home):
        rex.down = True
        rex.start_brings_up = False
        with pytest.raises(ConfigurationError, match="does not answer"):
            RexBackend(client=rex)

    def test_a_started_server_has_its_restored_terminals_watched(self, rex, home, monkeypatch):
        """Rex restores the saved sessions of a server CAO starts."""
        sid = rex.add_session("cao-proj")
        rex.add_window(sid, "sup", label("aaaa0001"))
        rex.down = True
        seen, daemon, done = [], [], threading.Event()

        def watch(self, records):
            seen.extend(records)
            daemon.append(threading.current_thread().daemon)
            done.set()

        monkeypatch.setattr(RexBackend, "close_unresumed", watch)
        RexBackend(client=rex)
        assert done.wait(5)
        assert [r["terminal_id"] for r in seen] == ["aaaa0001"]
        # A `cao` command that started the server waits for the cleanup before it exits.
        assert daemon == [False]

    def test_a_server_that_already_runs_has_nothing_restored(self, rex, home, monkeypatch):
        sid = rex.add_session("cao-proj")
        rex.add_window(sid, "sup", label("aaaa0001"))
        monkeypatch.setattr(
            RexBackend, "close_unresumed", lambda self, records: pytest.fail("watched")
        )
        RexBackend(client=rex)
        assert rex.calls_to("session.list") == []

    def test_restored_terminals_without_an_agent_are_closed(self, backend, rex, caplog):
        """A restored terminal Rex could not resume is a bare shell under a CAO label."""
        mixed = rex.add_session("cao-mixed")
        back = rex.add_window(mixed, "sup", label("aaaa0001"), process=AGENT)
        rex.add_window(mixed, "dev", label("aaaa0002"))
        dead = rex.add_session("cao-dead")
        rex.add_window(dead, "sup", label("aaaa0003"))
        users = rex.add_session("mine")
        rex.add_window(users, "shell", "shell")
        with caplog.at_level("WARNING", logger="cli_agent_orchestrator.backends.rex_backend"):
            closed = backend.close_unresumed(backend.list_managed())
        assert sorted(closed) == ["aaaa0002", "aaaa0003"]
        assert [r["terminal_id"] for r in backend.list_managed()] == ["aaaa0001"]
        assert rex.block(back["block_id"])  # the resumed agent's terminal stays
        assert dead not in rex.sessions and users in rex.sessions
        assert any("no agent came back in restored terminal aaaa0003" in m for m in caplog.messages)

    def test_a_restored_agent_may_take_a_moment_to_start(self, backend, rex, monkeypatch):
        """Rex runs the agent from the shell: the shell is in front until its startup files end."""
        sid = rex.add_session("cao-proj")
        block = rex.add_window(sid, "sup", label("aaaa0001"))
        looks = []

        def sleep(seconds):
            looks.append(seconds)
            if len(looks) == 2:
                block["process"] = AGENT

        monkeypatch.setattr(rex_backend, "RESUME_WAIT_S", 60)
        monkeypatch.setattr(rex_backend, "RESUME_POLL_S", 0.5)
        monkeypatch.setattr(rex_backend.time, "sleep", sleep)
        assert backend.close_unresumed(backend.list_managed()) == []
        assert looks == [0.5, 0.5]
        assert rex.block(block["block_id"])

    def test_a_restored_terminal_with_no_front_process_yet_is_looked_at_again(
        self, backend, rex, monkeypatch
    ):
        """No front process is not an agent: the shell that shows up later is closed."""
        sid = rex.add_session("cao-proj")
        block = rex.add_window(sid, "sup", label("aaaa0001"))
        shell = block["process"]
        block["process"] = {}
        clock = [0.0]

        def sleep(seconds):
            clock[0] += 50
            block["process"] = shell

        monkeypatch.setattr(rex_backend, "RESUME_WAIT_S", 60)
        monkeypatch.setattr(rex_backend.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(rex_backend.time, "sleep", sleep)
        assert backend.close_unresumed(backend.list_managed()) == ["aaaa0001"]

    def test_a_restored_terminal_that_cannot_be_read_is_left_alone(self, backend, rex):
        sid = rex.add_session("cao-proj")
        block = rex.add_window(sid, "sup", label("aaaa0001"))
        records = backend.list_managed()
        rex.fail_methods["block.method"] = "internal"
        assert backend.close_unresumed(records) == []
        assert rex.block(block["block_id"])
        # One that went away while Rex restored it needs nothing.
        rex.fail_methods["block.method"] = "not_found"
        assert backend.close_unresumed(records) == []

    def test_a_server_lost_while_closing_restored_terminals_is_only_logged(
        self, backend, rex, caplog
    ):
        sid = rex.add_session("cao-proj")
        rex.add_window(sid, "sup", label("aaaa0001"))
        records = backend.list_managed()
        rex.fail_methods["block.close"] = "internal"
        with caplog.at_level("WARNING", logger="cli_agent_orchestrator.backends.rex_backend"):
            assert backend.close_unresumed(records) == []
        assert any("could not close the restored terminals" in m for m in caplog.messages)

    def test_restored_terminals_that_cannot_be_listed_are_only_logged(self, rex, home, caplog):
        rex.down = True
        rex.fail_methods["session.list"] = "internal"
        with caplog.at_level("WARNING", logger="cli_agent_orchestrator.backends.rex_backend"):
            RexBackend(client=rex)
        assert any("could not list the restored terminals" in m for m in caplog.messages)

    def test_a_named_server_is_never_started(self, rex):
        """CAO starts only its own server, never one the user named (their own included)."""
        rex.down = True
        with pytest.raises(ConfigurationError, match=f"no Rex server answers at {SERVER}"):
            RexBackend(client=rex, server=SERVER)
        assert rex.started_state_dir is None

    def test_a_cao_home_too_long_for_a_socket_is_a_configuration_error(self, rex, monkeypatch):
        long_home = Path("/" + "h" * SOCKET_PATH_MAX_BYTES)
        monkeypatch.setattr("cli_agent_orchestrator.constants.CAO_HOME_DIR", long_home)
        with pytest.raises(ConfigurationError, match="shorter CAO_HOME_DIR"):
            RexBackend(client=rex)
        assert rex.calls == [] and rex.started_state_dir is None

    def test_it_knows_whether_the_server_is_its_own(self, rex, home, backend):
        assert RexBackend(client=rex).own_server
        assert not backend.own_server

    def test_socket_address_escapes_the_path(self):
        assert socket_address(Path("/a b/rex/cao.sock")) == "unix:///a%20b/rex/cao.sock"

    def test_the_tested_api_revision_is_logged_without_a_warning(self, rex, caplog):
        assert rex.api_revision == TESTED_API_REVISION
        with caplog.at_level("INFO", logger=rex_cli.__name__):
            RexBackend(client=rex, server=SERVER)
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
            ("INFO", f"rex: server API revision {TESTED_API_REVISION}")
        ]

    def test_another_api_revision_is_a_warning_and_cao_still_runs(self, rex, caplog):
        rex.api_revision = TESTED_API_REVISION + 3
        with caplog.at_level("INFO", logger=rex_cli.__name__):
            backend = RexBackend(client=rex, server=SERVER)
        (record,) = caplog.records
        assert record.levelname == "WARNING"
        assert f"tested against revision {TESTED_API_REVISION}" in record.getMessage()
        assert backend.list_sessions() == []

    def test_a_started_server_has_its_api_revision_checked_too(self, rex, home, caplog):
        rex.down = True
        rex.api_revision = TESTED_API_REVISION + 1
        with caplog.at_level("WARNING", logger=rex_cli.__name__):
            RexBackend(client=rex)
        assert len(caplog.records) == 1


class TestLifecycle:
    """Creating, listing and killing sessions and terminals."""

    def test_create_session_and_window(self, backend, rex, tmp_path):
        assert backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path)) == "sup"
        assert (
            backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path), extra_env={"FOO": "1"})
            == "w1"
        )
        created = rex.calls_to("session.create")[0]
        assert created["label"] == "cao-a"
        first = created["initial_windows"][0]
        assert first["window_label"] == "sup"
        window = rex.calls_to("session.new_window")[0]
        assert window["focus"] is False and window["window_label"] == "w1"
        # No idempotency key: Rex would answer a second create of the same terminal
        # id (a restored terminal) with the first call's, now destroyed, result.
        assert "idempotency_key" not in window and "idempotency_key" not in created
        for layout, tid in ((first["layout"], "aaaa0001"), (window["layout"], "aaaa0002")):
            block = layout["block"]
            assert block["flavor"] == FLAVOR
            assert block["label"] == label(tid)
            opts = block["options"]
            assert opts["cwd"] == str(tmp_path)
            assert opts["size"] == {"columns": 220, "rows": 50}
            assert opts["env"]["CAO_TERMINAL_ID"] == tid
            assert opts["env"]["CAO_SESSION_NAME"] == "cao-a"
            assert opts["env"]["HISTFILE"] == "/dev/null"
            assert opts["env"]["CAO_API"] == "http://x"
            assert opts["env"]["REX_SERVER"] == SERVER  # `rex` in the terminal reaches this server
            assert "command" not in opts
        assert window["layout"]["block"]["options"]["env"]["FOO"] == "1"
        assert len(rex.sessions) == 1

    def test_window_shell_becomes_the_command(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path), window_shell="exec agent")
        opts = rex.calls_to("session.new_window")[0]["layout"]["block"]["options"]
        assert opts["command"] == ["/bin/sh", "-c", "exec agent"]

    def test_identity_env_wins_over_extra_env(self, backend, rex, tmp_path):
        backend.create_session(
            "cao-a", "sup", "aaaa0001", str(tmp_path), extra_env={"CAO_TERMINAL_ID": "evil"}
        )
        env = rex.calls_to("session.create")[0]["initial_windows"][0]["layout"]["block"]["options"][
            "env"
        ]
        assert env["CAO_TERMINAL_ID"] == "aaaa0001"

    def test_missing_working_directory_is_refused(self, backend, rex, tmp_path):
        with pytest.raises(ValueError, match="does not exist"):
            backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path / "nope"))
        assert not rex.calls_to("session.create")

    def test_second_session_with_the_same_name_is_refused(self, backend, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        with pytest.raises(TerminalBackendError, match="already exists"):
            backend.create_session("cao-a", "sup", "aaaa0009", str(tmp_path))

    def test_users_session_with_the_same_label_is_not_ours(self, backend, rex, tmp_path):
        sid = rex.add_session("cao-a")
        users = rex.add_window(sid, "shell", "shell")
        assert backend.session_exists("cao-a") is False
        with pytest.raises(TerminalNotFoundError):
            backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        assert len(rex.sessions) == 2
        backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        assert [w["label"] for w in rex.sessions[sid]["windows"]] == ["shell"]
        assert users["label"] == "shell"

    def test_scans_only_read_the_users_sessions(self, backend, rex, tmp_path):
        mine = rex.add_session("notes")
        rex.add_window(mine, "shell", "shell")
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.list_managed()
        methods = {m for m, p in rex.calls if p.get("session_id") == mine}
        assert methods == {"session.view"}

    def test_create_window_in_a_missing_session(self, backend, tmp_path):
        with pytest.raises(TerminalNotFoundError):
            backend.create_window("cao-x", "w1", "aaaa0002", str(tmp_path))

    def test_create_window_in_ambiguous_session_is_refused(self, backend, rex, tmp_path):
        for _ in range(2):
            sid = rex.add_session("cao-a")
            rex.add_window(sid, "x", label("aaaa000" + str(len(rex.sessions))))
        with pytest.raises(TerminalBackendError, match="2 Rex sessions"):
            backend.create_window("cao-a", "w1", "aaaa0009", str(tmp_path))

    def test_lists_only_this_servers_terminals(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        other = rex.add_session("cao-b")
        rex.add_window(other, "sup", "cao:someoneelse:bbbb0001")
        mine = rex.add_session("notes")
        rex.add_window(mine, "shell", "shell")
        assert [s["name"] for s in backend.list_sessions()] == ["cao-a"]
        managed = backend.list_managed()
        assert [(r["session"], r["window"], r["terminal_id"]) for r in managed] == [
            ("cao-a", "sup", "aaaa0001")
        ]
        assert backend.session_exists("cao-b") is False

    def test_session_exists_hides_errors_but_strict_raises(self, backend, rex):
        rex.fail_methods["session.list"] = "internal"
        assert backend.session_exists("cao-a") is False
        assert backend.list_sessions() == []
        with pytest.raises(TerminalBackendError):
            backend.session_exists_strict("cao-a")

    def test_session_destroyed_between_list_and_view_is_skipped(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        original = rex.call

        def call(method, params=None, timeout=15.0):
            if method == "session.view":
                raise RexApiError("session_not_found", "gone")
            return original(method, params, timeout)

        rex.call = call
        assert backend.list_managed() == []

    def test_kill_window_closes_the_block_and_empty_session(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        assert backend.kill_window("cao-a", "w1") is True
        assert backend.kill_window("cao-a", "w1") is False
        assert len(rex.sessions) == 1
        assert backend.kill_window("cao-a", "sup") is True
        assert rex.sessions == {}

    def test_kill_session_keeps_a_users_block_and_its_session(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        sid = next(iter(rex.sessions))
        rex.add_window(sid, "mine", "shell")
        assert backend.kill_session("cao-a") is True
        assert sid in rex.sessions
        assert [w["label"] for w in rex.sessions[sid]["windows"]] == ["mine"]
        assert backend.kill_session("cao-a") is False

    def test_kill_session_reports_false_when_a_block_survives(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.unclosable.add(backend.get_pane_id("aaaa0001"))
        assert backend.kill_session("cao-a") is False


class TestRenamedAndMoved:
    """The user renames tabs and sessions in the Rex app and moves tabs between sessions."""

    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.rex_backend.time.sleep", lambda s: None
        )

    @pytest.fixture
    def team(self, backend, rex, rows, tmp_path):
        """Session cao-a with a supervisor and a worker; returns their block ids."""
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        rows.update({"aaaa0001": ("cao-a", "sup"), "aaaa0002": ("cao-a", "w1")})
        return backend.get_pane_id("aaaa0001"), backend.get_pane_id("aaaa0002")

    def restarted(self, rex):
        """A backend that remembers nothing, as after cao-server starts again."""
        return RexBackend(client=rex, server=SERVER)

    def test_a_renamed_tab_and_session_are_found_after_a_restart(self, rex, team):
        sup, _ = team
        rex.window_of(sup)["label"] = "Lead"
        next(iter(rex.sessions.values()))["label"] = "My agents"
        fresh = self.restarted(rex)
        fresh.send_keys("cao-a", "sup", "hello")
        assert rex.keys == [(sup, ("enter",))]
        assert fresh.session_exists("cao-a") is True
        assert [s["name"] for s in fresh.list_sessions()] == ["cao-a"]

    @pytest.mark.parametrize("restart", [False, True])
    def test_a_tab_moved_to_another_session_is_still_reached(self, backend, rex, team, restart):
        _, worker = team
        rex.block(worker)["text"] = "worker screen\n"
        mine = rex.add_session("notes")
        rex.add_window(mine, "shell", "shell")
        rex.move_window(worker, mine)
        used = self.restarted(rex) if restart else backend
        used.send_keys("cao-a", "w1", "hello")
        assert rex.keys == [(worker, ("enter",))]
        assert "worker screen" in used.get_history("cao-a", "w1")
        assert used.get_pane_id("aaaa0002", "cao-a", "w1") == worker
        assert used.session_of(worker) == mine
        assert used.session_holding(worker) == mine
        assert used.session_holding("block:gone") is None

    def test_the_session_holding_a_block_is_one_request(self, backend, rex, team):
        _, worker = team
        rex.calls.clear()
        assert backend.session_holding(worker) in rex.sessions
        assert [method for method, _ in rex.calls] == ["target.resolve"]

    def test_a_block_rex_cannot_place_is_not_reported_closed(self, backend, rex, team, monkeypatch):
        _, worker = team
        monkeypatch.setattr(rex, "_resolved", lambda q: {"query": q, "status": "ambiguous"})
        with pytest.raises(TerminalBackendError, match="could not place"):
            backend.session_holding(worker)

    def test_closing_reads_every_session_once(self, backend, rex, team):
        rex.calls.clear()
        assert backend.cleanup_terminal_exact("aaaa0002").outcome is TerminalCleanupOutcome.DELETED
        assert len(rex.calls_to("session.list")) == 1
        rex.calls.clear()
        assert backend.kill_session("cao-a") is True
        assert len(rex.calls_to("session.list")) == 1

    def test_a_terminal_without_a_row_yet_is_found_after_a_move(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        sup = backend.get_pane_id("aaaa0001")
        mine = rex.add_session("notes")
        rex.move_window(sup, mine)
        rex.window_of(sup)["label"] = "Lead"
        backend.send_keys("cao-a", "sup", "hello")
        assert rex.keys == [(sup, ("enter",))]

    def test_swapped_tab_titles_do_not_swap_the_terminals(self, rex, team):
        sup, worker = team
        rex.window_of(sup)["label"], rex.window_of(worker)["label"] = "w1", "sup"
        fresh = self.restarted(rex)
        fresh.send_keys("cao-a", "w1", "for the worker")
        assert rex.keys == [(worker, ("enter",))]
        assert rex.block(worker)["events"][0]["payload"]["text"] == "for the worker"
        assert "events" not in rex.block(sup)

    def test_a_new_window_opens_where_the_oldest_terminal_is(self, backend, rex, team, tmp_path):
        sup, worker = team
        home = rex.add_session("Agents")
        rex.move_window(sup, home)
        backend.create_window("cao-a", "w2", "aaaa0003", str(tmp_path))
        assert rex.calls_to("session.new_window")[-1]["session_id"] == home
        assert [w["label"] for w in rex.sessions[home]["windows"]] == ["sup", "w2"]

    def test_kill_session_closes_its_terminals_wherever_they_are(
        self, backend, rex, rows, team, tmp_path
    ):
        sup, worker = team
        backend.create_session("cao-b", "sup", "bbbb0001", str(tmp_path))
        rows["bbbb0001"] = ("cao-b", "sup")
        other = backend.get_pane_id("bbbb0001")
        first, second = list(rex.sessions)
        rex.move_window(worker, second)  # cao-a's worker now sits next to cao-b's supervisor
        assert backend.kill_session("cao-a") is True
        assert first not in rex.sessions
        assert [b["block_id"] for w in rex.sessions[second]["windows"] for b in w["blocks"]] == [
            other
        ]
        assert backend.session_exists("cao-a") is False
        assert backend.session_exists("cao-b") is True

    def test_kill_window_closes_a_renamed_and_moved_tab(self, backend, rex, team):
        _, worker = team
        mine = rex.add_session("notes")
        rex.move_window(worker, mine)
        rex.window_of(worker)["label"] = "Helper"
        assert backend.kill_window("cao-a", "w1") is True
        assert mine not in rex.sessions  # left empty by CAO's block
        assert backend.kill_window("cao-a", "w1") is False

    def test_listing_names_terminals_as_cao_knows_them(self, backend, rex, team):
        sup, worker = team
        mine = rex.add_session("notes")
        rex.move_window(worker, mine)
        rex.window_of(worker)["label"] = "Helper"
        managed = backend.list_managed()
        assert [(r["session"], r["window"], r["terminal_id"], r["known"]) for r in managed] == [
            ("cao-a", "sup", "aaaa0001", True),
            ("cao-a", "w1", "aaaa0002", True),
        ]
        assert managed[1]["session_id"] == mine
        # One Rex session only: its own labels, no rows read.
        assert [(r["session"], r["window"]) for r in backend.managed_in(mine)] == [
            ("notes", "Helper")
        ]

    def test_a_terminal_cao_has_no_names_for_keeps_its_rex_labels(self, backend, rex, team):
        stray = rex.add_session("cao-old")
        rex.add_window(stray, "sup", label("cccc0001"))
        managed = backend.list_managed()
        assert [(r["session"], r["window"], r["known"]) for r in managed][-1] == (
            "cao-old",
            "sup",
            False,
        )
        assert [s["name"] for s in backend.list_sessions()] == ["cao-a", "cao-old"]

    def test_a_renamed_tab_cannot_take_the_name_of_a_terminal_without_a_block(
        self, backend, rex, rows, team
    ):
        sup, worker = team
        rows["aaaa0009"] = ("cao-a", "w9")  # its block is gone
        rex.window_of(worker)["label"] = "w9"
        with pytest.raises(TerminalNotFoundError):
            self.restarted(rex).send_keys("cao-a", "w9", "x")
        assert rex.keys == []

    def test_unreadable_rows_fall_back_to_the_rex_labels(
        self, backend, rex, team, monkeypatch, caplog
    ):
        sup, _ = team

        def broken():
            raise RuntimeError("database is locked")

        monkeypatch.setattr(rex_backend, "row_names", broken)
        fresh = self.restarted(rex)
        with caplog.at_level("WARNING"):
            fresh.send_keys("cao-a", "sup", "hello")
        assert rex.keys == [(sup, ("enter",))]
        assert "going by Rex labels" in caplog.text

    def test_pane_id_without_names_remembers_the_row_names(self, rex, team):
        sup, _ = team
        rex.window_of(sup)["label"] = "Lead"
        fresh = self.restarted(rex)
        assert fresh.get_pane_id("aaaa0001") == sup
        calls = len(rex.calls)
        fresh.send_special_key("cao-a", "sup", "Enter")  # from the cache: no lookup
        assert len(rex.calls) == calls
        assert rex.keys == [(sup, ("enter",))]


class TestSharedSession:
    """terminal.rex_session: every CAO session opens its tabs in one Rex session."""

    @pytest.fixture
    def shared(self, rex, rows, backend):
        return RexBackend(client=rex, server=SERVER, session="agents")

    def tabs(self, rex, sid):
        return [w["label"] for w in rex.sessions[sid]["windows"]]

    def test_cao_sessions_open_as_tabs_of_the_one_session(self, shared, rex, rows, tmp_path):
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        shared.create_session("cao-b", "lead", "bbbb0001", str(tmp_path))
        shared.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        (sid,) = rex.sessions
        assert rex.sessions[sid]["label"] == "agents"
        assert self.tabs(rex, sid) == ["sup", "lead", "w1"]
        assert [c["label"] for c in rex.calls_to("session.create")] == ["agents"]
        assert all(c["focus"] is False for c in rex.calls_to("session.new_window"))
        # Before their rows are written, and after.
        assert [s["name"] for s in shared.list_sessions()] == ["cao-a", "cao-b"]
        rows.update(
            {
                "aaaa0001": ("cao-a", "sup"),
                "bbbb0001": ("cao-b", "lead"),
                "aaaa0002": ("cao-a", "w1"),
            }
        )
        fresh = RexBackend(client=rex, server=SERVER, session="agents")
        assert [s["name"] for s in fresh.list_sessions()] == ["cao-a", "cao-b"]
        assert fresh.session_exists("agents") is False
        env = rex.calls_to("session.new_window")[0]["layout"]["block"]["options"]["env"]
        assert env["CAO_SESSION_NAME"] == "cao-b"

    def test_adopt_finds_a_hand_made_tab_in_the_shared_session(self, shared, rex, tmp_path):
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        (sid,) = rex.sessions
        block = rex.add_window(sid, "w1", "shell")
        shared.adopt_terminal_window("aaaa0002", "cao-a", "w1")
        assert block["label"] == label("aaaa0002")
        assert shared.get_pane_id("aaaa0002", "cao-a", "w1") == block["block_id"]

    def test_a_second_cao_session_with_the_same_name_is_refused(self, shared, tmp_path):
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        with pytest.raises(TerminalBackendError, match="already exists"):
            shared.create_session("cao-a", "sup", "aaaa0009", str(tmp_path))

    def test_kill_session_leaves_the_other_sessions_tabs(self, shared, rex, tmp_path):
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        shared.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        shared.create_session("cao-b", "lead", "bbbb0001", str(tmp_path))
        (sid,) = rex.sessions
        assert shared.kill_session("cao-a") is True
        assert self.tabs(rex, sid) == ["lead"]
        assert shared.session_exists("cao-a") is False
        assert shared.kill_session("cao-b") is True
        assert rex.sessions == {}  # the last tab took the shared session with it
        shared.create_session("cao-c", "sup", "cccc0001", str(tmp_path))
        assert [s["label"] for s in rex.sessions.values()] == ["agents"]

    def test_messages_reach_the_right_tab_of_the_shared_session(
        self, shared, rex, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.rex_backend.time.sleep", lambda s: None
        )
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        shared.create_session("cao-b", "sup", "bbbb0001", str(tmp_path))  # same tab title
        shared.send_keys("cao-b", "sup", "for b")
        assert rex.keys == [(shared.get_pane_id("bbbb0001"), ("enter",))]

    def test_the_users_session_with_that_label_gets_the_tabs(self, shared, rex, tmp_path):
        mine = rex.add_session("agents")
        rex.add_window(mine, "shell", "shell")
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        assert self.tabs(rex, mine) == ["shell", "sup"]
        assert not rex.calls_to("session.create")
        assert shared.kill_session("cao-a") is True
        assert self.tabs(rex, mine) == ["shell"]

    def test_of_two_sessions_with_that_label_the_one_with_cao_terminals_is_used(
        self, shared, rex, tmp_path
    ):
        other = rex.add_session("agents")
        rex.add_window(other, "shell", "shell")
        used = rex.add_session("agents")
        rex.add_window(used, "old", label("cccc0001"))
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        assert self.tabs(rex, used) == ["old", "sup"]
        assert self.tabs(rex, other) == ["shell"]

    def test_a_shared_session_gone_since_the_listing_is_made_again(self, shared, rex, tmp_path):
        gone = rex.add_session("agents")
        rex.fail_methods["session.new_window"] = "session_not_found"
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        assert [c["label"] for c in rex.calls_to("session.create")] == ["agents"]
        assert self.tabs(rex, gone) == []

    def test_a_failed_first_window_is_a_backend_error(self, shared, rex, tmp_path):
        rex.add_session("agents")
        rex.fail_methods["session.new_window"] = "internal"
        with pytest.raises(TerminalBackendError, match="could not start terminal aaaa0001"):
            shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        assert shared.session_exists("cao-a") is False

    def test_attach_shows_the_sessions_first_tab(self, shared, rex, tmp_path):
        shared.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        shared.create_session("cao-b", "lead", "bbbb0001", str(tmp_path))
        shared.create_window("cao-b", "w1", "bbbb0002", str(tmp_path))
        rex.clients = [{"client_id": "client:1", "info": {"kind": "app"}}]
        shared.attach_session("cao-b")
        (sid,) = rex.sessions
        assert rex.runs == [["-C", "client:1", "do", "session.select", f"session_id={sid}"]]
        lead = rex.window_of(shared.get_pane_id("bbbb0001"))
        assert rex.sessions[sid]["active"] == lead["window_id"]

    def test_without_the_setting_attach_leaves_the_active_tab(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.clients = [{"client_id": "client:1", "info": {"kind": "app"}}]
        backend.attach_session("cao-a")
        assert not rex.calls_to("session.focus_window")


class TestExactCleanup:
    """Exact cleanup and adopting a window."""

    def test_cleanup_exact_outcomes(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.create_window("cao-a", "w1", "aaaa0002", str(tmp_path))
        assert (
            backend.cleanup_terminal_exact("aaaa0002", close=False).outcome
            is TerminalCleanupOutcome.STILL_PRESENT
        )
        assert backend.cleanup_terminal_exact("aaaa0002").outcome is TerminalCleanupOutcome.DELETED
        assert backend.cleanup_terminal_exact("aaaa0002").outcome is TerminalCleanupOutcome.ABSENT
        assert backend.cleanup_terminal_exact("aaaa0001").outcome is TerminalCleanupOutcome.DELETED
        assert rex.sessions == {}

    def test_cleanup_exact_finds_a_tab_moved_to_another_session(self, backend, rex, tmp_path):
        sid = rex.add_session("elsewhere")
        rex.add_window(sid, "moved", label("aaaa0003"))
        result = backend.cleanup_terminal_exact("aaaa0003", "cao-a", "w3")
        assert result.outcome is TerminalCleanupOutcome.DELETED

    def test_cleanup_exact_unknown_when_listing_fails(self, backend, rex):
        rex.fail_methods["session.list"] = "internal"
        assert backend.cleanup_terminal_exact("aaaa0001").outcome is TerminalCleanupOutcome.UNKNOWN

    def test_cleanup_exact_unknown_when_id_is_duplicated(self, backend, rex):
        for name in ("s1", "s2"):
            rex.add_window(rex.add_session(name), "w", label("aaaa0004"))
        assert backend.cleanup_terminal_exact("aaaa0004").outcome is TerminalCleanupOutcome.UNKNOWN

    def test_cleanup_exact_still_present_when_close_does_not_take(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.unclosable.add(backend.get_pane_id("aaaa0001"))
        assert (
            backend.cleanup_terminal_exact("aaaa0001").outcome
            is TerminalCleanupOutcome.STILL_PRESENT
        )

    def test_adopt_labels_a_single_unlabeled_block(self, backend, rex):
        sid = rex.add_session("cao-a")
        block = rex.add_window(sid, "w1", "shell")
        backend.adopt_terminal_window("aaaa0005", "cao-a", "w1")
        assert block["label"] == label("aaaa0005")
        backend.adopt_terminal_window("aaaa0005", "cao-a", "w1")  # same id: no-op
        assert len(rex.calls_to("session.set_block_label")) == 1

    def test_adopt_refuses_other_ids_and_ambiguity(self, backend, rex):
        sid = rex.add_session("cao-a")
        rex.add_window(sid, "w1", label("aaaa0006"))
        with pytest.raises(ValueError, match="already carries"):
            backend.adopt_terminal_window("aaaa0007", "cao-a", "w1")
        with pytest.raises(ValueError, match="0 Rex windows"):
            backend.adopt_terminal_window("aaaa0007", "cao-a", "nope")
        rex.add_window(sid, "w2", "shell")
        with pytest.raises(ValueError, match="another Rex block"):
            backend.adopt_terminal_window("aaaa0006", "cao-a", "w2")


class TestInput:
    def test_send_keys_pastes_then_presses_enter(self, backend, rex, tmp_path, monkeypatch):
        sleeps = []
        monkeypatch.setattr("cli_agent_orchestrator.backends.rex_backend.time.sleep", sleeps.append)
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.send_keys("cao-a", "sup", "hello\nworld", enter_count=2, submit_delay=0.4)
        bid = backend.get_pane_id("aaaa0001")
        event = rex.calls_to("block.event")[0]
        assert event["block_id"] == bid
        assert event["event"] == {"type": "paste", "payload": {"text": "hello\nworld"}}
        assert sleeps == [0.4]
        assert rex.keys == [(bid, ("enter",)), (bid, ("enter",))]

    def test_send_keys_without_enter_types_the_text(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.send_keys("cao-a", "sup", "1", enter_count=0)
        assert rex.block(backend.get_pane_id("aaaa0001"))["written"] == ["1"]
        assert rex.keys == [] and not rex.calls_to("block.event")

    @pytest.mark.parametrize("kind", ["bad_request", "conflict"])
    def test_send_keys_refused_before_typing_is_input_not_sent(self, backend, rex, tmp_path, kind):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.fail_methods["block.event"] = kind
        with pytest.raises(InputNotSentError):
            backend.send_keys("cao-a", "sup", "x")

    def test_send_keys_to_a_block_gone_for_good_is_terminal_not_found(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.fail_methods["block.event"] = "not_found"
        with pytest.raises(TerminalNotFoundError):
            backend.send_keys("cao-a", "sup", "x")

    def test_send_keys_unreachable_server_is_input_not_sent(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.down = True
        with pytest.raises(InputNotSentError):
            backend.send_keys("cao-a", "sup", "x")

    def test_send_keys_to_missing_terminal(self, backend):
        with pytest.raises(TerminalNotFoundError):
            backend.send_keys("cao-a", "sup", "x")

    def test_stale_cached_block_is_looked_up_again(self, backend, rex, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.rex_backend.time.sleep", lambda s: None
        )
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        old = backend.get_pane_id("aaaa0001")
        # The user closed the tab and CAO's terminal came back elsewhere.
        sid = next(iter(rex.sessions))
        rex.sessions[sid]["windows"].clear()
        new = rex.add_window(sid, "sup", label("aaaa0001"))
        backend.send_keys("cao-a", "sup", "x")
        assert new["block_id"] != old
        assert rex.keys == [(new["block_id"], ("enter",))]

    @pytest.mark.parametrize("enter_count", [1, 2, 0])
    def test_pre_write_hook_fires_once_before_the_first_write(
        self, backend, rex, tmp_path, monkeypatch, enter_count
    ):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.rex_backend.time.sleep", lambda s: None
        )
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        bid = backend.get_pane_id("aaaa0001")
        writes_at_hook_time = []

        def writes():
            return len(rex.calls_to("block.event")) + len(rex.block(bid).get("written", []))

        backend.send_keys(
            "cao-a",
            "sup",
            "3",
            enter_count=enter_count,
            pre_write_hook=lambda: writes_at_hook_time.append(writes()),
        )
        assert writes_at_hook_time == [0]
        assert writes() == 1

    def test_pre_write_hook_fires_once_when_a_stale_block_is_looked_up_again(
        self, backend, rex, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.rex_backend.time.sleep", lambda s: None
        )
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        sid = next(iter(rex.sessions))
        rex.sessions[sid]["windows"].clear()
        rex.add_window(sid, "sup", label("aaaa0001"))
        fired = []
        backend.send_keys("cao-a", "sup", "x", pre_write_hook=lambda: fired.append(True))
        assert fired == [True]

    def test_pre_write_hook_not_called_when_nothing_is_written(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        fired = []
        backend.send_keys("cao-a", "sup", "", enter_count=0, pre_write_hook=lambda: fired.append(1))
        with pytest.raises(TerminalNotFoundError):
            backend.send_keys("cao-a", "nope", "x", pre_write_hook=lambda: fired.append(1))
        assert fired == []
        assert not rex.calls_to("block.event")

    @pytest.mark.parametrize(
        ("key", "sent"),
        [
            ("Enter", "enter"),
            ("Escape", "escape"),
            ("Space", "space"),
            ("C-c", "ctrl+c"),
            ("M-x", "alt+x"),
            ("S-Tab", "shift+tab"),
            ("C-A", "ctrl+shift+a"),
            ("BTab", "shift+tab"),
            ("BSpace", "backspace"),
            ("Down", "down"),
            ("y", "y"),
            ("Y", "shift+y"),
            ("1", "1"),
            ("", "enter"),
        ],
    )
    def test_special_keys_map_to_rex_names(self, backend, rex, tmp_path, key, sent):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        backend.send_special_key("cao-a", "sup", key)
        assert rex.keys[-1][1] == (sent,)


class TestOutput:
    def test_history_tail_reads_only_the_tail(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["rows"] = 5
        block["text"] = "\n".join(f"ЛИНИЯ ✓ {i}" for i in range(20000))
        out = backend.get_history("cao-a", "sup", tail_lines=10, input_pane=True)
        lines = out.split("\n")
        assert len(lines) == 15
        assert lines[0] == "ЛИНИЯ ✓ 19985" and lines[-1] == "ЛИНИЯ ✓ 19999"
        reads = _blob_reads(rex)
        assert len(reads) == 1 and reads[0]["args"]["offset"] > 0
        total = len(block["text"].encode())
        assert total - reads[0]["args"]["offset"] == 15 * 160

    def test_history_tail_reaches_further_back_for_long_lines(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["rows"] = 2
        block["text"] = "\n".join(f"{i:04d}" + "─" * 200 for i in range(300))  # 600+ bytes a line
        lines = backend.get_history("cao-a", "sup", tail_lines=8).split("\n")
        assert len(lines) == 10 and lines[0].startswith("0290") and lines[-1].startswith("0299")
        offsets = [p["args"]["offset"] for p in _blob_reads(rex)]
        # Each try starts further back (a start inside a "─" is moved past it, which reads again).
        starts = [o for i, o in enumerate(offsets) if i == 0 or o < offsets[i - 1]]
        assert len(starts) == 3 and starts[0] > starts[1] > starts[2]  # grows 4x each time

    def test_history_tail_that_starts_inside_a_character(self, backend, rex, tmp_path, monkeypatch):
        """Rex reads each stray byte as U+FFFD: the next parts must still start on a character."""
        monkeypatch.setattr(rex_backend, "BLOB_READ_MAX_BYTES", 601)  # parts end inside the tail
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["rows"] = 5
        block["text"] = "\n".join(f"{i:04d}: " + "ы" * 60 + " ✓" for i in range(3000))  # 130 bytes
        data = block["text"].encode()
        wanted = next(
            n for n in range(10, 80) if data[len(data) - (n + 5) * 160] & 0xC0 == 0x80
        )  # a tail whose first byte is inside a character
        out = backend.get_history("cao-a", "sup", tail_lines=wanted)
        assert out == "\n".join(block["text"].split("\n")[-(wanted + 5) :])

    @pytest.mark.parametrize(
        "cut", [b"\xd1" + b"|" + b"\x8b", b"|"], ids=["stray-byte", "on-a-character"]
    )
    def test_history_tail_that_starts_at_a_replacement_character(
        self, backend, rex, tmp_path, monkeypatch, cut
    ):
        """A real U+FFFD where the tail starts is text, not a stray byte to skip."""
        monkeypatch.setattr(rex_backend, "BLOB_READ_MAX_BYTES", 601)  # parts end inside the tail
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["rows"] = 5
        head, first = cut.split(b"|")
        rest = "\n".join(f"{i:04d}: " + "€" * 30 for i in range(20)).encode()
        first += "\ufffd".encode()
        first += (
            b"z" * (15 * 160 - len(first) - 1 - len(rest)) + b"\n"
        )  # the tail starts at `first`
        block["text"] = (b"start " + head + first + rest).decode()
        out = backend.get_history("cao-a", "sup", tail_lines=10)
        assert out == "\n".join(block["text"].split("\n")[-15:])

    def test_history_tail_of_a_short_scrollback_reads_from_the_start(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["rows"] = 2
        block["text"] = "\n".join(f"line {i}" for i in range(30))
        assert backend.get_history("cao-a", "sup", tail_lines=500).split("\n")[0] == "line 0"

    def test_history_of_a_short_screen_comes_whole(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.block(backend.get_pane_id("aaaa0001"))["text"] = "a\nb"
        assert backend.get_history("cao-a", "sup") == "a\nb"

    def test_full_history_reads_everything(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["text"] = "everything"
        assert backend.get_history("cao-a", "sup", full_history=True) == "everything"
        big = "\n".join(f"строка {i}" for i in range(200000))  # over one 960 KiB reply
        block["text"] = big
        assert backend.get_history("cao-a", "sup", full_history=True) == big
        assert len(_blob_reads(rex)) >= 2

    def test_visible_only_reads_the_screen_rows(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["rows"] = 3
        block["text"] = "\n".join(str(i) for i in range(10))
        assert (
            backend.get_history("cao-a", "sup", visible_only=True, full_history=True) == "7\n8\n9"
        )

    def test_history_of_missing_terminal(self, backend):
        with pytest.raises(TerminalNotFoundError):
            backend.get_history("cao-a", "sup")

    def test_pane_cwd_and_command(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.block(backend.get_pane_id("aaaa0001"))["process"] = {
            "foreground": {"pid": 5, "name": "claude", "cwd": "/w"}
        }
        assert backend.get_pane_working_directory("cao-a", "sup") == "/w"
        assert backend.get_pane_current_command("cao-a", "sup") == "claude"


# A line of terminal text: any character but the line break, multi-byte ones,
# U+FFFD, and the box drawing agents print included (no surrogates: Rex's text
# is UTF-8).
_LINE = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\n\r"),
    max_size=40,
)


class TestTailReadProperty:
    @settings(
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        lines=st.lists(_LINE, min_size=1, max_size=120),
        tail=st.integers(min_value=0, max_value=150),
        part=st.integers(min_value=16, max_value=900),
        per_line=st.integers(min_value=1, max_value=200),
    )
    def test_a_tail_read_is_the_end_of_the_full_read(
        self, backend, rex, lines, tail, part, per_line
    ):
        """Invariant: for any text and any ``n``, reading the last ``n`` lines gives
        exactly the last ``n`` lines of reading everything, whatever byte the tail
        read starts at (inside a character, at a real U+FFFD) and however the
        server splits its reply into parts."""
        sid = rex.add_session("cao-p")
        block = rex.add_window(sid, "w", label("aaaa0001"), text="\n".join(lines))
        with (
            mock.patch.object(rex_backend, "BLOB_READ_MAX_BYTES", part),
            mock.patch.object(rex_backend, "TAIL_BYTES_PER_LINE", per_line),
        ):
            full = backend._text(sid, block["block_id"], False)
            got = backend._text(sid, block["block_id"], False, tail)
        assert got == ("\n".join(full.split("\n")[-tail:]) if tail > 0 else "")


class TestStatusAndAttach:
    def test_aggregate_program_status(self):
        def rec(state, rid=None):
            return {"id": rid, "state": state}

        assert aggregate_program_status([]) is None
        assert aggregate_program_status([rec("idle")]) == "idle"
        assert aggregate_program_status([rec("idle"), rec("blocked", "w1")]) == "blocked"
        assert aggregate_program_status([rec("working", "w1")]) == "working"
        assert aggregate_program_status([rec("idle", "w1")]) is None  # no root record
        assert aggregate_program_status(["junk", {"state": 3}]) is None

    @pytest.mark.parametrize(
        ("root", "child", "expected"),
        [
            # The turn ended and only a command or a monitor still runs.
            ({"state": "working", "msg": "1 shell still running"}, "bgopzgdzr", "done"),
            ({"state": "working", "msg": "1 monitor still running"}, "bk0ekk1pg", "done"),
            ({"state": "working", "msg": "1 shell, 1 monitor still running"}, "bk0ekk1pg", "done"),
            # The next turn ended, and a turn was interrupted, over the same command.
            ({"state": "done"}, "badwmhu8b", "done"),
            ({"state": "idle"}, "bre13vp2m", "idle"),
            # A turn is running next to the command.
            ({"state": "working"}, "bk0ekk1pg", "working"),
            ({"state": "working", "msg": "Running sleep 35"}, "b2pc1dwdn", "working"),
            # The turn ended and waits for an agent or a workflow (GH #392).
            ({"state": "working"}, "a62de74f8fdbacc54", "working"),
            ({"state": "working"}, "w1f8ezmr2", "working"),
        ],
    )
    def test_claude_code_background_tasks(self, root, child, expected):
        """Records Claude Code 2.1.358 reported with one background task running."""
        records = [
            {"app": "claude-code", **root},
            {"app": "claude-code", "id": child, "state": "working", "title": "sleep 400"},
        ]
        assert aggregate_program_status(records) == expected

    @pytest.mark.parametrize(
        ("front", "expected"),
        [("zsh", True), ("-bash", True), ("/bin/sh", True), ("claude", False), ("node", False)],
    )
    def test_shell_in_front(self, front, expected):
        assert shell_in_front({"foreground": {"pid": 1, "name": front}}) is expected
        assert shell_in_front({}) is False and shell_in_front(None) is False

    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            ("working", TerminalStatus.PROCESSING),
            ("blocked", TerminalStatus.WAITING_USER_ANSWER),
            ("done", TerminalStatus.COMPLETED),
            ("idle", TerminalStatus.IDLE),
            ("error", None),
        ],
    )
    def test_native_status(self, backend, rex, tmp_path, state, expected):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["process"] = {"foreground": {"pid": 42, "name": "claude"}}
        block["records"] = [{"state": state}]
        assert backend.get_native_status("cao-a", "sup") == expected

    def test_native_status_ignores_records_once_the_shell_is_back(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        block = rex.block(backend.get_pane_id("aaaa0001"))
        block["process"] = {"foreground": {"pid": 42, "name": "zsh"}}
        block["records"] = [{"state": "done"}]
        assert backend.get_native_status("cao-a", "sup") is None

    def test_native_status_none_without_terminal(self, backend):
        assert backend.get_native_status("cao-a", "sup") is None

    def test_pane_id_and_session_of(self, backend, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        bid = backend.get_pane_id("aaaa0001", "cao-a", "sup")
        assert bid.startswith("block:")
        assert backend.session_of(bid) is not None
        with pytest.raises(TerminalNotFoundError):
            backend.get_pane_id("nope")

    def test_event_inbox_flags(self, backend):
        assert backend.supports_event_inbox() is True
        assert backend.event_inbox_confirms_submit() is True

    def test_attach_selects_the_session_in_the_one_app(self, backend, rex, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        rex.clients = [
            {"client_id": "client:1", "info": {"kind": "app"}},
            {"client_id": "client:2", "info": {"kind": "cli"}},
        ]
        backend.attach_session("cao-a")
        sid = next(iter(rex.sessions))
        assert rex.runs == [["-C", "client:1", "do", "session.select", f"session_id={sid}"]]

    def test_attach_without_an_app_explains(self, backend, tmp_path):
        backend.create_session("cao-a", "sup", "aaaa0001", str(tmp_path))
        with pytest.raises(TerminalBackendError, match="open the Rex app"):
            backend.attach_session("cao-a")

    def test_web_attach_is_not_supported(self, backend):
        with pytest.raises(TerminalBackendError):
            backend.prepare_web_attach("cao-a", "sup")
