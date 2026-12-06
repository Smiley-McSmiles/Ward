"""Runtime bridge connecting Ward's incoming XMPP messages, invites, and tool approvals."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from .. import aio, paths, util
from ..api.server import _serialize_attachment
from . import cards as card_store
from .adapters import build_prompt, chat_workdir, delete_session, derive_session_id, kill_process_tree, run_harness
from .commands import is_admin_command, parse_command
from .config import BridgeConfig, resolve_model_alias, thinking_modes_for
from .menu import render_help

log = logging.getLogger("ward.bridge")


def _warning(text: str) -> str:
    return "\n\n" + text if text else ""


def _pre_quantum_label(proto: str) -> str:
    if proto == "omemo2":
        return "OMEMO 2"
    if proto == "omemo":
        return "OMEMO (0.3)"
    return ""


@dataclass
class ChatState:
    harness: str
    model: str = ""
    card: card_store.Card | None = None
    provider: str = ""
    thinking: str = ""
    nonce: int = 0
    is_admin: bool = True
    pending_texts: list[str] = field(default_factory=list)
    pending_atts: list[dict[str, Any]] = field(default_factory=list)
    pending_sender: str = ""
    pending_is_admin: bool = True
    debounce_task: asyncio.Task | None = None
    run_task: asyncio.Task | None = None
    proc: Any = None
    replied_via_mcp: bool = False
    interrupted: bool = False


@dataclass
class PendingApproval:
    kind: str                 # contact | muc_invite | tool
    target: str               # bare jid, room jid, or tool_name
    account_id: int = 0
    from_jid: str = ""
    password: str = ""
    future: asyncio.Future | None = None


class BridgeRunner:
    """Routes incoming XMPP messages, invites, and tool-clearance requests."""

    def __init__(self, core, config: BridgeConfig, sock_path: str, state_path: str | None = None):
        self.core = core
        self.config = config
        self.sock_path = sock_path
        if state_path is not None:
            self.state_path = state_path
        elif sock_path and os.path.basename(os.path.dirname(sock_path)) == "state":
            self.state_path = os.path.join(os.path.dirname(sock_path), "bridge_state.json")
        else:
            self.state_path = ""
        self.states: dict[int, ChatState] = {}
        self._load_states()
        self.pending_approvals: list[PendingApproval] = []
        self._notified_keys: set[tuple[str, int, str]] = set()
        self._preq_notified: set[tuple[int, str]] = set()
        self._recv_hid = core.messaging.connect("received", self._on_received)
        self._req_hid = 0
        if getattr(core, "requests", None) is not None and hasattr(core.requests, "connect"):
            self._req_hid = core.requests.connect("changed", self._on_requests_changed)
        self._muc_hid = 0
        if getattr(core, "muc", None) is not None and hasattr(core.muc, "connect"):
            self._muc_hid = core.muc.connect("invite", self._on_muc_invite)
        self._preq_hid = 0
        if hasattr(core, "connect"):
            with contextlib.suppress(TypeError):
                self._preq_hid = core.connect("pre-quantum-chat", self._on_pre_quantum_chat)

    def mark_mcp_reply(self, chat_id: int) -> None:
        st = self.states.get(chat_id)
        if st is not None:
            st.replied_via_mcp = True

    def close(self) -> None:
        for obj, hid in ((self.core.messaging, self._recv_hid),
                         (getattr(self.core, "requests", None), self._req_hid),
                         (getattr(self.core, "muc", None), self._muc_hid),
                         (self.core, self._preq_hid)):
            if obj is not None and hid and hasattr(obj, "handler_is_connected") and obj.handler_is_connected(hid):
                obj.disconnect(hid)
        self._recv_hid = self._req_hid = self._muc_hid = self._preq_hid = 0
        for p in self.pending_approvals:
            if p.future is not None and not p.future.done():
                p.future.set_result(False)
        self.pending_approvals.clear()
        for st in self.states.values():
            if st.debounce_task and not st.debounce_task.done():
                st.debounce_task.cancel()
            if st.run_task and not st.run_task.done():
                st.run_task.cancel()
            if st.proc is not None and st.proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    st.proc.kill()

    def pending_room_invites(self) -> list[dict[str, Any]]:
        return [
            {"account_id": p.account_id, "room": p.target, "from": p.from_jid}
            for p in self.pending_approvals if p.kind == "muc_invite"
        ]

    def _cards_root(self) -> str:
        root = self.config.cards_dir or os.path.join(paths.config_dir(), "models")
        return os.path.abspath(os.path.expanduser(root))

    def _default_card(self, is_admin: bool) -> card_store.Card | None:
        return card_store.default_card(self._cards_root(), "admin" if is_admin else "guest")

    @staticmethod
    def _apply_card(st: ChatState) -> str:
        """Write the card's Ollama settings into opencode's config.  Returns a warning for the chat, or ''."""
        if st.card is None or st.harness != "opencode":
            return ""
        try:
            card_store.write_opencode_config(st.card)
        except (OSError, ValueError) as exc:
            log.warning("could not apply card %s: %s", st.card.id, exc)
            return "I couldn't apply the card's settings to opencode: %s" % exc
        return ""

    def _load_states(self) -> None:
        if not self.state_path or not os.path.isfile(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            log.warning("could not read %s: %s", self.state_path, exc)
            return
        if not isinstance(raw, dict):
            return
        root = self._cards_root()
        for k, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            try:
                cid = int(k)
            except (TypeError, ValueError):
                continue
            harness = str(entry.get("harness") or self.config.default_harness)
            if harness not in self.config.harnesses:
                harness = self.config.default_harness
            is_admin = bool(entry.get("is_admin", False))
            role = "admin" if is_admin else "guest"
            card_id = str(entry.get("card_id") or "")
            card = card_store.find_card(card_store.cards_for_role(root, role), card_id) if card_id else None
            model = str(entry.get("model") or (card.model if card else ""))
            provider = str(entry.get("provider") or "")
            thinking = str(entry.get("thinking") or "")
            nonce = max(0, int(entry.get("nonce") or 0))
            st = ChatState(harness=harness, model=model, card=card, provider=provider,
                           thinking=thinking, nonce=nonce, is_admin=is_admin)
            self._apply_card(st)
            self.states[cid] = st

    def _save_states(self) -> None:
        if not self.state_path:
            return
        data: dict[str, Any] = {}
        for cid, st in self.states.items():
            data[str(cid)] = {
                "harness": st.harness,
                "model": st.model,
                "card_id": st.card.id if st.card is not None else "",
                "provider": st.provider,
                "thinking": st.thinking,
                "nonce": st.nonce,
                "is_admin": st.is_admin,
            }
        try:
            os.makedirs(os.path.dirname(self.state_path), mode=0o700, exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)
        except OSError as exc:
            log.warning("could not save %s: %s", self.state_path, exc)

    def _state_for(self, chat_id: int, is_admin: bool) -> ChatState:
        st = self.states.get(chat_id)
        if st is None:
            card = self._default_card(is_admin)
            st = ChatState(
                harness=self.config.default_harness if is_admin else self.config.guest_harness,
                model=card.model if card else (self.config.default_model if is_admin else self.config.guest_model),
                card=card,
                is_admin=is_admin,
            )
            self._apply_card(st)
            self.states[chat_id] = st
        return st

    async def _notify_admin(self, text: str) -> None:
        admin_jid = self.config.assigned_admin()
        if not admin_jid:
            return
        accs = self.core.accounts.list()
        if not accs:
            return
        chat = self.core.chats.find(accs[0].id, admin_jid)
        if chat is None:
            chat = await self.core.chats.get_or_create(accs[0].id, admin_jid)
        await self.core.messaging.send_text(chat, text)

    # ------------------------------------------------------------------ incoming invites / requests
    def _on_pre_quantum_chat(self, _core, chat, jid: str, proto: str) -> None:
        label = _pre_quantum_label(proto)
        if not label:
            return
        bare = util.bare(jid)
        acc_id = int(getattr(chat, "account_id", 0) or 0)
        if (acc_id, bare) in self._preq_notified or (0, bare) in self._preq_notified:
            return
        self._preq_notified.add((acc_id, bare))
        self._preq_notified.add((0, bare))
        aio.spawn(self._notify_admin(
            "Pre-quantum encryption warning: newly initiated chat with %s is using %s "
            "(pre-quantum encryption instead of PQ)." % (bare, label)
        ))

    def _on_requests_changed(self, _requests) -> None:
        aio.spawn(self._check_requests())

    async def _check_requests(self) -> None:
        for req in self.core.requests.items():
            key = ("contact", req.account_id, req.jid)
            if key in self._notified_keys:
                continue
            self._notified_keys.add(key)
            if self.config.auto_accept_owners and self.config.is_admin(req.jid):
                acc = self.core.accounts.get(req.account_id)
                if acc is not None:
                    await self.core.accept_request(acc, req.jid)
                continue
            self.pending_approvals.append(PendingApproval(kind="contact", target=req.jid, account_id=req.account_id))
            label = _pre_quantum_label(str(getattr(req, "encryption", "") or ""))
            if label:
                bare = util.bare(req.jid)
                self._preq_notified.add((req.account_id, bare))
                self._preq_notified.add((0, bare))
                await self._notify_admin(
                    "Pending contact request from %s (Warning: using pre-quantum %s encryption instead of PQ). "
                    "Reply `approve` or `deny`." % (req.jid, label)
                )
            else:
                await self._notify_admin(
                    "Pending contact request from %s. Reply `approve` or `deny`." % req.jid
                )

    def _on_muc_invite(self, _muc, account, info: dict) -> None:
        room = util.bare(info.get("room", ""))
        sender = util.bare(info.get("from", ""))
        password = str(info.get("password", ""))
        if not room:
            return
        key = ("muc_invite", account.id, room)
        if key in self._notified_keys:
            return
        self._notified_keys.add(key)
        if self.config.auto_accept_owners and self.config.is_admin(sender):
            aio.spawn(self.core.muc.join(account.id, room, password=password))
            return
        self.pending_approvals.append(PendingApproval(
            kind="muc_invite", target=room, account_id=account.id, from_jid=sender, password=password,
        ))
        aio.spawn(self._notify_admin(
            "Pending room invite to %s from %s. Reply `approve` or `deny`." % (room, sender or "unknown")
        ))

    async def request_tool_clearance(self, requester_jid: str, tool_name: str, timeout: float = 120.0) -> bool:
        """Ask the assigned admin to clear a tool by name only, keeping guest prompt/args private."""
        if self.config.is_admin(requester_jid):
            return True
        if not self.config.assigned_admin():
            return False
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        item = PendingApproval(kind="tool", target=tool_name, from_jid=requester_jid, future=fut)
        self.pending_approvals.append(item)
        who = util.bare(requester_jid) or "guest"
        await self._notify_admin(
            "Guest %s is requesting clearance to use tool `%s`. Reply `approve` or `deny`." % (who, tool_name)
        )
        try:
            return bool(await asyncio.wait_for(fut, timeout=timeout))
        except asyncio.TimeoutError:
            if item in self.pending_approvals:
                self.pending_approvals.remove(item)
            return False

    async def resolve_pending_approval(self, approve: bool, target: str = "") -> str:
        if not self.pending_approvals:
            return "No pending requests or tool clearances."
        idx = len(self.pending_approvals) - 1
        if target:
            want = target.strip().lower()
            match = next((i for i in range(len(self.pending_approvals) - 1, -1, -1)
                          if self.pending_approvals[i].target.lower() == want), None)
            if match is None:
                return "No pending request matching `%s`." % target
            idx = match
        item = self.pending_approvals.pop(idx)
        if item.kind == "tool":
            if item.future is not None and not item.future.done():
                item.future.set_result(approve)
            return "%s tool `%s`." % ("Approved" if approve else "Denied", item.target)
        if item.kind == "muc_invite":
            if approve:
                await self.core.muc.join(item.account_id, item.target, password=item.password)
                return "Joined room `%s`." % item.target
            return "Denied room invite to `%s`." % item.target
        acc = self.core.accounts.get(item.account_id)
        if acc is None:
            return "Account not found for `%s`." % item.target
        if approve:
            await self.core.accept_request(acc, item.target)
            return "Accepted contact `%s`." % item.target
        await self.core.decline_request(acc, item.target)
        return "Denied contact `%s`." % item.target

    # ------------------------------------------------------------------ incoming messages
    def _on_received(self, _svc, chat, msg, _mode: str) -> None:
        if msg.outgoing or msg.kind == "status":
            return
        sender = msg.sender_jid or chat.jid
        is_admin = self.config.is_admin(sender)
        if not is_admin and not self.config.allow_guests:
            return
        if chat.type == "groupchat" and self.config.room_respond == "mention":
            nick = (getattr(chat, "nick", "") or "").lower()
            if nick and nick not in (msg.body or "").lower():
                return
        aio.spawn(self._handle_inbound(chat, msg, sender, is_admin))

    async def _handle_inbound(self, chat, msg, sender: str, is_admin: bool | None = None) -> None:
        if is_admin is None:
            is_admin = self.config.is_admin(sender)
        cmd = parse_command(msg.body or "", bare=getattr(chat, "type", "") != "groupchat")
        if cmd is not None:
            if is_admin_command(cmd[0]) and not is_admin:
                await self.core.messaging.send_text(chat, "Permission denied: admin only.")
                return
            await self._run_command(chat, cmd[0], cmd[1], is_admin=is_admin)
            return

        for _ in range(30):
            if not msg.attachments or all(a.state in ("done", "failed") for a in msg.attachments):
                break
            await asyncio.sleep(0.1)

        st = self._state_for(chat.id, is_admin)
        if msg.body:
            st.pending_texts.append(msg.body)
        for att in msg.attachments:
            st.pending_atts.append(att)
        st.pending_sender = sender
        st.pending_is_admin = is_admin

        # If a turn is already running for this chat, keep the follow-up queued; the active
        # turn's finally block will drain pending messages once it finishes (no parallel
        # processes racing on the same session ID).
        if st.run_task and not st.run_task.done():
            return

        self._schedule_flush(chat, sender, st, is_admin=is_admin)

    def _schedule_flush(self, chat, sender: str, st: ChatState, is_admin: bool = True,
                        delay_ms: int | None = None) -> None:
        if st.debounce_task and not st.debounce_task.done():
            st.debounce_task.cancel()
        wait_ms = self.config.debounce_ms if delay_ms is None else delay_ms

        async def flush() -> None:
            if wait_ms > 0:
                await asyncio.sleep(wait_ms / 1000.0)
            if st.run_task and not st.run_task.done():
                return
            await self._dispatch_turn(chat, st.pending_sender or sender, st, is_admin=st.pending_is_admin)

        st.debounce_task = aio.spawn(flush())

    def _stop_turn(self, st: ChatState, mark_interrupted: bool = True) -> bool:
        stopped = False
        was_running = False
        if st.debounce_task and not st.debounce_task.done():
            st.debounce_task.cancel()
            stopped = True
        if st.pending_texts or st.pending_atts:
            st.pending_texts.clear()
            st.pending_atts.clear()
            stopped = True
        if st.run_task and not st.run_task.done():
            st.run_task.cancel()
            stopped = True
            was_running = True
        if st.proc is not None and st.proc.returncode is None:
            kill_process_tree(st.proc)
            stopped = True
            was_running = True
        if was_running and mark_interrupted:
            st.interrupted = True
        return stopped

    @staticmethod
    def _current_line(st: ChatState) -> str:
        model = "`%s`" % st.model if st.model else "the harness default"
        if st.card is not None:
            return "card **%s** (`%s`) on %s" % (st.card.name, st.card.id, model)
        return "model %s" % model

    @staticmethod
    def _model_label(st: ChatState) -> str:
        if st.card is not None:
            return "Card: `%s` | Model: `%s`" % (st.card.id, st.model)
        return "Model: `%s`" % (st.model or "default")

    def _model_reply(self, st: ChatState, arg: str, is_admin: bool) -> str:
        role = "admin" if is_admin else "guest"
        root = self._cards_root()
        arg = arg.strip()
        if not arg:
            return "This chat uses %s. Pick a card with `model <card-id>`." % self._current_line(st)
        if arg.lower() in ("default", "reset", "off"):
            card = card_store.default_card(root, role)
            if card is None:
                st.card = None
                st.model = self.config.default_model if is_admin else self.config.guest_model
                return ("No default card in `%s` or `%s`, so this chat now uses %s."
                        % (os.path.join(root, role), root, "`%s`" % st.model if st.model else "the harness default"))
            st.card, st.model = card, card.model
            warn = self._apply_card(st)
            return "Reset to the default card **%s** (`%s`).%s" % (card.name, card.id, _warning(warn))
        found = card_store.find_card(card_store.cards_for_role(root, role), arg)
        if found is not None:
            st.card, st.model = found, found.model
            warn = self._apply_card(st)
            return "Model switched to card **%s** (`%s`) for this chat. Its persona applies on the next turn.%s" % (
                found.name, found.id, _warning(warn))
        if is_admin:
            model = resolve_model_alias(self.config, arg)
            if model != arg or "/" in arg:
                st.card, st.model = None, model
                st.provider = model.split("/", 1)[0].lower() if "/" in model else st.provider
                return "Switched model to `%s`. No card is active, so no persona applies." % model
            if st.provider:
                st.card, st.model = None, "%s/%s" % (st.provider, arg)
                return "Switched model to `%s`. No card is active, so no persona applies." % st.model
        return "No card or allowed model matches `%s`. Send `help` to list the cards." % arg

    def _available_providers(self, is_admin: bool) -> list[str]:
        provs: set[str] = {"opencode", "openrouter", "venice", "ollama"}
        role = "admin" if is_admin else "guest"
        for card in card_store.cards_for_role(self._cards_root(), role):
            if "/" in card.model:
                provs.add(card.model.split("/", 1)[0].strip().lower())
        for m in [self.config.default_model, self.config.guest_model, *self.config.aliases.values()]:
            if m and "/" in m:
                provs.add(m.split("/", 1)[0].strip().lower())
        cfg_path = card_store.opencode_config_path()
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict) and isinstance(raw.get("providers"), dict):
                    provs.update(str(k).strip().lower() for k in raw["providers"] if str(k).strip())
            except (OSError, ValueError):
                pass
        return sorted(provs)

    @staticmethod
    def _active_provider(st: ChatState) -> str:
        if st.provider:
            return st.provider
        if st.model and "/" in st.model:
            return st.model.split("/", 1)[0].strip().lower()
        return "default"

    def _provider_reply(self, st: ChatState, arg: str, is_admin: bool) -> str:
        provs = self._available_providers(is_admin)
        avail = ", ".join("`%s`" % p for p in provs)
        sub = arg.strip().lower()
        if not sub or sub == "list":
            return "Active provider: `%s`\nAvailable providers: %s" % (self._active_provider(st), avail)
        if sub in ("default", "reset", "off"):
            st.provider = ""
            card = self._default_card(is_admin)
            if card is not None:
                st.card, st.model = card, card.model
                warn = self._apply_card(st)
                return "Reset provider to default (`%s`, card **%s**).%s" % (
                    self._active_provider(st), card.name, _warning(warn))
            st.card = None
            st.model = self.config.default_model if is_admin else self.config.guest_model
            return "Reset provider to default (`%s`)." % self._active_provider(st)
        st.provider = sub
        prefix = sub + "/"
        if st.model and st.model.lower().startswith(prefix):
            return "Active provider set to `%s` (keeping `%s`)." % (sub, st.model)
        role = "admin" if is_admin else "guest"
        root = self._cards_root()
        dcard = card_store.default_card(root, role)
        if dcard is not None and dcard.model.lower().startswith(prefix):
            st.card, st.model = dcard, dcard.model
            warn = self._apply_card(st)
            return "Switched provider to `%s` (card **%s**, `%s`).%s" % (sub, dcard.name, st.model, _warning(warn))
        base_default = self.config.default_model if is_admin else self.config.guest_model
        if base_default and base_default.lower().startswith(prefix):
            st.card, st.model = None, base_default
            return "Switched provider to `%s` (`%s`)." % (sub, st.model)
        for card in card_store.cards_for_role(root, role):
            if card.model.lower().startswith(prefix):
                st.card, st.model = card, card.model
                warn = self._apply_card(st)
                return "Switched provider to `%s` (card **%s**, `%s`).%s" % (
                    sub, card.name, st.model, _warning(warn))
        st.card, st.model = None, ""
        return "Switched provider to `%s`. Pick a model with `model <name>`." % sub

    def _pending_line(self) -> str:
        if not self.pending_approvals:
            return "Nothing is waiting for a decision."
        lines = ["Waiting for a decision:"]
        for p in self.pending_approvals:
            if p.kind == "tool":
                lines.append("- tool `%s` for %s" % (p.target, util.bare(p.from_jid) or "a guest"))
            elif p.kind == "muc_invite":
                lines.append("- room `%s` from %s" % (p.target, p.from_jid or "unknown"))
            else:
                lines.append("- contact `%s`" % p.target)
        lines.append("Reply `approve [target]` or `deny [target]`.")
        return "\n".join(lines)

    async def _run_command(self, chat, cmd: str, arg: str, is_admin: bool = True) -> None:
        st = self._state_for(chat.id, is_admin)
        if cmd == "help":
            root = self._cards_root()
            role = "admin" if is_admin else "guest"
            reply = render_help(
                is_admin=is_admin,
                current=self._current_line(st),
                cards=card_store.cards_for_role(root, role),
                default=card_store.default_card(root, role),
                folder=os.path.join(root, role),
                harnesses=sorted(self.config.harnesses),
            )
        elif cmd == "harness":
            avail = ", ".join("`%s`" % h for h in sorted(self.config.harnesses))
            if not arg or arg.strip().lower() == "list":
                reply = "Active harness: `%s`\nAvailable harnesses: %s" % (st.harness, avail)
            elif arg not in self.config.harnesses:
                reply = "Unknown harness `%s`. Available: %s" % (arg, avail)
            else:
                st.harness = arg
                self._save_states()
                reply = "Switched harness to `%s`." % arg
        elif cmd == "provider":
            reply = self._provider_reply(st, arg, is_admin)
            self._save_states()
        elif cmd == "model":
            reply = self._model_reply(st, arg, is_admin)
            self._save_states()
        elif cmd == "thinking":
            cfg = self.config.harnesses.get(st.harness)
            modes = thinking_modes_for(cfg.kind if cfg else st.harness, st.model)
            if not arg:
                reply = "Thinking: `%s` | Available for `%s`: %s" % (
                    st.thinking or "default", st.model or st.harness, ", ".join(modes))
            elif arg.lower() in ("default", "reset"):
                st.thinking = ""
                self._save_states()
                reply = "Reset thinking to default."
            else:
                mode = "none" if arg.lower() == "off" else arg.lower()
                if mode not in modes:
                    reply = "Unsupported thinking mode `%s`. Available: %s" % (arg, ", ".join(modes))
                else:
                    st.thinking = mode
                    self._save_states()
                    reply = "Set thinking to `%s`." % mode
        elif cmd == "invite":
            parts = arg.split()
            if not parts or "@" not in parts[0]:
                reply = "Usage: !invite <jid> [room]"
            else:
                target_jid = parts[0]
                room = parts[1] if len(parts) > 1 else (chat.jid if chat.type == "groupchat" else "")
                if room:
                    rchat = self.core.chats.find(chat.account_id, room)
                    if rchat is None:
                        reply = "Room `%s` not found." % room
                    else:
                        await self.core.muc.invite(rchat, target_jid)
                        reply = "Invited `%s` to `%s`." % (target_jid, room)
                else:
                    sess = self.core.sessions.get(chat.account_id)
                    if sess is None or not sess.online:
                        reply = "Cannot invite `%s`: account is offline." % target_jid
                    else:
                        await self.core.roster.add_contact(sess, target_jid)
                        await self.core.chats.get_or_create(chat.account_id, target_jid)
                        reply = "Sent contact invite to `%s`." % target_jid
        elif cmd == "join":
            room = arg.split()[0] if arg else ""
            if "@" not in room:
                reply = "Usage: `join <room@conference.host>`"
            else:
                await self.core.muc.join(chat.account_id, room)
                reply = "Joining `%s`." % room
        elif cmd == "pending":
            reply = self._pending_line()
        elif cmd in ("accept", "deny"):
            reply = await self.resolve_pending_approval(cmd == "accept", arg)
        elif cmd == "keys":
            reply = await self._handle_keys_command(chat, arg)
        elif cmd in ("new", "clear"):
            self._stop_turn(st, mark_interrupted=False)
            st.interrupted = False
            cfg = self.config.harnesses.get(st.harness)
            kind = (cfg.kind or cfg.name) if cfg else st.harness
            if cfg is not None and kind == "opencode":
                acc = self.core.accounts.get(chat.account_id)
                acc_jid = acc.jid if acc is not None else ""
                sid = derive_session_id(acc_jid, chat.jid, st.harness, self.config.session_version, st.nonce)
                workdir = chat_workdir(self.config.workdir, acc_jid, chat.jid, cfg.workspace)
                res = await delete_session(cfg, sid, workdir=workdir)
                msg_low = (res.stderr + " " + res.stdout).lower()
                if res.returncode == 0 or "not found" in msg_low:
                    st.nonce = 0
                    reply = ("Cleared this chat. Deleted the OpenCode session; next message starts fresh."
                             if cmd == "clear" else "Deleted the OpenCode session; next message starts fresh.")
                else:
                    st.nonce += 1
                    reply = (("Cleared this chat. " if cmd == "clear" else "")
                             + "Started a fresh session for `%s`." % st.harness)
            else:
                st.nonce += 1
                reply = ("Cleared this chat. " if cmd == "clear" else "") + "Started a fresh session for `%s`." % st.harness
            self._save_states()
        elif cmd == "stop":
            reply = "Stopped the running `%s` turn." % st.harness if self._stop_turn(st) else "Nothing is running right now."
        elif cmd == "status":
            running = bool(st.run_task and not st.run_task.done())
            queued = len(st.pending_texts) + len(st.pending_atts)
            pq = bool(getattr(self.core, "pq", None) and self.core.pq.available)
            omemo = bool(self.core.omemo and self.core.omemo.available)
            q_part = " | Queued: %d" % queued if queued else ""
            reply = "Harness: `%s` | %s | Thinking: `%s` | Running: %s%s | PQ: %s | OMEMO: %s" % (
                st.harness, self._model_label(st), st.thinking or "default",
                "yes" if running else "no", q_part, "on" if pq else "off", "on" if omemo else "off")
        else:
            return
        await self.core.messaging.send_text(chat, reply)

    async def _handle_keys_command(self, chat, arg: str) -> str:
        from ..core.omemo import trust as _trust

        parts = arg.split()
        sub = "status"
        target = ""
        if parts:
            first = parts[0].lower()
            if first in ("status", "refresh", "reset"):
                sub = first
                if len(parts) > 1 and "@" in parts[1]:
                    target = util.bare(parts[1])
            elif "@" in parts[0]:
                target = util.bare(parts[0])
            else:
                return "Usage: `keys [refresh / reset] [jid]`"
        if not target:
            if chat.type == "chat":
                target = util.bare(chat.jid)
            else:
                return "Specify a JID in a room: `!keys refresh <jid>`"

        sess = self.core.sessions.get(chat.account_id)
        if sess is None or not sess.online:
            return "Cannot manage keys for `%s`: account is offline." % target

        pq = getattr(self.core, "pq", None)
        pq_ok = pq is not None and getattr(pq, "available", False)
        omemo = getattr(self.core, "omemo", None)
        omemo_ok = omemo is not None and getattr(omemo, "available", False)

        if sub == "reset":
            if pq_ok:
                await pq.forget_contact(sess, target)
            if omemo_ok:
                with contextlib.suppress(Exception):
                    await omemo.forget_contact(sess, target)

        if sub in ("refresh", "reset"):
            if pq_ok:
                await pq.refresh_devices(sess, target, force=True)
                for d in await pq.list_devices(sess, target, refresh=False):
                    if d.active and d.trust == "undecided":
                        await pq.trust_device(sess, target, d.device_id, _trust.BLIND)
            if omemo_ok:
                with contextlib.suppress(Exception):
                    await omemo.refresh(sess, target, force=True)
                    for d in await omemo.devices(sess, target):
                        if d.active and d.trust == "undecided":
                            await omemo.set_trust(sess, target, d.device_id, _trust.BLIND)

        lines: list[str] = []
        if sub == "reset":
            lines.append("Reset and refreshed encryption sessions for `%s`." % target)
        elif sub == "refresh":
            lines.append("Refreshed encryption keys for `%s`." % target)
        else:
            lines.append("Encryption keys for `%s`:" % target)

        if pq_ok:
            pq_devs = await pq.list_devices(sess, target, refresh=False)
            if pq_devs:
                items = [
                    "`%d`%s (%s%s)" % (
                        d.device_id,
                        (" " + d.label) if d.label else "",
                        d.trust,
                        ", inactive" if not d.active else "",
                    )
                    for d in pq_devs
                ]
                lines.append("- **Ward PQ:** " + ", ".join(items))
            else:
                lines.append("- **Ward PQ:** none")
        if omemo_ok:
            o_devs = []
            with contextlib.suppress(Exception):
                o_devs = await omemo.devices(sess, target)
            if o_devs:
                items = [
                    "`%d`%s (%s%s)" % (
                        d.device_id,
                        (" " + d.label) if d.label else "",
                        d.trust,
                        ", inactive" if not d.active else "",
                    )
                    for d in o_devs
                ]
                lines.append("- **OMEMO:** " + ", ".join(items))
            else:
                lines.append("- **OMEMO:** none")
        return "\n".join(lines)

    async def _dispatch_turn(self, chat, sender_jid: str, st: ChatState, is_admin: bool = True) -> None:
        if st.run_task and not st.run_task.done():
            return
        texts = list(st.pending_texts)
        raw_atts = list(st.pending_atts)
        st.pending_texts.clear()
        st.pending_atts.clear()
        live_atts = [a for a in raw_atts if not isinstance(a, dict)]
        if live_atts:
            for a in live_atts:
                if getattr(a, "state", "") == "remote" and hasattr(self.core, "files"):
                    aio.spawn(self.core.files.download(a))
            for _ in range(150):
                if all(getattr(a, "state", "done") in ("done", "failed") for a in live_atts):
                    break
                await asyncio.sleep(0.1)
        atts = [a if isinstance(a, dict) else _serialize_attachment(a) for a in raw_atts]
        body = "\n".join(texts).strip()
        if not body and not atts:
            return
        cfg = self.config.harnesses.get(st.harness)
        if cfg is None:
            await self.core.messaging.send_text(chat, "Configured harness `%s` not found." % st.harness)
            return

        role = "admin" if is_admin else "guest"
        acc = self.core.accounts.get(chat.account_id)
        acc_jid = acc.jid if acc is not None else ""
        sid = derive_session_id(acc_jid, chat.jid, st.harness, self.config.session_version, st.nonce)
        workdir = chat_workdir(self.config.workdir, acc_jid, chat.jid, cfg.workspace)
        for att in atts:
            lp = str(att.get("local_path") or "")
            if lp and os.path.isfile(lp):
                import shutil
                att_dir = os.path.join(workdir, "attachments")
                os.makedirs(att_dir, mode=0o700, exist_ok=True)
                dst = os.path.join(att_dir, os.path.basename(lp))
                if not os.path.exists(dst):
                    shutil.copy2(lp, dst)
                att["local_path"] = dst
        card = st.card
        was_interrupted = st.interrupted
        st.interrupted = False
        prompt = build_prompt(chat.id, sender_jid, body, atts, self.sock_path,
                              role=role, thinking=st.thinking, workdir=workdir,
                              card_name=card.name if card else "",
                              persona=card_store.render_system(card, sender_jid) if card else "",
                              interrupted_prev=was_interrupted)
        agent = self.config.admin_agent if is_admin else self.config.guest_agent

        async def typing_keepalive() -> None:
            while True:
                try:
                    self.core.messaging.set_chat_state(chat, "composing", force=True)
                except Exception:
                    pass
                await asyncio.sleep(10.0)

        async def execute() -> None:
            st.replied_via_mcp = False
            cancelled = False
            log.info("Bridge launching harness=%s model=%s thinking=%s chat=%s",
                     st.harness, st.model or "default", st.thinking or "default", chat.jid)
            typing_task = aio.spawn(typing_keepalive())
            try:
                res = await run_harness(
                    cfg, sid, prompt, chat.id, sender_jid, atts, self.sock_path,
                    model=st.model, thinking=st.thinking, role=role,
                    workdir=workdir, on_proc=lambda p: setattr(st, "proc", p), agent=agent,
                )
                log.info("Bridge harness=%s finished rc=%d stdout=%dB stderr=%dB",
                         st.harness, res.returncode, len(res.stdout), len(res.stderr))
                if res.returncode != 0:
                    err = res.stderr or res.stdout or "no output"
                    await self.core.messaging.send_text(chat, "Harness `%s` exited (%d): %s" % (
                        st.harness, res.returncode, err[:500]))
                elif self.config.fallback_stdout and res.stdout and not st.replied_via_mcp:
                    await self.core.messaging.send_text(chat, res.stdout)
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as e:
                log.exception("Bridge turn failed")
                await self.core.messaging.send_text(chat, "Bridge error: %s" % e)
            finally:
                typing_task.cancel()
                try:
                    self.core.messaging.set_chat_state(chat, "paused")
                except Exception:
                    pass
                st.proc = None
                if st.run_task is asyncio.current_task():
                    st.run_task = None
                if not cancelled and (st.pending_texts or st.pending_atts):
                    self._schedule_flush(chat, st.pending_sender or sender_jid, st,
                                         is_admin=st.pending_is_admin, delay_ms=0)

        st.run_task = aio.spawn(execute())
