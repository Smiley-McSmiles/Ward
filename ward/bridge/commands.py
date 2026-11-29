"""Deterministic !<command> chat command parser and permission helpers for Ward's bridge."""

from __future__ import annotations

SHARED_COMMANDS = ("help", "status", "new")
ADMIN_COMMANDS = ("harness", "model", "thinking", "stop", "invite", "accept", "deny", "decline")
COMMANDS = SHARED_COMMANDS + ADMIN_COMMANDS


def is_admin_command(cmd: str) -> bool:
    return cmd in ADMIN_COMMANDS


def parse_command(body: str) -> tuple[str, str] | None:
    """Return (command, arg) for recognized !<command> lines, or None so normal text passes through."""
    text = body.strip()
    if not text.startswith("!"):
        return None
    parts = text[1:].split(None, 1)
    if not parts:
        return None
    cmd = parts[0].lower()
    if cmd not in COMMANDS:
        return None
    if cmd == "decline":
        cmd = "deny"
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg
