"""Who may use tools that reach this host (ADR-0081).

The bot runs as a user that can become root, so a shell, a file read or
anything that starts a local agent CLI is as good as root. Those are for
HOST_TOOLS_ALLOWED_USER_IDS only; the other admins keep every other tool.
An unknown speaker (``None``) is refused.
"""
from __future__ import annotations

# SecondOpinion starts the codex / agy CLIs here, and both can read files.
HOST_TOOLS = frozenset({"Read", "Write", "Edit", "Bash", "Glob", "Grep", "SecondOpinion"})

# playwright runs caller-supplied code in its own process on this host
# (browser_run_code_unsafe), uploads local files and can open localhost ports.
HOST_MCP_SERVERS = frozenset({"playwright"})

DENIED = "この道具は所有者だけが使えます（サーバーに直接触れるため）。使わずに答えてください。"


def allowed(user_id: int | None) -> bool:
    from config import HOST_TOOLS_ALLOWED_USER_IDS

    return user_id is not None and user_id in HOST_TOOLS_ALLOWED_USER_IDS


def server_allowed(key: str, user_id: int | None) -> bool:
    return key not in HOST_MCP_SERVERS or allowed(user_id)
