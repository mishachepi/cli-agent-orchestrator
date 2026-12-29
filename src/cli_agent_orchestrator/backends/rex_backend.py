"""RexBackend: TerminalBackend on a Rex server, shown in the Rex app.

A CAO session starts as one Rex session, each CAO terminal as one window (a
tab in the app) holding one terminal block. By default CAO runs a Rex server
of its own, as herdr-app runs its own herdr-core session, and starts it when it is
not running; the user adds it to the Rex app as a host to watch and type into
agents. That server restores its sessions after a restart, with the agents Rex
may start again; CAO closes the restored terminals no agent came back in.
``terminal.rex_server`` names another server instead, which CAO never
starts. On any server CAO only reads or changes blocks whose label carries its
identity: ``cao:<home>:<terminal_id>``.

That label is also how CAO finds a terminal. The session and window names it
is asked for are the ones in its own rows, and the row gives the terminal id:
the user may rename a tab or a session in the Rex app, or move a tab to
another session, and the terminal stays the same one to CAO.
"""

import logging
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple, TypeVar

from cli_agent_orchestrator.backends.app_common import (
    cao_home_label,
    is_provider_session_key,
    terminal_env,
)
from cli_agent_orchestrator.backends.base import (
    InputNotSentError,
    TerminalBackend,
    TerminalBackendError,
    TerminalCleanupOutcome,
    TerminalCleanupResult,
    TerminalNotFoundError,
)
from cli_agent_orchestrator.clients.rex_cli import (
    RexApiError,
    RexClient,
    RexNotSentError,
    RexSubscription,
)
from cli_agent_orchestrator.constants import (
    BRACKETED_PASTE_INCOMPATIBLE_SHELLS,
    REX_READ_MAX_LINES,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

FLAVOR = "com.superlogical.terminal.shell"
BLOCK_LABEL_PREFIX = "cao"
# Same size CAO gives a tmux window. A Rex app that shows the terminal becomes
# its owner and resizes it to its own window.
TERMINAL_COLUMNS = 220
TERMINAL_ROWS = 50
# Error kinds that refuse a request before it acts: nothing was typed.
_NOTHING_TYPED_KINDS = frozenset({"not_found", "session_not_found", "bad_request", "conflict"})
# Kinds that mean a cached session or block id is stale.
_GONE_KINDS = frozenset({"not_found", "session_not_found"})
# A tail read first asks for this many bytes per wanted line (Rex's text
# format trims trailing spaces, so agent output averages well under it), and
# reads four times as far back each time that holds too few lines.
TAIL_BYTES_PER_LINE = 160
TAIL_GROWTH = 4
# Most bytes one blob_read returns (Rex lowers larger values to this).
BLOB_READ_MAX_BYTES = 983040
# CAO's own server lives in this directory of the CAO home. The Rex app names
# a host it adds after the socket file.
OWN_SERVER_DIR = "rex"
OWN_SERVER_SOCKET = "cao.sock"
# Longest Unix socket path, in bytes, that binds on macOS (Linux takes 107).
SOCKET_PATH_MAX_BYTES = 103
# A server CAO starts brings back its saved sessions: each terminal as a shell
# in its directory, with the agent started again in it when Rex may resume that
# program (docs/features/session-restore). How long a restored terminal may
# stay at its shell before CAO takes its agent for gone, and how often it looks.
RESUME_WAIT_S = 30.0
RESUME_POLL_S = 1.0

# OSC 7501 program status (docs/build/program-status) to CAO status. No
# "error": like herdr-app, an agent back at its prompt after a failed turn must
# not make terminal_service refuse every later input; the screen decides.
REX_STATUS_TO_TERMINAL_STATUS: Dict[str, TerminalStatus] = {
    "working": TerminalStatus.PROCESSING,
    "blocked": TerminalStatus.WAITING_USER_ANSWER,
    "done": TerminalStatus.COMPLETED,
    "idle": TerminalStatus.IDLE,
}

# tmux key names Rex spells differently (the rest are the same in lower case:
# enter, escape, tab, space, up...), and tmux's modifier prefixes.
_TMUX_KEY_NAMES = {"btab": "shift+tab", "bspace": "backspace"}
_TMUX_MODIFIERS = {"c-": "ctrl", "m-": "alt", "s-": "shift"}

# A login shell at the front of a block means no program runs in it.
_SHELLS = BRACKETED_PASTE_INCOMPATIBLE_SHELLS | {"nu", "login"}


def own_server_dir() -> Path:
    """Where CAO keeps the Rex server it runs for itself: ``<CAO home>/rex``."""
    from cli_agent_orchestrator import constants

    return Path(constants.CAO_HOME_DIR).absolute() / OWN_SERVER_DIR


def socket_address(socket: Path) -> str:
    """``socket`` as a server address `rex -S` and the Rex app take."""
    return "unix://" + urllib.parse.quote(str(socket))


def block_label(home: str, terminal_id: str) -> str:
    """The label CAO gives the block of ``terminal_id`` (at most 128 characters)."""
    return f"{BLOCK_LABEL_PREFIX}:{home}:{terminal_id}"


def terminal_id_from_label(label: Any, home: str) -> Optional[str]:
    """The CAO terminal id in a block label of this server's ``home``, else None."""
    if not isinstance(label, str):
        return None
    parts = label.split(":")
    if len(parts) != 3 or parts[0] != BLOCK_LABEL_PREFIX or parts[1] != home or not parts[2]:
        return None
    return parts[2]


# The root record's message in Claude Code once its turn ended and only commands
# or monitors it started still run, such as "1 shell, 1 monitor still running".
_ONLY_TASKS_RUN = re.compile(r"\d+ (?:shell|monitor)s?(?:, \d+ (?:shell|monitor)s?)* still running")


def aggregate_program_status(records: Iterable[Any]) -> Optional[str]:
    """One state for a terminal's OSC 7501 records, or None.

    A program can be ``idle`` at its prompt while one of its workers is
    ``blocked``, so any ``blocked`` record wins. Then the root record (the one
    without an ``id``) decides: a ``working`` child does not make the program
    busy, because a command left in the background is one too. Claude Code keeps
    its root ``working`` while it waits for an agent or a workflow. It also does
    so when only commands or monitors still run, which its message tells apart:
    that turn is ``done``. Without a root record, any ``working`` one counts.
    """
    states: Dict[str, str] = {}
    root_msg = ""
    for record in records:
        if not isinstance(record, dict):
            continue
        state = record.get("state")
        if isinstance(state, str):
            record_id = str(record.get("id") or "")
            states[record_id] = state
            if not record_id:
                root_msg = str(record.get("msg") or "")
    values = set(states.values())
    if "blocked" in values:
        return "blocked"
    root = states.get("")
    if root == "working" and _ONLY_TASKS_RUN.fullmatch(root_msg):
        return "done"
    if root is None and "working" in values:
        return "working"
    return root


def rex_key_name(key: str) -> str:
    """A tmux key name (send_special_key, ``/terminals/{id}/key``) in Rex key syntax.

    Rex ignores the case of a key (docs/customize/keyboard-shortcuts), so an
    upper-case letter is ``shift+`` the letter. tmux's ``M-`` is Alt; Rex's
    ``meta`` would be Cmd.
    """
    key = key or "Enter"
    if len(key) == 1:
        return f"shift+{key.lower()}" if key.isupper() else key
    modifier = _TMUX_MODIFIERS.get(key[:2].lower())
    if modifier and len(key) > 2:
        return f"{modifier}+{rex_key_name(key[2:])}"
    lowered = key.lower()
    return _TMUX_KEY_NAMES.get(lowered, lowered)


def shell_in_front(process: Any) -> bool:
    """Whether the block's front program is its login shell, so no program runs.

    Rex keeps a terminal's status records after the program that wrote them
    exits ("done" and "error" by design, any state after a crash). A record's
    owner is the front process when it arrived, left out when that process was
    gone before the server looked, so the owner alone can't tell. A shell back
    at the front means no program is running, and its records are stale.
    """
    if not isinstance(process, dict):
        return False
    front = process.get("foreground")
    if not isinstance(front, dict):
        return False
    name = os.path.basename(str(front.get("name") or "")).lstrip("-")
    return name in _SHELLS


def row_names() -> Dict[str, Tuple[str, str]]:
    """Terminal id -> the (session, window) names in its row, oldest row first."""
    from cli_agent_orchestrator.clients.database import list_all_terminals

    return {
        str(row["id"]): (str(row["tmux_session"]), str(row["tmux_window"]))
        for row in list_all_terminals()
    }


class RexBackend(TerminalBackend):
    """TerminalBackend for a Rex server."""

    def __init__(
        self,
        server: Optional[str] = None,
        binary: Optional[str] = None,
        client: Optional[RexClient] = None,
        session: Optional[str] = None,
    ) -> None:
        from cli_agent_orchestrator.backends.factory import ConfigurationError

        # ``terminal.rex_session``: the label of the one Rex session every CAO
        # session opens its tabs in, or None for a Rex session each.
        self._shared = session or None
        self._create_lock = threading.Lock()

        # The directory of CAO's own server, or None on a server the user named.
        self._own_dir: Optional[Path] = None
        if not server:
            self._own_dir = own_server_dir()
            socket = self._own_dir / OWN_SERVER_SOCKET
            size = len(os.fsencode(socket))
            if size > SOCKET_PATH_MAX_BYTES:
                raise ConfigurationError(
                    f"the socket path of CAO's Rex server is {size} bytes, and a Unix socket "
                    f"path holds at most {SOCKET_PATH_MAX_BYTES}: {socket}. Use a shorter "
                    "CAO_HOME_DIR, or start a Rex server yourself and name it in "
                    "terminal.rex_server."
                )
            server = socket_address(socket)
        self._server = server
        self._client = client or RexClient(server=server, binary=binary)
        self._home = cao_home_label()
        # (session name, window name) -> (session id, block id). Ids never
        # change or get reused (docs/automate/cli), so a hit stays right until
        # the block goes; a call that finds it gone drops it and looks again.
        self._where: Dict[Tuple[str, str], Tuple[str, str]] = {}
        # Terminal id -> (session name, window name) of the terminals this
        # process started: a block is there before its row is.
        self._started: Dict[str, Tuple[str, str]] = {}
        self._where_lock = threading.Lock()
        self._connect()

    def _connect(self) -> None:
        from cli_agent_orchestrator.backends.factory import ConfigurationError

        try:
            self._client.hello()
            return
        except RexNotSentError as exc:
            unanswered = exc
        if self._own_dir is None:
            raise ConfigurationError(
                f"no Rex server answers at {self._server} ({unanswered}). Start it, then "
                "start cao-server again. CAO starts only its own server, the one it uses "
                "when terminal.rex_server is empty."
            ) from unanswered
        self._own_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Every terminal inherits the server's environment: keep this process's
        # provider-session variables (CLAUDECODE, CODEX_*...) out, as herdr-app does.
        self._client.start_server(
            state_dir=str(self._own_dir / "state"), drop_env=is_provider_session_key
        )
        try:
            self._client.hello()
        except TerminalBackendError as exc:
            raise ConfigurationError(
                f"started a Rex server at {self._server}, but it does not answer: {exc}"
            ) from exc
        logger.info("rex: started CAO's server at %s", self._server)
        self._watch_restored()

    def _watch_restored(self) -> None:
        """Once CAO started its server: sort out, off this thread, what Rex restored."""
        try:
            restored = self._placed()
        except TerminalBackendError as exc:
            logger.warning("rex: could not list the restored terminals: %s", exc)
            return
        if not restored:
            return
        logger.info("rex: the server restored %d CAO terminal(s)", len(restored))
        # Not a daemon: a short-lived `cao` command can be the process that
        # started the server, and its exit must not cut the cleanup short.
        threading.Thread(target=self.close_unresumed, args=(restored,), name="rex-restored").start()

    def close_unresumed(self, records: List[Dict[str, Any]]) -> List[str]:
        """Close the restored terminals that stay at their shell; returns their ids.

        A restored terminal whose agent Rex did not start again is a bare shell
        under a CAO label: left open, CAO would list a dead session as active
        and refuse a new one with its name. A terminal that could not be read
        is left alone.
        """
        deadline = time.monotonic() + RESUME_WAIT_S
        waiting = list(records)
        while True:
            at_shell: List[Dict[str, Any]] = []
            unread: List[Dict[str, Any]] = []
            for record in waiting:
                try:
                    process = self._block_call(record["session_id"], record["block_id"], "process")
                except RexApiError as exc:
                    if exc.kind not in _GONE_KINDS:
                        unread.append(record)
                    continue
                except TerminalBackendError:
                    unread.append(record)
                    continue
                if not isinstance(process, dict) or not isinstance(process.get("foreground"), dict):
                    unread.append(record)  # no front process yet: not proof the agent came back
                elif shell_in_front(process):
                    at_shell.append(record)
            waiting = at_shell + unread
            if not waiting or time.monotonic() >= deadline:
                break
            time.sleep(RESUME_POLL_S)
        closed: List[str] = []
        try:
            for record in at_shell:
                logger.warning(
                    "rex: no agent came back in restored terminal %s (%s/%s); closing it",
                    record["terminal_id"],
                    record["session"],
                    record["window"],
                )
                self.close_block(record["session_id"], record["block_id"])
                closed.append(record["terminal_id"])
            for session_id in sorted({r["session_id"] for r in at_shell}):
                self.drop_empty_session(session_id)
        except TerminalBackendError as exc:
            logger.warning("rex: could not close the restored terminals without an agent: %s", exc)
        return closed

    @property
    def server(self) -> str:
        """The address of the server CAO names on every call."""
        return self._server

    @property
    def own_server(self) -> bool:
        """Whether this is the server CAO runs for itself (``terminal.rex_server`` empty)."""
        return self._own_dir is not None

    def subscribe(self) -> RexSubscription:
        """Follow every event on the server (used by the inbox service)."""
        return self._client.subscribe()

    def close(self) -> None:
        """End the channel to the server now; Rex's terminals stay."""
        self._client.close()

    @property
    def home_label(self) -> str:
        """The ``<home>`` part of this server's block labels."""
        return self._home

    def _call(self, api_method: str, /, **params: Any) -> Any:
        return self._client.call(api_method, params)

    def _block_call(self, session_id: str, block_id: str, method: str, **args: Any) -> Any:
        return self._call(
            "block.method", session_id=session_id, block_id=block_id, method=method, args=args
        )

    def terminal_id_of(self, label: Any) -> Optional[str]:
        return terminal_id_from_label(label, self._home)

    # --- Environment and creation ---

    def _env(
        self, terminal_id: str, session_name: str, extra_env: Optional[Dict[str, str]]
    ) -> Dict[str, str]:
        # `rex` in the terminal (an agent, Rex's own session-start hook) finds
        # the user's own server unless told otherwise; point it at this one.
        return terminal_env(terminal_id, session_name, extra_env, {"REX_SERVER": self._server})

    def _layout(
        self,
        session_name: str,
        terminal_id: str,
        working_directory: Optional[str],
        window_shell: Optional[str],
        extra_env: Optional[Dict[str, str]],
    ) -> Dict[str, Any]:
        cwd = working_directory or os.getcwd()
        # Rex starts a terminal whose directory does not exist in $HOME, without an error.
        if not os.path.isdir(cwd):
            raise ValueError(f"working_directory does not exist: {cwd}")
        options: Dict[str, Any] = {
            "cwd": cwd,
            "env": self._env(terminal_id, session_name, extra_env),
            "size": {"columns": TERMINAL_COLUMNS, "rows": TERMINAL_ROWS},
        }
        if window_shell:
            # tmux runs a window_shell instead of the shell; so does Rex's command.
            options["command"] = ["/bin/sh", "-c", window_shell]
        return {
            "block": {
                "flavor": FLAVOR,
                "label": block_label(self._home, terminal_id),
                "options": options,
            }
        }

    def _ignore_labels(self, extra_labels: Optional[Mapping[str, str]]) -> None:
        if extra_labels:
            logger.debug("rex: blocks carry no extra labels; ignoring %s", sorted(extra_labels))

    def create_session(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        *,
        extra_labels: Optional[Mapping[str, str]] = None,
    ) -> str:
        self._ignore_labels(extra_labels)
        layout = self._layout(session_name, terminal_id, working_directory, None, extra_env)
        # One at a time: two sessions started at once must not each make the shared session.
        with self._create_lock:
            placed = self._records()
            if any(r["session"] == session_name for r in placed):
                # Rex allows two sessions with one label; CAO must not make them.
                raise TerminalBackendError(f"a Rex session for {session_name} already exists")
            try:
                session_id, blocks = self._open_first(session_name, window_name, layout, placed)
            except RexApiError as exc:
                raise TerminalBackendError(
                    f"could not start terminal {terminal_id}: {exc}"
                ) from exc
            self._note_started(terminal_id, session_name, window_name)
        if session_id and blocks:
            self._remember(session_name, window_name, session_id, str(blocks[0]))
        return window_name

    def _open_first(
        self,
        session_name: str,
        window_name: str,
        layout: Dict[str, Any],
        placed: List[Dict[str, Any]],
    ) -> Tuple[str, List[Any]]:
        """Open a CAO session's first window; returns its Rex session id and block ids.

        In a new Rex session labeled ``session_name``, or, with
        ``terminal.rex_session``, as one more tab of the session with that
        label, which is made when there is none.
        """
        shared = self._shared_session_id(placed) if self._shared else None
        if shared is not None:
            try:
                opened = self._call(
                    "session.new_window",
                    session_id=shared,
                    focus=False,
                    window_label=window_name,
                    layout=layout,
                )
                return shared, opened.get("block_ids") or []
            except RexApiError as exc:
                if exc.kind != "session_not_found":  # gone since the listing: make it
                    raise
        created = self._call(
            "session.create",
            label=self._shared or session_name,
            initial_windows=[{"window_label": window_name, "layout": layout}],
        )
        window = (created.get("initial_windows") or [{}])[0]
        return str(created.get("session_id") or ""), window.get("block_ids") or []

    def _shared_session_id(self, placed: List[Dict[str, Any]]) -> Optional[str]:
        """The Rex session labeled ``terminal.rex_session``, or None when there is none.

        Of several with that label, the one with most of this server's
        terminals (``placed``).
        """
        ids = [str(s.get("session_id", "")) for s in self._sessions(self._shared)]
        if len(ids) < 2:
            return ids[0] if ids else None
        held = [r["session_id"] for r in placed]
        return max(ids, key=held.count)

    def create_window(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        window_shell: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        *,
        extra_labels: Optional[Mapping[str, str]] = None,
    ) -> str:
        self._ignore_labels(extra_labels)
        layout = self._layout(session_name, terminal_id, working_directory, window_shell, extra_env)
        session_id = self._session_id(session_name)
        try:
            created = self._call(
                "session.new_window",
                session_id=session_id,
                focus=False,
                window_label=window_name,
                layout=layout,
            )
        except RexApiError as exc:
            if exc.kind == "session_not_found":
                raise TerminalNotFoundError(session_name, "no Rex session") from exc
            raise TerminalBackendError(f"could not start terminal {terminal_id}: {exc}") from exc
        blocks = created.get("block_ids") or []
        self._note_started(terminal_id, session_name, window_name)
        if blocks:
            self._remember(session_name, window_name, session_id, str(blocks[0]))
        return window_name

    def restore_session_env(self, session_name: str, key: str, launch_value: str) -> None:
        """Each terminal gets its own env, so later windows never inherit a first-window value."""
        return None

    # --- Lookup ---

    def _sessions(self, label: Optional[str] = None) -> List[Dict[str, Any]]:
        sessions = self._call("session.list").get("sessions") or []
        return [
            s
            for s in sessions
            if isinstance(s, dict) and (label is None or s.get("label") == label)
        ]

    def _view(self, session_id: str) -> Dict[str, Any]:
        view = self._call("session.view", session_id=session_id)
        return view if isinstance(view, dict) else {}

    def _session_records(self, session: Dict[str, Any]) -> List[Dict[str, Any]]:
        """This server's terminals in one Rex session (blocks placed in a window)."""
        session_id = str(session.get("session_id", ""))
        try:
            view = self._view(session_id)
        except RexApiError as exc:
            if exc.kind == "session_not_found":
                return []  # destroyed since the listing
            raise
        return self._view_records(
            session_id, str(view.get("label", session.get("label", ""))), view
        )

    def _view_records(
        self, session_id: str, session_label: str, view: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        for window in view.get("windows") or []:
            for layer in window.get("layers") or []:
                for block in layer.get("blocks") or []:
                    terminal_id = self.terminal_id_of(block.get("label"))
                    if terminal_id is None:
                        continue
                    found.append(
                        {
                            "session_id": session_id,
                            "session": session_label,
                            "window_id": str(window.get("window_id", "")),
                            "window": str(window.get("label", "")),
                            "block_id": str(block.get("block_id", "")),
                            "terminal_id": terminal_id,
                        }
                    )
        return found

    def _placed(self) -> List[Dict[str, Any]]:
        """Every terminal of this server, under its Rex session and window labels."""
        found: List[Dict[str, Any]] = []
        for session in self._sessions():
            found.extend(self._session_records(session))
        return found

    def _names(self) -> Dict[str, Tuple[str, str]]:
        """Terminal id -> the (session, window) names CAO knows it by, oldest first.

        From the terminal rows, then the terminals this process started that
        have no row yet.
        """
        try:
            names = row_names()
        except Exception as exc:  # noqa: BLE001 - the Rex labels still name a terminal
            logger.warning("rex: could not read the terminal rows, going by Rex labels: %s", exc)
            names = {}
        with self._where_lock:
            for terminal_id, started in self._started.items():
                names.setdefault(terminal_id, started)
        return names

    def _records(self, session_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """This server's terminals, or one CAO session's, oldest first.

        ``session`` and ``window`` are the names CAO knows a terminal by, in
        whichever Rex session and under whichever tab title it is now, and
        ``known`` is true. A terminal CAO has no names for keeps its Rex
        labels and comes last.
        """
        names = self._names()
        age = {terminal_id: n for n, terminal_id in enumerate(names)}
        found: List[Dict[str, Any]] = []
        for record in self._placed():
            known = names.get(record["terminal_id"])
            if known is not None:
                record["session"], record["window"] = known
            record["known"] = known is not None
            if session_name is None or record["session"] == session_name:
                found.append(record)
        found.sort(key=lambda r: age.get(r["terminal_id"], len(age)))
        return found

    def list_managed(self) -> List[Dict[str, Any]]:
        """This server's CAO terminals on the Rex server (used by the inbox service).

        Each record: ``session_id``, ``session``, ``window_id``, ``window``,
        ``block_id``, ``terminal_id`` and ``known`` (see ``_records``). Raises
        TerminalBackendError when the server cannot be read, which is not the
        same as "none".
        """
        return self._records()

    def managed_in(self, session_id: str) -> List[Dict[str, Any]]:
        """The terminals in one Rex session (one request), under its labels; [] once it is gone."""
        return self._session_records({"session_id": session_id})

    def _carrying(self, terminal_id: str) -> List[Dict[str, Any]]:
        """The records of ``terminal_id``'s blocks: one, unless something went wrong."""
        return [r for r in self._placed() if r["terminal_id"] == terminal_id]

    def _oldest(self, session_name: str) -> Dict[str, Any]:
        """The record of ``session_name``'s oldest terminal.

        A new window opens in the Rex session that holds it, so new terminals
        follow it when the user moved it. Only a session that holds this
        server's blocks is CAO's: the user may have a session of their own
        with the same label.
        """
        records = self._records(session_name)
        if not records:
            raise TerminalNotFoundError(session_name, "no Rex session")
        if not records[0]["known"]:
            ids: Set[str] = {str(r["session_id"]) for r in records}
            if len(ids) > 1:
                raise TerminalBackendError(f"{len(ids)} Rex sessions are labeled {session_name}")
        return records[0]

    def _session_id(self, session_name: str) -> str:
        """The Rex session a new window of ``session_name`` opens in."""
        return str(self._oldest(session_name)["session_id"])

    def _note_started(self, terminal_id: str, session_name: str, window_name: str) -> None:
        with self._where_lock:
            self._started[terminal_id] = (session_name, window_name)

    def _remember(
        self, session_name: str, window_name: str, session_id: str, block_id: str
    ) -> None:
        with self._where_lock:
            self._where[(session_name, window_name)] = (session_id, block_id)

    def _forget(self, session_name: str, window_name: Optional[str] = None) -> None:
        with self._where_lock:
            for key in [k for k in self._where if k[0] == session_name]:
                if window_name is None or key[1] == window_name:
                    del self._where[key]

    def _forget_block(self, block_id: str) -> None:
        with self._where_lock:
            for key in [k for k, v in self._where.items() if v[1] == block_id]:
                del self._where[key]
                for terminal_id in [t for t, names in self._started.items() if names == key]:
                    del self._started[terminal_id]

    def _record(self, session_name: str, window_name: str) -> Dict[str, Any]:
        found = [r for r in self._records(session_name) if r["window"] == window_name]
        if not found:
            raise TerminalNotFoundError(f"{session_name}:{window_name}", "no live Rex terminal")
        if len(found) > 1:
            raise TerminalBackendError(
                f"{len(found)} Rex terminals are {session_name}:{window_name}"
            )
        return found[0]

    def _locate(self, session_name: str, window_name: str) -> Tuple[str, str]:
        with self._where_lock:
            hit = self._where.get((session_name, window_name))
        if hit is not None:
            return hit
        record = self._record(session_name, window_name)
        where = (record["session_id"], record["block_id"])
        self._remember(session_name, window_name, *where)
        return where

    def _on_block(self, session_name: str, window_name: str, fn: Callable[[str, str], _T]) -> _T:
        """``fn(session_id, block_id)`` on the window's block; one fresh lookup if the cached one is gone."""
        where = self._locate(session_name, window_name)
        try:
            return fn(*where)
        except RexApiError as exc:
            if exc.kind not in _GONE_KINDS:
                raise
            self._forget(session_name, window_name)
            fresh = self._locate(session_name, window_name)
            if fresh == where:
                raise TerminalNotFoundError(
                    f"{session_name}:{window_name}", "no live Rex terminal"
                ) from exc
            return fn(*fresh)

    # --- Sessions and windows ---

    def session_exists(self, session_name: str) -> bool:
        try:
            return self.session_exists_strict(session_name)
        except TerminalBackendError:
            return False

    def session_exists_strict(self, session_name: str) -> bool:
        return bool(self._records(session_name))

    def list_sessions(self) -> List[Dict[str, str]]:
        try:
            names = sorted({r["session"] for r in self._records()})
        except TerminalBackendError:
            return []
        return [{"id": n, "name": n, "status": "active"} for n in names]

    def close_block(self, session_id: str, block_id: str) -> None:
        """Close one block and end its program; a missing one is fine."""
        self._forget_block(block_id)
        try:
            self._call("block.close", session_id=session_id, block_id=block_id)
        except RexApiError as exc:
            if exc.kind not in _GONE_KINDS:
                raise

    def drop_empty_session(self, session_id: str) -> None:
        """Destroy a session CAO emptied; Rex keeps a session with no windows."""
        try:
            if not self._view(session_id).get("windows"):
                self._call("session.destroy", session_id=session_id)
        except RexApiError as exc:
            if exc.kind not in _GONE_KINDS:
                logger.warning("rex: could not remove empty session %s: %s", session_id, exc)

    def kill_window(self, session_name: str, window_name: str) -> bool:
        try:
            record = self._record(session_name, window_name)
        except TerminalNotFoundError:
            return False
        self.close_block(record["session_id"], record["block_id"])
        self.drop_empty_session(record["session_id"])
        return True

    def kill_session(self, session_name: str) -> bool:
        records = self._records(session_name)
        if not records:
            return False
        self._forget(session_name)
        with self._where_lock:
            for record in records:
                self._started.pop(record["terminal_id"], None)
        for record in records:
            self.close_block(record["session_id"], record["block_id"])
        if any(self._holders([str(r["block_id"]) for r in records]).values()):
            return False
        for session_id in {r["session_id"] for r in records}:
            # Only a session left empty: a block the user added stays, with its session.
            self.drop_empty_session(session_id)
        return True

    def cleanup_terminal_exact(
        self,
        terminal_id: str,
        session_name: Optional[str] = None,
        window_name: Optional[str] = None,
        *,
        close: bool = True,
    ) -> TerminalCleanupResult:
        # The hints are not used: the user can move a tab to another session,
        # and absence is only proven by a read of every session.
        try:
            found = self._carrying(terminal_id)
        except TerminalBackendError as exc:
            return TerminalCleanupResult(TerminalCleanupOutcome.UNKNOWN, f"lookup failed: {exc}")
        if not found:
            return TerminalCleanupResult(TerminalCleanupOutcome.ABSENT)
        if len(found) > 1:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN, f"{len(found)} blocks carry {terminal_id}"
            )
        if not close:
            return TerminalCleanupResult(TerminalCleanupOutcome.STILL_PRESENT)
        record = found[0]
        try:
            self.close_block(record["session_id"], record["block_id"])
            gone = self.session_holding(str(record["block_id"])) is None
        except TerminalBackendError as exc:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN, f"close not confirmed: {exc}"
            )
        if gone:
            self.drop_empty_session(record["session_id"])
        return TerminalCleanupResult(
            TerminalCleanupOutcome.DELETED if gone else TerminalCleanupOutcome.STILL_PRESENT
        )

    def adopt_terminal_window(self, terminal_id: str, session_name: str, window_name: str) -> None:
        # A hand-made tab has no id yet, so its Rex labels are all there is to
        # go by: the session labeled like the CAO session, or the shared one.
        windows: List[Tuple[str, Dict[str, Any]]] = []
        for session in self._sessions(self._shared or session_name):
            session_id = str(session.get("session_id", ""))
            for window in self._view(session_id).get("windows") or []:
                if window.get("label") == window_name:
                    windows.append((session_id, window))
        if len(windows) != 1:
            raise ValueError(
                f"{session_name}:{window_name} names {len(windows)} Rex windows, not exactly one"
            )
        session_id, window = windows[0]
        blocks = [b for layer in window.get("layers") or [] for b in layer.get("blocks") or []]
        if len(blocks) != 1:
            raise ValueError(f"{session_name}:{window_name} holds {len(blocks)} blocks, not one")
        current = self.terminal_id_of(blocks[0].get("label"))
        if current == terminal_id:
            return
        if current is not None:
            raise ValueError(f"{session_name}:{window_name} already carries terminal {current}")
        if self._carrying(terminal_id):
            raise ValueError(f"another Rex block already carries terminal {terminal_id}")
        self._call(
            "session.set_block_label",
            session_id=session_id,
            block_id=blocks[0]["block_id"],
            label=block_label(self._home, terminal_id),
        )
        self._note_started(terminal_id, session_name, window_name)

    # --- Input ---

    def send_keys(
        self,
        session_name: str,
        window_name: str,
        keys: str,
        enter_count: int = 1,
        force_bracketed_paste: bool = False,
        submit_delay: float = 0.3,
        pre_write_hook: Optional[Callable[[], None]] = None,
    ) -> None:
        """Paste ``keys``, wait ``submit_delay``, then press Enter ``enter_count`` times.

        Rex wraps a paste in bracketed-paste markers whenever the program
        turned that mode on, so ``force_bracketed_paste`` needs nothing extra.
        With ``enter_count`` 0 the text is typed, not pasted, as tmux types
        short menu answers. ``pre_write_hook`` runs once, immediately before
        the paste or the typed text, also when a stale block is looked up
        again.
        """
        hook_pending = [pre_write_hook]

        def before_write() -> None:
            hook, hook_pending[0] = hook_pending[0], None
            if hook is not None:
                hook()

        try:
            self._locate(session_name, window_name)
        except TerminalNotFoundError:
            raise
        except TerminalBackendError as exc:
            raise InputNotSentError(f"could not find the terminal to type into: {exc}") from exc

        def first(session_id: str, block_id: str) -> Tuple[str, str]:
            if enter_count <= 0:
                if keys:
                    before_write()
                    self._block_call(session_id, block_id, "write", data=keys)
            else:
                before_write()
                self._call(
                    "block.event",
                    session_id=session_id,
                    block_id=block_id,
                    event={"type": "paste", "payload": {"text": keys}},
                )
            return session_id, block_id

        try:
            session_id, block_id = self._on_block(session_name, window_name, first)
        except RexNotSentError as exc:
            raise InputNotSentError(str(exc)) from exc
        except RexApiError as exc:
            if exc.kind in _NOTHING_TYPED_KINDS:
                raise InputNotSentError(str(exc)) from exc
            raise
        if enter_count <= 0:
            return
        if submit_delay > 0:
            time.sleep(submit_delay)
        for _ in range(enter_count):
            self._client.send_key(session_id, block_id, "enter")

    def send_special_key(self, session_name: str, window_name: str, key: str) -> None:
        name = rex_key_name(key)
        self._on_block(session_name, window_name, lambda s, b: self._client.send_key(s, b, name))

    # --- Output ---

    @property
    def max_history_lines(self) -> int:
        return REX_READ_MAX_LINES

    def _rows(self, session_id: str, block_id: str) -> int:
        size = self._block_call(session_id, block_id, "size")
        rows = size.get("rows") if isinstance(size, dict) else None
        return rows if isinstance(rows, int) and rows > 0 else TERMINAL_ROWS

    def _read(
        self, session_id: str, block_id: str, blob_id: Any, offset: int, align: bool = False
    ) -> str:
        """Text of a stored ``format`` result from byte ``offset`` to its end.

        ``align``: ``offset`` may fall inside a character (a tail read picks it
        by arithmetic). Rex reads each such stray byte as one U+FFFD, three
        bytes in the reply, so the reply's length would no longer give the
        next offset. One byte on, a stray start leaves one U+FFFD fewer at the
        front, and the start of a real U+FFFD more: step until it is not stray.
        """

        def part(at: int) -> Tuple[Any, str]:
            chunk = self._block_call(
                session_id,
                block_id,
                "blob_read",
                id=blob_id,
                offset=at,
                max_bytes=BLOB_READ_MAX_BYTES,
            )
            return chunk, str(chunk.get("data", "")) if isinstance(chunk, dict) else ""

        def front(data: str) -> int:
            return len(data) - len(data.lstrip("\ufffd"))

        chunk, data = part(offset)
        stray = front(data) if align and offset > 0 else 0
        while stray:
            next_chunk, next_data = part(offset + 1)
            if front(next_data) != stray - 1:
                break  # ``offset`` starts a real U+FFFD
            offset, chunk, data, stray = offset + 1, next_chunk, next_data, stray - 1
        parts: List[str] = []
        while True:
            parts.append(data)
            offset += len(data.encode("utf-8"))
            if not data or not isinstance(chunk, dict) or chunk.get("eof"):
                return "".join(parts)
            chunk, data = part(offset)

    def _text(
        self, session_id: str, block_id: str, unwrap: bool, lines: Optional[int] = None
    ) -> str:
        """The screen and scrollback as text: all of it, or its last ``lines`` lines.

        One `format` reply holds at most 1 MiB; with ``max_bytes`` the server
        keeps the whole text for ``blob_read``, which starts at any byte, so a
        tail read fetches only the end. It starts with TAIL_BYTES_PER_LINE per
        line and reaches further back while that holds too few lines.
        """
        first = self._block_call(
            session_id,
            block_id,
            "format",
            format="text",
            trim=True,
            unwrap=unwrap,
            max_bytes=16 if lines is not None else BLOB_READ_MAX_BYTES,
        )
        if not isinstance(first, dict):
            return ""
        content = str(first.get("content", ""))
        if first.get("id") is None:
            text = content  # the whole output fit in the reply
        elif lines is None:
            text = content + self._read(
                session_id, block_id, first["id"], len(content.encode("utf-8"))
            )
        else:
            total = int(first.get("total") or 0)
            window = max(lines, 1) * TAIL_BYTES_PER_LINE
            while True:
                offset = max(0, total - window)
                text = self._read(session_id, block_id, first["id"], offset, align=True)
                if offset > 0:
                    text = text.split("\n", 1)[1] if "\n" in text else ""  # partial first line
                if offset == 0 or text.count("\n") >= lines:
                    break
                window *= TAIL_GROWTH
        if lines is None:
            return text
        return "\n".join(text.split("\n")[-lines:]) if lines > 0 else ""

    def get_history(
        self,
        session_name: str,
        window_name: str,
        tail_lines: Optional[int] = None,
        strip_escapes: bool = False,
        full_history: bool = False,
        visible_only: bool = False,
        join_wrapped: bool = False,
        input_pane: bool = False,
    ) -> str:
        """Plain text (Rex's text format has no escapes): the screen plus ``tail_lines`` of history.

        ``input_pane`` is ignored: ``send_keys`` types into the block that is read here.
        """

        def read(session_id: str, block_id: str) -> str:
            if full_history and not visible_only:
                return self._text(session_id, block_id, join_wrapped)
            rows = self._rows(session_id, block_id)
            if visible_only:
                return self._text(session_id, block_id, join_wrapped, rows)
            lines = min(tail_lines or 500, REX_READ_MAX_LINES)
            return self._text(session_id, block_id, join_wrapped, lines + rows)

        return str(self._on_block(session_name, window_name, read))

    def _foreground(self, session_name: str, window_name: str, field: str) -> Optional[str]:
        """One field of the block's front process (``name``, ``cwd``), or None."""
        process = self._on_block(
            session_name, window_name, lambda s, b: self._block_call(s, b, "process")
        )
        front = process.get("foreground") if isinstance(process, dict) else None
        value = front.get(field) if isinstance(front, dict) else None
        return str(value) if value else None

    def get_pane_working_directory(self, session_name: str, window_name: str) -> Optional[str]:
        return self._foreground(session_name, window_name, "cwd")

    def get_pane_current_command(self, session_name: str, window_name: str) -> Optional[str]:
        return self._foreground(session_name, window_name, "name")

    # --- Status ---

    def supports_event_inbox(self) -> bool:
        return True

    def event_inbox_confirms_submit(self) -> bool:
        # RexInboxService delivers in a worker thread (asyncio.to_thread), and an
        # Enter the provider swallows while it still renders the paste is caught
        # and resent by the inbox, as on herdr-app.
        return True

    def program_state(self, session_id: str, block_id: str) -> Optional[str]:
        """The block's OSC 7501 state (aggregated); None while its shell is at the front."""
        records = (self._block_call(session_id, block_id, "program_status") or {}).get("records")
        if not records:
            return None
        if shell_in_front(self._block_call(session_id, block_id, "process")):
            return None
        return aggregate_program_status(records)

    def get_native_status(self, session_name: str, window_name: str) -> Optional[TerminalStatus]:
        try:
            state = self._on_block(session_name, window_name, self.program_state)
        except TerminalBackendError:
            return None
        return REX_STATUS_TO_TERMINAL_STATUS.get(state) if isinstance(state, str) else None

    def get_pane_id(self, terminal_id: str, session_name: str = "", window_name: str = "") -> str:
        """The terminal's block id (stable for the block's life)."""
        found = self._carrying(terminal_id)
        if not found:
            raise TerminalNotFoundError(terminal_id, "no live Rex terminal")
        record = found[0]
        if not (session_name and window_name):
            session_name, window_name = self._names().get(
                terminal_id, (record["session"], record["window"])
            )
        self._remember(session_name, window_name, record["session_id"], record["block_id"])
        return str(record["block_id"])

    def session_holding(self, block_id: str) -> Optional[str]:
        """The id of the Rex session that holds ``block_id`` now, None once it is closed.

        Read from the server (the inbox service asks when a block leaves a
        session: Rex reports a tab moved to another session as closed in the
        one it left).
        """
        return self._holders([block_id])[block_id]

    def _holders(self, block_ids: List[str]) -> Dict[str, Optional[str]]:
        """Block id -> the id of the Rex session that holds it, None once it is closed.

        One request for all of them. Raises TerminalBackendError for a block
        Rex could not place: that is not the same as "closed".
        """
        if not block_ids:
            return {}
        answer = self._call("target.resolve", kinds=["session"], queries=list(block_ids))
        results = {
            str(r.get("query")): r for r in answer.get("results") or [] if isinstance(r, dict)
        }
        held: Dict[str, Optional[str]] = {}
        for block_id in block_ids:
            result = results.get(block_id) or {}
            status = result.get("status")
            if status == "resolved":
                held[block_id] = str((result.get("target") or {}).get("session_id", ""))
            elif status == "not_found":
                held[block_id] = None
            else:
                raise TerminalBackendError(f"rex could not place block {block_id}: {status}")
        return held

    def session_of(self, block_id: str) -> Optional[str]:
        """The session id of a block this backend created or looked up, else None."""
        with self._where_lock:
            return next((s for s, b in self._where.values() if b == block_id), None)

    # --- Attach ---

    def attach_session(self, session_name: str) -> None:
        """Show the session in the Rex app (Rex has no terminal attach client).

        The Rex session that holds its oldest terminal, and in a shared session
        (``terminal.rex_session``) that terminal's tab.
        """
        first = self._oldest(session_name)
        session_id = str(first["session_id"])
        clients = self._call("client.list").get("clients") or []
        apps = [
            c for c in clients if isinstance(c, dict) and (c.get("info") or {}).get("kind") != "cli"
        ]
        if len(apps) != 1:
            raise TerminalBackendError(
                f"open the Rex app and select session {session_name}: Rex has no terminal "
                f"attach client, and {len(apps)} Rex apps are connected to {self._server}"
            )
        self._client.run(
            ["-C", str(apps[0]["client_id"]), "do", "session.select", f"session_id={session_id}"],
            what="session.select",
        )
        if self._shared:
            # The shared session's active tab may be another CAO session's.
            self._call("session.focus_window", session_id=session_id, window_id=first["window_id"])

    def prepare_web_attach(self, session_name: str, window_name: str) -> List[str]:
        raise TerminalBackendError(
            "the rex backend has no terminal attach client; open the session in the Rex app"
        )

    # --- Pipe-pane: event inbox instead ---

    def pipe_pane(self, session_name: str, window_name: str, file_path: str) -> None:
        return None

    def stop_pipe_pane(self, session_name: str, window_name: str) -> None:
        return None
