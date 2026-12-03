"""Runtime bridge connecting Ward's incoming XMPP messages, invites, and tool approvals."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

from .. import aio, util
from ..api.server import _serialize_attachment
from .adapters import build_prompt, chat_workdir, derive_session_id, run_harness
from .commands import is_admin_command, parse_command
from .config import BridgeConfig, resolve_model_alias, thinking_modes_for

log = logging.getLogger("ward.bridge")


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
    thinking: str = ""
    nonce: int = 0
    pending_texts: list[str] = field(default_factory=list)
    pending_atts: list[dict[str, Any]] = field(default_factory=list)
    debounce_task: asyncio.Task | None = None
    run_task: asyncio.Task | None = None
    proc: Any = None
    replied_via_mcp: bool = False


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

    def __init__(self, core, config: BridgeConfig, sock_path: str):
        self.core = core
        self.config = config
        self.sock_path = sock_path
        self.states: dict[int, ChatState] = {}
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

    def _state_for(self, chat_id: int, is_admin: bool) -> ChatState:
        st = self.states.get(chat_id)
        if st is None:
            st = ChatState(
                harness=self.config.default_harness if is_admin else self.config.guest_harness,
                model=self.config.default_model if is_admin else self.config.guest_model,
            )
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
                    "Reply !accept or !deny." % (req.jid, label)
                )
            else:
                await self._notify_admin(
                    "Pending contact request from %s. Reply !accept or !deny." % req.jid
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
            "Pending room invite to %s from %s. Reply !accept or !deny." % (room, sender or "unknown")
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
            "Guest %s is requesting clearance to use tool `%s`. Reply !accept or !deny." % (who, tool_name)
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
        cmd = parse_command(msg.body or "")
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

        if st.debounce_task and not st.debounce_task.done():
            st.debounce_task.cancel()

        async def flush() -> None:
            if self.config.debounce_ms > 0:
                await asyncio.sleep(self.config.debounce_ms / 1000.0)
            await self._dispatch_turn(chat, sender, st, is_admin=is_admin)

        st.debounce_task = aio.spawn(flush())

    async def _run_command(self, chat, cmd: str, arg: str, is_admin: bool = True) -> None:
        st = self._state_for(chat.id, is_admin)
        if cmd == "help":
            if is_admin:
                harnesses = ", ".join(sorted(self.config.harnesses))
                reply = (
                    "Ward bridge commands (admin):\n"
                    "!help — show this message\n"
                    "!status — show harness (%s), model (%s), thinking (%s)\n"
                    "!harness <name> — switch harness (%s)\n"
                    "!model <alias|id> — switch model (e.g. hydrogen, or default)\n"
                    "!thinking [mode] — list or set thinking mode\n"
                    "!invite <jid> [room] — send a contact or room invite\n"
                    "!accept [target] / !deny [target] — approve or deny pending requests\n"
                    "!new — start a fresh session\n"
                    "!stop — stop the active turn"
                ) % (st.harness, st.model or "default", st.thinking or "default", harnesses)
            else:
                reply = "Available commands: !help, !status, !new"
        elif cmd == "harness":
            if not arg:
                reply = "Active harness: %s (available: %s)" % (st.harness, ", ".join(sorted(self.config.harnesses)))
            elif arg not in self.config.harnesses:
                reply = "Unknown harness `%s`. Available: %s" % (arg, ", ".join(sorted(self.config.harnesses)))
            else:
                st.harness = arg
                reply = "Switched harness to `%s`." % arg
        elif cmd == "model":
            if not arg:
                reply = "Active model: %s" % (st.model or "default")
            elif arg.lower() == "default":
                st.model = self.config.default_model
                reply = "Reset model to default (%s)." % (st.model or "harness default")
            else:
                st.model = resolve_model_alias(self.config, arg)
                reply = "Switched model to `%s`." % st.model
        elif cmd == "thinking":
            cfg = self.config.harnesses.get(st.harness)
            modes = thinking_modes_for(cfg.kind if cfg else st.harness, st.model)
            if not arg:
                reply = "Thinking: `%s` | Available for `%s`: %s" % (
                    st.thinking or "default", st.model or st.harness, ", ".join(modes))
            elif arg.lower() in ("default", "reset"):
                st.thinking = ""
                reply = "Reset thinking to default."
            else:
                mode = "none" if arg.lower() == "off" else arg.lower()
                if mode not in modes:
                    reply = "Unsupported thinking mode `%s`. Available: %s" % (arg, ", ".join(modes))
                else:
                    st.thinking = mode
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
        elif cmd in ("accept", "deny"):
            reply = await self.resolve_pending_approval(cmd == "accept", arg)
        elif cmd == "new":
            st.nonce += 1
            reply = "Started a fresh session for `%s`." % st.harness
        elif cmd == "stop":
            stopped = False
            if st.run_task and not st.run_task.done():
                st.run_task.cancel()
                stopped = True
            if st.proc is not None and st.proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    st.proc.kill()
                stopped = True
            reply = "Stopped the running `%s` turn." % st.harness if stopped else "Nothing is running right now."
        elif cmd == "status":
            running = bool(st.run_task and not st.run_task.done())
            pq = bool(getattr(self.core, "pq", None) and self.core.pq.available)
            omemo = bool(self.core.omemo and self.core.omemo.available)
            reply = "Harness: `%s` | Model: `%s` | Thinking: `%s` | Running: %s | PQ: %s | OMEMO: %s" % (
                st.harness, st.model or "default", st.thinking or "default",
                "yes" if running else "no", "on" if pq else "off", "on" if omemo else "off")
        else:
            return
        await self.core.messaging.send_text(chat, reply)

    async def _dispatch_turn(self, chat, sender_jid: str, st: ChatState, is_admin: bool = True) -> None:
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
        prompt = build_prompt(chat.id, sender_jid, body, atts, self.sock_path,
                              role=role, thinking=st.thinking, workdir=workdir)

        async def typing_keepalive() -> None:
            while True:
                try:
                    self.core.messaging.set_chat_state(chat, "composing", force=True)
                except Exception:
                    pass
                await asyncio.sleep(10.0)

        async def execute() -> None:
            st.replied_via_mcp = False
            log.info("Bridge launching harness=%s model=%s thinking=%s chat=%s",
                     st.harness, st.model or "default", st.thinking or "default", chat.jid)
            typing_task = aio.spawn(typing_keepalive())
            try:
                res = await run_harness(
                    cfg, sid, prompt, chat.id, sender_jid, atts, self.sock_path,
                    model=st.model, thinking=st.thinking, role=role,
                    workdir=workdir, on_proc=lambda p: setattr(st, "proc", p),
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

        st.run_task = aio.spawn(execute())
