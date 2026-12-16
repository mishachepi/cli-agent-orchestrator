"""In-memory stand-in for RexClient: sessions, windows, blocks, and a call log."""

import copy
import itertools
from typing import Any, Callable, Dict, List, Optional, Set

from cli_agent_orchestrator.clients.rex_cli import (
    TESTED_API_REVISION,
    RexApiError,
    RexNotSentError,
    note_api_revision,
)


def _boundary(data: bytes, end: int) -> int:
    """``end``, moved back to the start of the character it falls inside."""
    end = min(end, len(data))
    while 0 < end < len(data) and data[end] & 0xC0 == 0x80:
        end -= 1
    return end


class FakeRex:
    def __init__(self) -> None:
        self.server: Optional[str] = None
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.calls: List[tuple] = []
        self.keys: List[tuple] = []
        self.runs: List[List[str]] = []
        self.fail_methods: Dict[str, str] = {}  # method -> error kind
        self.down = False  # no server answers
        self.started_with_env: Optional[Callable[[str], bool]] = None
        self.started_state_dir: Optional[str] = None
        self.start_brings_up = True
        # What server.status reports; the server leaves a 0 out.
        self.api_revision = TESTED_API_REVISION
        self.api_min_revision = 0
        # Blocks that outlive block.close (a close the server accepted but that
        # did not take, as seen by a re-read).
        self.unclosable: Set[str] = set()
        self.clients: List[Dict[str, Any]] = []
        self.blobs: Dict[int, str] = {}
        self.closed = False
        self._ids = itertools.count(1)

    # helpers for tests
    def _new_id(self, kind: str) -> str:
        return f"{kind}:{next(self._ids):04d}"

    def add_session(self, label: str) -> str:
        sid = self._new_id("session")
        self.sessions[sid] = {"session_id": sid, "label": label, "windows": []}
        return sid

    def add_window(self, sid: str, label: str, block_label: str, **block: Any) -> Dict[str, Any]:
        record = {
            "block_id": self._new_id("block"),
            "label": block_label,
            "text": "",
            "rows": 50,
            "records": [],
            "process": {"foreground": {"pid": 100, "name": "zsh", "cwd": "/tmp"}},
            "options": {},
        }
        record.update(block)
        window = {"window_id": self._new_id("window"), "label": label, "blocks": [record]}
        self.sessions[sid]["windows"].append(window)
        return record

    def block(self, block_id: str) -> Dict[str, Any]:
        for s in self.sessions.values():
            for w in s["windows"]:
                for b in w["blocks"]:
                    if b["block_id"] == block_id:
                        return b
        raise RexApiError("not_found", f"block not found: {block_id}")

    def window_of(self, block_id: str) -> Dict[str, Any]:
        for s in self.sessions.values():
            for w in s["windows"]:
                if any(b["block_id"] == block_id for b in w["blocks"]):
                    return w
        raise RexApiError("not_found", f"block not found: {block_id}")

    def move_window(self, block_id: str, to_sid: str) -> None:
        """The user drags a tab to another session: ids and labels stay (session.transfer_window)."""
        window = self.window_of(block_id)
        for s in self.sessions.values():
            if window in s["windows"]:
                s["windows"].remove(window)
        self.sessions[to_sid]["windows"].append(window)

    def _resolved(self, block_id: str) -> Dict[str, Any]:
        """target.resolve of a full block id, kinds=["session"]: the session that holds it."""
        for s in self.sessions.values():
            if any(b["block_id"] == block_id for w in s["windows"] for b in w["blocks"]):
                target = {"kind": "session", "session_id": s["session_id"], "label": s["label"]}
                return {"query": block_id, "status": "resolved", "target": target}
        reason = f'no open block has ID "{block_id}"'
        return {"query": block_id, "status": "not_found", "reason": reason}

    def calls_to(self, method: str) -> List[Dict[str, Any]]:
        return [p for m, p in self.calls if m == method]

    def _session(self, sid: str) -> Dict[str, Any]:
        if sid not in self.sessions:
            raise RexApiError("session_not_found", f"session {sid} not found")
        return self.sessions[sid]

    def _block_in(self, sid: str, block_id: str) -> Dict[str, Any]:
        for w in self._session(sid)["windows"]:
            for b in w["blocks"]:
                if b["block_id"] == block_id:
                    return b
        raise RexApiError("not_found", f"block not found: {block_id}")

    def _new_block(self, sid: str, window_label: str, layout: Dict[str, Any]) -> Dict[str, Any]:
        spec = layout["block"]
        return self.add_window(
            sid, window_label, spec.get("label", "shell"), options=spec["options"]
        )

    def _view(self, s: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "session_id": s["session_id"],
            "label": s["label"],
            "windows": [
                {
                    "window_id": w["window_id"],
                    "label": w["label"],
                    "layers": [
                        {
                            "blocks": [
                                {"block_id": b["block_id"], "label": b["label"]}
                                for b in w["blocks"]
                            ]
                        }
                    ],
                }
                for w in s["windows"]
            ],
        }

    # RexClient surface
    def status(self) -> Dict[str, Any]:
        if self.down:
            raise RexNotSentError(
                "rex server unreachable for server.status: no Rex server is running"
            )
        info = {"api_revision": self.api_revision, "api_min_revision": self.api_min_revision}
        return {"pid": 1, **{k: v for k, v in info.items() if v}}

    def hello(self) -> Dict[str, Any]:
        info = self.status()
        note_api_revision(info)
        return info

    def close(self) -> None:
        self.closed = True

    def start_server(
        self, state_dir: str, drop_env: Optional[Callable[[str], bool]] = None
    ) -> None:
        self.started_state_dir = state_dir
        self.started_with_env = drop_env
        if self.start_brings_up:
            self.down = False

    def call(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0
    ) -> Any:
        params = dict(params or {})
        self.calls.append((method, copy.deepcopy(params)))
        if self.down:
            raise RexNotSentError(f"rex server unreachable for {method}")
        if method in self.fail_methods:
            raise RexApiError(self.fail_methods[method], f"{method} failed")
        if method == "session.list":
            return {
                "sessions": [
                    {"session_id": s["session_id"], "label": s["label"]}
                    for s in self.sessions.values()
                ]
            }
        if method == "session.view":
            return self._view(self._session(params["session_id"]))
        if method == "session.create":
            sid = self.add_session(params.get("label", ""))
            windows = []
            for spec in params.get("initial_windows") or []:
                b = self._new_block(sid, spec.get("window_label", ""), spec["layout"])
                windows.append({"window_id": "w", "block_ids": [b["block_id"]]})
            return {"session_id": sid, "initial_windows": windows}
        if method == "session.new_window":
            sid = params["session_id"]
            self._session(sid)
            b = self._new_block(sid, params.get("window_label", ""), params["layout"])
            return {"window_id": "w", "block_ids": [b["block_id"]]}
        if method == "session.destroy":
            self._session(params["session_id"])
            del self.sessions[params["session_id"]]
            return {}
        if method == "session.focus_window":
            session = self._session(params["session_id"])
            if not any(w["window_id"] == params["window_id"] for w in session["windows"]):
                raise RexApiError("not_found", f"window not found: {params['window_id']}")
            session["active"] = params["window_id"]
            return {}
        if method == "session.set_block_label":
            self._block_in(params["session_id"], params["block_id"])["label"] = params["label"]
            return {}
        if method == "block.close":
            sid, bid = params["session_id"], params["block_id"]
            self._block_in(sid, bid)
            if bid not in self.unclosable:
                for w in list(self._session(sid)["windows"]):
                    w["blocks"] = [b for b in w["blocks"] if b["block_id"] != bid]
                    if not w["blocks"]:
                        self._session(sid)["windows"].remove(w)
            return {"block_id": bid}
        if method == "block.event":
            b = self._block_in(params["session_id"], params["block_id"])
            b.setdefault("events", []).append(params["event"])
            return {}
        if method == "block.method":
            b = self._block_in(params["session_id"], params["block_id"])
            return self._block_method(b, params["method"], params.get("args") or {})
        if method == "target.resolve":
            assert params["kinds"] == ["session"]  # the one form the backend uses
            return {"results": [self._resolved(query) for query in params["queries"]]}
        if method == "client.list":
            return {"clients": copy.deepcopy(self.clients)}
        raise AssertionError(f"FakeRex: unexpected method {method}")

    def _block_method(self, b: Dict[str, Any], name: str, args: Dict[str, Any]) -> Any:
        if name == "write":
            b.setdefault("written", []).append(args["data"])
            return {"bytes_written": len(args["data"])}
        if name == "size":
            return {"columns": 220, "rows": b["rows"]}
        if name == "program_status":
            return {"records": copy.deepcopy(b["records"])}
        if name == "process":
            return copy.deepcopy(b["process"])
        if name == "format":
            text = b["text"]
            limit = args.get("max_bytes") or 0
            data = text.encode("utf-8")
            if not limit or len(data) <= limit:
                return {"content": text}
            blob = next(self._ids)
            self.blobs[blob] = text
            return {
                "content": data[: _boundary(data, limit)].decode("utf-8"),
                "id": blob,
                "total": len(data),
            }
        if name == "blob_read":
            # As Rex does: a part never ends inside a character, and each stray
            # byte of a character that ``offset`` cuts reads as U+FFFD.
            data = self.blobs[args["id"]].encode("utf-8")
            start = args.get("offset") or 0
            stray = 0
            while start + stray < len(data) and data[start + stray] & 0xC0 == 0x80:
                stray += 1
            end = _boundary(data, start + stray + (args.get("max_bytes") or 49152))
            return {
                "id": args["id"],
                "data": "\ufffd" * stray + data[start + stray : end].decode("utf-8"),
                "total": len(data),
                "eof": end >= len(data),
            }
        raise AssertionError(f"FakeRex: unexpected block method {name}")

    def send_key(self, session_id: str, block_id: str, *keys: str) -> None:
        self._block_in(session_id, block_id)
        self.keys.append((block_id, keys))

    def run(self, args: List[str], **_: Any) -> str:
        self.runs.append(list(args))
        return ""
