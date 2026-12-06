"""Model cards: TOML personas for the bridge.

One card per ``*.toml`` file::

    id = "ada"
    name = "Ada (Story)"
    base_model_id = "venice/deepseek-v4-1-flash-1017-uncensored"

    [params]
    system = \"\"\"
    You are Ada...
    \"\"\"

``<root>/admin/`` holds cards only owners may pick, ``<root>/guest/`` cards everyone may pick, and the root holds
shared cards (owners only).  ``default.toml`` in a tier's folder (or the root) is the card a chat starts with.

``params`` also carries Ollama settings for ``ollama/...`` cards: ``think``, ``num_ctx``, ``temperature``, ``top_p``,
``top_k`` and the other sampling options in ``OPTIONS``.  They are written into opencode's config (see
``write_opencode_config``) when the card is selected, because opencode reads them from there, not from the request.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any

DEFAULT_NAME = "default.toml"
PROVIDERS = ("ollama", "openrouter", "venice")

# Ollama sampling options opencode forwards in the request body (the same list opencode-xmpp uses).
OPTIONS: dict[str, type] = {
    "temperature": float,
    "top_p": float,
    "top_k": int,
    "min_p": float,
    "typical_p": float,
    "tfs_z": float,
    "repeat_last_n": int,
    "repeat_penalty": float,
    "presence_penalty": float,
    "frequency_penalty": float,
    "mirostat": int,
    "mirostat_tau": float,
    "mirostat_eta": float,
    "num_keep": int,
    "num_predict": int,
    "num_batch": int,
    "seed": int,
}


@dataclass(frozen=True)
class Card:
    id: str
    name: str
    model: str       # harness model id, e.g. venice/deepseek-v4-1-flash-1017-uncensored
    system: str      # persona text, injected on every turn while the card is active
    source: str      # file the card was read from
    think: bool | None = None
    num_ctx: int | None = None
    options: dict[str, Any] = field(default_factory=dict)


def _options_from(params: dict) -> dict[str, Any]:
    options: dict[str, Any] = {}
    for key, kind in OPTIONS.items():
        value = params.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            options[key] = kind(value)
        except (TypeError, ValueError):
            continue
    if "num_predict" not in options:
        try:
            options["num_predict"] = int(params["max_tokens"])
        except (KeyError, TypeError, ValueError):
            pass
    stop = params.get("stop")
    if isinstance(stop, str) and stop:
        options["stop"] = [stop]
    elif isinstance(stop, list) and stop and all(isinstance(item, str) for item in stop):
        options["stop"] = list(stop)
    return options


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _card(entry: object, source: str, providers: tuple[str, ...] = PROVIDERS) -> Card | None:
    if not isinstance(entry, dict):
        return None
    cid = _text(entry.get("id") or entry.get("slug") or entry.get("name"))
    name = _text(entry.get("name") or cid)
    base = _text(entry.get("base_model_id") or entry.get("baseModelId")) or cid
    if not cid or not name or not base:
        return None
    known = {p.strip().lower() for p in providers} | {"ollama"}
    if "/" not in base or base.split("/", 1)[0].strip().lower() not in known:
        base = "ollama/" + base
    params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
    think = params.get("think")
    try:
        num_ctx = int(params["num_ctx"]) if params.get("num_ctx") is not None else None
    except (TypeError, ValueError):
        num_ctx = None
    return Card(id=cid, name=name, model=base, system=_text(params.get("system")), source=source,
                think=bool(think) if isinstance(think, bool) else None, num_ctx=num_ctx,
                options=_options_from(params))


def _read(path: str, providers: tuple[str, ...]) -> list[Card]:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return []
    card = _card(data, path, providers)
    return [card] if card is not None else []


def read_cards(folder: str, providers: tuple[str, ...] = PROVIDERS) -> list[Card]:
    """Every card in one folder, skipping files that are not cards."""
    if not os.path.isdir(folder):
        return []
    cards: list[Card] = []
    for name in sorted(os.listdir(folder)):
        if name.endswith(".toml"):
            cards.extend(_read(os.path.join(folder, name), providers))
    return cards


def cards_for_role(root: str, role: str, providers: tuple[str, ...] = PROVIDERS) -> list[Card]:
    """The cards one tier may select: guests get ``guest/``; owners get the root, ``admin/`` and ``guest/``."""
    folders = [os.path.join(root, "guest")] if role == "guest" else [
        root, os.path.join(root, "admin"), os.path.join(root, "guest")]
    cards: list[Card] = []
    seen: set[tuple[str, str]] = set()
    for folder in folders:
        for card in read_cards(folder, providers):
            key = (card.id.casefold(), card.model.casefold())
            if key not in seen:
                seen.add(key)
                cards.append(card)
    return cards


def default_card(root: str, role: str, providers: tuple[str, ...] = PROVIDERS) -> Card | None:
    """``<role>/default.json``, falling back to the root ``default.json``."""
    for path in (os.path.join(root, role, DEFAULT_NAME), os.path.join(root, DEFAULT_NAME)):
        cards = _read(path, providers) if os.path.isfile(path) else []
        if cards:
            return cards[0]
    return None


def find_card(cards: list[Card], query: str) -> Card | None:
    """Exact id or name first, then a case-insensitive substring of either."""
    wanted = query.strip().casefold()
    if not wanted:
        return None
    for card in cards:
        if wanted in (card.id.casefold(), card.name.casefold()):
            return card
    for card in cards:
        if wanted in card.id.casefold() or wanted in card.name.casefold():
            return card
    return None


def _char_name(card: Card) -> str:
    # "Ada (Local)" -> "Ada"; the parenthetical is a label, not part of the name.
    return re.sub(r"\s*\([^)]*\)\s*$", "", card.name).strip() or card.name


def render_system(card: Card, user: str) -> str:
    """The persona with the Open WebUI placeholders filled in."""
    if not card.system:
        return ""
    sender = (user or "").split("@", 1)[0] or "the user"
    char = _char_name(card)
    return (card.system.replace("{{char}}", char).replace("{{user}}", sender)
            .replace("{char}", char).replace("{user}", sender))


def ollama_model_id(model: str) -> str | None:
    """``gemma4:26b`` for ``ollama/gemma4:26b[#variant]``, else None."""
    provider, sep, rest = model.strip().partition("/")
    if not sep or provider.strip().lower() != "ollama":
        return None
    return rest.split("#", 1)[0].strip() or None


def apply_params(config: dict, card: Card) -> bool:
    """Write a card's Ollama settings into an opencode config dict.  Returns True when anything was set.

    Cloud cards (OpenRouter, Venice) carry only a persona, so nothing is written for them.
    """
    model_id = ollama_model_id(card.model)
    if model_id is None or (card.think is None and card.num_ctx is None and not card.options):
        return False
    models = config.setdefault("providers", {}).setdefault("ollama", {}).setdefault("models", {})
    entry = models.setdefault(model_id, {})
    if card.think is not None:
        reasoning = entry.setdefault("capabilities", {}).setdefault("reasoning", {})
        reasoning["supported"] = card.think
        body = entry.setdefault("body", {})
        if card.think:
            body.pop("think", None)
        else:
            body["think"] = False
    if card.num_ctx is not None:
        entry.setdefault("limit", {})["context"] = card.num_ctx
    if card.options:
        body = entry.setdefault("body", {})
        options = body.get("options") if isinstance(body.get("options"), dict) else {}
        options.update(card.options)
        body["options"] = options
    return True


def opencode_config_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "opencode", "opencode.json")


def write_opencode_config(card: Card, path: str | None = None) -> bool:
    """Apply a card's Ollama settings to opencode's config file, creating it when missing.

    Plain JSON only: opencode-xmpp's JSONC comments are not handled, and a file that does not parse is left alone.
    """
    path = path or opencode_config_path()
    data: dict = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            try:
                data = json.load(fh)
            except ValueError as exc:
                raise ValueError("%s is not plain JSON (%s); fix it by hand" % (path, exc)) from exc
        if not isinstance(data, dict):
            raise ValueError("%s does not hold a JSON object" % path)
    if not apply_params(data, card):
        return False
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return True
