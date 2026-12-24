"""Client for a Rex server, spoken through the `rex` CLI.

CAO never speaks the server's socket protocol. API requests go through one
long-lived `rex do` child that runs a small Lua script: it reads one JSON
request per line on stdin, makes it with ``rex.call`` (docs/reference/lua) and
writes the reply as one JSON line. One child keeps one connection, so a request
costs well under a millisecond instead of a `rex` process per request. Keys,
the event stream and starting the server use their own `rex` commands.

The CLI finds the user's own server by default, the one the Rex app starts;
``server`` names another (``unix://…``, ``ssh://…``), such as the one CAO runs
for itself.
"""

import collections
import itertools
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from cli_agent_orchestrator.backends.base import TerminalBackendError

logger = logging.getLogger(__name__)

# Where Rex.app keeps the CLI on macOS; it is not on PATH unless the user
# linked it there.
REX_APP_BINARY = "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
# Inherited from a Rex terminal (cao-server may run in one), these would point
# the CLI at the caller's pane, session, app or server instead of the one CAO
# names on each call.
CALLER_REX_ENV = ("REX_BLOCK", "REX_SESSION", "REX_CLIENT", "REX_SERVER")
# The API revision this client and RexBackend were written and tested against
# (Rex 1.0.1). `server.status` reports the newest revision a server supports
# as ``api_revision`` and the oldest as ``api_min_revision``.
TESTED_API_REVISION = 31
# The CLI's own per-request limit is 10 s (`--timeout`); give it room to say so.
CALL_TIMEOUT_S = 15.0
# `rex server start` returns once the server answers; 30 s covers a cold start.
SERVER_START_TIMEOUT_S = 30
# What a server CAO starts for itself runs with. Rex's per-server limits (64
# sessions, 64 windows in one) would cap CAO's sessions and terminals, so they
# are off. Session restore stays on, Rex's default: after a restart the server
# brings back its sessions and the agents it can start again.
OWN_SERVER_FLAGS = ("--max-sessions=0", "--max-windows=0", "--max-blocks=0")
# `rex server start --env` takes NAME or NAME=VALUE: only plain names are safe to pass.
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
# Reaping a `rex` child we just SIGKILLed: it holds no state to flush, so it
# exits at once; the bound only keeps a wedged kernel from hanging close().
REAP_TIMEOUT_S = 5
# A child whose stdout ended is exiting; how long to wait for it before reading
# what it wrote to stderr. Only the error text depends on it.
EXIT_WAIT_S = 1
# How much of a child's stderr to keep for its error message. The pipe is read
# while the child runs, so a chatty child never blocks on a full pipe.
STDERR_KEEP_LINES = 50
# The CLI reports a server's refusal as `... (status=404 code=not_found)`, and
# rex.call returns the same text. The CLI's exit code does not tell refusals
# apart (not_found exits 3, bad_request 1).
_CODE_RE = re.compile(r"\bcode=([a-z_]+)\)")
_NO_SERVER_RE = re.compile(r"no Rex server is running|connection refused|no such file", re.I)
_EOF = object()

# The channel. A connection may use a session's methods only once it is
# attached to it; `session.attach_all` lets it use every session's without
# joining any (the Rex app does not list it as a client of the user's
# sessions). Its "session" scope leaves out block output events, and the `rex`
# host drains the rest. rex.call returns nil and the error text instead of
# raising (docs/reference/lua). A line it cannot decode still gets a reply,
# without an id, so the caller learns at once that nothing ran.
CHANNEL_LUA = """
local _, err = rex.call("session.attach_all", {event_scope = "session"})
if err ~= nil then error("session.attach_all: " .. tostring(err)) end
for line in io.lines() do
  local ok, req = pcall(rex.json.decode, line)
  if ok and type(req) == "table" then
    local res, call_err = rex.call(req.method, req.params or {})
    local reply = {id = req.id}
    if res == nil and call_err ~= nil then
      reply.error = tostring(call_err)
    else
      reply.result = res
    end
    io.write(rex.json.encode(reply), "\\n")
  else
    io.write(rex.json.encode({error = "rex: undecodable request (code=bad_request)"}), "\\n")
  end
  io.flush()
end
"""


class RexApiError(TerminalBackendError):
    """The server refused a request; ``kind`` is its stable error code (``not_found``...)."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"rex {kind}: {message}")
        self.kind = kind
        self.message = message


class RexNotSentError(TerminalBackendError):
    """The request never reached a Rex server: nothing it asked for can have run."""


def rex_binary(configured: Optional[str] = None) -> str:
    """The `rex` CLI: ``configured``, else `rex` on PATH, else Rex.app's copy."""
    if configured:
        path = shutil.which(configured)
        if not path:
            raise RexNotSentError(f"rex binary not found: {configured}")
        return path
    path = shutil.which("rex")
    if path:
        return path
    if sys.platform == "darwin" and os.access(REX_APP_BINARY, os.X_OK):
        return REX_APP_BINARY
    raise RexNotSentError(
        "Rex is not installed: `rex` is not on PATH (install Rex, or set terminal.rex_binary)"
    )


def rex_env(drop: Optional[Callable[[str], bool]] = None) -> Dict[str, str]:
    """This process's environment without the caller's Rex pointers (and ``drop`` keys)."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in CALLER_REX_ENV and (drop is None or not drop(k))
    }


def note_api_revision(info: Mapping[str, Any]) -> None:
    """Log the server's API revision; warn when it is not the tested one.

    Rex is updated on its own schedule. A server that changes an event or a
    method does not refuse CAO, it just stops behaving as RexBackend expects
    (herdr 0.9 did that to the herdr backend), so an untested revision is worth
    a warning. CAO still runs: a newer revision is usually compatible.
    """
    newest = info.get("api_revision", 0)  # the server leaves a 0 out
    if newest == TESTED_API_REVISION:
        logger.info("rex: server API revision %s", newest)
        return
    logger.warning(
        "rex: the server supports API revisions %s to %s; CAO was tested against revision %s. "
        "Terminal status, input or inbox delivery may not work as documented",
        info.get("api_min_revision", 0),
        newest,
        TESTED_API_REVISION,
    )


def _error(text: str, what: str) -> TerminalBackendError:
    text = text.strip() or f"{what} failed"
    found = _CODE_RE.search(text)
    if found:
        return RexApiError(found.group(1), text.removeprefix("Error: "))
    if _NO_SERVER_RE.search(text):
        return RexNotSentError(f"rex server unreachable for {what}: {text}")
    return TerminalBackendError(f"rex {what} failed: {text}")


class _Child:
    """One long-lived `rex` child; a reader thread queues the JSON objects it prints, one a line."""

    def __init__(self, argv: List[str], stdin: int = subprocess.DEVNULL) -> None:
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=rex_env(),
            )
        except OSError as exc:
            raise RexNotSentError(f"could not start rex: {exc}") from exc
        self._lines: "queue.Queue[Any]" = queue.Queue()
        self._err: "collections.deque[str]" = collections.deque(maxlen=STDERR_KEEP_LINES)
        self._err_reader = threading.Thread(target=self._drain_stderr, daemon=True)
        self._err_reader.start()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict):
                    self._lines.put(message)
        except (OSError, ValueError):
            pass  # the pipe closed under us (close()): the end of the output all the same
        finally:
            self._lines.put(_EOF)

    def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        try:
            for line in self._proc.stderr:
                self._err.append(line)
        except (OSError, ValueError):
            pass

    def alive(self) -> bool:
        return self._proc.poll() is None

    def next(self, timeout: float) -> Optional[Dict[str, Any]]:
        """The next object, or None after ``timeout`` of silence; EOFError once the output ends."""
        try:
            item = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is _EOF:
            self._lines.put(_EOF)  # later calls see the end too
            raise EOFError(self._stderr() or f"rex exited with {self._proc.poll()}")
        return dict(item)

    def _stderr(self) -> str:
        """The end of what the child said on stderr before it exited (empty while it runs)."""
        try:
            self._proc.wait(timeout=EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            return ""
        self._err_reader.join(timeout=EXIT_WAIT_S)
        return "".join(self._err).strip()

    def close(self) -> None:
        if self.alive():
            self._proc.kill()
        try:
            self._proc.wait(timeout=REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class _Channel(_Child):
    """The `rex do` child running CHANNEL_LUA: a request line in, its reply line out."""

    def __init__(self, argv: List[str]) -> None:
        super().__init__(argv, stdin=subprocess.PIPE)
        self.answered = False

    def write(self, message: Dict[str, Any]) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

    def get(self, timeout: float) -> Dict[str, Any]:
        reply = self.next(timeout)
        if reply is None:
            raise TimeoutError(f"no reply in {timeout:.0f}s")
        self.answered = True
        return reply


class RexSubscription(_Child):
    """The `rex events` child.

    Rex sends no heartbeat and keeps no sequence numbers: a quiet stream is a
    quiet server, and a reconnect must re-read state, not replay events.
    """

    def next_event(self, timeout: float) -> Optional[Dict[str, Any]]:
        """Next event, or None after ``timeout`` of silence; EOFError once the stream ends."""
        return self.next(timeout)


class RexClient:
    """Requests to one Rex server. Thread-safe; one request at a time on its channel."""

    def __init__(self, server: Optional[str] = None, binary: Optional[str] = None) -> None:
        self.server = server or None
        self._binary = binary
        self._lock = threading.Lock()
        self._channel: Optional[_Channel] = None
        self._ids = itertools.count(1)
        self._closed = False

    def argv(self, *args: str, autostart: bool = False) -> List[str]:
        """The command line for ``args`` against this client's server."""
        argv = [rex_binary(self._binary)]
        if self.server:
            argv += ["-S", self.server]
        if not autostart:
            argv.append("--autostart=false")
        return argv + list(args)

    def run(
        self,
        args: Sequence[str],
        *,
        timeout: float = CALL_TIMEOUT_S,
        what: str = "",
        autostart: bool = False,
        env: Optional[Mapping[str, str]] = None,
    ) -> str:
        """Run one `rex` command and return its stdout.

        ``env`` replaces the environment `rex` gets, ``rex_env()`` by default.

        Raises:
            RexNotSentError: No binary, or no server answered: nothing ran.
            RexApiError: The server refused the request: nothing ran.
            TerminalBackendError: Anything else, including a timeout, after
                which the request may have run.
        """
        what = what or " ".join(args[:3])
        try:
            done = subprocess.run(
                self.argv(*args, autostart=autostart),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=rex_env() if env is None else env,
                check=False,
            )
        except OSError as exc:
            raise RexNotSentError(f"could not run rex for {what}: {exc}") from exc
        except subprocess.TimeoutExpired:
            # Sent but unanswered: it may have run, so never resend.
            raise TerminalBackendError(f"rex {what} timed out after {timeout:.0f}s") from None
        if done.returncode != 0:
            raise _error(done.stderr, what)
        return done.stdout

    def call(
        self,
        method: str,
        params: Optional[Mapping[str, Any]] = None,
        timeout: float = CALL_TIMEOUT_S,
    ) -> Any:
        """One API request over the channel; returns the decoded result.

        Raises:
            RexNotSentError: No binary, no server, or a closed client: nothing ran.
            RexApiError: The server refused the request: nothing ran.
            TerminalBackendError: The channel died or went quiet after the
                request was written, so it may have run; never resent.
        """
        request = {"id": next(self._ids), "method": method, "params": dict(params or {})}
        try:
            # json.dumps writes a lone surrogate as an escape that is no
            # character: refuse it here rather than leave it to Rex's decoder.
            json.dumps(request, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise RexNotSentError(f"rex cannot send {method}: {exc.reason}") from None
        with self._lock:
            channel = self._write(request, method)
            try:
                reply = channel.get(timeout)
            except EOFError as exc:
                self._drop()
                if not channel.answered and _NO_SERVER_RE.search(str(exc)):
                    # The child exited before it reached a server.
                    raise RexNotSentError(f"rex server unreachable for {method}: {exc}") from None
                raise TerminalBackendError(f"rex lost {method}: {exc}") from None
            except TimeoutError as exc:
                self._drop()
                raise TerminalBackendError(f"rex lost {method}: {exc}") from None
            if reply.get("id") is None and "error" in reply:
                pass  # the channel could not read the request: nothing ran
            elif reply.get("id") != request["id"]:
                # Every later reply would be one behind: start a new channel.
                self._drop()
                raise TerminalBackendError(f"rex answered {method} out of order: {reply!r}")
            if "error" in reply and not _CODE_RE.search(str(reply["error"])):
                # Not the server's refusal: the child lost its connection (the
                # server stopped or restarted) and never reconnects by itself.
                self._drop()
        if "error" in reply:
            raise _error(str(reply["error"]), method)
        result = reply.get("result")
        return {} if result is None else result

    def _write(self, request: Dict[str, Any], method: str) -> _Channel:
        """Write ``request`` to the channel, opening one when none is alive."""
        for attempt in (0, 1):
            if self._channel is None or not self._channel.alive():
                self._drop()
                if self._closed:
                    raise RexNotSentError(f"rex client closed before {method}")
                self._channel = _Channel(self.argv("do", "-e", CHANNEL_LUA))
                if self._closed:  # close() ran while the child started
                    self._drop()
                    raise RexNotSentError(f"rex client closed before {method}")
            try:
                self._channel.write(request)
                return self._channel
            except (OSError, ValueError):
                self._drop()  # not written, so one resend on a new channel is safe
        raise RexNotSentError(f"rex unreachable for {method}")

    def _drop(self) -> None:
        if self._channel is not None:
            try:
                self._channel.close()
            except Exception:  # noqa: BLE001 - already broken
                pass
        self._channel = None

    def close(self) -> None:
        """End the channel now, without waiting for a call in flight.

        A call in flight gets EOF and fails as lost: it may have run. Calls
        after this one fail as not sent: a closed client never starts another
        `rex do` child.
        """
        self._closed = True
        channel = self._channel
        if channel is not None:
            try:
                channel.close()
            except Exception:  # noqa: BLE001 - already broken
                pass

    def status(self) -> Dict[str, Any]:
        """``server.status``; raises RexNotSentError when no server answers."""
        info = self.call("server.status")
        if not isinstance(info, dict) or not info:
            raise TerminalBackendError(f"rex server.status returned {info!r}")
        return info

    def hello(self) -> Dict[str, Any]:
        """``status()``, with its API revision checked (note_api_revision)."""
        info = self.status()
        note_api_revision(info)
        return info

    def start_server(
        self, state_dir: str, drop_env: Optional[Callable[[str], bool]] = None
    ) -> None:
        """Start this client's server if it is not running (idempotent).

        The server keeps its state under ``state_dir`` and runs with
        OWN_SERVER_FLAGS. `rex server start` gives a new server only the
        variables that ``--env`` names, and every terminal inherits the
        server's environment: this passes all of this process's but the
        ``drop_env`` keys, by name, so no value shows in the process list.
        All of it only matters when this call is the one that starts the server.
        """
        if not self.server:
            # Without -S this would start the user's own server with CAO's flags.
            raise TerminalBackendError("rex server start needs the server's address")
        env = rex_env(drop_env)
        args = ["server", "start", "--state-dir", state_dir, *OWN_SERVER_FLAGS]
        for name in sorted(env):
            if _ENV_NAME_RE.match(name):
                args += ["--env", name]
        self.run(
            [*args, "--json"],
            timeout=SERVER_START_TIMEOUT_S,
            what="server start",
            autostart=True,
            env=env,
        )

    def send_key(self, session_id: str, block_id: str, *keys: str) -> None:
        """Press ``keys`` (Rex key names: ``enter``, ``escape``, ``ctrl+c``...).

        `rex send-key` turns a key name into the physical-key event a block
        takes (``block.event`` type ``key``), so keys go through it.
        """
        self.run(["send-key", "-s", session_id, "-b", block_id, *keys], what="send-key")

    def subscribe(self) -> RexSubscription:
        """Follow every event on the server (`rex events --all --json`)."""
        return RexSubscription(self.argv("events", "--all", "--json"))
