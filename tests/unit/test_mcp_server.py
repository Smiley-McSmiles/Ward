"""Unit tests for ward.mcp.server (stdio MCP protocol and image blocks)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from ward.mcp.server import McpServer


class McpServerTests(unittest.TestCase):
    def test_initialize_tools_list_and_image_blocks(self):
        with tempfile.NamedTemporaryFile(suffix=".png") as img:
            img.write(b"\x89PNG\r\n\x1a\nfakepng")
            img.flush()

            async def fake_caller(method, params, timeout):
                self.assertEqual(method, "get_messages")
                return {
                    "chat": {"id": 1},
                    "messages": [
                        {
                            "id": 10,
                            "body": "see pic",
                            "attachments": [{"mime": "image/png", "local_path": img.name}],
                        }
                    ],
                }

            srv = McpServer(fake_caller)

            async def run():
                init = await srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init["result"]["serverInfo"]["name"], "ward")

                tools = await srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                by_name = {t["name"]: t for t in tools["result"]["tools"]}
                self.assertTrue({"ward_status", "send_message", "send_file", "wait_for_messages", "get_messages"} <= set(by_name))
                self.assertIn("PQ", by_name["ward_status"]["description"])
                self.assertIn("PQ", by_name["send_message"]["description"])
                self.assertIn("pre-quantum", by_name["list_requests"]["description"])

                res = await srv.handle_request({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "get_messages", "arguments": {"chat_id": 1}},
                })
                content = res["result"]["content"]
                self.assertEqual(content[0]["type"], "text")
                self.assertIn("see pic", json.loads(content[0]["text"])["messages"][0]["body"])
                self.assertEqual(content[1]["type"], "image")
                self.assertEqual(content[1]["mimeType"], "image/png")
                self.assertEqual(base64.b64decode(content[1]["data"]), b"\x89PNG\r\n\x1a\nfakepng")

                with patch.dict(os.environ, {"WARD_BRIDGE_ROLE": "guest", "WARD_CHAT_ID": "2"}):
                    denied = await srv.handle_request({
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "send_invite", "arguments": {"jid": "test@sonder.guru"}},
                    })
                    self.assertTrue(denied["result"]["isError"])
                    self.assertIn("admin-only", denied["result"]["content"][0]["text"])

                    cross_chat = await srv.handle_request({
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "get_messages", "arguments": {"chat_id": 1}},
                    })
                    self.assertTrue(cross_chat["result"]["isError"])
                    self.assertIn("own chat", cross_chat["result"]["content"][0]["text"])

            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
