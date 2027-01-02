"""RexBackend and RexInboxService against a throwaway Rex server.

Every test module gets its own server on a unix socket under a short scratch
dir in /tmp (socket paths are limited to 104 bytes on macOS, so pytest's deep
``tmp_path`` is too long), with its own ``REX_RUNTIME_DIR`` and state dir, an
empty config file (the user's init.lua is not read) and ``--restore=false``.
Two tests have CAO start a server of its own instead, in a scratch CAO home.
The user's own Rex server and the sessions the Rex app shows are never touched.

Run with: uv run pytest -m e2e test/e2e/test_rex_backend_e2e.py -v -s
"""

import asyncio
import base64
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.models.terminal import TerminalStatus


def _rex():
    from cli_agent_orchestrator.clients.rex_cli import rex_binary

    try:
        return rex_binary()
    except Exception:  # noqa: BLE001 - not installed
        return None


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_rex() is None, reason="rex not installed"),
]


def _rex_cmd(server, *args, env=None, timeout=30, input=None):
    from cli_agent_orchestrator.clients.rex_cli import rex_binary, rex_env

    return subprocess.run(
        [rex_binary(), "-S", server, *args],
        env={**rex_env(), **(env or {})},
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@pytest.fixture(scope="module")
def server():
    scratch = Path(tempfile.mkdtemp(prefix="rexe2e", dir="/tmp"))
    config = scratch / "empty.lua"
    config.write_text("")
    sock = f"unix://{scratch}/rex.sock"
    env = {"REX_RUNTIME_DIR": str(scratch / "rt")}
    with pytest.MonkeyPatch.context() as mp:
        # Every `rex` the tests run, the backend's included, uses this runtime dir.
        mp.setenv("REX_RUNTIME_DIR", env["REX_RUNTIME_DIR"])
        started = _rex_cmd(
            sock,
            "server",
            "start",
            "--state-dir",
            str(scratch / "state"),
            "--restore=false",
            "--config",
            str(config),
            "--json",
            env=env,
        )
        assert started.returncode == 0, started.stderr
        try:
            yield sock
        finally:
            _rex_cmd(sock, "--autostart=false", "server", "stop", "--discard", env=env)
            shutil.rmtree(scratch, ignore_errors=True)


@pytest.fixture
def backend(server, monkeypatch, tmp_path):
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.backends.rex_backend import RexBackend

    # Block labels carry the CAO home: this one is the tests' own.
    monkeypatch.setattr(constants, "CAO_HOME_DIR", tmp_path / "home")
    b = RexBackend(server=server)
    yield b
    for session in {r["session"] for r in b.list_managed()}:
        b.kill_session(session)
    b.close()


def _wait_for(predicate, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.25)
    return False


def test_cao_starts_its_own_server_once(monkeypatch):
    """With no server named, CAO runs one in its home and finds it again later."""
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.backends.rex_backend import RexBackend

    home = Path(tempfile.mkdtemp(prefix="rexown", dir="/tmp"))
    (home / "empty.lua").write_text("")
    monkeypatch.setattr(constants, "CAO_HOME_DIR", home)
    # Rex's own runtime files and the user's init.lua stay out of this server.
    monkeypatch.setenv("REX_RUNTIME_DIR", str(home / "rt"))
    monkeypatch.setenv("REX_CONFIG", str(home / "empty.lua"))
    monkeypatch.setenv("REXOWN_PROBE", "from-cao-server")
    monkeypatch.setenv("CLAUDECODE", "1")
    first = RexBackend()
    try:
        assert first.server == f"unix://{home}/rex/cao.sock"
        status = first._client.status()
        assert not status.get("exit_empty")  # it outlives cao-server, as agents must
        # Terminals inherit cao-server's environment, minus provider-session keys.
        first.create_session("cao-own", "sup", "own00001", str(home))
        assert _wait_for(lambda: first.get_pane_current_command("cao-own", "sup") is not None)
        first.send_keys(
            "cao-own",
            "sup",
            "echo probe=$REXOWN_PROBE claude=${CLAUDECODE:-unset} at=$REX_SERVER",
            submit_delay=0.2,
        )
        said = f"probe=from-cao-server claude=unset at={first.server}"
        assert _wait_for(lambda: said in first.get_history("cao-own", "sup", tail_lines=20))
        again = RexBackend()
        try:
            assert again._client.status()["pid"] == status["pid"]
            assert again.session_exists_strict("cao-own")
        finally:
            again.close()
    finally:
        _rex_cmd(first.server, "--autostart=false", "server", "stop", "--discard")
        first.close()
        shutil.rmtree(home, ignore_errors=True)


def test_a_restarted_server_keeps_the_terminals_rex_resumes(monkeypatch):
    """Rex restores its sessions; CAO closes the terminals no program came back in."""
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.backends import rex_backend
    from cli_agent_orchestrator.backends.rex_backend import RexBackend

    home = Path(tempfile.mkdtemp(prefix="rexres", dir="/tmp"))
    # `sleep 86400` stands in for an agent that Rex may start again.
    (home / "init.lua").write_text(
        'rex.set("resume.trust.caoe2e", { command = { "sleep", "86400" }, detect = true })\n'
    )
    monkeypatch.setattr(constants, "CAO_HOME_DIR", home)
    monkeypatch.setenv("REX_RUNTIME_DIR", str(home / "rt"))
    monkeypatch.setenv("REX_CONFIG", str(home / "init.lua"))
    monkeypatch.setattr(rex_backend, "RESUME_WAIT_S", 8.0)
    first = RexBackend()
    second = None
    try:
        first.create_session("cao-res", "agent", "res00001", str(home))
        first.create_window("cao-res", "shell", "res00002", str(home))
        first.create_session("cao-gone", "shell", "res00003", str(home))
        for session, window in (("cao-res", "agent"), ("cao-res", "shell"), ("cao-gone", "shell")):
            assert _wait_for(
                lambda s=session, w=window: first.get_pane_current_command(s, w) is not None
            )
        first.send_keys("cao-res", "agent", "sleep 86400", submit_delay=0.2)
        assert _wait_for(lambda: first.get_pane_current_command("cao-res", "agent") == "sleep")
        stopped = _rex_cmd(first.server, "--autostart=false", "server", "stop")
        assert stopped.returncode == 0, stopped.stderr

        second = RexBackend()  # as the next cao-server: starts the server, which restores
        assert second.session_exists_strict("cao-res")
        assert _wait_for(
            lambda: [r["terminal_id"] for r in second.list_managed()] == ["res00001"], timeout=30
        )
        assert second.get_pane_current_command("cao-res", "agent") == "sleep"
        assert not second.session_exists_strict("cao-gone")
    finally:
        _rex_cmd(first.server, "--autostart=false", "server", "stop", "--discard")
        first.close()
        if second is not None:
            second.close()
        shutil.rmtree(home, ignore_errors=True)


def test_session_lifecycle(backend, tmp_path):
    backend.create_session("cao-e2e", "sup", "e2e00001", str(tmp_path))
    backend.create_window("cao-e2e", "w1", "e2e00002", str(tmp_path))
    managed = backend.list_managed()
    assert sorted((r["window"], r["terminal_id"]) for r in managed) == [
        ("sup", "e2e00001"),
        ("w1", "e2e00002"),
    ]
    assert backend.session_exists_strict("cao-e2e")
    assert backend.kill_window("cao-e2e", "w1")
    assert backend.cleanup_terminal_exact("e2e00002").outcome is TerminalCleanupOutcome.ABSENT
    assert backend.kill_session("cao-e2e")
    assert not backend.session_exists_strict("cao-e2e")


def test_input_history_and_env(backend, tmp_path):
    backend.create_session(
        "cao-e2e-io", "sup", "e2e00003", str(tmp_path), extra_env={"E2E_VAR": "ok"}
    )
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-io", "sup") is not None)
    backend.send_keys(
        "cao-e2e-io", "sup", "echo id=$CAO_TERMINAL_ID var=$E2E_VAR", submit_delay=0.2
    )
    assert _wait_for(
        lambda: "id=e2e00003 var=ok" in backend.get_history("cao-e2e-io", "sup", tail_lines=20)
    )
    assert backend.get_pane_working_directory("cao-e2e-io", "sup") == str(tmp_path.resolve())


def test_special_keys_keep_their_case_and_modifiers(backend, tmp_path):
    """Rex ignores a key's case: an upper-case letter must arrive as one."""
    backend.create_session("cao-e2e-keys", "sup", "e2e00009", str(tmp_path))
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-keys", "sup") is not None)
    backend.send_keys("cao-e2e-keys", "sup", "cat", submit_delay=0.2)
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-keys", "sup") == "cat")
    for key in ("K", "e", "Y", "Enter"):
        backend.send_special_key("cao-e2e-keys", "sup", key)
    assert _wait_for(
        lambda: backend.get_history("cao-e2e-keys", "sup", tail_lines=20).count("KeY") >= 2
    )  # the typed line and cat's echo of it
    backend.send_special_key("cao-e2e-keys", "sup", "C-c")
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-keys", "sup") != "cat")


def test_the_channel_answers_a_line_it_cannot_decode(server):
    """CHANNEL_LUA replies to an undecodable line, so nothing waits out its timeout."""
    from cli_agent_orchestrator.clients.rex_cli import CHANNEL_LUA

    done = _rex_cmd(
        server,
        "--autostart=false",
        "do",
        "-e",
        CHANNEL_LUA,
        input='not json\n{"id": 7, "method": "server.status", "params": {}}\n',
    )
    assert done.returncode == 0, done.stderr
    first, second = [json.loads(line) for line in done.stdout.splitlines()]
    assert "id" not in first and "code=bad_request" in first["error"]
    assert second["id"] == 7 and second["result"]["pid"]


def test_long_history_tail(backend, tmp_path):
    backend.create_session("cao-e2e-long", "sup", "e2e00004", str(tmp_path))
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-long", "sup") is not None)
    backend.send_keys(
        "cao-e2e-long",
        "sup",
        "awk 'BEGIN{for(i=1;i<=20000;i++) printf \"line %05d ✓\\n\", i}'; echo END-MARK",
        submit_delay=0.2,
    )
    assert _wait_for(
        lambda: "END-MARK\n" in backend.get_history("cao-e2e-long", "sup", tail_lines=5), 30
    )
    tail = backend.get_history("cao-e2e-long", "sup", tail_lines=100).split("\n")
    assert "line 20000 ✓" in tail
    # 100 lines of history plus the 50-row screen, all from the end of the output.
    assert len(tail) <= 150
    numbered = [int(line.split()[1]) for line in tail if line.startswith("line ")]
    assert numbered and min(numbered) > 20000 - 150
    full = backend.get_history("cao-e2e-long", "sup", full_history=True)
    assert "line 00001 ✓" in full


def test_program_status_drives_native_status(backend, tmp_path):
    backend.create_session("cao-e2e-st", "sup", "e2e00005", str(tmp_path))
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-st", "sup") is not None)
    # A program that reports a question and stays in front, as an agent would.
    backend.send_keys(
        "cao-e2e-st",
        "sup",
        "printf '\\033]7501;state=blocked:kind=question\\007'; sleep 30",
        submit_delay=0.2,
    )
    assert _wait_for(
        lambda: backend.get_native_status("cao-e2e-st", "sup") == TerminalStatus.WAITING_USER_ANSWER
    )


def test_a_command_left_in_the_background_does_not_keep_an_agent_busy(backend, tmp_path):
    """What Claude Code reports once its turn ended and a background command still runs."""
    backend.create_session("cao-e2e-bg", "sup", "e2e00099", str(tmp_path))
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-bg", "sup") is not None)
    msg = base64.b64encode(b"1 shell still running").decode()
    backend.send_keys(
        "cao-e2e-bg",
        "sup",
        "printf '\\033]7501;state=working\\007\\033]7501;id=b1:state=working\\007'; sleep 3; "
        f"printf '\\033]7501;state=working:msg={msg}\\007'; sleep 30",
        submit_delay=0.2,
    )
    for expected in (TerminalStatus.PROCESSING, TerminalStatus.COMPLETED):
        assert _wait_for(lambda: backend.get_native_status("cao-e2e-bg", "sup") == expected)


def test_inbox_service_tears_down_an_exited_terminal(backend, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import rex_inbox_service as mod

    torn = []
    monkeypatch.setattr(mod, "_teardown", lambda tid, reason: torn.append((tid, reason)))
    monkeypatch.setattr(mod, "_row_ids", lambda: {"e2e00006"})
    backend.create_session("cao-e2e-ev", "sup", "e2e00006", str(tmp_path))
    svc = mod.RexInboxService(backend, lambda tid: None)

    async def go():
        task = asyncio.create_task(svc.start())
        try:
            assert await asyncio.to_thread(_wait_for, lambda: "e2e00006" in svc.mapped().values())
            await asyncio.to_thread(backend.send_keys, "cao-e2e-ev", "sup", "exit", 1, False, 0.2)
            assert await asyncio.to_thread(_wait_for, lambda: torn != [])
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(go())
    assert torn[0] == ("e2e00006", "terminal_finished")
    assert _wait_for(lambda: not backend.session_exists_strict("cao-e2e-ev"))
    assert not [s for s in backend._sessions("cao-e2e-ev")], "the emptied Rex session is removed"


def test_inbox_service_tears_down_a_tab_closed_from_outside(backend, tmp_path, monkeypatch):
    """Rex reports a closed tab's view change before its block_closed."""
    from cli_agent_orchestrator.services import rex_inbox_service as mod

    torn = []
    monkeypatch.setattr(mod, "_teardown", lambda tid, reason: torn.append((tid, reason)))
    monkeypatch.setattr(mod, "_row_ids", lambda: {"e2e00007", "e2e00008"})
    backend.create_session("cao-e2e-close", "sup", "e2e00007", str(tmp_path))
    backend.create_window("cao-e2e-close", "w1", "e2e00008", str(tmp_path))
    svc = mod.RexInboxService(backend, lambda tid: None)
    record = [r for r in backend.list_managed() if r["terminal_id"] == "e2e00008"][0]

    async def go():
        task = asyncio.create_task(svc.start())
        try:
            assert await asyncio.to_thread(_wait_for, lambda: "e2e00008" in svc.mapped().values())
            # What the Rex app does when the user closes the tab.
            await asyncio.to_thread(
                backend._client.call,
                "block.close",
                {"session_id": record["session_id"], "block_id": record["block_id"]},
            )
            assert await asyncio.to_thread(_wait_for, lambda: torn != [])
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(go())
    assert torn == [("e2e00008", "terminal_finished")]
    assert backend.session_exists_strict("cao-e2e-close"), "the supervisor's tab stays"
    backend.kill_session("cao-e2e-close")


def _users_session(backend, label):
    """A session of the user's own, with one tab, as the Rex app makes them."""
    block = {"flavor": "com.superlogical.terminal.shell", "label": "shell", "options": {}}
    created = backend._client.call(
        "session.create",
        {
            "label": label,
            "initial_windows": [{"window_label": "notes", "layout": {"block": block}}],
        },
    )
    return created["session_id"]


def test_a_renamed_and_moved_tab_is_still_the_same_terminal(backend, server, tmp_path, monkeypatch):
    """What a user does in the Rex app: rename a tab and its session, drag the tab elsewhere."""
    from cli_agent_orchestrator.backends import rex_backend as mod
    from cli_agent_orchestrator.backends.rex_backend import RexBackend

    rows = {"e2e00010": ("cao-e2e-mv", "sup"), "e2e00011": ("cao-e2e-mv", "w1")}
    monkeypatch.setattr(mod, "row_names", lambda: dict(rows))
    backend.create_session("cao-e2e-mv", "sup", "e2e00010", str(tmp_path))
    backend.create_window("cao-e2e-mv", "w1", "e2e00011", str(tmp_path))
    assert _wait_for(lambda: backend.get_pane_current_command("cao-e2e-mv", "w1") is not None)
    record = [r for r in backend.list_managed() if r["terminal_id"] == "e2e00011"][0]
    at = {"session_id": record["session_id"], "window_id": record["window_id"]}
    call = backend._client.call
    mine = _users_session(backend, "mine")
    try:
        call("session.set_window_label", {**at, "label": "Helper"})
        call("session.set_label", {"session_id": record["session_id"], "label": "My agents"})
        call("session.transfer_window", {**at, "to_session_id": mine})
        assert backend.session_holding(record["block_id"]) == mine
        # With the ids it remembers, then with none, as after cao-server starts again.
        restarted = RexBackend(server=server)
        try:
            for used, n in ((backend, 2), (restarted, 3)):
                used.send_keys("cao-e2e-mv", "w1", f"echo sum-$((40+{n}))", submit_delay=0.2)
                assert _wait_for(
                    lambda: f"sum-{40 + n}" in used.get_history("cao-e2e-mv", "w1", tail_lines=20)
                )
            assert [(r["session"], r["window"]) for r in restarted.list_managed()] == [
                ("cao-e2e-mv", "sup"),
                ("cao-e2e-mv", "w1"),
            ]
        finally:
            restarted.close()
        # A new terminal opens next to the supervisor, in the session the user renamed.
        backend.create_window("cao-e2e-mv", "w2", "e2e00012", str(tmp_path))
        new = [r for r in backend.list_managed() if r["terminal_id"] == "e2e00012"][0]
        assert new["session_id"] == record["session_id"]
        assert backend.kill_session("cao-e2e-mv")
        assert not backend.session_exists_strict("cao-e2e-mv")
        left = call("session.view", {"session_id": mine}).get("windows") or []
        assert [w["label"] for w in left] == ["notes"], "the user's own tab and session stay"
    finally:
        call("session.destroy", {"session_id": mine})


def test_inbox_service_keeps_a_tab_moved_to_another_session(backend, tmp_path, monkeypatch):
    """Rex reports a moved tab as block_closed in the session it left."""
    from cli_agent_orchestrator.services import rex_inbox_service as mod

    torn = []
    monkeypatch.setattr(mod, "_teardown", lambda tid, reason: torn.append((tid, reason)))
    monkeypatch.setattr(mod, "_row_ids", lambda: {"e2e00013"})
    backend.create_session("cao-e2e-drag", "sup", "e2e00013", str(tmp_path))
    svc = mod.RexInboxService(backend, lambda tid: None)
    record = backend.list_managed()[0]
    block = record["block_id"]
    call = backend._client.call
    mine = _users_session(backend, "mine")

    async def go():
        task = asyncio.create_task(svc.start())
        try:
            assert await asyncio.to_thread(_wait_for, lambda: "e2e00013" in svc.mapped().values())
            await asyncio.to_thread(
                call,
                "session.transfer_window",
                {
                    "session_id": record["session_id"],
                    "window_id": record["window_id"],
                    "to_session_id": mine,
                },
            )
            assert await asyncio.to_thread(_wait_for, lambda: svc._at(block) == ("e2e00013", mine))
            # The session it left had nothing else in it, and goes.
            assert await asyncio.to_thread(_wait_for, lambda: not backend._sessions("cao-e2e-drag"))
            await asyncio.sleep(1)
            assert torn == []
            await asyncio.to_thread(call, "block.close", {"session_id": mine, "block_id": block})
            assert await asyncio.to_thread(_wait_for, lambda: torn != [])
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    try:
        asyncio.run(go())
        assert torn == [("e2e00013", "terminal_finished")]
    finally:
        call("session.destroy", {"session_id": mine})
