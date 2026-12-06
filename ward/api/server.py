"""Unix-socket JSON-RPC 2.0 server and client backed directly by ward.core."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from typing import Any

from .. import __version__

log = logging.getLogger("ward.api")


def _serialize_attachment(att) -> dict[str, Any]:
    return {
        "id": att.id,
        "name": att.name,
        "mime": att.mime,
        "size": att.size,
        "width": att.width,
        "height": att.height,
        "local_path": att.local_path,
        "thumbnail": att.thumbnail,
        "state": att.state,
        "encrypted": bool(att.encrypted),
    }


def _serialize_message(m) -> dict[str, Any]:
    return {
        "id": m.id,
        "chat_id": m.chat_id,
        "timestamp": m.timestamp,
        "direction": m.direction,
        "outgoing": bool(m.outgoing),
        "sender": m.sender,
        "sender_jid": m.sender_jid,
        "sender_name": m.sender_name,
        "kind": m.kind,
        "body": m.body,
        "status": m.status,
        "encrypted": bool(getattr(m, "encrypted", False) or getattr(m, "encryption", "")),
        "encryption": m.encryption,
        "reply_to": m.reply_to,
        "attachments": [_serialize_attachment(a) for a in m.attachments],
    }


def _serialize_chat(c) -> dict[str, Any]:
    return {
        "id": c.id,
        "account_id": c.account_id,
        "jid": c.jid,
        "type": c.type,
        "name": c.name,
        "unread": c.unread,
        "last_activity": c.last_activity,
        "preview": c.preview,
        "encryption": c.encryption,
        "encryption_state": getattr(c, "encryption_state", ""),
    }


class ApiHandler:
    """Dispatches JSON-RPC methods against a running Ward Core instance."""

    def __init__(self, core, bridge=None):
        self.core = core
        self.bridge = bridge
        self._waiters: list[tuple[int | None, asyncio.Future]] = []
        self._recv_hid = core.messaging.connect("received", self._on_received)

    def close(self) -> None:
        if self._recv_hid and self.core.messaging.handler_is_connected(self._recv_hid):
            self.core.messaging.disconnect(self._recv_hid)
        self._recv_hid = 0
        for _cid, fut in self._waiters:
            if not fut.done():
                fut.cancel()
        self._waiters.clear()

    def _on_received(self, _svc, chat, msg, _mode: str) -> None:
        if msg.outgoing:
            return
        for cid, fut in list(self._waiters):
            if fut.done():
                continue
            if cid is None or cid == chat.id:
                fut.set_result((chat, msg))

    def _resolve_chat(self, chat_id: int | None = None, jid: str | None = None,
                      account_id: int | None = None):
        if chat_id is not None:
            chat = self.core.chats.by_id.get(int(chat_id))
            if chat is None:
                raise ValueError("Unknown chat_id: %s" % chat_id)
            return chat
        if jid:
            if account_id is not None:
                chat = self.core.chats.find(int(account_id), jid)
                if chat is not None:
                    return chat
            else:
                for acc in self.core.accounts.list():
                    chat = self.core.chats.find(acc.id, jid)
                    if chat is not None:
                        return chat
        raise ValueError("Chat not found (provide chat_id or jid)")

    async def _get_or_create_chat(self, chat_id: int | None = None, jid: str | None = None,
                                  account_id: int | None = None):
        if chat_id is not None:
            return self._resolve_chat(chat_id=chat_id)
        if not jid:
            raise ValueError("Provide chat_id or jid")
        try:
            return self._resolve_chat(jid=jid, account_id=account_id)
        except ValueError:
            accs = self.core.accounts.list()
            if not accs:
                raise ValueError("No accounts configured") from None
            acc_id = int(account_id) if account_id is not None else accs[0].id
            return await self.core.chats.get_or_create(acc_id, jid)

    async def dispatch(self, method: str, params: dict[str, Any] | None = None) -> Any:
        p = params or {}
        if method == "status":
            accounts = []
            for acc in self.core.accounts.list():
                sess = self.core.sessions.get(acc.id)
                accounts.append({
                    "id": acc.id,
                    "jid": acc.jid,
                    "enabled": bool(acc.enabled),
                    "online": bool(sess and sess.online),
                    "state": sess.account.state if sess else "offline",
                })
            pref_proto = "pq"
            settings = getattr(self.core, "settings", None)
            if settings is not None:
                with contextlib.suppress(KeyError, TypeError):
                    pref_proto = str(settings["encryption.protocol"] or "pq")
            return {
                "version": __version__,
                "pq": bool(getattr(self.core, "pq", None) and self.core.pq.available),
                "preferred_protocol": pref_proto,
                "omemo": bool(self.core.omemo and self.core.omemo.available),
                "pgp": bool(self.core.pgp and self.core.pgp.available),
                "accounts": accounts,
                "unread_total": sum(c.unread for c in self.core.chats.by_id.values()),
            }

        if method == "list_chats":
            limit = max(1, min(200, int(p.get("limit", 50))))
            unread_only = bool(p.get("unread_only", False))
            chats = sorted(self.core.chats.by_id.values(), key=lambda c: c.last_activity, reverse=True)
            if unread_only:
                chats = [c for c in chats if c.unread > 0]
            return {"chats": [_serialize_chat(c) for c in chats[:limit]]}

        if method == "get_messages":
            chat = self._resolve_chat(p.get("chat_id"), p.get("jid"), p.get("account_id"))
            limit = max(1, min(200, int(p.get("limit", 30))))
            before_id = int(p.get("before_id", 0))
            ml = await self.core.chats.open_list(chat) if hasattr(self.core.chats, "open_list") else None
            if ml is not None and not before_id:
                items = [ml.store.get_item(i) for i in range(ml.store.get_n_items())]
                msgs = [m for m in items[-limit:] if m is not None]
            else:
                from ..core.chats import attachment_from_row, load_attachments_job, message_from_row

                def job(conn):
                    if before_id:
                        rows = conn.execute(
                            "SELECT * FROM messages WHERE chat_id = ? AND id < ? AND retracted = 0 "
                            "ORDER BY id DESC LIMIT ?", (chat.id, before_id, limit)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM messages WHERE chat_id = ? AND retracted = 0 "
                            "ORDER BY id DESC LIMIT ?", (chat.id, limit)).fetchall()
                    ordered = list(reversed(rows))
                    att_map = load_attachments_job(conn, [r["id"] for r in ordered])
                    return ordered, att_map

                rows, att_map = await (
                    self.core.db.run_read(job) if hasattr(self.core.db, "run_read") else self.core.db.run(job)
                )
                msgs = []
                for r in rows:
                    m = message_from_row(r)
                    m.attachments = [attachment_from_row(a) for a in att_map.get(m.id, ())]
                    msgs.append(m)
            return {"chat": _serialize_chat(chat), "messages": [_serialize_message(m) for m in msgs]}

        if method == "search_messages":
            query = str(p.get("query", "")).strip()
            if not query:
                return {"results": []}
            limit = max(1, min(100, int(p.get("limit", 20))))
            chat_id = int(p["chat_id"]) if p.get("chat_id") is not None else None

            def job(conn):
                sql = ("SELECT m.id, m.chat_id, m.timestamp, m.sender, m.body, c.jid AS chat_jid "
                       "FROM messages m JOIN chats c ON c.id = m.chat_id "
                       "WHERE m.retracted = 0 AND m.body LIKE ?")
                args: list[Any] = ["%" + query + "%"]
                if chat_id is not None:
                    sql += " AND m.chat_id = ?"
                    args.append(chat_id)
                sql += " ORDER BY m.id DESC LIMIT ?"
                args.append(limit)
                return [dict(r) for r in conn.execute(sql, args).fetchall()]

            rows = await self.core.db.run_read(job) if hasattr(self.core.db, "run_read") else await self.core.db.run(job)
            return {"results": rows}

        if method == "send_message":
            body = str(p.get("body", ""))
            if not body:
                raise ValueError("body is required")
            chat = await self._get_or_create_chat(p.get("chat_id"), p.get("jid"), p.get("account_id"))
            reply_to = None
            if p.get("reply_to_id") is not None:
                ml = self.core.chats.lists.get(chat.id)
                reply_to = ml.get(int(p["reply_to_id"])) if ml is not None else None
            msg = await self.core.messaging.send_text(chat, body, reply_to=reply_to)
            if self.bridge is not None:
                self.bridge.mark_mcp_reply(chat.id)
            return {"sent": _serialize_message(msg) if msg is not None else None, "chat_id": chat.id}

        if method == "send_file":
            path = str(p.get("path", ""))
            if not path or not os.path.isfile(path):
                raise ValueError("File does not exist: %s" % path)
            chat = await self._get_or_create_chat(p.get("chat_id"), p.get("jid"), p.get("account_id"))
            caption = str(p.get("caption", ""))
            msg = await self.core.files.send_file(chat, path, caption=caption)
            if self.bridge is not None:
                self.bridge.mark_mcp_reply(chat.id)
            return {"sent": _serialize_message(msg) if msg is not None else None, "chat_id": chat.id}

        if method == "send_reaction":
            message_id = int(p["message_id"])
            emoji = str(p.get("emoji", "")).strip()
            if not emoji:
                raise ValueError("emoji is required")
            chat = self._resolve_chat(p.get("chat_id"), p.get("jid"), p.get("account_id"))
            ml = await self.core.chats.open_list(chat) if hasattr(self.core.chats, "open_list") else self.core.chats.lists.get(chat.id)
            msg = ml.get(message_id) if ml is not None else None
            if msg is None:
                raise ValueError("Message not found: %s" % message_id)
            await self.core.messaging.react(chat, msg, emoji)
            return {"ok": True}

        if method == "mark_read":
            chat = self._resolve_chat(p.get("chat_id"), p.get("jid"), p.get("account_id"))
            await self.core.messaging.mark_read(chat)
            return {"ok": True}

        if method == "list_requests":
            reqs = []
            for r in self.core.requests.items():
                enc = str(getattr(r, "encryption", "") or "")
                reqs.append({
                    "account_id": r.account_id,
                    "jid": r.jid,
                    "kind": r.kind,
                    "text": r.text,
                    "timestamp": r.timestamp,
                    "encryption": enc,
                    "pre_quantum": enc in ("omemo", "omemo2"),
                })
            room_invites = self.bridge.pending_room_invites() if self.bridge is not None else []
            return {"requests": reqs, "room_invites": room_invites}

        if method == "send_invite":
            jid = str(p.get("jid", "")).strip()
            if "@" not in jid:
                raise ValueError("Valid jid is required")
            room = str(p.get("room", "")).strip()
            reason = str(p.get("reason", ""))
            accs = self.core.accounts.list()
            if not accs:
                raise ValueError("No accounts configured")
            acc_id = int(p["account_id"]) if p.get("account_id") is not None else accs[0].id
            if room:
                chat = self._resolve_chat(jid=room, account_id=acc_id)
                await self.core.muc.invite(chat, jid, reason=reason)
                return {"ok": True, "kind": "muc", "room": room, "jid": jid}
            if p.get("chat_id") is not None:
                chat = self._resolve_chat(chat_id=p.get("chat_id"))
                if chat.type == "groupchat":
                    await self.core.muc.invite(chat, jid, reason=reason)
                    return {"ok": True, "kind": "muc", "room": chat.jid, "jid": jid}
            sess = self.core.sessions.get(acc_id)
            if sess is None or not sess.online:
                raise ValueError("Account session is offline")
            await self.core.roster.add_contact(sess, jid)
            await self.core.chats.get_or_create(acc_id, jid)
            return {"ok": True, "kind": "contact", "jid": jid}

        if method == "accept_request":
            jid = str(p.get("jid", "")).strip()
            room = str(p.get("room", "")).strip()
            if self.bridge is not None:
                msg = await self.bridge.resolve_pending_approval(True, jid or room)
                return {"ok": True, "message": msg}
            accs = self.core.accounts.list()
            if not accs:
                raise ValueError("No accounts configured")
            acc = next((a for a in accs if p.get("account_id") is None or a.id == int(p["account_id"])), accs[0])
            await self.core.accept_request(acc, jid)
            return {"ok": True, "jid": jid}

        if method == "decline_request":
            jid = str(p.get("jid", "")).strip()
            room = str(p.get("room", "")).strip()
            if self.bridge is not None:
                msg = await self.bridge.resolve_pending_approval(False, jid or room)
                return {"ok": True, "message": msg}
            accs = self.core.accounts.list()
            if not accs:
                raise ValueError("No accounts configured")
            acc = next((a for a in accs if p.get("account_id") is None or a.id == int(p["account_id"])), accs[0])
            await self.core.decline_request(acc, jid, block=bool(p.get("block", False)),
                                            spam=bool(p.get("spam", False)))
            return {"ok": True, "jid": jid}

        if method == "request_tool_clearance":
            tool_name = str(p.get("tool_name", "")).strip()
            requester_jid = str(p.get("requester_jid") or os.environ.get("WARD_PEER_JID", "")).strip()
            if not tool_name:
                raise ValueError("tool_name is required")
            if self.bridge is None:
                return {"approved": False, "reason": "No bridge admin clearance handler active"}
            timeout = max(5.0, min(300.0, float(p.get("timeout", 120.0))))
            approved = await self.bridge.request_tool_clearance(requester_jid, tool_name, timeout=timeout)
            return {"approved": bool(approved), "tool_name": tool_name}

        if method == "wait_for_messages":
            timeout = max(0.1, min(300.0, float(p.get("timeout", 60.0))))
            chat_id = int(p["chat_id"]) if p.get("chat_id") is not None else None
            loop = asyncio.get_running_loop()
            fut: asyncio.Future = loop.create_future()
            entry = (chat_id, fut)
            self._waiters.append(entry)
            try:
                chat, msg = await asyncio.wait_for(fut, timeout=timeout)
                # Give auto-download a brief window so inbound image local_path is ready when small
                for _ in range(10):
                    if not msg.attachments or all(a.state in ("done", "failed") for a in msg.attachments):
                        break
                    await asyncio.sleep(0.1)
                return {"messages": [{"chat": _serialize_chat(chat), "message": _serialize_message(msg)}]}
            except asyncio.TimeoutError:
                return {"messages": [], "timed_out": True}
            finally:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(entry)

        raise ValueError("Unknown method: %s" % method)


class ApiServer:
    """Asyncio Unix domain socket server speaking newline-delimited JSON-RPC 2.0."""

    def __init__(self, core, sock_path: str, bridge=None):
        self.core = core
        self.sock_path = sock_path
        self.handler = ApiHandler(core, bridge=bridge)
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        parent = os.path.dirname(self.sock_path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if os.path.exists(self.sock_path):
            with contextlib.suppress(OSError):
                os.unlink(self.sock_path)
        self._server = await asyncio.start_unix_server(self._handle_client, path=self.sock_path)
        os.chmod(self.sock_path, 0o600)
        log.info("API socket listening on %s", self.sock_path)

    async def stop(self) -> None:
        self.handler.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if os.path.exists(self.sock_path):
            with contextlib.suppress(OSError):
                os.unlink(self.sock_path)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                req_id = None
                try:
                    req = json.loads(line.decode("utf-8"))
                    req_id = req.get("id")
                    result = await self.handler.dispatch(req["method"], req.get("params"))
                    resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
                except Exception as e:
                    resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(e)}}
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                await writer.drain()
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


class ApiClient:
    """Asyncio Unix-socket JSON-RPC 2.0 client."""

    def __init__(self, sock_path: str):
        self.sock_path = sock_path
        self._seq = 0

    async def call(self, method: str, params: dict[str, Any] | None = None,
                   timeout: float | None = 30.0) -> Any:
        reader, writer = await asyncio.open_unix_connection(self.sock_path)
        try:
            self._seq += 1
            req = {"jsonrpc": "2.0", "id": self._seq, "method": method, "params": params or {}}
            writer.write((json.dumps(req) + "\n").encode("utf-8"))
            await writer.drain()
            coro = reader.readline()
            line = await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
            if not line:
                raise ConnectionError("Ward API socket closed")
            resp = json.loads(line.decode("utf-8"))
            if "error" in resp:
                raise RuntimeError(resp["error"].get("message", "API error"))
            return resp.get("result")
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
