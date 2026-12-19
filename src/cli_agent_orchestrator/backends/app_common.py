"""Helpers for the backends whose terminals a desktop app shows (herdr-app).

Such a backend runs CAO's terminals next to other terminals (another
cao-server's, or the user's own), so it needs this server's identity, keeps
provider-session variables out of a server it starts, and builds a terminal's
environment the same way as the others.
"""

import hashlib
import logging
from pathlib import Path
from typing import Dict, Mapping, Optional

logger = logging.getLogger(__name__)


def cao_home_label() -> str:
    """This server's identity among cao-servers sharing a terminal server: the
    first 16 hex of the SHA-256 of its resolved CAO home directory
    (``CAO_HOME_DIR``). Two servers with different homes have separate
    databases, so neither may see, reconcile, or kill the other's terminals."""
    from cli_agent_orchestrator import constants

    home = Path(constants.CAO_HOME_DIR).resolve()
    return hashlib.sha256(str(home).encode("utf-8")).hexdigest()[:16]


def is_provider_session_key(key: str) -> bool:
    """Provider-session variables (``CLAUDECODE``, ``CODEX_*``...) of the process
    that starts a terminal server. Every terminal inherits the server's
    environment, and these make an agent CLI think it is nested in another
    session. Same prefixes and allowlist tmux keeps out of its sessions; the
    operator's own ``PATH`` and friends stay."""
    from cli_agent_orchestrator.clients.tmux import TmuxClient

    if key in TmuxClient._BLOCKED_PREFIX_ALLOWLIST:
        return False
    return key.startswith(TmuxClient._BLOCKED_ENV_PREFIXES)


def terminal_env(
    terminal_id: str,
    session_name: str,
    extra_env: Optional[Mapping[str, str]],
    server_env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """A CAO terminal's environment, as a dict (values travel as JSON).

    Same policy as HerdrBackend._build_env_args: CAO's own address and home,
    the forwarded ``extra_env`` without blocked keys or oversized values, then
    ``server_env`` (variables that point the terminal at its terminal server),
    then the terminal's identity last, so it always wins.
    """
    from cli_agent_orchestrator.clients.tmux import TmuxClient
    from cli_agent_orchestrator.utils.mcp_resolution import cao_server_env

    env: Dict[str, str] = dict(cao_server_env())
    for key, value in (extra_env or {}).items():
        if TmuxClient._is_blocked_env_key(key):
            logger.warning("Dropping forwarded env var with blocked key: %s", key)
            continue
        if len(value.encode("utf-8")) >= TmuxClient._MAX_ENV_VALUE_BYTES:
            logger.warning("Dropping forwarded env var %s -- exceeds byte cap", key)
            continue
        env[key] = value
    env.update(server_env or {})
    env["CAO_TERMINAL_ID"] = terminal_id
    env["CAO_SESSION_NAME"] = session_name
    env["HISTFILE"] = "/dev/null"
    return env
