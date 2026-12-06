"""Chat commands for Ward's bridge: ``model <card>`` in a direct chat, or ``!model <card>`` anywhere.

A bare command is a whole message: ``help me debug this`` goes to the model, and ``model`` with a card id switches
the card.  Rooms only take the ``!`` form, because room history is shared and a command there could affect others.
"""

from __future__ import annotations

ANYONE_COMMANDS = ("help", "status", "stop", "new", "clear", "model")
ADMIN_COMMANDS = ("harness", "provider", "thinking", "invite", "join", "pending", "accept", "deny", "keys")
COMMANDS = ANYONE_COMMANDS + ADMIN_COMMANDS
NO_ARG_COMMANDS = ("help", "status", "stop", "new", "clear", "pending")
ALIASES = {"approve": "accept", "decline": "deny"}


def is_admin_command(cmd: str) -> bool:
    return cmd in ADMIN_COMMANDS


def parse_command(body: str, bare: bool = False) -> tuple[str, str] | None:
    """Return (command, arg) for a recognised command, or None so the message goes to the model.

    ``bare`` allows the plain form (``model ada``, ``help``).  Commands that take no argument only match alone.
    """
    text = body.strip()
    if text.startswith("!"):
        parts = text[1:].split(None, 1)
    elif bare:
        parts = text.split(None, 1)
        if parts:
            parts[0] = parts[0].rstrip(":,")
    else:
        return None
    if not parts:
        return None
    cmd = ALIASES.get(parts[0].lower(), parts[0].lower())
    if cmd not in COMMANDS:
        return None
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in NO_ARG_COMMANDS and arg:
        return None
    return cmd, arg
