"""Configuration loader, model aliases, and thinking modes for Ward's optional harness bridge."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from typing import Any

from .. import paths

DEFAULT_ALIASES: dict[str, str] = {
    "hydrogen": "gemini-4-hydrogen-medium",
    "neon": "gemini-4-neon-medium",
    "carbon": "gemini-4-carbon-medium",
    "argon": "gemini-4-argon-medium",
    "flash": "gemini-3.8-flash-medium",
    "pro": "pro",
    "flash_lite": "flash_lite",
}

THINKING_MODES: dict[str, list[str]] = {
    "opencode": ["none", "low", "medium", "high"],
    "claude": ["none", "low", "medium", "high"],
    "codex": ["none", "low", "medium", "high"],
    "antigravity": ["low", "medium", "high", "xhigh", "max"],
    "agy": ["low", "medium", "high", "xhigh", "max"],
    "openclaw": ["off", "minimal", "low", "medium", "high", "xhigh"],
    "hermes": ["none", "low", "medium", "high"],
}


@dataclass
class HarnessConfig:
    name: str
    kind: str = ""            # opencode | antigravity | claude | codex | openclaw | hermes | command | webhook
    binary: str = ""
    model: str = ""
    workspace: str = "~"
    timeout_s: float = 600.0
    attach_url: str = ""
    webhook_url: str = ""
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class BridgeConfig:
    owners: list[str] = field(default_factory=list)
    admin_jid: str = ""
    allow_guests: bool = True
    auto_accept_owners: bool = True
    room_respond: str = "always"    # always | mention
    default_harness: str = "opencode"
    default_model: str = ""
    guest_harness: str = "opencode"
    guest_model: str = ""
    debounce_ms: int = 1200
    session_version: str = "1"
    fallback_stdout: bool = True
    workdir: str = ""
    cards_dir: str = ""             # model cards; empty means <config dir>/models
    admin_agent: str = ""           # opencode --agent for owners (empty: opencode's default)
    guest_agent: str = ""           # opencode --agent for everyone else, e.g. a read-only agent
    aliases: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ALIASES))
    harnesses: dict[str, HarnessConfig] = field(default_factory=dict)

    def assigned_admin(self) -> str:
        return self.admin_jid or (self.owners[0] if self.owners else "")

    def is_admin(self, jid: str) -> bool:
        bare = jid.strip().lower().split("/", 1)[0]
        return bool(bare) and bare in self.owners


def resolve_model_alias(cfg: BridgeConfig, raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    return cfg.aliases.get(val.lower(), val)


def thinking_modes_for(harness_kind: str, model: str = "") -> list[str]:
    modes = THINKING_MODES.get(harness_kind)
    if modes is not None:
        return list(modes)
    return ["none", "low", "medium", "high"]


def _default_harnesses() -> dict[str, HarnessConfig]:
    return {
        "opencode": HarnessConfig(name="opencode", kind="opencode", binary="opencode"),
        "agy": HarnessConfig(name="agy", kind="antigravity", binary="agy"),
        "antigravity": HarnessConfig(name="antigravity", kind="antigravity", binary="agy"),
        "claude": HarnessConfig(name="claude", kind="claude", binary="claude"),
        "codex": HarnessConfig(name="codex", kind="codex", binary="codex"),
        "openclaw": HarnessConfig(name="openclaw", kind="openclaw", binary="openclaw"),
        "hermes": HarnessConfig(name="hermes", kind="hermes", binary="hermes"),
    }


def config_path() -> str:
    return os.path.join(paths.config_dir(), "bridge.toml")


def load_config(path: str | None = None) -> BridgeConfig:
    p = path or config_path()
    harnesses = _default_harnesses()
    if not os.path.isfile(p):
        return BridgeConfig(harnesses=harnesses)
    with open(p, "rb") as fh:
        raw: dict[str, Any] = tomllib.load(fh)
    pol = raw.get("bridge") or raw.get("policy") or {}
    rooms = raw.get("rooms") or {}
    owners = [str(j).strip().lower().split("/", 1)[0] for j in pol.get("owners", []) if str(j).strip()]
    aliases = dict(DEFAULT_ALIASES)
    for k, v in (raw.get("aliases") or {}).items():
        aliases[str(k).strip().lower()] = str(v).strip()
    for name, cfg in (raw.get("harnesses") or {}).items():
        if not isinstance(cfg, dict):
            continue
        base = harnesses.get(name, HarnessConfig(name=name, kind=cfg.get("kind", "command")))
        harnesses[name] = HarnessConfig(
            name=name,
            kind=str(cfg.get("kind", base.kind or name)),
            binary=str(cfg.get("binary", base.binary)),
            model=str(cfg.get("model", base.model)),
            workspace=str(cfg.get("workspace", base.workspace)),
            timeout_s=float(cfg.get("timeout_s", base.timeout_s)),
            attach_url=str(cfg.get("attach_url", base.attach_url)),
            webhook_url=str(cfg.get("webhook_url", base.webhook_url)),
            command=[str(x) for x in cfg.get("command", base.command)],
            env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()},
        )
    default_harness = str(pol.get("default_harness", "opencode"))
    default_model = str(pol.get("default_model", ""))
    return BridgeConfig(
        owners=owners,
        admin_jid=str(pol.get("admin_jid", "")).strip().lower().split("/", 1)[0],
        allow_guests=bool(pol.get("allow_guests", True)),
        auto_accept_owners=bool(pol.get("auto_accept_owners", True)),
        room_respond=str(rooms.get("respond", pol.get("room_respond", "always"))).lower(),
        default_harness=default_harness,
        default_model=default_model,
        guest_harness=str(pol.get("guest_harness", default_harness)),
        guest_model=str(pol.get("guest_model", default_model)),
        debounce_ms=max(0, int(pol.get("debounce_ms", 1200))),
        session_version=str(pol.get("session_version", "1")),
        fallback_stdout=bool(pol.get("fallback_stdout", True)),
        workdir=str(pol.get("workdir", "")),
        cards_dir=str(pol.get("cards_dir", "")),
        admin_agent=str(pol.get("admin_agent", "")),
        guest_agent=str(pol.get("guest_agent", "")),
        aliases=aliases,
        harnesses=harnesses,
    )
