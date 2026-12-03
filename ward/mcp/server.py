"""Model Context Protocol (MCP) stdio JSON-RPC 2.0 server for Ward."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from typing import Any

from .. import __version__
from ..api.server import ApiClient, ApiHandler

log = logging.getLogger("ward.mcp")

PROTOCOL_VERSION = "2024-11-05"
MAX_IMAGE_BYTES = 4 * 1024 * 1024

TOOLS: list[dict[str, Any]] = [
    {
        "name": "ward_status",
        "description": "Check Ward connection status, enabled XMPP accounts, PQ / OMEMO / PGP availability, preferred protocol, and unread count.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_chats",
        "description": "List recent XMPP chats and group rooms with unread counts and previews.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "unread_only": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "get_messages",
        "description": "Read recent messages and attachment file paths/images from a chat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "integer"},
                "jid": {"type": "string", "description": "Contact or room bare JID if chat_id is omitted."},
                "account_id": {"type": "integer"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
                "before_id": {"type": "integer", "default": 0},
            },
        },
    },
    {
        "name": "search_messages",
        "description": "Search message text across chats or within a specific chat_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "chat_id": {"type": "integer"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wait_for_messages",
        "description": "Long-poll until a new incoming XMPP message arrives (or timeout expires).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout": {"type": "number", "minimum": 0.1, "maximum": 300, "default": 60},
                "chat_id": {"type": "integer"},
            },
        },
    },
    {
        "name": "send_message",
        "description": "Send a text message (encrypted with PQ by default, falling back to OMEMO 2 / OMEMO when enabled) to a chat_id or JID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "integer"},
                "jid": {"type": "string"},
                "account_id": {"type": "integer"},
                "body": {"type": "string"},
                "reply_to_id": {"type": "integer"},
            },
            "required": ["body"],
        },
    },
    {
        "name": "send_file",
        "description": "Upload and send an image or file (encrypted with PQ or OMEMO when enabled) to a chat_id or JID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "integer"},
                "jid": {"type": "string"},
                "account_id": {"type": "integer"},
                "path": {"type": "string"},
                "caption": {"type": "string", "default": ""},
            },
            "required": ["path"],
        },
    },
    {
        "name": "send_reaction",
        "description": "Send an emoji reaction to a message.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "integer"},
                "message_id": {"type": "integer"},
                "emoji": {"type": "string"},
            },
            "required": ["chat_id", "message_id", "emoji"],
        },
    },
    {
        "name": "mark_read",
        "description": "Mark all messages in a chat as read.",
        "inputSchema": {
            "type": "object",
            "properties": {"chat_id": {"type": "integer"}},
            "required": ["chat_id"],
        },
    },
    {
        "name": "list_requests",
        "description": "List pending contact/message requests (including encryption protocol and pre-quantum warning flag) and room invites.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "send_invite",
        "description": "Admin-only: send an XMPP contact invite (or MUC room invite if room/group chat_id is given).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "jid": {"type": "string"},
                "room": {"type": "string"},
                "chat_id": {"type": "integer"},
                "reason": {"type": "string", "default": ""},
                "account_id": {"type": "integer"},
            },
            "required": ["jid"],
        },
    },
    {
        "name": "accept_request",
        "description": "Admin-only: accept a pending contact request or room invite.",
        "inputSchema": {
            "type": "object",
            "properties": {"jid": {"type": "string"}, "room": {"type": "string"}, "account_id": {"type": "integer"}},
        },
    },
    {
        "name": "decline_request",
        "description": "Admin-only: decline/deny a pending contact request or room invite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "jid": {"type": "string"},
                "room": {"type": "string"},
                "block": {"type": "boolean", "default": False},
                "spam": {"type": "boolean", "default": False},
                "account_id": {"type": "integer"},
            },
        },
    },
    {
        "name": "request_tool_clearance",
        "description": "Ask the assigned admin to approve or deny use of a tool during a guest turn (only sends the tool name, keeping the guest's prompt and arguments private).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string"},
                "requester_jid": {"type": "string"},
                "timeout": {"type": "number", "minimum": 5, "maximum": 300, "default": 120},
            },
            "required": ["tool_name"],
        },
    },
]

_ADMIN_ONLY_TOOLS = {"send_invite", "accept_request", "decline_request"}

_TOOL_TO_METHOD = {
    "ward_status": "status",
    "list_chats": "list_chats",
    "get_messages": "get_messages",
    "search_messages": "search_messages",
    "wait_for_messages": "wait_for_messages",
    "send_message": "send_message",
    "send_file": "send_file",
    "send_reaction": "send_reaction",
    "mark_read": "mark_read",
    "list_requests": "list_requests",
    "send_invite": "send_invite",
    "accept_request": "accept_request",
    "decline_request": "decline_request",
    "request_tool_clearance": "request_tool_clearance",
}


def _collect_image_blocks(result: Any) -> list[dict[str, str]]:
    """Attach inline MCP image blocks for small downloaded image attachments."""
    items: list[dict[str, Any]] = []
    if isinstance(result, dict):
        if "messages" in result and isinstance(result["messages"], list):
            for entry in result["messages"]:
                if isinstance(entry, dict) and "message" in entry:
                    items.append(entry["message"])
                elif isinstance(entry, dict):
                    items.append(entry)
    blocks: list[dict[str, str]] = []
    for msg in items:
        for att in msg.get("attachments") or ():
            mime = str(att.get("mime") or "")
            path = str(att.get("local_path") or "")
            if not mime.startswith("image/") or not path or not os.path.isfile(path):
                continue
            try:
                if os.path.getsize(path) > MAX_IMAGE_BYTES:
                    continue
                with open(path, "rb") as fh:
                    data = base64.b64encode(fh.read()).decode("ascii")
                blocks.append({"type": "image", "data": data, "mimeType": mime})
            except OSError:
                continue
    return blocks


def format_tool_result(tool_name: str, result: Any) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(result, indent=2)}]
    if tool_name in ("get_messages", "wait_for_messages"):
        content.extend(_collect_image_blocks(result))
    return {"content": content, "isError": False}


class McpServer:
    """Stdio JSON-RPC 2.0 MCP server delegating to a Ward ApiClient or local ApiHandler."""

    def __init__(self, caller):
        self._caller = caller

    async def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "notifications/initialized" or req_id is None:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ward", "version": __version__},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            if os.environ.get("WARD_BRIDGE_ROLE") == "guest":
                if name in _ADMIN_ONLY_TOOLS:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "Permission denied: %s is admin-only." % name}],
                            "isError": True,
                        },
                    }
                scoped_chat = os.environ.get("WARD_CHAT_ID", "")
                if scoped_chat:
                    if name == "search_messages" and "chat_id" not in args:
                        args = dict(args, chat_id=int(scoped_chat))
                    if "chat_id" in args and str(args["chat_id"]) != scoped_chat:
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": "Permission denied: guest sessions can only access their own chat."}],
                                "isError": True,
                            },
                        }
            rpc_method = _TOOL_TO_METHOD.get(name)
            if rpc_method is None:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "Unknown tool: %s" % name}], "isError": True},
                }
            try:
                if rpc_method in ("wait_for_messages", "request_tool_clearance"):
                    timeout = float(args.get("timeout", 120.0 if rpc_method == "request_tool_clearance" else 60.0)) + 5.0
                else:
                    timeout = 60.0
                res = await self._caller(rpc_method, args, timeout)
                if os.environ.get("WARD_BRIDGE_ROLE") == "guest" and name == "list_chats":
                    scoped_chat = os.environ.get("WARD_CHAT_ID", "")
                    if scoped_chat and isinstance(res, dict) and isinstance(res.get("chats"), list):
                        res = dict(res, chats=[c for c in res["chats"] if str(c.get("id")) == scoped_chat])
                return {"jsonrpc": "2.0", "id": req_id, "result": format_tool_result(name, res)}
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": str(e)}], "isError": True},
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": "Method not found: %s" % method},
        }

    async def serve_stdio(self) -> None:
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin)

        while raw := await reader.readline():
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as e:
                out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}}
            else:
                out = await self.handle_request(req)
            if out is not None:
                sys.stdout.write(json.dumps(out) + "\n")
                sys.stdout.flush()


async def run_mcp(sock_path: str) -> int:
    """Run the stdio MCP server, forwarding tool calls to the Ward daemon's Unix socket."""
    client = ApiClient(sock_path)

    async def call_daemon(method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            return await client.call(method, params, timeout=timeout)
        except (ConnectionRefusedError, FileNotFoundError) as exc:
            raise RuntimeError(
                f"Ward daemon is not running at {sock_path}. "
                f"Start it with `ward --headless --bridge` (or `--profile <name>`)."
            ) from exc

    await McpServer(call_daemon).serve_stdio()
    return 0
