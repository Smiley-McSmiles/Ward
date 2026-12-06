"""Markdown help menu for the bridge: commands for the caller's tier, the active card and the cards they may pick."""

from __future__ import annotations

from .cards import Card


def render_help(*, is_admin: bool, current: str, cards: list[Card], default: Card | None,
                folder: str, harnesses: list[str]) -> str:
    who = "admin" if is_admin else "guest"
    rows = [
        ("`help`", "This menu"),
        ("`status`", "Harness, model, thinking, and whether a turn is running"),
        ("`model <card-id>`", "Switch this chat to a card" + (" or a `provider/model`" if is_admin else "")),
        ("`model default`", "Load your tier's default card"),
        ("`stop`", "Stop the answer in flight"),
        ("`new` or `clear`", "Start a fresh session"),
    ]
    if is_admin:
        rows += [
            ("`thinking [mode]`", "List or set the thinking mode"),
            ("`harness [name / list]`", "List or switch harness (%s)" % ", ".join("`%s`" % h for h in harnesses)),
            ("`provider [name / list]`", "List or switch provider (e.g. `openrouter`, `venice`, `opencode`, `ollama`)"),
            ("`invite <jid> [room]`", "Send a contact or room invite"),
            ("`join <room>`", "Join a room"),
            ("`pending`", "List requests waiting for a decision"),
            ("`approve [target]` / `deny [target]`", "Accept or refuse a pending request"),
            ("`keys [refresh / reset]`", "Show, refresh, or reset PQ and OMEMO keys for this chat"),
        ]
    lines = [
        "## Ward bridge · %s" % who,
        "",
        "**This chat:** %s" % current,
        "",
        "### Commands",
        "",
        "| Command | What it does |",
        "| --- | --- |",
    ]
    lines += ["| %s | %s |" % row for row in rows]
    lines += ["", "### Cards", "", "Folder: `%s`" % folder, ""]
    if cards:
        for card in cards:
            mark = " *(default)*" if default is not None and card.id == default.id and card.source == default.source else ""
            lines.append("- `%s`: %s%s" % (card.id, card.name, mark))
        lines += ["", "Pick one with `model <card-id>`, for example `model %s`." % cards[0].id]
    else:
        lines.append("_No cards yet. Add a JSON card to that folder._")
    lines += ["", "_Bare commands work in a direct chat. In a room, prefix them with `!`, for example `!model %s`._"
              % (cards[0].id if cards else "<card-id>")]
    return "\n".join(lines)
