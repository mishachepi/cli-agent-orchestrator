import json
import logging
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from cli_agent_orchestrator.backends.base import TerminalBackendError
from cli_agent_orchestrator.clients import rex_cli
from cli_agent_orchestrator.clients.rex_cli import (
    RexApiError,
    RexClient,
    RexNotSentError,
    rex_binary,
    rex_env,
)

FAKE = Path(__file__).with_name("fake_rex_cli.py")
SERVER = "unix:///cao/rex/cao.sock"


@pytest.fixture
def fake_rex(tmp_path, monkeypatch):
    """Put a `rex` on PATH that runs fake_rex_cli.py; return a reader of its call log."""
    exe = tmp_path / "rex"
    exe.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE} "$@"\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_REX_LOG", str(log))

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return calls


def reply(monkeypatch, **kw):
    monkeypatch.setenv("FAKE_REX_REPLY", json.dumps(kw))


@pytest.fixture
def inside_rex_terminal(monkeypatch):
    """What a Rex terminal hands its programs: pointers at the user's server and pane."""
    for key in rex_cli.CALLER_REX_ENV:
        monkeypatch.setenv(key, "x")


def channel(monkeypatch, **answers):
    monkeypatch.setenv("FAKE_REX_CHANNEL", json.dumps(answers))


def requests(calls):
    return [c["request"] for c in calls if "request" in c]


def test_call_goes_over_one_channel_to_the_named_server(fake_rex, monkeypatch, inside_rex_terminal):
    channel(monkeypatch, **{"session.list": {"result": {"sessions": []}}})
    client = RexClient(server="unix:///tmp/r.sock")
    try:
        assert client.call("session.list", {"a": 1}) == {"sessions": []}
        assert client.call("other.method", {"b": 2}) == {"echo": {"b": 2}}
    finally:
        client.close()
    calls = fake_rex()
    starts = [c for c in calls if c.get("channel")]
    assert len(starts) == 1, "one child for every request"
    assert starts[0]["argv"] == ["-S", "unix:///tmp/r.sock", "--autostart=false", "do", "-e"]
    assert not set(rex_cli.CALLER_REX_ENV) & set(starts[0]["env"])
    assert [(r["method"], r["params"]) for r in requests(calls)] == [
        ("session.list", {"a": 1}),
        ("other.method", {"b": 2}),
    ]


def test_channel_reaches_every_session_without_joining_one():
    assert 'rex.call("session.attach_all", {event_scope = "session"})' in rex_cli.CHANNEL_LUA


def test_default_server_is_not_named(fake_rex, monkeypatch):
    client = RexClient()
    try:
        client.call("x")
    finally:
        client.close()
    assert fake_rex()[0]["argv"][:3] == ["--autostart=false", "do", "-e"]


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ('stream response "c-1" failed: block not found (status=404 code=not_found)', "not_found"),
        ("session gone (status=404 code=session_not_found)", "session_not_found"),
        ("stream is not attached to session s (status=409 code=conflict)", "conflict"),
    ],
)
def test_refusals_carry_their_code(fake_rex, monkeypatch, text, kind):
    channel(monkeypatch, **{"block.close": {"error": text}})
    client = RexClient()
    try:
        with pytest.raises(RexApiError) as caught:
            client.call("block.close", {})
        assert caught.value.kind == kind
        assert client.call("after") == {"echo": {}}, "a refusal keeps the channel"
    finally:
        client.close()


def test_a_lost_connection_starts_a_new_child(fake_rex, monkeypatch):
    """The child outlives its server and never reconnects: every later call would fail."""
    gone = "reading API control: reading control message: failed to read frame header: EOF"
    channel(monkeypatch, **{"session.list": {"error": gone}})
    client = RexClient()
    try:
        with pytest.raises(TerminalBackendError, match="frame header") as caught:
            client.call("session.list")
        assert not isinstance(caught.value, (RexApiError, RexNotSentError))
        assert client.call("after") == {"echo": {}}
    finally:
        client.close()
    assert len([c for c in fake_rex() if c.get("channel")]) == 2


def test_an_out_of_order_reply_starts_a_new_channel(fake_rex, monkeypatch):
    """Every later reply would be one behind on the same child."""
    channel(monkeypatch, **{"skewed": {"skew": True, "result": {}}})
    client = RexClient()
    try:
        with pytest.raises(TerminalBackendError, match="out of order"):
            client.call("skewed")
        assert client.call("after") == {"echo": {}}
    finally:
        client.close()
    assert len([c for c in fake_rex() if c.get("channel")]) == 2


def test_no_server_is_not_sent(fake_rex, monkeypatch):
    monkeypatch.setenv("FAKE_REX_CHANNEL_DOWN", "Error: no Rex server is running at /x.sock")
    with pytest.raises(RexNotSentError):
        RexClient().status()


def test_a_child_that_dies_mid_request_may_have_run(fake_rex, monkeypatch):
    channel(monkeypatch, **{"block.close": {"exit": "boom"}})
    client = RexClient()
    try:
        client.call("first")
        with pytest.raises(TerminalBackendError, match="lost block.close") as caught:
            client.call("block.close", {})
        assert not isinstance(caught.value, (RexApiError, RexNotSentError))
        assert client.call("again") == {"echo": {}}, "the next call starts a new child"
    finally:
        client.close()
    assert len([c for c in fake_rex() if c.get("channel")]) == 2


def test_timeout_is_not_not_sent(fake_rex, monkeypatch):
    channel(monkeypatch, **{"slow": {"hang": True}})
    client = RexClient()
    try:
        with pytest.raises(TerminalBackendError, match="lost slow") as caught:
            client.call("slow", timeout=0.5)
        assert not isinstance(caught.value, RexNotSentError)
    finally:
        client.close()


def test_closed_client_sends_nothing(fake_rex, monkeypatch):
    client = RexClient()
    client.call("x")
    client.close()
    with pytest.raises(RexNotSentError):
        client.call("y")
    assert [r["method"] for r in requests(fake_rex())] == ["x"]


def test_close_does_not_wait_for_a_call_in_flight_and_is_final(fake_rex, monkeypatch):
    """close() ends a call the channel is waiting on instead of waiting out its timeout."""
    channel(monkeypatch, **{"slow": {"hang": True}})
    client = RexClient()
    client.call("x")  # the child is up
    failed = []

    def held():
        try:
            client.call("slow", timeout=30)
        except TerminalBackendError as exc:
            failed.append(exc)

    caller = threading.Thread(target=held)
    caller.start()
    deadline = time.monotonic() + 5
    while not client._lock.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)  # the request is on the wire
    started = time.monotonic()
    client.close()
    caller.join(5)
    assert not caller.is_alive() and time.monotonic() - started < 5
    assert failed and "lost slow" in str(failed[0])
    assert not isinstance(failed[0], RexNotSentError), "it was written, so it may have run"
    with pytest.raises(RexNotSentError, match="closed before y"):
        client.call("y")
    assert len([c for c in fake_rex() if c.get("channel")]) == 1  # no new child after close


def test_an_undecodable_request_is_refused_and_the_channel_stays(fake_rex, monkeypatch):
    channel(monkeypatch, **{"odd": {"undecodable": True}})
    client = RexClient()
    try:
        with pytest.raises(RexApiError) as caught:
            client.call("odd")
        assert caught.value.kind == "bad_request"
        assert client.call("again") == {"echo": {}}
    finally:
        client.close()
    assert len([c for c in fake_rex() if c.get("channel")]) == 1


def test_a_lone_surrogate_is_not_sent(fake_rex):
    client = RexClient()
    with pytest.raises(RexNotSentError, match="cannot send block.event"):
        client.call("block.event", {"text": "a\ud800b"})
    client.close()
    assert fake_rex() == []


def test_hello_logs_the_tested_api_revision_without_a_warning(fake_rex, monkeypatch, caplog):
    revision = rex_cli.TESTED_API_REVISION
    channel(monkeypatch, **{"server.status": {"result": {"api_revision": revision}}})
    client = RexClient()
    try:
        with caplog.at_level(logging.INFO, logger=rex_cli.__name__):
            assert client.hello()["api_revision"] == revision
    finally:
        client.close()
    assert f"rex: server API revision {revision}" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "info, said",
    [
        ({"api_revision": 40, "api_min_revision": 31}, "revisions 31 to 40"),
        ({"api_revision": 30, "api_min_revision": 20}, "revisions 20 to 30"),
        ({"api_min_revision": 0}, "revisions 0 to 0"),
    ],
)
def test_another_api_revision_is_a_warning_and_the_client_still_works(
    fake_rex, monkeypatch, caplog, info, said
):
    channel(monkeypatch, **{"server.status": {"result": info or {"x": 1}}})
    client = RexClient()
    try:
        client.hello()
    finally:
        client.close()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and said in warnings[0]
    assert f"tested against revision {rex_cli.TESTED_API_REVISION}" in warnings[0]


def test_run_failures(fake_rex, monkeypatch):
    reply(monkeypatch, stderr="Error: bad (status=400 code=bad_request)", rc=1)
    with pytest.raises(RexApiError) as caught:
        RexClient().run(["send-key", "enter"])
    assert caught.value.kind == "bad_request"
    reply(monkeypatch, stderr="Error: no Rex server is running", rc=4)
    with pytest.raises(RexNotSentError):
        RexClient().run(["send-key", "enter"])
    reply(monkeypatch, stderr="boom", rc=1)
    with pytest.raises(TerminalBackendError) as caught2:
        RexClient().run(["send-key", "enter"])
    assert not isinstance(caught2.value, (RexApiError, RexNotSentError))
    reply(monkeypatch, sleep=5)
    with pytest.raises(TerminalBackendError, match="timed out"):
        RexClient().run(["send-key", "enter"], timeout=0.5)


def test_missing_binary_is_not_sent(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(rex_cli, "REX_APP_BINARY", str(tmp_path / "nope"))
    with pytest.raises(RexNotSentError):
        RexClient().call("x")


def test_rex_binary_lookup(fake_rex, monkeypatch, tmp_path):
    assert rex_binary() == str(tmp_path / "rex")
    assert rex_binary(str(tmp_path / "rex")) == str(tmp_path / "rex")
    with pytest.raises(TerminalBackendError, match="not found"):
        rex_binary(str(tmp_path / "other"))


def test_rex_binary_falls_back_to_the_app(monkeypatch, tmp_path):
    app = tmp_path / "app-rex"
    app.write_text("#!/bin/sh\n")
    app.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(rex_cli, "REX_APP_BINARY", str(app))
    monkeypatch.setattr(rex_cli.sys, "platform", "darwin")
    assert rex_binary() == str(app)
    monkeypatch.setattr(rex_cli.sys, "platform", "linux")
    with pytest.raises(TerminalBackendError, match="not installed"):
        rex_binary()


def test_rex_env_drops_caller_pointers_and_named_keys(monkeypatch, inside_rex_terminal):
    monkeypatch.setenv("CLAUDECODE", "1")
    env = rex_env(lambda k: k == "CLAUDECODE")
    assert not set(rex_cli.CALLER_REX_ENV) & set(env)
    assert "CLAUDECODE" not in env and "PATH" in env


def test_start_server_passes_its_state_dir_flags_and_env_names(fake_rex, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("KEPT_SECRET", "hunter2")
    monkeypatch.setenv("odd.name", "1")  # not a name --env can take
    reply(monkeypatch, stdout="{}")
    RexClient(server=SERVER).start_server("/home/rex/state", lambda k: k.startswith("CLAUDE"))
    (call,) = fake_rex()
    argv = call["argv"]
    assert argv[:2] == ["-S", SERVER] and "--autostart=false" not in argv
    assert argv[2:6] == ["server", "start", "--state-dir", "/home/rex/state"]
    # No limits, and session restore left on (Rex's default).
    assert argv[6:9] == ["--max-sessions=0", "--max-windows=0", "--max-blocks=0"]
    assert argv[6:9] == list(rex_cli.OWN_SERVER_FLAGS) and not any("restore" in a for a in argv)
    assert argv[-1] == "--json"
    # A new server gets only what --env names: everything but the dropped keys,
    # by name, so no value is on the command line.
    named = argv[9:-1]
    assert named[0::2] == ["--env"] * (len(named) // 2)
    assert "KEPT_SECRET" in named[1::2] and "PATH" in named[1::2]
    assert "CLAUDECODE" not in named and "odd.name" not in named
    assert not any("hunter2" in arg for arg in argv)
    assert "CLAUDECODE" not in call["env"]


def test_start_server_never_starts_the_users_own_server(fake_rex):
    with pytest.raises(TerminalBackendError, match="needs the server's address"):
        RexClient().start_server("/home/rex/state")
    assert fake_rex() == []


def test_start_server_failure(fake_rex, monkeypatch):
    reply(monkeypatch, stderr="nope", rc=1)
    with pytest.raises(TerminalBackendError, match="server start failed"):
        RexClient(server=SERVER).start_server("/home/rex/state")


def test_status_must_be_an_object(fake_rex, monkeypatch):
    channel(monkeypatch, **{"server.status": {"result": []}})
    client = RexClient()
    try:
        with pytest.raises(TerminalBackendError):
            client.status()
    finally:
        client.close()
    channel(monkeypatch, **{"server.status": {"result": {"api_revision": 31}}})
    client = RexClient()
    try:
        assert client.status()["api_revision"] == 31
    finally:
        client.close()


def test_send_key_argv(fake_rex, monkeypatch):
    RexClient().send_key("session:1", "block:2", "enter", "ctrl+c")
    (key,) = fake_rex()
    assert key["argv"][1:] == ["send-key", "-s", "session:1", "-b", "block:2", "enter", "ctrl+c"]


def test_subscription_yields_events_then_eof(fake_rex, monkeypatch):
    reply(
        monkeypatch,
        lines=['{"type": "session_created"}', "not json", "[1]", '{"type": "b"}'],
        stderr="bye",
        rc=1,
    )
    sub = RexClient().subscribe()
    try:
        assert sub.next_event(5) == {"type": "session_created"}
        assert sub.next_event(5) == {"type": "b"}
        with pytest.raises(EOFError, match="bye"):
            sub.next_event(5)
        with pytest.raises(EOFError):
            sub.next_event(5)
    finally:
        sub.close()
    assert fake_rex()[0]["argv"] == ["--autostart=false", "events", "--all", "--json"]


def test_undecodable_output_does_not_end_the_stream(fake_rex, monkeypatch):
    reply(monkeypatch, raw="ff0a", lines=['{"type": "a"}'], rc=1)
    sub = RexClient().subscribe()
    try:
        assert sub.next_event(5) == {"type": "a"}
        with pytest.raises(EOFError):
            sub.next_event(5)
    finally:
        sub.close()


def test_a_chatty_stderr_does_not_stall_the_stream(fake_rex, monkeypatch):
    """More than a pipe holds on stderr: unread, it would block the child before its output."""
    reply(monkeypatch, stderr_bytes=1 << 20, lines=['{"type": "a"}'], sleep=5)
    sub = RexClient().subscribe()
    try:
        assert sub.next_event(5) == {"type": "a"}
    finally:
        sub.close()


def test_subscription_silence_is_none(fake_rex, monkeypatch):
    reply(monkeypatch, sleep=5)
    sub = RexClient().subscribe()
    try:
        assert sub.next_event(0.2) is None
        assert sub.alive()
    finally:
        sub.close()
    assert not sub.alive()
