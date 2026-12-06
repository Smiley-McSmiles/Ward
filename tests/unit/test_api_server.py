"""Unit tests for ward.api.server (Unix-socket JSON-RPC API)."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import unittest
from types import SimpleNamespace

from ward.api.server import ApiClient, ApiServer


class _FakeSignalObj:
    def __init__(self):
        self._cbs: dict[int, tuple[str, object]] = {}
        self._seq = 0

    def connect(self, name: str, cb):
        self._seq += 1
        self._cbs[self._seq] = (name, cb)
        return self._seq

    def handler_is_connected(self, hid: int) -> bool:
        return hid in self._cbs

    def disconnect(self, hid: int) -> None:
        self._cbs.pop(hid, None)

    def emit_received(self, chat, msg, mode="omemo"):
        for name, cb in list(self._cbs.values()):
            if name == "received":
                cb(self, chat, msg, mode)


class ApiServerTests(unittest.TestCase):
    def test_unix_socket_roundtrip_and_wait_for_messages(self):
        chat = SimpleNamespace(
            id=1, account_id=1, jid="alice@example.org", type="chat", name="Alice",
            unread=1, last_activity=1000, preview="hi", encryption="default", encryption_state="pq",
        )
        msg_in = SimpleNamespace(
            id=42, chat_id=1, timestamp=1000, direction=0, outgoing=False,
            sender="alice@example.org", sender_jid="alice@example.org", sender_name="Alice",
            kind="text", body="hello", status=0, encrypted=True, encryption="omemo",
            reply_to="", attachments=[],
        )
        sent_calls: list[tuple[int, str]] = []

        class _Messaging(_FakeSignalObj):
            async def send_text(self, c, body, reply_to=None):
                sent_calls.append((c.id, body))
                return SimpleNamespace(
                    id=43, chat_id=c.id, timestamp=1001, direction=1, outgoing=True,
                    sender="bot@example.org", sender_jid="bot@example.org", sender_name="Bot",
                    kind="text", body=body, status=1, encrypted=True, encryption="omemo",
                    reply_to="", attachments=[],
                )

        messaging = _Messaging()
        acc = SimpleNamespace(id=1, jid="bot@example.org", enabled=True)
        core = SimpleNamespace(
            accounts=SimpleNamespace(list=lambda: [acc]),
            sessions={1: SimpleNamespace(online=True, account=SimpleNamespace(state="online"))},
            settings={"encryption.protocol": "pq"},
            pq=SimpleNamespace(available=True),
            omemo=SimpleNamespace(available=True),
            pgp=None,
            chats=SimpleNamespace(
                by_id={1: chat},
                find=lambda aid, jid: chat if jid == "alice@example.org" else None,
                lists={},
            ),
            requests=SimpleNamespace(items=lambda: [
                SimpleNamespace(account_id=1, jid="carol@example.org", kind="message",
                                text="hi", timestamp=999, encryption="omemo2"),
                SimpleNamespace(account_id=1, jid="dave@example.org", kind="subscription",
                                text="", timestamp=1000, encryption="pq"),
            ]),
            messaging=messaging,
            files=SimpleNamespace(),
            db=SimpleNamespace(),
        )

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                sock = os.path.join(tmp, "ward.sock")
                srv = ApiServer(core, sock)
                await srv.start()
                try:
                    mode = stat.S_IMODE(os.stat(sock).st_mode)
                    self.assertEqual(mode, 0o600)
                    client = ApiClient(sock)
                    st = await client.call("status")
                    self.assertTrue(st["pq"])
                    self.assertEqual(st["preferred_protocol"], "pq")
                    self.assertTrue(st["omemo"])
                    self.assertEqual(st["unread_total"], 1)

                    chats = await client.call("list_chats")
                    self.assertEqual(chats["chats"][0]["jid"], "alice@example.org")
                    self.assertEqual(chats["chats"][0]["encryption_state"], "pq")

                    reqs = await client.call("list_requests")
                    self.assertEqual(reqs["requests"][0]["encryption"], "omemo2")
                    self.assertTrue(reqs["requests"][0]["pre_quantum"])
                    self.assertEqual(reqs["requests"][1]["encryption"], "pq")
                    self.assertFalse(reqs["requests"][1]["pre_quantum"])

                    sent = await client.call("send_message", {"chat_id": 1, "body": "On it!"})
                    self.assertEqual(sent_calls, [(1, "On it!")])
                    self.assertEqual(sent["sent"]["body"], "On it!")

                    async def trigger():
                        await asyncio.sleep(0.05)
                        messaging.emit_received(chat, msg_in)

                    t = asyncio.create_task(trigger())
                    waited = await client.call("wait_for_messages", {"timeout": 2.0})
                    await t
                    self.assertEqual(waited["messages"][0]["message"]["body"], "hello")
                finally:
                    await srv.stop()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
